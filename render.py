"""Compose a 1080x1920 vertical clip from the show's 1080p HLS stream."""
from __future__ import annotations

import subprocess
from pathlib import Path

import captions

ROOT = Path(__file__).parent
MEDIA = ROOT / "media"


def grab(url: str, start: float, dur: float, out: Path) -> Path:
    """Extract [start,start+dur] of the source stream, re-encoded once."""
    out.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", url,
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "17", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-ar", "48000", str(out)],
        check=True,
    )
    return out


def compose(src: Path, words: list[dict], clip: dict, cfg: dict, out: Path) -> Path:
    start, end = clip["start"], clip["end"]
    dur = end - start
    work = out.parent / (out.stem + ".work")
    strip = captions.build_track(words, start, end, work)
    hook = captions.hook_png(clip.get("title") or "", cfg["brand"].get("handle", ""), work)

    fade_out = max(0.0, dur - 0.25)
    graph = (
        "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,"
        "crop=1080:1920,gblur=sigma=32,eq=brightness=-0.15:saturation=1.05[bg];"
        "[0:v]scale=1080:-2[fg];"
        "[bg][fg]overlay=(W-w)/2:(H-h)/2-90[b];"
        "[b][1:v]overlay=0:1360[c];"
        "[c][2:v]overlay=0:0[v]"
    )
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-ss", "0", "-t", f"{dur:.3f}", "-i", str(src),
         "-i", str(strip),
         "-loop", "1", "-t", f"{dur:.3f}", "-i", str(hook),
         "-filter_complex", graph,
         "-map", "[v]", "-map", "0:a:0",
         "-af", f"loudnorm=I=-14:TP=-1.5:LRA=11,"
                f"afade=t=in:st=0:d=0.12,afade=t=out:st={fade_out:.2f}:d=0.25",
         "-c:v", "libx264", "-preset", "medium", "-crf", "19",
         "-profile:v", "high", "-level", "4.2", "-pix_fmt", "yuv420p",
         "-r", "30", "-g", "60", "-keyint_min", "60", "-sc_threshold", "0",
         "-flags", "+cgop",
         "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
         "-movflags", "+faststart", "-shortest", str(out)],
        check=True,
    )
    import shutil
    shutil.rmtree(work, ignore_errors=True)
    return out


def cover(src: Path, at: float, out: Path) -> Path:
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-ss", f"{at:.2f}", "-i", str(src), "-frames:v", "1", "-q:v", "3", str(out)],
        check=True,
    )
    return out


def shrink(src: Path, out: Path) -> Path:
    """720x1280 copy: X's published dimension cap is ambiguous for 1080x1920."""
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
         "-vf", "scale=720:1280:flags=lanczos", "-c:v", "libx264", "-preset", "medium",
         "-crf", "20", "-pix_fmt", "yuv420p", "-g", "60", "-keyint_min", "60",
         "-sc_threshold", "0", "-c:a", "copy", "-movflags", "+faststart", str(out)],
        check=True,
    )
    return out
