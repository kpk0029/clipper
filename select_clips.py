"""Clip selection: an uncensored/open-weight model reads the transcript.

Two passes:
  1. FIND  - sliding 8-minute windows -> candidate windows (start/end + quote).
  2. RANK  - all candidates in one call -> top N with platform copy.

Model is any OpenAI-compatible endpoint. Default is an abliterated 24B
(thedrummer/cydonia-24b-v4.1 via OpenRouter); a local mlx/ollama server works by
changing base_url in config.toml.
"""
from __future__ import annotations

import json
import os
import time
import re
import urllib.request
from concurrent.futures import ThreadPoolExecutor

SEG_SYS = """\
You find topic boundaries in a livestream transcript. The lines are numbered and
each starts at a timestamp. Nick Fuentes speaks in long monologues; a topic block
is one subject, argument, story or rant that he develops until he moves on.

Return the line numbers where a NEW block begins. The first line is always a
boundary. A 12-minute window usually has 2-6 boundaries - if you return many
evenly spaced lines you are guessing, not listening. Only mark a boundary when
you can name the new subject in 3-6 words. If he is still on the same point, do
not mark anything.

Return strict JSON only:
{"bounds":[{"line":<int>,"topic":"<3-6 words>"}]}\
"""

SCORE_SYS = """\
You score topic blocks from America First with Nick Fuentes for use as a vertical
clip on Instagram Reels and X. For each block, using only the excerpt:

- score 0-10: does it stand alone for someone who saw none of the show? Setup,
  development, payoff, and at least one quotable line. Ads, greetings, tech
  problems, crew banter: 0-2.
- Superchat reading scores 0-2: any block that opens with a donor, "sent $20",
  "shout out", "gifted", a viewer name, or him answering chat. A monologue where
  he develops one argument alone is what we want.
- quote: the single most specific sentence in the excerpt, copied verbatim.
- why: one sentence on why it travels, or why it does not.

Return strict JSON only:
{"blocks":[{"index":<int>,"score":<0-10>,"quote":"...","why":"..."}]}\
"""

RANK_SYS = """\
You are the producer picking today's posts. You get candidate clips from one
episode of America First with Nick Fuentes. Choose the ones most likely to travel
on Instagram Reels and X, spread across different topics (do not pick three
variants of the same rant).

For each chosen clip write:
- title: ALL CAPS hook, <= 55 chars, no quotes, no hashtags. The claim, not the topic.
- caption_ig: <= 140 chars, ONE sentence, no hashtags, no links, no emojis. State
  the claim, do not describe the video: banned openers are "Nick Fuentes",
  "warns of", "discusses", "talks about", "reacts to". No slurs or profanity.
- caption_x: <= 220 chars, may be sharper than IG, still one claim.
- hashtags: 4 strings, no '#', platform-safe, mix of broad and niche.

Return strict JSON only:
{"picks":[{"index":<candidate index>,"title":"...","caption_ig":"...",
"caption_x":"...","hashtags":["...","..."]}]}\
"""


