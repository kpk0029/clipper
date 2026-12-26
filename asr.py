"""Transcription: whisper.cpp large-v3-turbo, word-level timestamps.

`-ml 1 -sow` makes whisper emit one segment per word with its own offsets; that
is the only reliable way to get word timings out of whisper.cpp (token timestamps
inside a segment are frequently reversed / zero-length).
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).parent
MODEL = ROOT / "models" / "ggml-large-v3-turbo.bin"
WHISPER = "whisper-cli"

_PUNCT = re.compile(r"^[\W_]+$", re.UNICODE)


def wav_duration(path: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    return float(out)


def extract_audio(m3u8: str, out: Path, start: float | None = None,
                  duration: float | None = None) -> Path:
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    if start is not None:
        cmd += ["-ss", f"{start:.3f}"]
    if duration is not None:
        cmd += ["-t", f"{duration:.3f}"]
    cmd += ["-i", m3u8, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(out)]
    subprocess.run(cmd, check=True)
    return out


def transcribe(wav: Path, out_json: Path, language: str = "en", threads: int = 6) -> list[dict]:
    subprocess.run(
        [WHISPER, "-m", str(MODEL), "-f", str(wav), "-l", language, "-t", str(threads),
         "-ml", "1", "-sow", "-oj", "-of", str(out_json.with_suffix("")), "--no-prints"],
        check=True, capture_output=True,
    )
    raw = json.loads(Path(str(out_json.with_suffix("")) + ".json").read_text())
    words = []
    for seg in raw.get("transcription", []):
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        a, b = seg["offsets"]["from"] / 1000.0, seg["offsets"]["to"] / 1000.0
        if words and _PUNCT.match(text):
            words[-1]["text"] += text
            continue
        words.append({"start": a, "end": max(b, a), "text": text})
    # whisper drops timings on the first tokens of a run; make them monotonic
    for i, w in enumerate(words):
        floor = words[i - 1]["end"] if i else 0.0
        if w["start"] < floor:
            w["start"] = floor
        if w["end"] <= w["start"]:
            w["end"] = w["start"] + 0.08
    Path(str(out_json.with_suffix("")) + ".json").replace(out_json)
    return words


def boundaries(words: list[dict]) -> list[int]:
    """Indices where a sentence starts: after [.?!], or after a >=0.7 s pause
    when the next word is capitalized. Index len(words) is the end sentinel."""
    b = [0]
    for k in range(1, len(words)):
        prev = words[k - 1]["text"].rstrip()
        nxt = words[k]["text"]
        # "U.S. government" must not look like a sentence end: require the next
        # word to open a clause (capital, digit or quote).
        strong = bool(re.search(r"[.?!…][\"')\]]?$", prev)) and (
            nxt[:1].isupper() or nxt[:1].isdigit() or nxt[:1] in "\"'“‘(")
        weak = (words[k]["start"] - words[k - 1]["end"]) >= 0.7 and nxt[:1].isupper()
        if strong or weak:
            b.append(k)
    if b[-1] != len(words) - 1:
        b.append(len(words))
    return b


def sentence_spans(words: list[dict]) -> list[dict]:
    b = boundaries(words)
    return [
        {"start": words[b[i]]["start"], "end": words[b[i + 1] - 1]["end"],
         "text": " ".join(x["text"] for x in words[b[i]:b[i + 1]])}
        for i in range(len(b) - 1)
    ]


def transcript_for_prompt(words: list[dict], t0: float, t1: float) -> str:
    """Compact '[mm:ss] text' lines, ~one line per 12s, for LLM context."""
    out, buf, line_start = [], [], None
    for w in words:
        if w["end"] < t0 or w["start"] > t1:
            continue
        if line_start is None:
            line_start = w["start"]
        buf.append(w["text"])
        if w["end"] - line_start >= 12:
            out.append(f"[{_ts(line_start)}] " + " ".join(buf))
            buf, line_start = [], None
    if buf:
        out.append(f"[{_ts(line_start)}] " + " ".join(buf))
    return "\n".join(out)


def _ts(s: float) -> str:
    s = int(s)
    return f"{s // 60:d}:{s % 60:02d}"
