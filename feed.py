"""Episode discovery.

Rumble's channel feed is gone (410), so this module *is* the feed: it turns the
americafirst.plus catalog (plus Kick live status) into standard RSS 2.0, and the
rest of the pipeline consumes that RSS like any other podcast feed.

  clip.py feed              # print RSS to stdout
  clip.py feed --serve      # http://127.0.0.1:8787/feed.xml
"""
from __future__ import annotations

import json
import urllib.request
from datetime import datetime, timezone
from email.utils import format_datetime
from xml.sax.saxutils import escape

import afplus

KICK_API = "https://kick.com/api/v2/channels/nickfuentes"


def kick_live() -> dict:
    try:
        req = urllib.request.Request(KICK_API, headers={"User-Agent": afplus.UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            d = json.load(r)
        ls = d.get("livestream") or {}
        return {
            "is_live": bool(ls.get("is_live")),
            "title": ls.get("session_title") or "",
            "start": ls.get("start_time") or "",
            "followers": d.get("followers_count"),
        }
    except Exception as e:  # feed must render even if Kick is down
        return {"is_live": None, "error": str(e)}


def discover(pages: int = 1) -> list[dict]:
    """Member feed (full archive) when configured, catalogue otherwise."""
    eps = afplus.rss_episodes(("af",)) or afplus.catalog(pages=pages, category="af")
    eps.sort(key=lambda e: e["air_date"], reverse=True)
    return eps


def rss(episodes: list[dict], live: dict | None = None) -> str:
    now = format_datetime(datetime.now(timezone.utc))
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/" '
        'xmlns:af="https://americafirst.plus/ns">',
        "<channel>",
        "<title>America First - Nick Fuentes (clip source)</title>",
        "<link>https://americafirst.plus/</link>",
        "<description>Episode feed for automated clipping. Source: americafirst.plus catalog.</description>",
        "<language>en-us</language>",
        f"<lastBuildDate>{now}</lastBuildDate>",
        "<generator>clipper/1.0</generator>",
    ]
    if live and live.get("is_live"):
        parts.append(
            "<item><title>LIVE: %s</title><link>https://kick.com/nickfuentes</link>"
            "<guid isPermaLink=\"false\">live:%s</guid><af:live>true</af:live></item>"
            % (escape(live.get("title") or "America First"), escape(live.get("start") or ""))
        )
    for e in episodes:
        try:
            dt = datetime.fromisoformat(e["air_date"]).replace(tzinfo=timezone.utc)
        except ValueError:
            dt = datetime.now(timezone.utc)
        mins = int(e["duration"] // 60)
        desc = (
            f"{e['title']} | {mins}m | episode {e['episode']} | "
            f"https://americafirst.plus/watch/{e['slug']}"
        )
        parts += [
            "<item>",
            f"<title>{escape(e['title'])}</title>",
            f"<link>https://americafirst.plus/watch/{escape(e['slug'])}</link>",
            f"<guid isPermaLink=\"false\">af:{e['episode']}</guid>",
            f"<pubDate>{format_datetime(dt)}</pubDate>",
            f"<description>{escape(desc)}</description>",
            f"<category>{escape(e['category'])}</category>",
            f"<af:episode>{e['episode']}</af:episode>",
            f"<af:slug>{escape(e['slug'])}</af:slug>",
            f"<af:duration>{int(e['duration'])}</af:duration>",
            f"<af:airDate>{e['air_date']}</af:airDate>",
            *([f'<enclosure url="{escape(e["audio_url"])}" type="audio/x-m4a" length="0"/>']
              if e.get("audio_url") else []),
            "</item>",
        ]
    parts += ["</channel>", "</rss>"]
    return "\n".join(parts)


def serve(port: int = 8787, pages: int = 1, interval: int = 600) -> None:
    """Tiny HTTP server; rebuilds the feed at most every `interval` seconds."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    cache = {"body": b"", "t": 0.0}

    def body() -> bytes:
        import time

        if time.time() - cache["t"] > interval or not cache["body"]:
            cache["body"] = rss(discover(pages), kick_live()).encode()
            cache["t"] = time.time()
        return cache["body"]

    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path not in ("/feed.xml", "/rss", "/"):
                self.send_error(404)
                return
            b = body()
            self.send_response(200)
            self.send_header("Content-Type", "application/rss+xml; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def log_message(self, *a):
            pass

    print(f"feed on http://127.0.0.1:{port}/feed.xml  (rebuild {interval}s)")
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
