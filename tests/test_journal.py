"""Staying signed in when a refresh response never reaches the browser.

Spotify PKCE refresh tokens are single-use: refreshing returns a new one and retires the
old one. These tests use a fake token endpoint that behaves the same way."""
import json
import time
from urllib.parse import parse_qs, urlparse

from flask.testing import FlaskClient

from app import config, create_app, spotify
from app.session import SESSION_COOKIE, SIGNIN_LIFETIME_S, RotationJournal
from tests.conftest import FakeHttp, FakeResponse

CID = "0123456789abcdef0123456789abcdef"
H = {"X-Lyricue": "1"}
ITEM = {"type": "track", "id": "t1", "name": "Test Song", "duration_ms": 180000,
        "album": {"name": "Alb"}, "artists": [{"name": "A1"}]}


class FakeSpotify:
    """Token endpoint with single-use refresh tokens, like Spotify's PKCE."""

    def __init__(self, expires_in=1):
        self.n = 1
        self.valid = {"rt-1"}
        self.expires_in = expires_in            # 1 s: every poll needs a refresh
        self.refreshes = 0

    def token(self, method, url, kw):
        d = kw["data"]
        if d["grant_type"] == "authorization_code":
            return FakeResponse(200, {"access_token": "at-1", "expires_in": self.expires_in, "refresh_token": "rt-1"})
        if d["refresh_token"] not in self.valid:
            return FakeResponse(400, {"error": "invalid_grant", "error_description": "Invalid refresh token"})
        self.valid.discard(d["refresh_token"])   # single use
        self.n += 1
        self.refreshes += 1
        new = f"rt-{self.n}"
        self.valid.add(new)
        return FakeResponse(200, {"access_token": f"at-{self.n}", "expires_in": self.expires_in, "refresh_token": new})


class LoopbackClient(FlaskClient):
    def open(self, *a, **kw):
        kw.setdefault("base_url", "http://127.0.0.1:5000")
        return super().open(*a, **kw)


def make(tmp_path, fake):
    cfg = config.Config(data_dir=str(tmp_path), cache_db="", coalesce_ms=0)
    http = FakeHttp({"api/token": fake.token,
                     "currently-playing": FakeResponse(200, {"progress_ms": 1000, "is_playing": True,
                                                             "currently_playing_type": "track", "item": ITEM})})
    app = create_app(cfg, http=http, lrclib_http=FakeHttp({}))
    app.testing = True
    app.test_client_class = LoopbackClient
    return app


def sign_in(c):
    c.post("/api/client-id", json={"client_id": CID}, headers=H)
    q = parse_qs(urlparse(c.get("/login").headers["Location"]).query)
    c.get(f"/callback?code=x&state={q['state'][0]}")


def cookie(c):
    for k in c._cookies.values():
        if k.key == SESSION_COOKIE:
            return k.value
    return None


def set_cookie(c, value):
    c.set_cookie(SESSION_COOKIE, value, domain="127.0.0.1", path="/")


def rt_in(app, c):
    return app.extensions["lyricue"]["keys"].open(cookie(c))["rt"]


# ---- the bug: lost response -> signed out -------------------------------------------------
def test_lost_refresh_response_does_not_sign_out(tmp_path):
    fake = FakeSpotify()
    app = make(tmp_path, fake)
    c = app.test_client()
    sign_in(c)
    old = cookie(c)                                  # browser holds rt-1
    assert c.get("/api/state").json["status"] == "playing"
    assert fake.refreshes == 1 and "rt-1" not in fake.valid       # Spotify retired rt-1
    set_cookie(c, old)                               # ...but the response never arrived
    j = c.get("/api/state").json
    assert j["status"] == "playing", j               # recovered instead of "Sign in to Spotify"
    assert rt_in(app, c) == "rt-3"                   # continued from rt-2, refreshed to rt-3


def test_recovery_survives_a_restart_and_hours(tmp_path, monkeypatch):
    fake = FakeSpotify()
    c = make(tmp_path, fake).test_client()
    sign_in(c)
    old = cookie(c)
    c.get("/api/state")                              # rotates rt-1 -> rt-2, response "lost"
    # server restarts (nightly update) and the phone comes back hours later
    t0 = time.time()
    monkeypatch.setattr(time, "time", lambda: t0 + 6 * 3600)
    app2 = make(tmp_path, fake)                      # same data dir: same key, same journal
    c2 = app2.test_client()
    set_cookie(c2, old)
    assert c2.get("/api/state").json["status"] == "playing"


