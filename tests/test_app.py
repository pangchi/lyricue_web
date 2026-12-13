import time
from urllib.parse import parse_qs, urlparse

from flask.testing import FlaskClient

from app import config, create_app
from app.session import AUTH_COOKIE, SESSION_COOKIE
from tests.conftest import FakeHttp, FakeResponse

CID = "0123456789abcdef0123456789abcdef"
H = {"X-Lyricue": "1"}
ITEM = {"type": "track", "id": "t1", "name": "Test Song", "duration_ms": 180000,
        "album": {"name": "Alb"}, "artists": [{"name": "A1"}]}


class LoopbackClient(FlaskClient):
    """Defaults to http://127.0.0.1:5000 (the kiosk origin) so cookies line up."""

    def open(self, *args, **kw):
        kw.setdefault("base_url", "http://127.0.0.1:5000")
        return super().open(*args, **kw)


def make(tmp_path, routes=None, demo=False, **cfgkw):
    cfg = config.Config(data_dir=str(tmp_path), cache_db="", **cfgkw)
    http = FakeHttp(routes or {})
    lr = FakeHttp({"/get": FakeResponse(200, {"syncedLyrics": "[00:01.00]made up line"})})
    app = create_app(cfg, demo=demo, offline=demo, http=http, lrclib_http=lr)
    app.testing = True
    app.test_client_class = LoopbackClient
    return app, http


def cookie(client, name, domain=None):
    for c in client._cookies.values():
        if c.key == name and (domain is None or c.domain == domain):
            return c.value
    return None


def sign_in(app, client, routes_http, base="http://127.0.0.1:5000"):
    client.post("/api/client-id", json={"client_id": CID}, headers=H, base_url=base)
    r = client.get("/login", base_url=base)
    q = parse_qs(urlparse(r.headers["Location"]).query)
    routes_http.routes["api/token"] = FakeResponse(200, {"access_token": "at-1", "expires_in": 3600,
                                                         "refresh_token": "rt-1"})
    return client.get(f"/callback?code=c0de&state={q['state'][0]}", base_url=base), q


def test_no_client_then_client_saved(tmp_path):
    app, _ = make(tmp_path)
    c = app.test_client()
    assert c.get("/api/state").json["status"] == "no_client"
    r = c.post("/api/client-id", json={"client_id": "bad id"}, headers=H)
    assert r.status_code == 400
    r = c.post("/api/client-id", json={"client_id": CID}, headers=H)
    assert r.json["ok"]
    sc = r.headers["Set-Cookie"]
    assert "HttpOnly" in sc and "SameSite=Lax" in sc and "Path=/" in sc and "Max-Age=31536000" in sc
    assert CID not in sc                                   # encrypted
    assert c.get("/api/state").json["status"] == "signed_out"


def test_api_post_requires_header_and_same_origin(tmp_path):
    app, _ = make(tmp_path)
    c = app.test_client()
    assert c.post("/api/client-id", json={"client_id": CID}).status_code == 403
    r = c.post("/api/client-id", json={"client_id": CID},
               headers={**H, "Origin": "http://evil.example"})
    assert r.status_code == 403


def test_loopback_full_sign_in_and_state(tmp_path):
    app, http = make(tmp_path)
    c = app.test_client()
    r, q = sign_in(app, c, http)
    assert q["redirect_uri"] == ["http://127.0.0.1:5000/callback"]
    assert q["code_challenge_method"] == ["S256"]
    assert r.status_code == 302 and "ok=1" in r.headers["Location"]
    tok_call = [k for m, u, k in http.calls if "api/token" in u][0]["data"]
    assert tok_call["grant_type"] == "authorization_code" and tok_call["code_verifier"]
    assert tok_call["client_id"] == CID and "client_secret" not in tok_call
    assert cookie(c, AUTH_COOKIE) is None
    assert "at-1" not in cookie(c, SESSION_COOKIE)

    http.routes["currently-playing"] = FakeResponse(200, {"progress_ms": 5000, "is_playing": True,
                                                          "currently_playing_type": "track", "item": ITEM})
    j = c.get("/api/state", base_url="http://127.0.0.1:5000").json
    assert j["status"] == "playing" and j["track"]["title"] == "Test Song"
    assert j["lyrics"]["key"] == "t1"
    assert "at-1" not in str(j) and "rt-1" not in str(j)
    for _ in range(100):
        lj = c.get("/api/lyrics?key=t1").json
        if lj["kind"] != "loading":
            break
        time.sleep(0.01)
    assert lj["kind"] == "synced" and lj["lines"] == [[1000, "made up line"]]


