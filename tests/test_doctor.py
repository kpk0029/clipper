from __future__ import annotations

import json
import os
import shutil
import urllib.error

import pytest

import afplus
import clip

TOKEN = "SECRET123tok"
COOKIE = "session=COOKIEsecret456"
FEED_URL = f"https://americafirst.plus/api/rss/feed?token={TOKEN}"


def write(path, text, mode=0o600):
    path.write_text(text)
    os.chmod(path, mode)
    return path


@pytest.fixture
def secrets(env, monkeypatch):
    write(afplus.RSS_FILE, FEED_URL)
    write(afplus.COOKIE_FILE, COOKIE)
    monkeypatch.setattr(afplus, "COOKIE", COOKIE)
    return env


def feed_probe(head=200, body=b"<rss><item><enclosure url='x'/></item></rss>"):
    def probe(url, method="GET", limit=0, timeout=30):
        assert url == FEED_URL
        return (head, b"") if method == "HEAD" else (200, body[:limit or None])
    return probe


# ------------------------------------------------------------------ secret files
def test_secret_file_ok(secrets):
    ch = clip.check_secret_file("afp_rss_url", afplus.RSS_FILE, clip.RSS_FIX)
    assert ch["status"] == "ok" and "0600" in ch["detail"] and "has_token: true" in ch["detail"]
    assert TOKEN not in json.dumps(ch)


def test_secret_file_mode_0644_fails_and_names_mode(secrets):
    os.chmod(afplus.COOKIE_FILE, 0o644)
    ch = clip.check_secret_file("afp_cookie", afplus.COOKIE_FILE, clip.COOKIE_FIX)
    assert ch["status"] == "fail" and "0644" in ch["detail"]
    assert "chmod 600" in ch["fix"] and "COOKIEsecret" not in json.dumps(ch)


def test_secret_file_mode_0400_warns(secrets):
    os.chmod(afplus.COOKIE_FILE, 0o400)
    ch = clip.check_secret_file("afp_cookie", afplus.COOKIE_FILE, clip.COOKIE_FIX)
    assert ch["status"] == "warn" and "0400" in ch["detail"]


def test_secret_file_missing_empty_and_not_regular(env):
    assert clip.check_secret_file("afp_cookie", env / "nope", "")["status"] == "fail"
    write(env / "empty", "")
    assert "empty" in clip.check_secret_file("x", env / "empty", "")["detail"]
    (env / "dir").mkdir()
    ch = clip.check_secret_file("x", env / "dir", "")
    assert ch["status"] == "fail" and "not a regular file" in ch["detail"]
    write(env / "real", "v")
    (env / "link").symlink_to(env / "real")
    assert clip.check_secret_file("x", env / "link", "")["status"] == "fail"


# ------------------------------------------------------------------ feed
def test_feed_ok(secrets, monkeypatch):
    monkeypatch.setattr(afplus, "probe", feed_probe())
    ch = clip.check_feed()
    assert ch["status"] == "ok" and "HEAD 200" in ch["detail"]
    assert TOKEN not in json.dumps(ch)


@pytest.mark.parametrize("head", [401, 403, 500])
def test_feed_head_not_200_fails(secrets, monkeypatch, head):
    monkeypatch.setattr(afplus, "probe", feed_probe(head=head))
    ch = clip.check_feed()
    assert ch["status"] == "fail" and f"HEAD {head}" in ch["detail"]


def test_feed_without_enclosure_fails(secrets, monkeypatch):
    monkeypatch.setattr(afplus, "probe", feed_probe(body=b"<rss><channel/></rss>"))
    ch = clip.check_feed()
    assert ch["status"] == "fail" and "<enclosure>" in ch["detail"]


def test_feed_unreachable_fails_without_leaking(secrets, monkeypatch):
    def down(url, **k):
        raise urllib.error.URLError(f"timed out fetching {url}")

    monkeypatch.setattr(afplus, "probe", down)
    ch = clip.check_feed()
    assert ch["status"] == "fail" and "unreachable" in ch["detail"]
    assert TOKEN not in json.dumps(ch)


def test_feed_unconfigured_warns(env):
    assert clip.check_feed()["status"] == "warn"


