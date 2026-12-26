"""Hermetic setup: a throwaway HOME (so the real secrets are never read), a temp
DB and data dir, and a network guard that fails any test touching the network."""
from __future__ import annotations

import os
import sys
import tempfile
import urllib.request
from pathlib import Path

import pytest

_HOME = tempfile.mkdtemp(prefix="clipper-home-")
os.environ["HOME"] = _HOME
for k in ("AFP_COOKIE", "AFP_RSS_URL"):
    os.environ.pop(k, None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import afplus  # noqa: E402
import clip  # noqa: E402
import store  # noqa: E402


class NetCalls(list):
    pass


@pytest.fixture
def net(monkeypatch):
    """Record (and refuse) every HTTP call that is not explicitly stubbed."""
    calls = NetCalls()

    def refuse(*a, **k):
        calls.append(a)
        raise AssertionError("network access in a test")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.setattr(afplus, "_get", refuse)
    monkeypatch.setattr(afplus, "probe", refuse)
    return calls


@pytest.fixture
def env(tmp_path, monkeypatch, net):
    monkeypatch.setattr(store, "DB", tmp_path / "state.db")
    monkeypatch.setattr(clip, "DATA", tmp_path / "data")
    monkeypatch.setattr(clip, "MEDIA", tmp_path / "media")
    monkeypatch.setattr(afplus, "RSS_FILE", tmp_path / "afp_rss_url")
    monkeypatch.setattr(afplus, "COOKIE_FILE", tmp_path / "afp_cookie")
    monkeypatch.setattr(afplus, "COOKIE", "")
    monkeypatch.setattr(clip.time, "sleep", lambda s: None)
    return tmp_path


def seed(rows: list[tuple[int, str, str]]) -> None:
    """rows: (episode, air_date, status)."""
    db = store.conn()
    for ep, date, status in rows:
        store.upsert_episode(db, {"episode": ep, "slug": f"slug-{ep}", "title": f"t{ep}",
                                  "air_date": date, "duration": 7200.0, "category": "af"})
        store.set_episode(db, ep, status=status)
