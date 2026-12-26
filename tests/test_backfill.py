from __future__ import annotations

import urllib.error

import pytest
from conftest import seed

import afplus
import asr
import clip
import select_clips
import store

EPS = [(300, "2018-12-20", "new"), (301, "2018-12-20", "new"), (302, "2018-12-31", "selected"),
       (303, "2019-01-01", "new"), (304, "2019-01-02", "transcribed"), (305, "2019-01-03", "new")]


def status(ep: int) -> tuple[str, str | None]:
    r = store.episode(store.conn(), ep)
    return r["status"], r["error"]


@pytest.fixture
def pipeline(env, monkeypatch):
    """Real stage_ingest/stage_select over stubbed network, ffmpeg, whisper and LLM."""
    calls = {"signed": 0, "render": []}

    def signed_urls(slug):
        calls["signed"] += 1
        return {"master": "https://cdn.njf.app/x/master.m3u8",
                "audio": "https://cdn.njf.app/x/audio/index.m3u8"}

    def extract_audio(src, out, *a, **k):
        out.write_bytes(b"RIFF" + b"\0" * 64)
        return out

    words = [{"start": float(i), "end": i + 0.5, "text": f"w{i}."} for i in range(40)]
    pick = {"start": 1.0, "end": 30.0, "score": 8, "title": "t"}
    monkeypatch.setattr(afplus, "signed_urls", signed_urls)
    monkeypatch.setattr(asr, "extract_audio", extract_audio)
    monkeypatch.setattr(asr, "transcribe", lambda *a, **k: words)
    monkeypatch.setattr(select_clips, "segment", lambda *a: [dict(pick)])
    monkeypatch.setattr(select_clips, "score_blocks", lambda c, *a: c)
    monkeypatch.setattr(select_clips, "rank", lambda c, *a, **k: c)
    monkeypatch.setattr(select_clips, "snap", lambda c, *a: c)
    monkeypatch.setattr(select_clips, "trim_ads", lambda c, *a: c)
    monkeypatch.setattr(clip, "stage_render", lambda c, cl, force=False: calls["render"].append(
        cl["id"]))
    seed(EPS)
    return calls


# ------------------------------------------------------------------ queue
def test_queue_oldest_skips_done_and_range_is_inclusive(env):
    seed(EPS)
    q, done = clip.backfill_queue(store.conn(), 301, 304, "oldest", 0)
    assert [r["episode"] for r in q] == [301, 303]
    assert sorted(r["episode"] for r in done) == [302, 304]


def test_queue_newest_and_limit(env):
    seed(EPS)
    q, _ = clip.backfill_queue(store.conn(), None, None, "newest", 2)
    assert [r["episode"] for r in q] == [305, 303]
    q, _ = clip.backfill_queue(store.conn(), None, None, "oldest", 3)
    assert [r["episode"] for r in q] == [300, 301, 303]


def test_queue_single_episode_range(env):
    seed(EPS)
    q, done = clip.backfill_queue(store.conn(), 301, 301, "oldest", 1)
    assert [r["episode"] for r in q] == [301] and done == []
    q, done = clip.backfill_queue(store.conn(), 302, 302, "oldest", 1)
    assert q == [] and [r["episode"] for r in done] == [302]


# ------------------------------------------------------------------ dry run
def test_dry_run_makes_no_requests(env, net, monkeypatch, capsys):
    seed(EPS)
    monkeypatch.setattr(clip, "stage_ingest", lambda *a, **k: pytest.fail("ingest ran"))
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("prompted"))
    assert clip.main(["backfill", "--dry-run", "--limit", "5"]) == 0
    out = capsys.readouterr().out
    assert net == []
    for ep in (300, 301, 303, 305):
        assert f"  {ep}  " in out
    assert "processed 0, skipped 2, failed 0" in out
    assert status(300) == ("new", None)


def test_without_yes_requires_y(pipeline, monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda *a: "n")
    assert clip.main(["backfill", "--limit", "1"]) == 1
    assert pipeline["signed"] == 0
    assert status(300) == ("new", None)
    monkeypatch.setattr("builtins.input", lambda *a: "y")
    assert clip.main(["backfill", "--limit", "1"]) == 0
    assert status(300) == ("selected", None)


