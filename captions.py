"""Burned captions: 3-4 word karaoke pages rendered with Pillow.

ffmpeg 8.1 on this box is built without libass/freetype, so no `subtitles` or
`drawtext` filters. Instead we rasterize a transparent caption strip per word
state and let ffmpeg overlay the strip as one track.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

STRIP_W, STRIP_H = 1080, 420
FONT_CANDIDATES = [
    "/System/Library/Fonts/Supplemental/Arial Black.ttf",
    "/System/Library/Fonts/Supplemental/Impact.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
]
YELLOW = (255, 212, 0, 255)
WHITE = (255, 255, 255, 255)
BLACK = (0, 0, 0, 255)


def font(size: int) -> ImageFont.FreeTypeFont:
    for p in FONT_CANDIDATES:
        if Path(p).exists():
            return ImageFont.truetype(p, size)
    raise RuntimeError("no bold font found")


def _w(draw: ImageDraw.ImageDraw, f: ImageFont.FreeTypeFont, s: str) -> float:
    return draw.textlength(s, font=f)


def pages(words: list[dict], max_words: int = 4, max_width: int = 980,
          max_gap: float = 0.5) -> list[list[dict]]:
    f = font(64)
    img, draw = Image.new("RGBA", (8, 8)), None
    draw = ImageDraw.Draw(img)
    out, cur = [], []
    for w in words:
        if cur:
            too_long = sum(_w(draw, f, x["text"]) + 18 for x in cur + [w]) > max_width
            if len(cur) >= max_words or too_long or w["start"] - cur[-1]["end"] > max_gap:
                out.append(cur)
                cur = []
        cur.append(w)
    if cur:
        out.append(cur)
    return out


def _layout(draw, f, page: list[dict], max_width: int):
    """Greedy wrap -> list of lines, each a list of (word_index, x_offset, width)."""
    space = _w(draw, f, " ")
    lines, cur, cur_w = [], [], 0.0
    for i, w in enumerate(page):
        ww = _w(draw, f, w["text"])
        need = ww if not cur else cur_w + space + ww
        if cur and need > max_width:
            lines.append(cur)
            cur, cur_w = [], 0.0
            need = ww
        cur.append((i, ww))
        cur_w = need
    if cur:
        lines.append(cur)
    return lines, space


def render_page(page: list[dict], active: int) -> Image.Image:
    img = Image.new("RGBA", (STRIP_W, STRIP_H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    size = 64
    f = font(size)
    while size > 40:
        lines, space = _layout(draw, f, page, 980)
        widths = [sum(x[1] for x in ln) + space * (len(ln) - 1) for ln in lines]
        if max(widths, default=0) <= 980:
            break
        size -= 4
        f = font(size)
    lines, space = _layout(draw, f, page, 980)
    line_h = int(size * 1.28)
    total_h = line_h * len(lines)
    y = (STRIP_H - total_h) // 2
    for ln in lines:
        lw = sum(x[1] for x in ln) + space * (len(ln) - 1)
        x = (STRIP_W - lw) / 2
        for wi, ww in ln:
            word = page[wi]["text"]
            if wi == active:
                pad_x, pad_y = 12, 6
                draw.rounded_rectangle(
                    [x - pad_x, y + (line_h - size) / 2 - pad_y,
                     x + ww + pad_x, y + (line_h + size) / 2 + pad_y],
                    radius=14, fill=YELLOW,
                )
                draw.text((x, y), word, font=f, fill=BLACK)
            else:
                draw.text((x + 2, y + 3), word, font=f, fill=(0, 0, 0, 210))
                draw.text((x, y), word, font=f, fill=WHITE)
            x += ww + space
        y += line_h
    return img


def build_track(words: list[dict], t0: float, t1: float, work: Path) -> Path:
    """Render the caption strip track for [t0,t1] and return the .mov path."""
    work.mkdir(parents=True, exist_ok=True)
    for p in work.glob("*"):
        p.unlink()
    sel = [w for w in words if w["end"] > t0 and w["start"] < t1]
    if not sel:
        raise RuntimeError("no words in clip window")

    def rel(t: float) -> float:
        return max(0.0, min(t1, t) - t0)

    frames: list[tuple[Path, float]] = []
    pages_ = pages(sel)
    # blank lead-in
    if rel(sel[0]["start"]) > 0.05:
        blank = Image.new("RGBA", (STRIP_W, STRIP_H), (0, 0, 0, 0))
        p = work / "000_blank.png"
        blank.save(p)
        frames.append((p, rel(sel[0]["start"])))
    for pi, page in enumerate(pages_):
        page_end = pages_[pi + 1][0]["start"] if pi + 1 < len(pages_) else t1
        for wi in range(len(page)):
            start = page[wi]["start"]
            stop = page[wi + 1]["start"] if wi + 1 < len(page) else page_end
            dur = rel(stop) - rel(start)
            if dur <= 0.02:
                continue
            p = work / f"{pi:03d}_{wi:02d}.png"
            render_page(page, wi).save(p)
            frames.append((p, dur))
    if not frames:
        raise RuntimeError("empty caption track")
    # concat demuxer needs the final frame repeated without a duration
    lines = []
    for p, d in frames:
        lines.append(f"file '{p.resolve()}'\nduration {d:.3f}")
    lines.append(f"file '{frames[-1][0].resolve()}'")
    (work / "concat.txt").write_text("\n".join(lines) + "\n")
    out = work / "captions.mov"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "concat", "-safe", "0", "-i", str(work / "concat.txt"),
         "-vf", "fps=30,format=rgba", "-c:v", "png", "-pix_fmt", "rgba", str(out)],
        check=True,
    )
    return out


def hook_png(text: str, handle: str, work: Path) -> Path:
    img = Image.new("RGBA", (1080, 1920), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    f = font(62)
    words = text.split()
    lines, cur = [], ""
    for w in words:
        trial = f"{cur} {w}".strip()
        if draw.textlength(trial, font=f) > 940 and cur:
            lines.append(cur)
            cur = w
        else:
            cur = trial
    if cur:
        lines.append(cur)
    lines = lines[:3]
    line_h = 74
    y = 70
    for ln in lines:
        wpx = draw.textlength(ln, font=f)
        x = (1080 - wpx) / 2
        draw.text((x + 3, y + 4), ln, font=f, fill=(0, 0, 0, 220))
        draw.text((x, y), ln, font=f, fill=WHITE)
        y += line_h
    if handle:
        f2 = font(30)
        tag = handle if handle.startswith("@") else "@" + handle
        draw.text(((1080 - draw.textlength(tag, font=f2)) / 2, 1300), tag, font=f2,
                  fill=(255, 255, 255, 190))
    p = work / "hook.png"
    img.save(p)
    return p
