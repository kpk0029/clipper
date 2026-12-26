#!/usr/bin/env python3
"""America First clipper.

  clip.py doctor [--json]
  clip.py backfill --from-ep 300 --to-ep 320 --limit 5 --dry-run
  clip.py feed --serve
  clip.py run                 # discover -> ingest -> select -> render
  clip.py run --publish --live
  clip.py render --episode 1788 --top 2
  clip.py publish --clip 1788:3421 --live
"""
from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
import time
import urllib.error
import urllib.parse
from pathlib import Path

import afplus
import asr
import feed
import render
import select_clips
import store
from publish import ig_publish, x_post

ROOT = Path(__file__).parent
DATA = ROOT / "data"
MEDIA = ROOT / "media"


def cfg() -> dict:
    import tomllib

    c = tomllib.loads((ROOT / "config.toml").read_text())
    c.setdefault("brand", {})
    c.setdefault("publish", {"platforms": ["instagram", "x"]})
    return c


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- stages
def stage_discover(c: dict, pages: int = 1) -> int:
    db = store.conn()
    eps = afplus.episodes(("af",)) or afplus.catalog(pages=pages, category="af")
    for e in eps:
        store.upsert_episode(db, e)
    log(f"discover: {len(eps)} episodes in catalog, "
        f"{len(store.new_episodes(db, 99))} new")
    return len(eps)


def stage_ingest(c: dict, episode: int, force: bool = False) -> list[dict] | None:
    db = store.conn()
    ep = store.episode(db, episode)
    if not ep:
        raise SystemExit(f"episode {episode} not discovered yet; run `clip.py discover`")
    work = DATA / str(episode)
    work.mkdir(parents=True, exist_ok=True)
    words_path = work / "words.json"

    if words_path.exists() and not force:
        log(f"ingest {episode}: transcript cached")
        w = json.loads(words_path.read_text())
        store.set_episode(db, episode, words_path=str(words_path), status="transcribed")
        return w

    urls = None
    try:
        urls = afplus.signed_urls(ep["slug"])
        (work / "urls.json").write_text(json.dumps(urls, indent=1))
        os.chmod(work / "urls.json", 0o600)  # signed CDN URLs are tokens
    except Exception:  # noqa: BLE001 - any gate falls back to feed audio
        log(f"ingest {episode}: video gated, using member feed audio")
    audio = urls["audio"] if urls else afplus.episode_audio(episode)
    if not audio:
        raise SystemExit(f"episode {episode}: no audio source (feed not configured?)")
    wav = work / "audio.wav"
    if force or not wav.exists():
        log(f"ingest {episode}: audio {int(ep['duration']//60)}m ...")
        t = time.time()
        asr.extract_audio(audio, wav)
        log(f"ingest {episode}: audio done in {time.time()-t:.0f}s "
            f"({wav.stat().st_size/1e6:.0f} MB)")
    t = time.time()
    log(f"ingest {episode}: transcribing ...")
    words = asr.transcribe(wav, words_path, language=c["asr"].get("language", "en"),
                           threads=c["asr"].get("threads", 6))
    words_path.write_text(json.dumps(words))
    store.set_episode(db, episode, words_path=str(words_path), status="transcribed",
                      audio_path=str(wav))
    log(f"ingest {episode}: {len(words)} words in {time.time()-t:.0f}s")
    return words


