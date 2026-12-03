import os
import stat
import sys
import threading
import time

import pytest

from app import spotify
from app.crypto import KeyStore
from app.session import Session, TokenBroker, load_session, seal_session
from tests.conftest import FakeHttp, FakeResponse


# ---- PKCE ------------------------------------------------------------------
def test_pkce_rfc7636_vector():
    assert spotify.challenge_for("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk") == \
        "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_verifier_shape():
    v = spotify.make_verifier()
    assert 43 <= len(v) <= 128
    assert all(c.isalnum() or c in "-._~" for c in v)
    assert v != spotify.make_verifier()


def test_authorize_url():
    from urllib.parse import parse_qs, urlparse
    u = spotify.authorize_url("cid123", "http://127.0.0.1:5000/callback", "st", "ver")
    q = parse_qs(urlparse(u).query)
    assert q["code_challenge_method"] == ["S256"]
    assert q["code_challenge"] == [spotify.challenge_for("ver")]
    assert q["redirect_uri"] == ["http://127.0.0.1:5000/callback"]
    assert q["scope"] == ["user-read-currently-playing user-read-playback-state"]
    assert q["state"] == ["st"] and q["client_id"] == ["cid123"]
    assert "client_secret" not in u


# ---- cookies -----------------------------------------------------------------
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes; Windows uses an icacls ACL instead")
def test_key_file_created_0600(tmp_path):
    ks = KeyStore(tmp_path / "d" / "server.key")
    mode = stat.S_IMODE(os.stat(ks.path).st_mode)
    assert mode == 0o600


def test_seal_open_roundtrip_and_encrypted(tmp_path):
    ks = KeyStore(tmp_path / "server.key")
    tok = ks.seal({"cid": "abc", "rt": "secret-refresh-token"})
    assert "secret-refresh-token" not in tok and "abc" not in tok    # encrypted, not just signed
    obj = ks.open(tok)
    assert obj["cid"] == "abc" and obj["rt"] == "secret-refresh-token" and "_iat" in obj


def test_tamper_rejected(tmp_path):
    ks = KeyStore(tmp_path / "server.key")
    tok = ks.seal({"cid": "abc"})
    i = len(tok) // 2
    bad = tok[:i] + ("A" if tok[i] != "A" else "B") + tok[i + 1:]
    assert ks.open(bad) is None
    assert ks.open("garbage") is None
    assert ks.open("") is None and ks.open(None) is None


def test_foreign_key_and_rotation_reject(tmp_path):
    a = KeyStore(tmp_path / "a.key")
    b = KeyStore(tmp_path / "b.key")
    tok = a.seal({"x": 1})
    assert b.open(tok) is None
    a.rotate()
    assert a.open(tok) is None


def test_rotation_by_other_process_is_picked_up(tmp_path):
    p = tmp_path / "server.key"
    server = KeyStore(p)
    tok = server.seal({"x": 1})
    time.sleep(0.01)
    KeyStore(p).rotate()          # e.g. `lyricue-web forget-all`
    assert server.open(tok) is None


def test_ttl(tmp_path):
    ks = KeyStore(tmp_path / "k")
    tok = ks.seal({"x": 1})
    assert ks.open(tok, max_age=60) is not None
    assert ks.fernet().decrypt(tok.encode(), ttl=60)
    # forge an old timestamp by sealing with a fixed time
    old = ks.fernet().encrypt_at_time(b'{"x":1}', int(time.time()) - 3600).decode()
    assert ks.open(old, max_age=60) is None


def test_session_cookie_size(tmp_path):
    ks = KeyStore(tmp_path / "k")
    s = Session()
    s.client_id = "a" * 32
    s.set_tokens(spotify.Tokens("A" * 400, int(time.time()) + 3600, "R" * 200))
    v = seal_session(ks, s)
    assert len(v) < 2000
    back = load_session(ks, v)
    assert back.signed_in and back.access_token == "A" * 400 and back.refresh_token == "R" * 200


# ---- token refresh -------------------------------------------------------------
def signed_in(at="old-at", exp=0):
    s = Session()
    s.client_id, s.refresh_token, s.access_token, s.expires_at = "cid", "rt-1", at, exp
    return s


def test_refresh_when_expired_and_rotation_saved():
    http = FakeHttp({"api/token": FakeResponse(200, {"access_token": "new-at", "expires_in": 3600,
                                                     "refresh_token": "rt-2"})})
    s = signed_in()
    assert TokenBroker(http).access_token(s) == "new-at"
    assert s.refresh_token == "rt-2" and s.dirty and s.expires_at > time.time() + 3000
    _, url, kw = http.calls[0]
    assert kw["data"] == {"grant_type": "refresh_token", "refresh_token": "rt-1", "client_id": "cid"}
    assert "Authorization" not in kw["headers"]          # PKCE: no client secret


