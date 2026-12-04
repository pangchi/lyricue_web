"""Running under https://example.com/lyricue behind a reverse proxy (gunicorn + nginx)."""
from urllib.parse import parse_qs, urlparse

from flask.testing import FlaskClient

from app import config, create_app
from app.session import SESSION_COOKIE
from tests.conftest import FakeHttp, FakeResponse

CID = "0123456789abcdef0123456789abcdef"
PUB = "https://example.com"
FWD = {"X-Forwarded-For": "203.0.113.9", "X-Forwarded-Proto": "https", "X-Forwarded-Host": "example.com"}
API = {"X-Lyricue": "1", "Origin": PUB, **FWD}


class ProxiedClient(FlaskClient):
    """Looks like nginx forwarding https://example.com/lyricue/... to gunicorn on 127.0.0.1:5000."""

    def open(self, *args, **kw):
        kw.setdefault("base_url", "http://127.0.0.1:5000")
        kw.setdefault("environ_base", {"REMOTE_ADDR": "127.0.0.1"})
        h = dict(FWD)
        h.update(kw.pop("headers", None) or {})
        kw["headers"] = h
        return super().open(*args, **kw)


def make(tmp_path, **kw):
    cfg = config.Config(data_dir=str(tmp_path), cache_db="", url_prefix="lyricue/",
                        public_url=PUB + "/lyricue", trust_proxy=True, **kw)
    http = FakeHttp({})
    app = create_app(cfg, http=http, lrclib_http=FakeHttp({}))
    app.testing = True
    app.test_client_class = ProxiedClient
    return app, http


def test_pages_and_urls_use_prefix(tmp_path):
    app, _ = make(tmp_path)
    c = app.test_client()
    r = c.get("/lyricue/")
    assert r.status_code == 200
    assert b'data-base="/lyricue"' in r.data
    assert b'/lyricue/static/lyrics.js' in r.data and b'href="/lyricue/setup"' in r.data
    assert c.get("/lyricue/static/style.css").status_code == 200
    assert c.get("/lyricue/healthz").json["ok"]
    assert c.get("/lyricue/api/state").json["status"] == "no_client"


def test_proxy_that_strips_prefix(tmp_path):
    app, _ = make(tmp_path)
    r = app.test_client().get("/", headers={"X-Forwarded-Prefix": "/lyricue"})
    assert b'data-base="/lyricue"' in r.data


def test_direct_access_without_prefix_still_works(tmp_path):
    """The kiosk on the Pi talks straight to gunicorn at http://127.0.0.1:5000/."""
    cfg = config.Config(data_dir=str(tmp_path), cache_db="", url_prefix="/lyricue", trust_proxy=True,
                        public_url=PUB + "/lyricue")
    app = create_app(cfg, http=FakeHttp({}), lrclib_http=FakeHttp({}))
    c = app.test_client()
    r = c.get("/", base_url="http://127.0.0.1:5000")
    assert r.status_code == 200 and b'data-base=""' in r.data
    c.post("/api/client-id", json={"client_id": CID}, headers={"X-Lyricue": "1"},
           base_url="http://127.0.0.1:5000")
    loc = c.get("/login", base_url="http://127.0.0.1:5000").headers["Location"]
    assert parse_qs(urlparse(loc).query)["redirect_uri"] == ["http://127.0.0.1:5000/callback"]


def test_https_sign_in_under_prefix(tmp_path):
    app, http = make(tmp_path)
    c = app.test_client()
    r = c.post("/lyricue/api/client-id", json={"client_id": CID}, headers=API)
    assert r.json["ok"]
    sc = r.headers["Set-Cookie"]
    assert "Path=/lyricue/" in sc and "Secure" in sc and "HttpOnly" in sc
    assert b"Finish sign-in" not in c.get("/lyricue/setup").data       # automatic mode
    r = c.get("/lyricue/login")
    q = parse_qs(urlparse(r.headers["Location"]).query)
    assert q["redirect_uri"] == ["https://example.com/lyricue/callback"]
    assert "Path=/lyricue/" in r.headers["Set-Cookie"]
    http.routes["api/token"] = FakeResponse(200, {"access_token": "at", "expires_in": 3600,
                                                  "refresh_token": "rt"})
    r = c.get(f"/lyricue/callback?code=x&state={q['state'][0]}")
    assert r.headers["Location"].endswith("/lyricue/setup?ok=1")
    sent = [k["data"] for _, u, k in http.calls if "api/token" in u][0]
    assert sent["redirect_uri"] == "https://example.com/lyricue/callback"
    http.routes["currently-playing"] = FakeResponse(204)
    assert c.get("/lyricue/api/state").json["status"] == "idle"
    r = c.post("/lyricue/api/clear", headers=API)
    assert "lyricue_s=;" in r.headers.get("Set-Cookie", "") and "Path=/lyricue/" in r.headers["Set-Cookie"]