def test_state_mismatch_rejected(tmp_path):
    app, http = make(tmp_path)
    c = app.test_client()
    c.post("/api/client-id", json={"client_id": CID}, headers=H, base_url="http://127.0.0.1:5000")
    c.get("/login", base_url="http://127.0.0.1:5000")
    r = c.get("/callback?code=x&state=wrong", base_url="http://127.0.0.1:5000")
    assert "msg=" in r.headers["Location"]
    assert not [u for _, u, _ in http.calls if "api/token" in u]


def test_paste_flow_from_lan(tmp_path):
    app, http = make(tmp_path)
    c = app.test_client()
    base = "http://lyricue.local:5000"
    c.post("/api/client-id", json={"client_id": CID}, headers=H, base_url=base)
    assert b"Finish sign-in" in c.get("/setup", base_url=base).data
    r = c.get("/login", base_url=base)
    q = parse_qs(urlparse(r.headers["Location"]).query)
    assert q["redirect_uri"] == ["http://127.0.0.1:5000/callback"]
    http.routes["api/token"] = FakeResponse(200, {"access_token": "at", "expires_in": 3600,
                                                  "refresh_token": "rt"})
    bad = c.post("/api/paste", json={"url": "http://127.0.0.1:5000/callback?code=x&state=nope"},
                 headers=H, base_url=base)
    assert bad.status_code == 400
    pasted = f"http://127.0.0.1:5000/callback?code=c0de&state={q['state'][0]}"
    r = c.post("/api/paste", json={"url": pasted}, headers=H, base_url=base)
    assert r.json["ok"]
    assert c.get("/api/state", base_url=base).json["status"] != "signed_out"


def test_paste_without_pending_cookie(tmp_path):
    app, _ = make(tmp_path)
    c = app.test_client()
    r = c.post("/api/paste", json={"url": "http://127.0.0.1:5000/callback?code=a&state=b"}, headers=H)
    assert r.status_code == 400 and "wasn't started" in r.json["error"]


def test_refresh_on_expiry_updates_cookie_and_401_retry(tmp_path):
    app, http = make(tmp_path)
    c = app.test_client()
    sign_in(app, c, http)
    before = cookie(c, SESSION_COOKIE)
    # Spotify says 401 once (token revoked early), then OK after a forced refresh
    http.routes["api/token"] = FakeResponse(200, {"access_token": "at-2", "expires_in": 3600,
                                                  "refresh_token": "rt-2"})
    http.routes["currently-playing"] = [FakeResponse(401), FakeResponse(204)]
    j = c.get("/api/state").json
    assert j["status"] == "idle"
    assert cookie(c, SESSION_COOKIE) != before            # rotated refresh token saved
    sess = app.extensions["lyricue"]["keys"].open(cookie(c, SESSION_COOKIE))
    assert sess["rt"] == "rt-2" and sess["at"] == "at-2"


def test_revoked_refresh_signs_out(tmp_path):
    app, http = make(tmp_path)
    c = app.test_client()
    sign_in(app, c, http)
    http.routes["api/token"] = FakeResponse(400, {"error": "invalid_grant"})
    http.routes["currently-playing"] = FakeResponse(401)
    j = c.get("/api/state").json
    assert j["status"] == "signed_out"
    sess = app.extensions["lyricue"]["keys"].open(cookie(c, SESSION_COOKIE))
    assert sess["cid"] == CID and "rt" not in sess        # client ID kept, tokens dropped


def test_rate_limit_backoff(tmp_path):
    app, http = make(tmp_path)
    c = app.test_client()
    sign_in(app, c, http)
    http.routes["currently-playing"] = FakeResponse(429, headers={"Retry-After": "30"})
    j = c.get("/api/state").json
    assert j["status"] == "rate_limited" and j["retry_after"] == 30
    n = len(http.calls)
    j = c.get("/api/state").json
    assert j["status"] == "rate_limited" and len(http.calls) == n    # Spotify not called again


def test_spotify_timeout_does_not_crash(tmp_path):
    import requests
    app, http = make(tmp_path)
    c = app.test_client()
    sign_in(app, c, http)
    http.routes["currently-playing"] = requests.Timeout("slow")
    j = c.get("/api/state").json
    assert j["status"] == "error" and "Timeout" in j["message"]


def test_clear_and_logout(tmp_path):
    app, http = make(tmp_path)
    c = app.test_client()
    sign_in(app, c, http)
    r = c.post("/api/clear", headers=H)
    assert r.json["ok"] and cookie(c, SESSION_COOKIE) is None
    sign_in(app, c, http)
    assert c.get("/logout").status_code == 200              # confirmation page, no change
    assert cookie(c, SESSION_COOKIE) is not None
    c.post("/logout")
    assert cookie(c, SESSION_COOKIE) is None