def test_two_lost_responses_in_a_row(tmp_path):
    fake = FakeSpotify()
    app = make(tmp_path, fake)
    c = app.test_client()
    sign_in(c)
    old = cookie(c)
    c.get("/api/state"); set_cookie(c, old)          # rt-1 -> rt-2, lost
    c.get("/api/state"); set_cookie(c, old)          # rt-2 -> rt-3, lost again
    assert c.get("/api/state").json["status"] == "playing"
    assert rt_in(app, c) == "rt-4"


def test_journal_entry_dropped_once_browser_has_new_token(tmp_path):
    fake = FakeSpotify(expires_in=3600)
    app = make(tmp_path, fake)
    c = app.test_client()
    sign_in(c)
    j = app.extensions["lyricue"]["journal"]
    # force one rotation: expire the access token in the cookie
    keys = app.extensions["lyricue"]["keys"]
    d = keys.open(cookie(c)); d.pop("_iat"); d["exp"] = 0
    set_cookie(c, keys.seal(d))
    c.get("/api/state")
    assert len(j) == 1                               # rt-1 -> rt-2 recorded
    c.get("/api/state")                              # browser now sends rt-2
    assert len(j) == 0                               # entry no longer needed


def test_journal_file_holds_no_usable_tokens(tmp_path):
    p = tmp_path / "token-journal.json"
    jr = RotationJournal(p)
    jr.record("rt-old-secret", spotify.Tokens("at-new-secret", int(time.time()) + 3600, "rt-new-secret"))
    raw = p.read_text()
    assert "secret" not in raw                       # tokens and ids are encrypted / hashed
    assert (p.stat().st_mode & 0o777) == 0o600
    assert RotationJournal(p).resolve("rt-wrong") is None          # needs the old token
    t = RotationJournal(p).resolve("rt-old-secret")                 # reloaded from disk
    assert (t.refresh_token, t.access_token) == ("rt-new-secret", "at-new-secret")


def test_journal_expires_old_entries(tmp_path):
    p = tmp_path / "j.json"
    jr = RotationJournal(p, ttl_s=60)
    jr.record("a", spotify.Tokens("x", 0, "b"))
    data = json.loads(p.read_text())
    for v in data.values():
        v["t"] -= 120
    p.write_text(json.dumps(data))
    assert len(RotationJournal(p, ttl_s=60)) == 0


# ---- glitches are not sign-outs; real expiry is explained -------------------------------------------
def test_empty_400_is_temporary_not_a_sign_out(tmp_path):
    fake = FakeSpotify()
    app = make(tmp_path, fake)
    c = app.test_client()
    sign_in(c)
    real = fake.token
    fake.token = lambda m, u, kw: FakeResponse(400, None) if kw["data"]["grant_type"] == "refresh_token" else real(m, u, kw)
    app.extensions["lyricue"]["broker"].http.routes["api/token"] = fake.token
    j = c.get("/api/state").json
    assert j["status"] == "error" and "renew the sign-in" in j["message"]
    assert rt_in(app, c) == "rt-1"                   # tokens kept
    app.extensions["lyricue"]["broker"].http.routes["api/token"] = real
    assert c.get("/api/state").json["status"] == "playing"


def test_six_month_expiry_message_and_countdown(tmp_path, monkeypatch):
    fake = FakeSpotify(expires_in=3600)
    app = make(tmp_path, fake)
    c = app.test_client()
    sign_in(c)
    j = c.get("/api/state").json
    assert j["signin_days_left"] in (181, 182)
    assert b"Sign-in valid until" in c.get("/setup").data
    # 6 months later Spotify ends the refresh token
    t0 = time.time()
    monkeypatch.setattr(time, "time", lambda: t0 + SIGNIN_LIFETIME_S + 3600)
    fake.valid.clear()
    keys = app.extensions["lyricue"]["keys"]
    d = keys.open(cookie(c)); d.pop("_iat"); d["exp"] = 0
    set_cookie(c, keys.seal(d))
    j = c.get("/api/state").json
    assert j["status"] == "signed_out" and "6 months" in j["message"]


def test_revoked_early_gets_the_other_message(tmp_path):
    fake = FakeSpotify()
    app = make(tmp_path, fake)
    c = app.test_client()
    sign_in(c)
    fake.valid.clear()                               # e.g. access removed at spotify.com/account/apps
    j = c.get("/api/state").json
    assert j["status"] == "signed_out" and "6 months" not in j["message"]


def test_app_uses_the_on_disk_journal(tmp_path):
    """Regression: an empty journal is falsy, and `journal or RotationJournal()` replaced it."""
    app = make(tmp_path, FakeSpotify())
    ext = app.extensions["lyricue"]
    assert ext["broker"].journal is ext["journal"]
    assert ext["journal"].path == tmp_path / "token-journal.json"
