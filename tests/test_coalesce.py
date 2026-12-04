"""Combining repeat Spotify calls from the same browser (PlaybackCache)."""
import threading
import time

from flask.testing import FlaskClient

from app import config, create_app, spotify
from app.session import PlaybackCache
from tests.conftest import FakeHttp, FakeResponse

ITEM = {"type": "track", "id": "t1", "name": "Test Song", "duration_ms": 180000,
        "album": {"name": "Alb"}, "artists": [{"name": "A1"}]}
PLAYING = {"progress_ms": 10000, "is_playing": True, "currently_playing_type": "track", "item": ITEM}
H = {"X-Lyricue": "1"}
CID = "0123456789abcdef0123456789abcdef"


# ---- unit ------------------------------------------------------------------------
def pb_playing(progress=10000, playing=True):
    return spotify.parse_playing(200, dict(PLAYING, progress_ms=progress, is_playing=playing))


def test_reuses_within_window_and_advances_position():
    c = PlaybackCache(window_s=2.0)
    n = []
    fetch = lambda: n.append(1) or pb_playing()
    a = c.get("rt", fetch)
    time.sleep(0.2)
    b = c.get("rt", fetch)
    assert len(n) == 1 and c.calls == 1
    assert a.progress_ms == 10000 and 10150 <= b.progress_ms <= 10600   # moved on by ~200 ms


def test_paused_position_not_advanced():
    c = PlaybackCache(window_s=2.0)
    c.get("rt", lambda: pb_playing(playing=False))
    time.sleep(0.1)
    assert c.get("rt", lambda: None).progress_ms == 10000


def test_position_clamped_to_duration():
    c = PlaybackCache(window_s=2.0)
    c.get("rt", lambda: pb_playing(progress=179990))
    time.sleep(0.05)
    assert c.get("rt", lambda: None).progress_ms == 180000


def test_expires_after_window():
    c = PlaybackCache(window_s=0.05)
    fetch = lambda: pb_playing()
    c.get("rt", fetch)
    time.sleep(0.08)
    c.get("rt", fetch)
    assert c.calls == 2


def test_separate_browsers_not_shared():
    c = PlaybackCache(window_s=2.0)
    c.get("rt-browser-1", pb_playing)
    c.get("rt-browser-2", pb_playing)
    assert c.calls == 2


def test_errors_and_rate_limits_not_cached():
    c = PlaybackCache(window_s=2.0)
    c.get("rt", lambda: spotify.Playback("error", error="x"))
    c.get("rt", lambda: spotify.Playback("rate_limited", retry_after=5))
    c.get("rt", lambda: spotify.Playback("idle"))
    c.get("rt", lambda: spotify.Playback("idle"))
    assert c.calls == 3          # idle cached, errors not


def test_window_zero_disables():
    c = PlaybackCache(window_s=0)
    c.get("rt", pb_playing)
    c.get("rt", pb_playing)
    assert c.calls == 2


def test_concurrent_requests_share_one_call():
    c = PlaybackCache(window_s=2.0)

    def slow():
        time.sleep(0.1)
        return pb_playing()
    out = []
    th = [threading.Thread(target=lambda: out.append(c.get("rt", slow))) for _ in range(5)]
    [t.start() for t in th]
    [t.join() for t in th]
    assert c.calls == 1 and len(out) == 5 and all(p.kind == "playing" for p in out)


def test_exception_propagates_and_is_not_cached():
    c = PlaybackCache(window_s=2.0)

    def boom():
        raise spotify.AuthError("revoked", revoked=True)
    try:
        c.get("rt", boom)
    except spotify.AuthError:
        pass
    else:
        raise AssertionError("expected AuthError")
    c.get("rt", pb_playing)
    assert c.calls == 2


def test_cache_holds_no_tokens():
    c = PlaybackCache(window_s=2.0)
    c.get("secret-refresh-token", pb_playing)
    assert "secret-refresh-token" not in repr(c._entries) + repr(c._locks)


# ---- through the app ----------------------------------------------------------------
class LoopbackClient(FlaskClient):
    def open(self, *a, **kw):
        kw.setdefault("base_url", "http://127.0.0.1:5000")
        return super().open(*a, **kw)


def signed_in_app(tmp_path, coalesce_ms=2000):
    from urllib.parse import parse_qs, urlparse
    cfg = config.Config(data_dir=str(tmp_path), cache_db="", coalesce_ms=coalesce_ms)
    http = FakeHttp({"api/token": FakeResponse(200, {"access_token": "at", "expires_in": 3600,
                                                     "refresh_token": "rt"}),
                     "currently-playing": FakeResponse(200, PLAYING)})
    app = create_app(cfg, http=http, lrclib_http=FakeHttp({}))
    app.testing = True
    app.test_client_class = LoopbackClient
    c = app.test_client()
    c.post("/api/client-id", json={"client_id": CID}, headers=H)
    q = parse_qs(urlparse(c.get("/login").headers["Location"]).query)
    c.get(f"/callback?code=x&state={q['state'][0]}")
    return app, c, http


def spotify_calls(http):
    return sum("currently-playing" in u for _, u, _ in http.calls)


def test_tabs_of_one_browser_share_spotify_calls(tmp_path):
    app, tab, http = signed_in_app(tmp_path)
    for _ in range(5):                                   # 5 tabs / fast polls in one window
        assert tab.get("/api/state").json["status"] == "playing"
    assert spotify_calls(http) == 1


def test_coalesce_off(tmp_path):
    app, tab, http = signed_in_app(tmp_path, coalesce_ms=0)
    for _ in range(3):
        tab.get("/api/state")
    assert spotify_calls(http) == 3