def test_forget_all_rotates_key(tmp_path):
    app, http = make(tmp_path)
    a, b = app.test_client(), app.test_client()
    sign_in(app, a, http)
    sign_in(app, b, http)
    # from the LAN: refused
    r = b.post("/api/admin/forget-all", headers=H, environ_base={"REMOTE_ADDR": "192.168.1.20"})
    assert r.status_code == 403
    r = b.post("/api/admin/forget-all", headers=H, environ_base={"REMOTE_ADDR": "127.0.0.1"})
    assert r.json["ok"]
    assert a.get("/api/state").json["status"] == "no_client"   # old cookie no longer decrypts


def test_secure_cookie_over_https(tmp_path):
    app, _ = make(tmp_path)
    c = app.test_client()
    r = c.post("/api/client-id", json={"client_id": CID}, headers=H, base_url="https://pi.example")
    assert "Secure" in r.headers["Set-Cookie"]
    r = c.post("/api/client-id", json={"client_id": CID}, headers=H, base_url="http://pi.local")
    assert "Secure" not in r.headers["Set-Cookie"]


def test_https_public_url_mode(tmp_path):
    app, _ = make(tmp_path, public_url="https://lyrics.example.ts.net")
    c = app.test_client()
    base = "https://lyrics.example.ts.net"
    c.post("/api/client-id", json={"client_id": CID}, headers=H, base_url=base)
    r = c.get("/login", base_url=base)
    q = parse_qs(urlparse(r.headers["Location"]).query)
    assert q["redirect_uri"] == ["https://lyrics.example.ts.net/callback"]


def test_localhost_redirects_to_loopback_ip(tmp_path):
    app, _ = make(tmp_path)
    r = app.test_client().get("/setup", base_url="http://localhost:5000")
    assert r.status_code == 302 and r.headers["Location"].startswith("http://127.0.0.1:5000/setup")


def test_pages_have_no_secrets_and_csp(tmp_path):
    app, http = make(tmp_path)
    c = app.test_client()
    sign_in(app, c, http)
    for path in ("/", "/setup", "/?kiosk=1"):
        r = c.get(path)
        assert r.status_code == 200
        assert b"at-1" not in r.data and b"rt-1" not in r.data and CID.encode() not in r.data
        assert "script-src 'self'" in r.headers["Content-Security-Policy"]


def test_demo_mode(tmp_path):
    app, _ = make(tmp_path, demo=True)
    c = app.test_client()
    j = c.get("/api/state").json
    assert j["demo"] and j["status"] == "playing" and j["track"]["title"] == "Paper Lanterns"
    c.post("/api/demo/stop", headers=H)
    assert c.get("/api/state").json["status"] == "idle"
    c.post("/api/demo/stop", headers=H)
    c.post("/api/demo/pause", headers=H)
    assert c.get("/api/state").json["status"] == "paused"
    kinds = {}
    for i in range(5):
        c.post("/api/demo/track", json={"value": i}, headers=H)
        key = c.get("/api/state").json["lyrics"]["key"]
        for _ in range(100):
            k = c.get("/api/lyrics?key=" + key).json["kind"]
            if k != "loading":
                break
            time.sleep(0.01)
        kinds[i] = k
    assert kinds == {0: "synced", 1: "synced", 2: "plain", 3: "instrumental", 4: "not_found"}


def test_lyrics_endpoint_unknown_track(tmp_path):
    app, _ = make(tmp_path)
    assert app.test_client().get("/api/lyrics?key=never-seen").status_code == 404


def test_browse_settings_reach_the_pages(tmp_path):
    app, _ = make(tmp_path, browse_resume_s=9, plain_pace_s=4)
    c = app.test_client()
    page = c.get("/").data
    assert b'data-resume="9"' in page and b'data-pace="4"' in page
    assert page.index(b"lyrics-core.js") < page.index(b"lyrics.js?")       # core loads first
    assert b'id="live-pill"' in page and b'id="viewport"' in page
    assert c.get("/static/lyrics-core.js").status_code == 200
    setup = c.get("/setup").data
    assert b'data-default-resume="9"' in setup and b'data-default-pace="4"' in setup
    assert b'id="resume"' in setup and b'id="pace-mode"' in setup


def test_setup_shows_project_link_and_qr(tmp_path):
    app, _ = make(tmp_path)
    c = app.test_client()
    html = c.get("/setup").get_data(as_text=True)
    assert 'href="https://github.com/pangchi/lyricue_web"' in html and "github-qr.svg" in html
    r = c.get("/static/github-qr.svg")
    assert r.status_code == 200 and b"<svg" in r.data