# ------------------------------------------------------------------ runs
def test_success_deletes_wav_and_marks_selected(pipeline, env, capsys):
    assert clip.main(["backfill", "--from-ep", "301", "--to-ep", "301", "--yes"]) == 0
    assert status(301) == ("selected", None)
    assert not (env / "data" / "301" / "audio.wav").exists()
    assert (env / "data" / "301" / "words.json").exists()
    assert store.episode(store.conn(), 301)["audio_path"] is None
    assert len(store.clips_for(store.conn(), 301)) == 1
    assert pipeline["render"] == []
    assert "processed 1, skipped 0, failed 0" in capsys.readouterr().out


def test_render_keeps_wav_and_renders_top_n(pipeline, env):
    assert clip.main(["backfill", "--from-ep", "301", "--to-ep", "301", "--yes",
                      "--render", "1"]) == 0
    assert status(301) == ("selected", None)
    assert (env / "data" / "301" / "audio.wav").exists()
    assert pipeline["render"] == ["301:1"]


def test_resumes_across_runs_and_sleeps_between(pipeline, monkeypatch):
    slept = []
    monkeypatch.setattr(clip.time, "sleep", slept.append)
    assert clip.main(["backfill", "--limit", "2", "--yes", "--interval", "7"]) == 0
    assert slept == [7.0]
    assert [status(e)[0] for e in (300, 301, 303)] == ["selected", "selected", "new"]
    q, _ = clip.backfill_queue(store.conn(), None, None, "oldest", 5)
    assert [r["episode"] for r in q] == [303, 305]


def test_failure_is_recorded_and_retried(pipeline, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("LLM timeout")

    monkeypatch.setattr(select_clips, "segment", boom)
    assert clip.main(["backfill", "--from-ep", "301", "--to-ep", "301", "--yes"]) == 1
    st, err = status(301)
    assert st == "new" and "LLM timeout" in err
    q, _ = clip.backfill_queue(store.conn(), 301, 301, "oldest", 1)
    assert [r["episode"] for r in q] == [301]


def test_stops_after_three_auth_failures(env, monkeypatch, capsys):
    seed(EPS)
    tried = []

    def denied(slug):
        tried.append(slug)
        raise urllib.error.HTTPError("https://americafirst.plus/watch/x", 403, "Forbidden",
                                     None, None)

    def feed_denied(ep):
        raise RuntimeError("member feed fetch failed: HTTP Error 403: Forbidden "
                           "https://americafirst.plus/api/rss/media/x?token=SECRET123")

    monkeypatch.setattr(afplus, "signed_urls", denied)
    monkeypatch.setattr(afplus, "episode_audio", feed_denied)
    assert clip.main(["backfill", "--limit", "0", "--yes"]) == 1
    out = capsys.readouterr().out
    assert tried == ["slug-300", "slug-301", "slug-303"]
    assert "afp_cookie" in out and "fix:" in out
    assert "processed 0, skipped 2, failed 3" in out
    assert "SECRET123" not in out
    for ep in (300, 301, 303):
        st, err = status(ep)
        assert st == "new" and "403" in err and "SECRET123" not in err
    assert status(305) == ("new", None)


def test_non_auth_failure_breaks_the_streak(env, monkeypatch, capsys):
    seed([(e, f"2020-01-{e:02d}", "new") for e in range(1, 6)])
    n = {"i": 0}

    def flaky(slug):
        n["i"] += 1
        raise RuntimeError("HTTP Error 401" if n["i"] != 3 else "disk full")

    monkeypatch.setattr(afplus, "signed_urls", lambda s: (_ for _ in ()).throw(OSError("x")))
    monkeypatch.setattr(afplus, "episode_audio", flaky)
    assert clip.main(["backfill", "--limit", "0", "--yes"]) == 1
    out = capsys.readouterr().out
    assert n["i"] == 5 and "fix:" not in out