def _call(cfg: dict, system: str, user: str, max_tokens: int = 1600) -> str:
    llm = cfg["llm"]
    key = os.environ.get(llm["api_key_env"], "")
    if not key:
        f = os.path.expanduser(llm.get("api_key_file", ""))
        if f and os.path.exists(f):
            key = open(f).read().strip()
    body = json.dumps(
        {
            "model": llm["model"],
            "temperature": llm.get("temperature", 0.35),
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
    ).encode()
    req = urllib.request.Request(
        llm["base_url"].rstrip("/") + "/chat/completions",
        data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
    )
    with urllib.request.urlopen(req, timeout=llm.get("timeout", 180)) as r:
        d = json.load(r)
    if "error" in d:
        raise RuntimeError(d["error"])
    return d["choices"][0]["message"]["content"]


def _json(text: str) -> dict:
    text = text.strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
    i, j = text.find("{"), text.rfind("}")
    if i < 0 or j < 0:
        raise ValueError(f"no json in model output: {text[:200]}")
    return json.loads(text[i : j + 1])


def _lines(words: list[dict], a: float, b: float, step: float = 15.0):
    """Numbered transcript lines for the boundary prompt."""
    text, starts, buf, t0 = [], [], [], None
    for w in words:
        if w["end"] < a or w["start"] > b:
            continue
        if t0 is None:
            t0 = max(a, w["start"])
        buf.append(w["text"])
        if w["end"] - t0 >= step:
            text.append(f"{len(text)}. " + " ".join(buf))
            starts.append(t0)
            buf, t0 = [], None
    if buf:
        text.append(f"{len(text)}. " + " ".join(buf))
        starts.append(t0)
    return "\n".join(text), starts


def segment(words: list[dict], ep: dict, cfg: dict, window: float = 720.0,
            hop: float = 600.0) -> list[dict]:
    """Topic blocks from LLM-chosen boundaries, not from block lengths."""
    stop = max(w["end"] for w in words)
    chunks = [(a, min(a + window, stop)) for a in _frange(0, stop, hop)]

    def one(span):
        a, b = span
        body, starts = _lines(words, a, b)
        user = (
            f"Episode {ep['episode']} - {ep['title']} ({ep['air_date']}).\n"
            f"Part {a/60:.0f}-{b/60:.0f} min. This excerpt starts at "
            f"{a:.0f} seconds of the show.\n\n{body}"
        )
        d = None
        for attempt in range(4):
            try:
                d = _json(_call(cfg, SEG_SYS, user, max_tokens=1200))
                break
            except Exception as e:
                print(f"  ! segment {a:.0f}-{b:.0f} attempt {attempt+1}: {e}")
                time.sleep(4 * (attempt + 1))
        if d is None:
            return []
        marks = {}
        for x in d.get("bounds", []):
            try:
                i = int(x.get("line", -1))
            except (TypeError, ValueError):
                continue
            if 0 <= i < len(starts):
                marks.setdefault(i, str(x.get("topic", ""))[:120])
        if 0 not in marks:
            marks[0] = ""
        idx = sorted(marks)
        out = []
        for n, i in enumerate(idx):
            s0 = starts[i]
            e0 = starts[idx[n + 1]] if n + 1 < len(idx) else b
            if e0 - s0 < 12:
                continue
            out.append({"start": s0, "end": e0, "topic": marks[i]})
        return out

    with ThreadPoolExecutor(max_workers=int(cfg["llm"].get("parallel", 4))) as ex:
        found = sorted((c for chunk in ex.map(one, chunks) for c in chunk),
                       key=lambda b: b["start"])
    merged: list[dict] = []
    for b in found:
        if merged and b["end"] - b["start"] < 45:
            merged[-1]["end"] = b["end"]
            merged[-1]["topic"] = merged[-1].get("topic") or b.get("topic", "")
        else:
            merged.append(dict(b))
    return _dedupe(merged)


def score_blocks(blocks: list[dict], words: list[dict], ep: dict, cfg: dict,
                 batch: int = 8) -> list[dict]:
    """Second pass: does the block stand alone, and what is its quotable line."""
    if not blocks:
        return blocks

    def excerpt(b: dict) -> str:
        ws = [w["text"] for w in words if w["end"] > b["start"] and w["start"] < b["end"]]
        return " ".join(ws[:120]) + (" ... " + " ".join(ws[-40:]) if len(ws) > 160 else "")

    def one(group):
        items = [{"index": i, "topic": b["topic"], "seconds": round(b["end"] - b["start"]),
                  "excerpt": excerpt(b)}
                 for i, b in enumerate(group)]
        d = None
        for attempt in range(4):
            try:
                d = _json(_call(cfg, SCORE_SYS, json.dumps(items, indent=1),
                                max_tokens=1800))
                break
            except Exception as e:
                print(f"  ! score attempt {attempt+1}: {e}")
                time.sleep(4 * (attempt + 1))
        return d or {}

    groups = [(i, blocks[i:i + batch]) for i in range(0, len(blocks), batch)]
    with ThreadPoolExecutor(max_workers=int(cfg["llm"].get("parallel", 4))) as ex:
        answers = list(ex.map(one, [g for _, g in groups]))
    scores: dict[tuple[int, int], dict] = {}
    for (base, group), d in zip(groups, answers):
        for x in d.get("blocks", []):
            try:
                scores[(base, int(x["index"]))] = {
                    "score": float(x.get("score", 0)),
                    "quote": str(x.get("quote", ""))[:400],
                    "why": str(x.get("why", ""))[:300],
                }
            except (KeyError, TypeError, ValueError):
                continue
    out = []
    for base, group in groups:
        for i, b in enumerate(group):
            s = scores.get((base, i))
            if not s or s["score"] <= 2:
                continue
            out.append({**b, **s})
    return out


def rank(cands: list[dict], ep: dict, cfg: dict, top: int = 4) -> list[dict]:
    compact = [
        {"index": i, "t": f"{c['start']/60:.1f}-{c['end']/60:.1f}min",
         "quote": c["quote"], "why": c["why"], "score": c["score"]}
        for i, c in enumerate(cands)
    ]
    user = (
        f"Episode {ep['episode']} - {ep['title']} ({ep['air_date']}).\n"
        f"Pick the best {top}.\n\n{json.dumps(compact, indent=1)}"
    )
    try:
        d = _json(_call(cfg, RANK_SYS, user, max_tokens=1200))
    except Exception as e:
        print(f"  ! rank: {e}; keeping raw scores")
        return sorted(cands, key=lambda c: -c["score"])[:top]
    picks = []
    for p in d.get("picks", []):
        try:
            c = dict(cands[int(p["index"])])
        except (KeyError, IndexError, ValueError):
            continue
        c.update(
            title=str(p.get("title", ""))[:80],
            caption_ig=str(p.get("caption_ig", ""))[:300],
            caption_x=str(p.get("caption_x", ""))[:400],
            hashtags=[h.lstrip("#") for h in p.get("hashtags", [])][:6],
        )
        picks.append(c)
    return picks[:top] or sorted(cands, key=lambda c: -c["score"])[:top]


def snap(cands: list[dict], words: list[dict], cfg: dict) -> list[dict]:
    """Put each topic block on sentence boundaries. No length target: the block
    decides its own start and end; we only refuse fragments < 12 s or blocks
    over 10 min (a mis-segmentation) and strip promo reads."""
    import re

    from asr import boundaries

    AD = re.compile(r"americafirst\.?plus|america first dot plus|promo code|use code|"
                    r"exclusive streams|sign up|sponsor|brought to you by|"
                    r"link in the description|rumble|cozy|follow button|smash the follow|"
                    r"support the show|watch the show live|streaming the show|"
                    r"subscribe at|subscribe to the show", re.I)
    lo, hi = cfg["clip"]["min_seconds"], cfg["clip"]["max_seconds"]
    lead, tail = cfg["clip"].get("lead", 0.35), cfg["clip"].get("tail", 0.45)
    b = boundaries(words)
    texts = [" ".join(x["text"] for x in words[b[t]:b[t + 1]]) for t in range(len(b) - 1)]

    def span(k: int, j: int) -> tuple[float, float]:
        return words[b[k]]["start"], words[b[j] - 1]["end"]

    def length(k: int, j: int) -> float:
        return words[b[j] - 1]["end"] - words[b[k]]["start"]

    out = []
    for c in cands:
        k = max((i for i in range(len(b) - 1) if words[b[i]]["start"] <= c["start"]),
                default=None)
        if k is None:
            continue
        j = next((i for i in range(k + 1, len(b) - 1)
                  if words[b[i]]["start"] > c["end"]), len(b) - 1)
        j = max(j, k + 1)

        ads = [t for t in range(k, j) if AD.search(texts[t])]
        if ads:
            trailing = [t for t in ads if t >= j - 5]
            leading = [t for t in ads if t <= k + 2]
            if trailing:
                j = trailing[0]
                while j - 1 > k and AD.search(texts[j - 1]):
                    j -= 1
            elif leading:
                k = leading[-1] + 1
            else:
                ad = ads[len(ads) // 2]
                sides = [(k, ad), (ad + 1, j)]
                sides = [(x, z) for x, z in sides if z - x >= 1]
                if not sides:
                    continue
                k, j = max(sides, key=lambda s: length(*s))
            if j - k < 1:
                continue

        s0, e0 = span(k, j)
        if not (lo <= e0 - s0 <= hi):
            continue
        floor = words[b[k] - 1]["end"] + 0.05 if k > 0 else 0.0
        start = max(floor, s0 - lead, 0.0)
        ceil = words[b[j]]["start"] - 0.05 if j < len(b) - 1 else words[-1]["end"]
        end = min(ceil, e0 + tail)
        if end - start < lo:
            continue
        out.append(dict(c, start=round(start, 3), end=round(end, 3)))
    return _dedupe(out)


TRIM_SYS = """\
You cut promo reads out of clip windows from a livestream. A promo read is the
host asking viewers to follow, subscribe, smash a button, buy merch, join a site,
or watch on another platform ("americafirst.plus", "rumble", "link below",
"sponsor", "this collab", "it's all up there"). Everything else is content.

For each window, return the largest sub-window that starts at a sentence start,
ends at a sentence end, and contains no promo read. If there is no promo, return
the window unchanged. If the whole window is promo, return start: null.

Return strict JSON only:
{"trims":[{"index":<int>,"start":<seconds|null>,"end":<seconds>}]}\
"""


def trim_ads(cands: list[dict], words: list[dict], ep: dict, cfg: dict) -> list[dict]:
    from asr import transcript_for_prompt

    if not cands:
        return cands
    blocks = []
    for i, c in enumerate(cands):
        blocks.append(
            f"--- window {i}: {c['start']:.0f}-{c['end']:.0f}s "
            f"(quote: {c.get('quote','')[:120]})\n"
            + transcript_for_prompt(words, c["start"] - 2, c["end"] + 2)
        )
    user = (f"Episode {ep['episode']} - {ep['title']} ({ep['air_date']}).\n\n"
            + "\n\n".join(blocks))
    d = None
    for attempt in range(4):
        try:
            d = _json(_call(cfg, TRIM_SYS, user, max_tokens=1200))
            break
        except Exception as e:
            print(f"  ! trim attempt {attempt + 1}: {e}")
            time.sleep(4 * (attempt + 1))
    if d is None:
        return cands
    by_index = {int(t["index"]): t for t in d.get("trims", []) if "index" in t}
    out = []
    for i, c in enumerate(cands):
        t = by_index.get(i)
        if t is None:
            out.append(c)
            continue
        if t.get("start") is None:
            continue
        a = max(c["start"], float(t["start"]))
        b = min(c["end"], float(t["end"]))
        if b - a < cfg["clip"]["min_seconds"] * 0.6:
            continue
        out.append(dict(c, start=a, end=b))
    return out


def _dedupe(cands: list[dict]) -> list[dict]:
    keep: list[dict] = []
    for c in sorted(cands, key=lambda x: -x.get("score", 0)):
        if any(_iou(c, k) > 0.35 for k in keep):
            continue
        keep.append(c)
    return sorted(keep, key=lambda x: x["start"])


def _iou(a: dict, b: dict) -> float:
    inter = max(0.0, min(a["end"], b["end"]) - max(a["start"], b["start"]))
    union = max(a["end"], b["end"]) - min(a["start"], b["start"])
    return inter / union if union else 0.0


def _frange(start: float, stop: float, step: float):
    x = start
    while x < stop:
        yield x
        x += step