def stage_select(c: dict, episode: int, top: int | None = None) -> list[dict]:
    db = store.conn()
    ep = store.episode(db, episode)
    words = json.loads(Path(ep["words_path"]).read_text())
    top = top or int(c["clip"]["per_episode"])
    log(f"select {episode}: segmenting ...")
    cands = select_clips.segment(words, dict(ep), c)
    cands = select_clips.score_blocks(cands, words, dict(ep), c)
    (Path(ep["words_path"]).parent / "blocks.json").write_text(json.dumps(cands, indent=1))
    import statistics
    d = [x["end"] - x["start"] for x in cands]
    if d:
        log(f"select {episode}: {len(cands)} topic blocks, median {statistics.median(d):.0f}s, "
            f"p10 {sorted(d)[len(d)//10]:.0f}s, p90 {sorted(d)[9*len(d)//10]:.0f}s -> rank {top}")
    picks = select_clips.rank(cands, dict(ep), c, top=top)
    picks = select_clips.snap(picks, words, c)
    picks = select_clips.trim_ads(picks, words, dict(ep), c)
    picks = select_clips.snap(picks, words, c)
    # a re-select replaces unrendered candidates; rendered/published rows stay
    db.execute("delete from clips where episode=? and status='candidate'", (episode,))
    db.commit()
    store.save_clips(db, episode, picks)
    store.set_episode(db, episode, status="selected")
    for p in picks:
        cid = f"{episode}:{round(p['start'])}"
        log(f"  {cid:12} {p['start']:7.1f}-{p['end']:7.1f} "
            f"({(p['end']-p['start'])/60:.1f} min)  {p.get('title') or ''}")
    return picks


def stage_render(c: dict, clip: dict, force: bool = False) -> Path:
    db = store.conn()
    ep = store.episode(db, clip["episode"])
    out = MEDIA / str(clip["episode"]) / f"{clip['id'].split(':')[-1]}.mp4"
    if out.exists() and not force:
        log(f"render {clip['id']}: cached")
        return out
    urls_path = DATA / str(clip["episode"]) / "urls.json"
    if not urls_path.exists():
        try:
            urls = afplus.signed_urls(ep["slug"])
        except Exception:  # noqa: BLE001
            log(f"render {clip['id']}: video is members-only; transcript kept")
            return None
    else:
        urls = json.loads(urls_path.read_text())
    dur = clip["end"] - clip["start"]
    work = DATA / str(clip["episode"]) / f"src_{clip['id'].split(':')[-1]}.mp4"
    src = afplus.best_video(urls["master"]) if urls.get("master") else urls["v1080"]
    log(f"render {clip['id']}: grab {dur:.1f}s @ {clip['start']:.1f}s")
    render.grab(src, clip["start"], dur, work)
    words = json.loads(Path(ep["words_path"]).read_text())
    log(f"render {clip['id']}: compose")
    render.compose(work, words, dict(clip), c, out)
    cover = out.with_suffix(".jpg")
    render.cover(out, min(1.0, dur / 3), cover)
    xv = out.with_name(out.stem + ".x.mp4")
    render.shrink(out, xv)
    work.unlink(missing_ok=True)
    db.execute("update clips set render_path=?, status='rendered', updated=? where id=?",
               (str(out), time.time(), clip["id"]))
    db.commit()
    log(f"render {clip['id']}: {out} ({out.stat().st_size/1e6:.1f} MB)")
    return out


def stage_publish(c: dict, clip: dict, live: bool) -> None:
    db = store.conn()
    video = Path(clip["render_path"])
    xv = video.with_name(video.stem + ".x.mp4")
    tags = " ".join("#" + t for t in json.loads(clip["hashtags"] or "[]"))
    platforms = c["publish"]["platforms"]
    for p in platforms:
        row = db.execute("select * from posts where clip_id=? and platform=?",
                         (clip["id"], p)).fetchone()
        if row and row["remote_id"]:
            log(f"publish {clip['id']} {p}: already {row['remote_id']}")
            continue
        try:
            if p == "instagram":
                cap = (clip["caption_ig"] or "") + ("\n\n" + tags if tags else "")
                res = ig_publish(video, cap, c, live)
            elif p == "x":
                text = (clip["caption_x"] or "") + (" " + tags if tags else "")
                res = x_post(xv if xv.exists() else video, text, c, live)
            else:
                continue
        except Exception as e:  # noqa: BLE001 - recorded per platform
            db.execute("insert or replace into posts(clip_id,platform,at,error) values(?,?,?,?)",
                       (clip["id"], p, time.time(), str(e)))
            db.commit()
            log(f"publish {clip['id']} {p}: FAILED {e}")
            continue
        if not live:
            log(f"publish {clip['id']} {p}: dry-run {json.dumps(res)[:300]}")
            continue
        db.execute("insert or replace into posts(clip_id,platform,remote_id,url,at) "
                   "values(?,?,?,?,?)",
                   (clip["id"], p, res.get("id"), res.get("url"), time.time()))
        db.execute("update clips set status='published', updated=? where id=?",
                   (time.time(), clip["id"]))
        db.commit()
        log(f"publish {clip['id']} {p}: {res.get('url')}")