def test_csrf_origin_checked_against_public_host(tmp_path):
    app, _ = make(tmp_path)
    c = app.test_client()
    bad = dict(API, Origin="https://evil.example")
    assert c.post("/lyricue/api/client-id", json={"client_id": CID}, headers=bad).status_code == 403


def test_admin_refused_through_proxy(tmp_path):
    """Every proxied request comes from 127.0.0.1; it must not count as 'on the Pi'."""
    app, _ = make(tmp_path)
    c = app.test_client()
    r = c.post("/lyricue/api/admin/forget-all", headers=API)
    assert r.status_code == 403
    # even if the proxy forgot X-Forwarded-For but still sent other forwarding headers
    r = c.post("/lyricue/api/admin/forget-all", headers={"X-Lyricue": "1", "X-Forwarded-For": ""},
               environ_base={"REMOTE_ADDR": "127.0.0.1"})
    assert r.status_code == 403


def test_proxied_localhost_host_is_not_auto_mode(tmp_path):
    cfg = config.Config(data_dir=str(tmp_path), cache_db="", url_prefix="/lyricue")   # no trust_proxy
    app = create_app(cfg, http=FakeHttp({}), lrclib_http=FakeHttp({}))
    r = app.test_client().get("/lyricue/setup", base_url="http://127.0.0.1:5000",
                              headers={"X-Forwarded-For": "203.0.113.9"})
    assert b"Finish sign-in" in r.data             # paste mode, not the automatic loopback flow


def test_loopback_sign_in_under_prefix_uses_prefixed_callback(tmp_path):
    """Windows test run with -Prefix /lyricue, or a kiosk at 127.0.0.1:5000/lyricue/."""
    cfg = config.Config(data_dir=str(tmp_path), cache_db="", url_prefix="/lyricue")
    http = FakeHttp({"api/token": FakeResponse(200, {"access_token": "a", "expires_in": 3600,
                                                     "refresh_token": "r"})})
    app = create_app(cfg, http=http, lrclib_http=FakeHttp({}))
    c = app.test_client()
    b = "http://127.0.0.1:5000"
    c.post("/lyricue/api/client-id", json={"client_id": CID}, headers={"X-Lyricue": "1"}, base_url=b)
    assert b"http://127.0.0.1:5000/lyricue/callback" in c.get("/lyricue/setup", base_url=b).data
    loc = c.get("/lyricue/login", base_url=b).headers["Location"]
    q = parse_qs(urlparse(loc).query)
    assert q["redirect_uri"] == ["http://127.0.0.1:5000/lyricue/callback"]
    r = c.get(f"/lyricue/callback?code=x&state={q['state'][0]}", base_url=b)
    assert r.headers["Location"].endswith("/lyricue/setup?ok=1")      # cookie was sent: sign-in done


def test_apache_style_forwarded_headers(tmp_path):
    """Apache appends to client-sent X-Forwarded-* and adds X-Forwarded-Server; the app must
    trust only the last (Apache's) value. X-Forwarded-Proto is overwritten by RequestHeader set."""
    app, _ = make(tmp_path)
    c = app.test_client()
    apache = {"X-Forwarded-Host": "evil.example, example.com",
              "X-Forwarded-For": "6.6.6.6, 203.0.113.9",
              "X-Forwarded-Server": "example.com",
              "X-Forwarded-Proto": "https"}
    r = c.post("/lyricue/api/client-id", json={"client_id": CID},
               headers={**apache, "X-Lyricue": "1", "Origin": PUB})
    assert r.status_code == 200 and "Secure" in r.headers["Set-Cookie"]
    loc = c.get("/lyricue/login", headers=apache).headers["Location"]
    assert parse_qs(urlparse(loc).query)["redirect_uri"] == ["https://example.com/lyricue/callback"]
    # the spoofed host never becomes the trusted origin
    bad = c.post("/lyricue/api/client-id", json={"client_id": CID},
                 headers={**apache, "X-Lyricue": "1", "Origin": "https://evil.example"})
    assert bad.status_code == 403
    assert c.post("/lyricue/api/admin/forget-all", headers={**apache, "X-Lyricue": "1",
                                                            "Origin": PUB}).status_code == 403