def test_refresh_keeps_old_refresh_token_if_not_rotated():
    http = FakeHttp({"api/token": FakeResponse(200, {"access_token": "new-at", "expires_in": 3600})})
    s = signed_in()
    TokenBroker(http).access_token(s)
    assert s.refresh_token == "rt-1"


def test_no_refresh_while_valid():
    http = FakeHttp()
    s = signed_in("valid", int(time.time()) + 600)
    assert TokenBroker(http).access_token(s) == "valid" and http.calls == []


def test_revoked_refresh_token():
    http = FakeHttp({"api/token": FakeResponse(400, {"error": "invalid_grant"})})
    with pytest.raises(spotify.AuthError) as e:
        TokenBroker(http).access_token(signed_in())
    assert e.value.revoked


def test_network_error_is_not_revocation():
    import requests
    http = FakeHttp({"api/token": requests.ConnectionError("x")})
    with pytest.raises(spotify.AuthError) as e:
        TokenBroker(http).access_token(signed_in())
    assert not e.value.revoked


def test_concurrent_requests_share_one_refresh():
    n = {"calls": 0}

    def tok(method, url, kw):
        n["calls"] += 1
        time.sleep(0.05)
        if kw["data"]["refresh_token"] != "rt-1":
            return FakeResponse(400, {"error": "invalid_grant"})
        return FakeResponse(200, {"access_token": "at-%d" % n["calls"], "expires_in": 3600,
                                  "refresh_token": "rt-2"})
    broker = TokenBroker(FakeHttp({"api/token": tok}))
    results = []
    threads = [threading.Thread(target=lambda: results.append(broker.access_token(signed_in())))
               for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert n["calls"] == 1 and results == ["at-1"] * 4


def test_exchange_code_requires_refresh_token():
    http = FakeHttp({"api/token": FakeResponse(200, {"access_token": "a", "expires_in": 3600})})
    with pytest.raises(spotify.AuthError):
        spotify.exchange_code(http, "cid", "code", "http://127.0.0.1:5000/callback", "ver")


# ---- currently-playing parsing --------------------------------------------------
ITEM = {"type": "track", "id": "t1", "name": "Song", "duration_ms": 180000,
        "album": {"name": "Alb"}, "artists": [{"name": "A1"}, {"name": "A2"}]}


def test_parse_playing():
    pb = spotify.parse_playing(200, {"progress_ms": 1234, "is_playing": True,
                                     "currently_playing_type": "track", "item": ITEM})
    assert pb.kind == "playing" and pb.progress_ms == 1234 and pb.is_playing
    assert pb.track.primary_artist == "A1" and pb.track.album == "Alb" and pb.track.key == "t1"


def test_parse_special_statuses():
    assert spotify.parse_playing(204, None).kind == "idle"
    assert spotify.parse_playing(200, {"currently_playing_type": "episode", "item": None}).kind == "idle"
    assert spotify.parse_playing(200, {"currently_playing_type": "ad", "item": None}).kind == "idle"
    assert spotify.parse_playing(200, {"currently_playing_type": "track", "item": None}).kind == "idle"
    assert spotify.parse_playing(401, None).kind == "unauthorized"
    rl = spotify.parse_playing(429, None, {"Retry-After": "17"})
    assert rl.kind == "rate_limited" and rl.retry_after == 17
    assert spotify.parse_playing(503, None).kind == "error"


def test_local_file_key():
    item = dict(ITEM, id=None, uri="spotify:local:A:B:Song:180")
    assert spotify.track_from_item(item).key == "spotify:local:A:B:Song:180"


def test_windows_key_acl_restricted(tmp_path, monkeypatch):
    """On Windows chmod is a no-op, so the key file's ACL is limited with icacls."""
    import app.crypto as crypto
    calls = []
    monkeypatch.setattr(crypto.sys, "platform", "win32")
    monkeypatch.setattr(crypto.subprocess, "run", lambda args, **kw: calls.append(args))
    monkeypatch.setattr(crypto.getpass, "getuser", lambda: "alan")
    ks = KeyStore(tmp_path / "server.key")
    assert ks.open(ks.seal({"x": 1}))["x"] == 1
    assert calls and calls[0][0] == "icacls"
    assert "/inheritance:r" in calls[0] and "alan:F" in calls[0]


def test_windows_acl_failure_is_harmless(tmp_path, monkeypatch):
    import app.crypto as crypto
    monkeypatch.setattr(crypto.sys, "platform", "win32")

    def boom(*a, **k):
        raise FileNotFoundError("icacls")
    monkeypatch.setattr(crypto.subprocess, "run", boom)
    assert KeyStore(tmp_path / "server.key").fernet()