# ---------------------------------------------------------------- cli
def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="clip.py")
    sub = ap.add_subparsers(dest="cmd", required=True)

    dr = sub.add_parser("doctor")
    dr.add_argument("--json", action="store_true", help="print checks as a JSON list")
    f = sub.add_parser("feed")
    f.add_argument("--serve", action="store_true")
    f.add_argument("--port", type=int, default=8787)
    f.add_argument("--pages", type=int, default=1)

    d = sub.add_parser("discover")
    d.add_argument("--pages", type=int, default=1)

    i = sub.add_parser("ingest")
    i.add_argument("--episode", type=int, required=True)
    i.add_argument("--force", action="store_true")

    s = sub.add_parser("select")
    s.add_argument("--episode", type=int, required=True)
    s.add_argument("--top", type=int)

    r = sub.add_parser("render")
    r.add_argument("--episode", type=int)
    r.add_argument("--clip")
    r.add_argument("--top", type=int)
    r.add_argument("--force", action="store_true")

    p = sub.add_parser("publish")
    p.add_argument("--clip", required=True)
    p.add_argument("--live", action="store_true")
    p.add_argument("--platform", choices=["instagram", "x", "all"], default="all")

    run = sub.add_parser("run")
    run.add_argument("--pages", type=int, default=1)
    run.add_argument("--episode", type=int)
    run.add_argument("--top", type=int)
    run.add_argument("--publish", action="store_true")
    run.add_argument("--live", action="store_true")

    b = sub.add_parser("backfill", help="ingest+select `new` episodes from the DB, resumable")
    b.add_argument("--from-ep", type=int, help="first episode number (inclusive)")
    b.add_argument("--to-ep", type=int, help="last episode number (inclusive)")
    b.add_argument("--limit", type=int, default=1, help="episodes this run (0 = all)")
    b.add_argument("--order", choices=["newest", "oldest"], default="oldest")
    b.add_argument("--interval", type=float, default=4.0, help="seconds between episodes")
    b.add_argument("--render", type=int, default=0, help="render the top N picks")
    b.add_argument("--dry-run", action="store_true", help="print the queue, no network")
    b.add_argument("--yes", action="store_true", help="skip the confirmation prompt")

    a = ap.parse_args(argv)
    c = cfg()

    if a.cmd == "doctor":
        return doctor(c, a.json)
    if a.cmd == "backfill":
        return backfill(c, a)
    if a.cmd == "feed":
        if a.serve:
            feed.serve(port=a.port, pages=a.pages)
        else:
            print(feed.rss(feed.discover(a.pages), feed.kick_live()))
        return 0
    if a.cmd == "discover":
        stage_discover(c, a.pages)
        return 0
    if a.cmd == "ingest":
        stage_ingest(c, a.episode, a.force)
        return 0
    if a.cmd == "select":
        stage_select(c, a.episode, a.top)
        return 0
    if a.cmd == "render":
        db = store.conn()
        if a.clip:
            clips = [db.execute("select * from clips where id=?", (a.clip,)).fetchone()]
        elif a.episode:
            clips = store.clips_for(db, a.episode)[: a.top or 99]
        else:
            raise SystemExit("render: --clip or --episode")
        for cl in clips:
            stage_render(c, dict(cl), a.force)
        return 0
    if a.cmd == "publish":
        if a.platform != "all":
            c["publish"]["platforms"] = [a.platform]
        db = store.conn()
        cl = db.execute("select * from clips where id=?", (a.clip,)).fetchone()
        if not cl or not cl["render_path"]:
            raise SystemExit(f"{a.clip}: not rendered")
        stage_publish(c, dict(cl), a.live)
        return 0
    if a.cmd == "run":
        if a.episode:
            eps = [a.episode]
        else:
            stage_discover(c, a.pages)
            eps = [r["episode"] for r in store.new_episodes(store.conn(), 1)]
        for ep in eps:
            stage_ingest(c, ep)
            have = store.clips_for(store.conn(), ep)
            if have and not a.top:
                log(f"select {ep}: {len(have)} clips already, skipping (pass --top to redo)")
            else:
                stage_select(c, ep, a.top)
            db = store.conn()
            for cl in store.clips_for(db, ep, "candidate"):
                stage_render(c, dict(cl))
            if a.publish:
                for cl in store.clips_for(db, ep, "rendered"):
                    stage_publish(c, dict(cl), a.live)
        return 0
    return 1


