#!/usr/bin/env python3
"""Hand rendered clips to Postline (http://127.0.0.1:8765) with their captions.

Postline is a separate app; this only speaks its HTTP API. Nothing here tells
Postline where the clips came from.

  python export_postline.py --episode 1788 --platforms instagram,x --at 09:00 --tz America/New_York
  python export_postline.py --clips 1788:3592 --platforms instagram,facebook_reel --dry-run
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).parent
EXPORTED = ROOT / "data" / "postline_exported.json"
CAPTION_KEY = {
    "instagram": "caption_ig",
    "x": "caption_x",
    "tiktok": "caption_x",
    "facebook_reel": "caption_x",
    "facebook_feed": "caption_x",
}


def local_zone() -> str:
    """IANA zone of this machine (/etc/localtime is a symlink into zoneinfo)."""
    try:
        parts = str(Path("/etc/localtime").resolve()).split("zoneinfo/")
        if len(parts) == 2:
            return parts[1]
    except OSError:
        pass
    return "UTC"


def api(base: str, path: str, *, method: str = "GET", body: bytes | None = None,
        headers: dict | None = None, timeout: int = 600) -> dict:
    req = urllib.request.Request(base.rstrip("/") + path, data=body,
                                 headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{method} {path} -> {e.code}: {e.read().decode()[:300]}") from None


def upload(base: str, path: Path, name: str) -> int:
    """Postline's upload endpoint takes the raw file body, not multipart."""
    out = api(base, f"/api/assets/upload?filename={urllib.parse.quote(name)}",
              method="POST", body=path.read_bytes(),
              headers={"Content-Type": "video/mp4"})
    return int(out["id"])


def slug(text: str, limit: int = 70) -> str:
    keep = "".join(ch if ch.isalnum() or ch in " -_" else "" for ch in text)
    return (" ".join(keep.split())[:limit].strip() or "clip")


def caption_for(clip: dict, platform: str, tags: list[str]) -> str:
    text = (clip.get(CAPTION_KEY.get(platform, "caption_x")) or "").strip()
    if platform == "instagram":
        return text + ("\n\n" + " ".join(tags) if tags else "")
    return (text + (" " + " ".join(tags) if tags else "")).strip()


def clips_from_db(episode: int | None, ids: list[str], status: str) -> list[dict]:
    db = sqlite3.connect(ROOT / "state.db")
    db.row_factory = sqlite3.Row
    if ids:
        q = f"select * from clips where id in ({','.join('?' * len(ids))})"
        rows = db.execute(q, ids).fetchall()
    elif episode is not None:
        rows = db.execute("select * from clips where episode=? and status=? order by score desc",
                          (episode, status)).fetchall()
    else:
        rows = db.execute("select * from clips where status=? order by updated desc",
                          (status,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if not d.get("render_path") or not Path(d["render_path"]).exists():
            continue
        d["hashtags"] = json.loads(d["hashtags"] or "[]")
        out.append(d)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default=os.environ.get("POSTLINE_API", "http://127.0.0.1:8765"))
    ap.add_argument("--episode", type=int)
    ap.add_argument("--clips", help="comma-separated clip ids, e.g. 1788:3592")
    ap.add_argument("--status", default="rendered")
    ap.add_argument("--platforms", default="instagram,x",
                    help="instagram,x,facebook_reel,facebook_feed,tiktok")
    ap.add_argument("--at", help="first slot, local wall clock YYYY-MM-DDTHH:MM (default: now)")
    ap.add_argument("--tz", default=local_zone())
    ap.add_argument("--gap", type=int, default=0, help="minutes between platforms")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="re-export clips already sent")
    a = ap.parse_args()

    ids = [x.strip() for x in a.clips.split(",")] if a.clips else []
    clips = clips_from_db(a.episode, ids, a.status)
    if not clips:
        print("no rendered clips matched")
        return 1

    done = json.loads(EXPORTED.read_text()) if EXPORTED.exists() else {}
    platforms = [p.strip() for p in a.platforms.split(",") if p.strip()]
    base_time = (datetime.fromisoformat(a.at) if a.at
                 else datetime.now().replace(second=0, microsecond=0))

    for clip in clips:
        if clip["id"] in done and not a.force:
            print(f"{clip['id']}: already exported -> {done[clip['id']]}")
            continue
        title = (clip.get("title") or f"clip {clip['id']}")[:90]
        targets = []
        for n, platform in enumerate(platforms):
            targets.append({
                "platform": platform,
                "caption": caption_for(clip, platform, clip["hashtags"]),
                "local_time": (base_time + timedelta(minutes=a.gap * n)).strftime("%Y-%m-%dT%H:%M"),
                "tz": a.tz,
            })
        if a.dry_run:
            print(f"{clip['id']} {Path(clip['render_path']).name} -> {len(targets)} targets")
            print(json.dumps({"title": title, "targets": targets}, indent=1)[:1200])
            continue
        asset_id = upload(a.api, Path(clip["render_path"]), slug(title) + ".mp4")
        api(a.api, f"/api/assets/{asset_id}", method="PATCH",
            body=json.dumps({"title": title}).encode(),
            headers={"Content-Type": "application/json"})
        out = api(a.api, "/api/posts", method="POST",
                  body=json.dumps({"asset_id": asset_id, "title": title,
                                   "base_caption": targets[0]["caption"] if targets else "",
                                   "targets": targets}).encode(),
                  headers={"Content-Type": "application/json"})
        if out.get("created"):  # an idempotent repeat returns no new targets
            done[clip["id"]] = {"post_id": out.get("post_id"), "targets": out.get("created")}
            EXPORTED.parent.mkdir(exist_ok=True)
            EXPORTED.write_text(json.dumps(done, indent=1))
        print(f"{clip['id']} -> post {out.get('post_id')} targets {out.get('created')} "
              f"status {out.get('status')}")
        for b in out.get("blocked", []):
            print(f"   blocked {b.get('platform')}: {'; '.join(b.get('blockers', []))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
