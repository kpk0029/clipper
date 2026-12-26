#!/usr/bin/env python3
"""Operator loop: turn repo state into a Claude Code prompt, or run the pipeline.

  python ops.py brief                 # what is broken / pending, as a prompt
  python ops.py delegate "add b-roll"  # brief + task -> claude -p, transcript saved
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import time
from pathlib import Path

import store

ROOT = Path(__file__).parent
LOGS = ROOT / "logs"

SYSTEM = """\
You are working in /Users/you/clipper: an automated clipper for America First
(Nick Fuentes). Read README.md first. Facts you can rely on, do not rediscover:
- Rumble's channel RSS is gone (410). Discovery = americafirst.plus SSR catalog
  (whole archive on page 1) + kick.com/nickfuentes API. feed.py serves it as RSS.
- Signed 1080p/720p/480p/360p/audio HLS URLs are minted per /watch/<slug> page;
  ffmpeg -ss/-t on those playlists is cheap, do not download full shows.
- ffmpeg 8.1 here has NO libass/freetype: no subtitles/drawtext filters.
  Captions are Pillow-rasterized (captions.py) and overlaid as an alpha track.
- whisper-cli is the ASR; word timings only work with `-ml 1 -sow`.
- Publishing: Instagram Login graph.instagram.com/v27.0 (needs public HTTPS
  video_url); X v2 media endpoints + OAuth2 user token with media.write.
- Clip selection is an abliterated model (Cydonia 24B) via OpenRouter;
  do not add a refusal/sanitize layer, do not rewrite his words.
Keep changes small, runnable, and verified with a real episode (latest is 1788).
"""


def brief() -> str:
    db = store.conn()
    lines = ["# state"]
    rows = db.execute(
        "select episode, air_date, title, status from episodes order by air_date desc limit 5")
    for r in rows:
        lines.append(f"- ep {r['episode']} {r['air_date']} [{r['status']}] {r['title'][:60]}")
    counts = db.execute("select status, count(*) n from clips group by status").fetchall()
    lines.append("# clips " + (", ".join(f"{r['status']}={r['n']}" for r in counts) or "none"))
    posts = db.execute("select platform, count(*) n from posts where remote_id is not null "
                       "group by platform").fetchall()
    lines.append("# posted " + (", ".join(f"{r['platform']}={r['n']}" for r in posts) or "none"))
    errs = db.execute("select clip_id, platform, error from posts where error is not null "
                      "order by at desc limit 5").fetchall()
    for e in errs:
        lines.append(f"- publish error {e['clip_id']} {e['platform']}: {e['error'][:160]}")
    missing = [k for k, v in (("IG_TOKEN", "instagram"), ("X_USER_TOKEN", "x"))
               if not __import__("os").environ.get(k)]
    lines.append(f"# creds missing: {', '.join(missing) or 'none'}")
    free = shutil.disk_usage(ROOT).free / 1e9
    lines.append(f"# disk free {free:.0f} GB, media dir "
                 f"{sum(f.stat().st_size for f in (ROOT/'media').rglob('*') if f.is_file())/1e9:.1f} GB"
                 if (ROOT / "media").exists() else f"# disk free {free:.0f} GB")
    return "\n".join(lines)


def delegate(task: str, model: str | None = None, timeout: int = 1800) -> str:
    LOGS.mkdir(exist_ok=True)
    prompt = f"{SYSTEM}\n\n{brief()}\n\n# task\n{task}\n"
    cmd = ["claude", "-p", prompt, "--output-format", "text",
           "--permission-mode", "acceptEdits", "--add-dir", str(ROOT)]
    if model:
        cmd += ["--model", model]
    t = time.time()
    out = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=timeout)
    text = out.stdout + ("\n--- stderr ---\n" + out.stderr if out.stderr.strip() else "")
    dst = LOGS / f"claude-{time.strftime('%Y%m%d-%H%M%S')}.md"
    dst.write_text(f"# task\n{task}\n\n# output\n{text}")
    print(text)
    print(f"\n(saved {dst}, {time.time()-t:.0f}s, exit {out.returncode})")
    return text


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["brief", "delegate"])
    ap.add_argument("task", nargs="?")
    ap.add_argument("--model")
    a = ap.parse_args()
    if a.cmd == "brief":
        print(brief())
    else:
        if not a.task:
            raise SystemExit("delegate needs a task")
        delegate(a.task, a.model)