# ---------------------------------------------------------------- secrets
# Episode 302: outside the free window, so its watch page only carries a signed
# CDN manifest when the member cookie is sent.
MEMBERS_PROBE_SLUG = "new-years-whitepills"
AUTH_RE = re.compile(r"401|403|paywall|sign in|expired", re.IGNORECASE)
COOKIE_FIX = ("refresh ~/.config/clipper/afp_cookie from 1Password `AI/AmericaFirst.plus "
              "session` (umask 077, chmod 600), then run `clip.py doctor`")
RSS_FIX = ("refresh ~/.config/clipper/afp_rss_url from 1Password `AI/AmericaFirst.plus` "
           "(umask 077, chmod 600)")
_URL_RE = re.compile(r"https?://[^\s'\"<>]+")
_TOKEN_RE = re.compile(r"token=[^\s&'\"]+", re.IGNORECASE)


def redact(text: str) -> str:
    """Keep scheme+host+path of URLs; drop query strings (feed token) and CDN paths
    (signed). Anything printed or stored from an exception goes through here."""
    def one(m: re.Match) -> str:
        u = urllib.parse.urlsplit(m.group(0))
        path = "/..." if u.netloc.endswith("njf.app") else u.path
        return f"{u.scheme}://{u.netloc}{path}" + ("?<has_token>" if u.query else "")
    return _TOKEN_RE.sub("token=<redacted>", _URL_RE.sub(one, str(text)))


def _tilde(p: Path) -> str:
    home = str(Path.home())
    return "~" + str(p)[len(home):] if str(p).startswith(home + os.sep) else str(p)


def _chk(cid: str, status: str, detail: str, fix: str = "") -> dict:
    return {"id": cid, "status": status, "detail": redact(detail), "fix": fix}


