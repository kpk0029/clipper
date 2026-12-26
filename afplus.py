"""americafirst.plus: catalog + signed HLS URLs.

The site is SvelteKit SSR: the whole catalog page (24 episodes) ships inside the
HTML as devalue data, including objectKey/hlsManifestKey. Signed CDN URLs are
minted per `/watch/<slug>` page load, so resolve them at fetch time, not catalog
time.
"""
from __future__ import annotations

import html
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

SITE = "https://americafirst.plus"
UA = "Mozilla/5.0 (Macintosh; arm64 Mac OS X) clipper/1.0"
CDN_RE = re.compile(r"https://cdn\.njf\.app/[^\"'<>\\ ]+master\.m3u8")
ITEM_RE = re.compile(
    r'\{id:(\d+),slug:"((?:[^"\\]|\\.)*)",title:"((?:[^"\\]|\\.)*)",'
    r'airDate:"([^"]+)",category:"([^"]+)",episode:"([^"]+)",duration:"([^"]+)",'
    r'objectKey:"((?:[^"\\]|\\.)*)",hlsManifestKey:"((?:[^"\\]|\\.)*)",'
    r'thumbnailKey:"((?:[^"\\]|\\.)*)",isAudioOnly:(true|false),isVisible:(true|false)'
)


RSS_FILE = Path.home() / ".config/clipper/afp_rss_url"
COOKIE_FILE = Path.home() / ".config/clipper/afp_cookie"
FEED_CACHE = Path(__file__).parent / "data" / "feed.xml"
# Members-only video: the logged-in site cookie, from env or a 0600 file.
COOKIE = (os.environ.get("AFP_COOKIE", "").strip()
          or (COOKIE_FILE.read_text().strip() if COOKIE_FILE.exists() else ""))


def rss_url() -> str:
    """Member podcast feed, kept outside the repo (it carries a token)."""
    return os.environ.get("AFP_RSS_URL", "").strip() or (
        RSS_FILE.read_text().strip() if RSS_FILE.exists() else "")


_TOKEN_RE = re.compile(rb"\?token=[^\"&]+")


def _strip_tokens(xml: bytes) -> bytes:
    """The feed embeds the account token in every enclosure URL. Keep it out of
    the cache; re-sign at fetch time instead."""
    return _TOKEN_RE.sub(b"", xml)


def _sign(url: str) -> str:
    if not url or "token=" in url:
        return url
    base = rss_url()
    m = re.search(r"[?&]token=([^&]+)", base) if base else None
    return url + (("&" if "?" in url else "?") + "token=" + m.group(1) if m else "")


def _feed_xml(max_age: float = 3600) -> bytes | None:
    url = rss_url()
    if not url:
        return None
    if FEED_CACHE.exists() and time.time() - FEED_CACHE.stat().st_mtime < max_age:
        return _strip_tokens(FEED_CACHE.read_bytes())
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=_headers()),
                                    timeout=120) as r:
            body = r.read()
    except Exception as e:  # noqa: BLE001 - fall back to the cache
        if FEED_CACHE.exists():
            return _strip_tokens(FEED_CACHE.read_bytes())
        raise RuntimeError(f"member feed fetch failed: {e}") from None
    FEED_CACHE.parent.mkdir(parents=True, exist_ok=True)
    body = _strip_tokens(body)
    FEED_CACHE.write_bytes(body)
    os.chmod(FEED_CACHE, 0o600)
    return body


def _hms(text: str) -> float:
    parts = [p for p in (text or "").strip().split(":") if p != ""]
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        return float(parts[0]) if parts else 0.0
    except ValueError:
        return 0.0


def rss_episodes(categories: tuple[str, ...] = ("af",)) -> list[dict]:
    """Every episode in the member feed, including members-only back catalogue.

    The feed is the only source that reaches past the free window: it carries the
    full audio (2,538 items back to 2015) plus the slug, so video can be resolved
    later if a session exists.
    """
    body = _feed_xml()
    if not body:
        return []
    root = ET.fromstring(body)
    out = []
    for it in root.iter("item"):
        guid = (it.findtext("guid") or "").strip()
        enc = it.find("enclosure")
        if enc is None:
            continue
        url = enc.attrib.get("url", "")
        m = re.search(r"/api/rss/media/([^?]+)", url)
        slug = urllib.parse.unquote(m.group(1)) if m else ""
        date = ""
        ep = None
        mm = re.match(r"^(AF|AFP|APPEARANCE|COMMENTARY|SPACE|RSBN|DEBATE|GAMING|SPECIAL|"
                      r"SPEECH|OTHER|GMG|NR)[-:](\d{4}-\d{2}-\d{2})(?:-([\d.]+))?", guid)
        cat = "af"
        if mm:
            cat = mm.group(1).lower()
            date = mm.group(2)
            if mm.group(3):
                ep = int(float(mm.group(3)))
        duration = 0.0
        for c in it:
            if c.tag.endswith("}duration"):
                duration = _hms(c.text or "")
                break
        if not date:
            continue
        if categories and cat not in categories:
            continue
        out.append({
            "episode": ep if ep is not None else 0,
            "slug": slug,
            "title": (it.findtext("title") or "").strip(),
            "air_date": date,
            "category": cat,
            "duration": duration,
            "audio_url": _sign(url),
            "guid": guid,
        })
    out.sort(key=lambda e: (e["air_date"], e["episode"]), reverse=True)
    return out


