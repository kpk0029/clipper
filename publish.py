"""Publishers: Instagram Reels (Instagram Login) and X (v2 media + post).

Dry-run unless `live=True`. IG needs the MP4 at a public HTTPS URL: set
`public_base` and sync files yourself, or `upload_cmd` whose last stdout line is
the URL (e.g. `rclone copyto {file} r2:{bucket}/{key} && echo {public_base}/{key}`).
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

IGV = "v27.0"
IG_HOST = "https://graph.instagram.com"
X_HOST = "https://api.x.com"


# ---------------------------------------------------------------- http
def _req(url: str, *, method: str = "GET", body: bytes | None = None,
         headers: dict | None = None, form: dict | None = None, auth: str | None = None,
         timeout: int = 120) -> dict:
    h = dict(headers or {})
    if form is not None:
        body = urllib.parse.urlencode(form).encode()
        h.setdefault("Content-Type", "application/x-www-form-urlencoded")
    if auth:
        h["Authorization"] = auth
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:800]
        raise RuntimeError(f"{method} {url.split('?')[0]} -> {e.code}: {detail}") from None


# ---------------------------------------------------------------- instagram
def public_url(video: Path, c: dict) -> str:
    if c.get("upload_cmd"):
        out = subprocess.run(
            c["upload_cmd"].format(file=str(video), key=video.name,
                                   public_base=(c.get("public_base") or "").rstrip("/")),
            shell=True, capture_output=True, text=True, check=True)
        return out.stdout.strip().splitlines()[-1]
    base = (c.get("public_base") or "").rstrip("/")
    if not base:
        raise RuntimeError("instagram: set public_base or upload_cmd in config.toml")
    return f"{base}/{video.name}"


def ig_publish(video: Path, caption: str, cfg: dict, live: bool) -> dict:
    c = cfg["instagram"]
    user = c["ig_user_id"]
    create = {"media_type": "REELS", "caption": caption,
              "share_to_feed": bool(c.get("share_to_feed", True)),
              "thumb_offset": int(max(0.0, c.get("thumb_offset_s", 1.0)) * 1000)}
    if not live:
        return {"platform": "instagram", "dry_run": True,
                "request": {"POST": f"{IG_HOST}/{c.get('api_version', IGV)}/{user}/media",
                            **create, "video_url": "<public url>"}}
    tok = os.environ[c["token_env"]]
    create["video_url"] = public_url(video, c)
    cid = _req(f"{IG_HOST}/{c.get('api_version', IGV)}/{user}/media", method="POST",
               body=json.dumps(create).encode(),
               headers={"Content-Type": "application/json"},
               auth=f"Bearer {tok}")["id"]
    deadline, delay = time.time() + 600, 10
    while time.time() < deadline:
        st = _req(f"{IG_HOST}/{c.get('api_version', IGV)}/{cid}?fields=status_code,status", auth=f"Bearer {tok}")
        code = st.get("status_code")
        if code == "FINISHED":
            break
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"container {cid}: {st}")
        time.sleep(delay)
        delay = min(60, delay * 2)
    else:
        raise RuntimeError("instagram: container not FINISHED in 10 min")
    mid = _req(f"{IG_HOST}/{c.get('api_version', IGV)}/{user}/media_publish", method="POST",
               form={"creation_id": cid}, auth=f"Bearer {tok}")["id"]
    perma = _req(f"{IG_HOST}/{c.get('api_version', IGV)}/{mid}?fields=permalink", auth=f"Bearer {tok}")
    return {"platform": "instagram", "id": mid, "url": perma.get("permalink")}


def ig_quota(cfg: dict) -> dict:
    c = cfg["instagram"]
    d = _req(f"{IG_HOST}/{c.get('api_version', IGV)}/{c['ig_user_id']}/content_publishing_limit"
             f"?fields=quota_usage,config", auth=f"Bearer {os.environ[c['token_env']]}")
    return d["data"][0]


# ---------------------------------------------------------------- x
def _x_token(c: dict) -> str:
    tok = os.environ[c["env"]["user_token"]]
    if c.get("refresh") and os.environ.get(c["env"]["refresh_token"]):
        try:
            _req(f"{X_HOST}/2/oauth2/token", method="POST",
                 form={"grant_type": "refresh_token",
                       "refresh_token": os.environ[c["env"]["refresh_token"]],
                       "client_id": os.environ[c["env"]["client_id"]]})
        except RuntimeError:
            pass
    return tok


def x_upload(video: Path, cfg: dict, live: bool) -> str:
    c = cfg["x"]
    if not live:
        return "<media_id>"
    tok = _x_token(c)
    a = f"Bearer {tok}"
    init = _req(f"{X_HOST}/2/media/upload/initialize", method="POST", auth=a,
                body=json.dumps({"media_type": "video/mp4",
                                 "total_bytes": video.stat().st_size,
                                 "media_category": "tweet_video"}).encode(),
                headers={"Content-Type": "application/json"})["data"]
    mid, chunk = init["id"], 4 * 1024 * 1024
    with open(video, "rb") as fh:
        for idx, off in enumerate(range(0, video.stat().st_size, chunk)):
            blob = fh.read(chunk)
            b = "----x" + os.urandom(8).hex()
            body = (f"--{b}\r\nContent-Disposition: form-data; name=\"media\"; "
                    f"filename=\"chunk\"\r\nContent-Type: application/octet-stream\r\n\r\n"
                    ).encode() + blob + f"\r\n--{b}--\r\n".encode()
            _req(f"{X_HOST}/2/media/upload/{mid}/append", method="POST", body=body, auth=a,
                 headers={"Content-Type": f"multipart/form-data; boundary={b}"})
    final = _req(f"{X_HOST}/2/media/upload/{mid}/finalize", method="POST", auth=a,
                 headers={"Content-Type": "application/json"})
    info = (final.get("data") or {}).get("processing_info") or {}
    while info.get("state") in ("pending", "in_progress"):
        time.sleep(info.get("check_after_secs", 2))
        st = _req(f"{X_HOST}/2/media/upload?command=STATUS&media_id={mid}", auth=a)
        info = (st.get("data") or {}).get("processing_info") or {}
    if info.get("state") == "failed":
        raise RuntimeError(f"x media failed: {info}")
    alt = (cfg.get("x") or {}).get("alt_text")
    if alt:
        _req(f"{X_HOST}/2/media/metadata", method="POST", auth=a,
             body=json.dumps({"id": mid,
                              "metadata": {"alt_text": {"text": alt[:1000]}}}).encode(),
             headers={"Content-Type": "application/json"})
    return mid


def x_post(video: Path, text: str, cfg: dict, live: bool) -> dict:
    c = cfg["x"]
    if not live:
        return {"platform": "x", "dry_run": True,
                "request": {"POST": f"{X_HOST}/2/tweets",
                            "text": text, "media_ids": ["<uploaded>"]}}
    mid = x_upload(video, cfg, live)
    d = _req(f"{X_HOST}/2/tweets", method="POST", auth=f"Bearer {_x_token(c)}",
             body=json.dumps({"text": text, "media": {"media_ids": [mid]}}).encode(),
             headers={"Content-Type": "application/json"})
    tid = d["data"]["id"]
    return {"platform": "x", "id": tid, "url": f"https://x.com/i/status/{tid}"}