def check_secret_file(cid: str, path: Path, fix: str) -> dict:
    """Exists, regular file (not a symlink), mode 0600, non-empty. Never reads it out."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        return _chk(cid, "fail", f"{_tilde(path)} missing", fix)
    if not stat.S_ISREG(st.st_mode):
        return _chk(cid, "fail", f"{_tilde(path)} is not a regular file",
                    f"replace it with a plain file: {fix}")
    mode = stat.S_IMODE(st.st_mode)
    chmod = f"chmod 600 {_tilde(path)}"
    if mode & 0o077:
        return _chk(cid, "fail", f"{_tilde(path)} mode {mode:04o}, group/other can access "
                    "(want 0600)", f"{chmod}; it was exposed, so rotate it: {fix}")
    if st.st_size == 0:
        return _chk(cid, "fail", f"{_tilde(path)} is empty", fix)
    if mode != 0o600:
        return _chk(cid, "warn", f"{_tilde(path)} mode {mode:04o} (want 0600)", chmod)
    extra = ""
    if cid == "afp_rss_url":
        extra = f", has_token: {'true' if 'token=' in path.read_text() else 'false'}"
    return _chk(cid, "ok", f"{_tilde(path)} regular file, mode 0600, {st.st_size} bytes{extra}")


def check_feed() -> dict:
    """HEAD answers 200 and the body carries at least one <enclosure>."""
    url = afplus.rss_url()
    if not url:
        return _chk("feed", "warn", "skipped: no member feed URL configured", RSS_FIX)
    try:
        code, _ = afplus.probe(url, method="HEAD")
        if code != 200:
            why = " (feed token rejected)" if code in (401, 403) else ""
            return _chk("feed", "fail", f"HEAD {code}{why}", RSS_FIX)
        code, body = afplus.probe(url, limit=256_000)
    except OSError as e:
        return _chk("feed", "fail", f"feed unreachable: {type(e).__name__}: {e}",
                    "check the network, then rerun `clip.py doctor`")
    if code != 200 or b"<enclosure" not in body:
        return _chk("feed", "fail", f"HEAD 200 but GET {code} has no <enclosure> in the "
                    "first 256 KB", RSS_FIX)
    return _chk("feed", "ok", "HEAD 200, body has <enclosure>, has_token: true")


def check_members() -> dict:
    """A members-only watch page yields a signed CDN manifest with the cookie."""
    if not afplus.COOKIE:
        return _chk("members", "fail", "no site cookie (afp_cookie missing or empty)",
                    COOKIE_FIX)
    try:
        afplus.signed_urls(MEMBERS_PROBE_SLUG)
    except urllib.error.HTTPError as e:
        return _chk("members", "fail", f"cookie expired or invalid: watch page HTTP {e.code}",
                    COOKIE_FIX)
    except OSError as e:
        return _chk("members", "fail", f"site unreachable: {type(e).__name__}: {e}",
                    "check the network, then rerun `clip.py doctor`")
    except RuntimeError:
        return _chk("members", "fail", "cookie expired or invalid: members-only watch page "
                    "has no signed manifest", COOKIE_FIX)
    return _chk("members", "ok", "members-only watch page returned a signed CDN manifest, "
                f"cookie {len(afplus.COOKIE)} bytes")


def doctor_checks(c: dict) -> list[dict]:
    import shutil

    out = []
    for b in ("ffmpeg", "ffprobe", "whisper-cli"):
        p = shutil.which(b)
        pkg = "whisper-cpp" if b == "whisper-cli" else "ffmpeg"
        out.append(_chk(b, "ok", p) if p else _chk(b, "fail", "MISSING", f"brew install {pkg}"))
    m = ROOT / c["asr"]["model"]
    out.append(_chk("model", "ok", f"{m.name} ({m.stat().st_size/1e9:.2f} GB)") if m.exists()
               else _chk("model", "fail", f"{m.name}: MISSING", f"download it to {m}"))
    kf = os.path.expanduser(c["llm"].get("api_key_file", ""))
    have = os.environ.get("OPENROUTER_API_KEY") or (kf and os.path.exists(kf))
    out.append(_chk("llm_key", "ok" if have else "warn", "set" if have else "-",
                    "" if have else "set OPENROUTER_API_KEY or llm.api_key_file"))
    for k in ("IG_TOKEN", "X_USER_TOKEN"):
        out.append(_chk(k, "ok", "set") if os.environ.get(k) else
                   _chk(k, "warn", "- (only needed to publish)"))
    db = store.conn()
    n = db.execute("select count(*) from episodes").fetchone()[0]
    k = db.execute("select count(*) from clips").fetchone()[0]
    out.append(_chk("state", "ok", f"episodes {n}, clips {k}, media dir {MEDIA}"))
    out.append(check_secret_file("afp_rss_url", afplus.RSS_FILE, RSS_FIX))
    out.append(check_secret_file("afp_cookie", afplus.COOKIE_FILE, COOKIE_FIX))
    out.append(check_feed())
    out.append(check_members())
    return out


def doctor(c: dict, as_json: bool = False) -> int:
    checks = doctor_checks(c)
    if as_json:
        print(json.dumps(checks, indent=1))
    else:
        for ch in checks:
            print(f"  {ch['status'].upper() if ch['status'] != 'ok' else 'ok':5} "
                  f"{ch['id']:13} {ch['detail']}")
            if ch["fix"] and ch["status"] != "ok":
                print(f"  {'':5} {'':13} fix: {ch['fix']}")
        n = {s: sum(ch["status"] == s for ch in checks) for s in ("ok", "warn", "fail")}
        print(f"doctor: {n['ok']} ok, {n['warn']} warn, {n['fail']} fail")
    return 1 if any(ch["status"] == "fail" for ch in checks) else 0


# ---------------------------------------------------------------- backfill
def backfill_queue(db, from_ep: int | None = None, to_ep: int | None = None,
                   order: str = "oldest", limit: int = 1) -> tuple[list, list]:
    """(queue, done): `new` episodes in the inclusive range, ordered and capped at
    `limit` (0 = all); `done` is every other episode in the range."""
    where, args = [], []
    if from_ep is not None:
        where.append("episode >= ?")
        args.append(from_ep)
    if to_ep is not None:
        where.append("episode <= ?")
        args.append(to_ep)
    d = "desc" if order == "newest" else "asc"
    rows = db.execute("select * from episodes"
                      + (" where " + " and ".join(where) if where else "")
                      + f" order by air_date {d}, episode {d}", args).fetchall()
    queue = [r for r in rows if r["status"] == "new"]
    done = [r for r in rows if r["status"] != "new"]
    return (queue[:limit] if limit > 0 else queue), done


def _backfill_one(c: dict, episode: int, render_top: int) -> None:
    stage_ingest(c, episode)
    stage_select(c, episode)
    db = store.conn()
    if render_top > 0:
        for cl in store.clips_for(db, episode, "candidate")[:render_top]:
            stage_render(c, dict(cl))
    else:
        wav = DATA / str(episode) / "audio.wav"
        if wav.exists():
            mb = wav.stat().st_size / 1e6
            wav.unlink()
            log(f"backfill {episode}: removed audio.wav ({mb:.0f} MB)")
        store.set_episode(db, episode, audio_path=None)
    store.set_episode(db, episode, status="selected", error=None)


def backfill(c: dict, a: argparse.Namespace) -> int:
    db = store.conn()
    queue, done = backfill_queue(db, a.from_ep, a.to_ep, a.order, a.limit)
    print(f"backfill: {len(queue)} queued ({a.order} first), "
          f"{len(done)} in range already past `new`")
    for r in queue:
        last = f"  last error: {r['error'][:60]}" if r["error"] else ""
        print(f"  {r['episode']:>5}  {r['air_date']}  {r['slug']}{last}")
    t0 = time.time()
    processed = failed = streak = 0

    def summary() -> None:
        print(f"backfill: processed {processed}, skipped {len(done)}, failed {failed}, "
              f"{time.time() - t0:.0f}s elapsed")

    if a.dry_run or not queue:
        summary()
        return 0
    if not a.yes:
        try:
            ans = input(f"process {len(queue)} episode(s)? [y/N] ")
        except EOFError:
            ans = ""
        if ans.strip().lower() != "y":
            print("backfill: aborted")
            return 1
    for i, r in enumerate(queue):
        ep = r["episode"]
        if i:
            time.sleep(a.interval)
        log(f"backfill {ep}: ingest + select ({i + 1}/{len(queue)})")
        try:
            _backfill_one(c, ep, a.render)
        except KeyboardInterrupt:
            store.set_episode(db, ep, status="new", error="interrupted")
            failed += 1
            summary()
            return 130
        except (Exception, SystemExit) as e:  # noqa: BLE001 - kept on the row, retried next run
            err = redact(f"{type(e).__name__}: {e}")[:500]
            store.set_episode(db, ep, status="new", error=err)
            failed += 1
            log(f"backfill {ep}: FAILED {err}")
            streak = streak + 1 if AUTH_RE.search(err) else 0
            if streak >= 3:
                log("backfill: 3 consecutive auth failures, stopping early")
                print(f"fix: {COOKIE_FIX}")
                break
            continue
        processed += 1
        streak = 0
    summary()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    sys.exit(main(sys.argv[1:]))