def episode_audio(episode: int) -> str:
    for e in rss_episodes(("af",)):
        if e["episode"] == episode:
            return e["audio_url"]
    return ""


def episodes(categories: tuple[str, ...] = ("af",)) -> list[dict]:
    """Feed when configured (full archive), catalogue otherwise (free window)."""
    got = rss_episodes(categories)
    return got or catalog(pages=1, category=categories[0] if categories else "af")


def _headers() -> dict[str, str]:
    h = {"User-Agent": UA}
    if COOKIE:
        h["Cookie"] = COOKIE
    return h


def _get(url: str, timeout: int = 40) -> str:
    req = urllib.request.Request(url, headers=_headers())
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def probe(url: str, method: str = "GET", limit: int = 0,
          timeout: int = 30) -> tuple[int, bytes]:
    """HTTP status plus at most `limit` body bytes. HTTP errors come back as their
    status instead of raising; network errors still raise (OSError)."""
    req = urllib.request.Request(url, headers=_headers(), method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, (r.read(limit) if limit and method != "HEAD" else b"")
    except urllib.error.HTTPError as e:
        return e.code, b""


def _unescape(s: str) -> str:
    return html.unescape(s.replace('\\"', '"').replace("\\/", "/"))


def catalog_page(page: int = 1) -> tuple[int, list[dict]]:
    url = SITE + ("/" if page == 1 else f"/?page={page}")
    body = _get(url)
    m = re.search(r"catalogPageCount:(\d+)", body)
    total_pages = int(m.group(1)) if m else 1
    items = []
    for hit in ITEM_RE.finditer(body):
        g = hit.groups()
        items.append(
            {
                "id": int(g[0]),
                "slug": _unescape(g[1]),
                "title": _unescape(g[2]),
                "air_date": g[3],
                "category": g[4],
                "episode": int(float(g[5])),
                "duration": float(g[6]),
                "object_key": _unescape(g[7]),
                "hls_key": _unescape(g[8]),
                "thumb_key": _unescape(g[9]),
                "audio_only": g[10] == "true",
            }
        )
    return total_pages, items


def catalog(pages: int = 1, category: str = "af") -> list[dict]:
    """Deduped catalog. Page 1 already embeds the whole archive (~1.9k items)."""
    seen, out, total = set(), [], None
    for p in range(1, pages + 1):
        if total is not None and p > total:
            break
        total, items = catalog_page(p)
        for i in items:
            if i["episode"] in seen or (category and i["category"] != category):
                continue
            seen.add(i["episode"])
            out.append(i)
    return out


def best_video(master: str) -> str:
    """Highest-resolution variant in a master playlist (old episodes stop at 720p)."""
    body = _get(master)
    lines = body.splitlines()
    best, score = "", -1
    for i, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF"):
            continue
        m = re.search(r"RESOLUTION=(\d+)x(\d+)", line)
        nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
        if not m or not nxt or nxt.startswith("#"):
            continue
        pixels = int(m.group(1)) * int(m.group(2))
        if pixels > score:
            best, score = nxt, pixels
    if not best:
        return master
    return master.rsplit("/master.m3u8", 1)[0] + "/" + best


def signed_urls(slug: str) -> dict[str, str]:
    """Resolve per-episode CDN roots. Tokens come from the watch page."""
    body = _get(f"{SITE}/watch/{urllib.parse.quote(slug)}")
    m = CDN_RE.search(body)
    if not m:
        raise RuntimeError(f"no signed master URL on watch page for {slug!r}")
    master = m.group(0)
    base = master.rsplit("/master.m3u8", 1)[0]
    return {
        "master": master,
        "audio": base + "/audio/index.m3u8",
        "v1080": base + "/1080p/index.m3u8",
        "v720": base + "/720p/index.m3u8",
        "v480": base + "/480p/index.m3u8",
        "v360": base + "/360p/index.m3u8",
    }