# ------------------------------------------------------------------ members cookie
def test_members_ok(secrets, monkeypatch):
    seen = []
    monkeypatch.setattr(afplus, "signed_urls", lambda slug: seen.append(slug) or {"master": "m"})
    ch = clip.check_members()
    assert ch["status"] == "ok" and seen == [clip.MEMBERS_PROBE_SLUG]
    assert "COOKIEsecret" not in json.dumps(ch)


@pytest.mark.parametrize("exc", [
    urllib.error.HTTPError("https://americafirst.plus/watch/x", 403, "Forbidden", None, None),
    RuntimeError("no signed master URL on watch page"),
])
def test_members_rejected_says_cookie_expired(secrets, monkeypatch, exc):
    def gated(slug):
        raise exc

    monkeypatch.setattr(afplus, "signed_urls", gated)
    ch = clip.check_members()
    assert ch["status"] == "fail" and "cookie expired or invalid" in ch["detail"]
    assert "afp_cookie" in ch["fix"]


def test_members_unreachable_is_not_blamed_on_cookie(secrets, monkeypatch):
    def down(slug):
        raise urllib.error.URLError("nodename nor servname provided")

    monkeypatch.setattr(afplus, "signed_urls", down)
    ch = clip.check_members()
    assert ch["status"] == "fail" and "unreachable" in ch["detail"]


def test_members_without_cookie_fails(env):
    assert clip.check_members()["status"] == "fail"


# ------------------------------------------------------------------ doctor overall
@pytest.fixture
def healthy(secrets, monkeypatch):
    model = secrets / "model.bin"
    model.write_bytes(b"\0" * 10)
    monkeypatch.setattr(shutil, "which", lambda b: f"/usr/bin/{b}")
    monkeypatch.setattr(afplus, "probe", feed_probe())
    monkeypatch.setattr(afplus, "signed_urls", lambda slug: {"master": "m"})
    monkeypatch.delenv("IG_TOKEN", raising=False)
    c = clip.cfg()
    c["asr"]["model"] = str(model)
    return c


def test_doctor_json_ok_with_warnings_exits_0(healthy, capsys):
    assert clip.doctor(healthy, as_json=True) == 0
    out = capsys.readouterr().out
    checks = json.loads(out)
    assert all(set(ch) == {"id", "status", "detail", "fix"} for ch in checks)
    by = {ch["id"]: ch["status"] for ch in checks}
    assert by["afp_cookie"] == by["afp_rss_url"] == by["feed"] == by["members"] == "ok"
    assert by["IG_TOKEN"] == "warn"
    assert TOKEN not in out and "COOKIEsecret" not in out


def test_doctor_fails_on_0644_cookie(healthy, capsys):
    os.chmod(afplus.COOKIE_FILE, 0o644)
    assert clip.doctor(healthy) == 1
    out = capsys.readouterr().out
    assert "FAIL  afp_cookie" in out and "0644" in out and "chmod 600" in out


def test_doctor_fails_on_missing_binary_and_model(healthy, monkeypatch, capsys):
    monkeypatch.setattr(shutil, "which", lambda b: None if b == "whisper-cli" else "/x")
    assert clip.doctor(healthy) == 1
    healthy["asr"]["model"] = "/nonexistent/model.bin"
    monkeypatch.setattr(shutil, "which", lambda b: "/x")
    assert clip.doctor(healthy) == 1


def test_doctor_text_has_no_secrets(healthy, monkeypatch, capsys):
    def leaky(url, **k):
        raise OSError(f"failed {url}")

    monkeypatch.setattr(afplus, "probe", leaky)
    assert clip.doctor(healthy) == 1
    out = capsys.readouterr().out
    assert TOKEN not in out and "COOKIEsecret" not in out and "has_token" in out


def test_redact():
    s = clip.redact("x https://cdn.njf.app/abc/sig/master.m3u8 y "
                    "https://americafirst.plus/api/rss/feed?token=T z token=Q")
    assert "abc" not in s and "token=T" not in s and "token=Q" not in s
    assert "https://americafirst.plus/api/rss/feed?<has_token>" in s
