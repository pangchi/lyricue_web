"""Error retries: the server gives the browser what it needs for a countdown."""
import time

from app import lyrics as L
from tests.conftest import FakeResponse
from tests.test_app import CID, H, make, sign_in

ITEM = {"type": "track", "id": "t1", "name": "Test Song", "duration_ms": 180000,
        "album": {"name": "Alb"}, "artists": [{"name": "A1"}]}
PLAYING = FakeResponse(200, {"progress_ms": 1000, "is_playing": True, "currently_playing_type": "track", "item": ITEM})


def test_rate_limit_message_is_static_and_retry_after_given(tmp_path):
    app, http = make(tmp_path)
    c = app.test_client()
    sign_in(app, c, http)
    http.routes["currently-playing"] = FakeResponse(429, headers={"Retry-After": "25"})
    j = c.get("/api/state").json
    assert j["status"] == "rate_limited" and j["retry_after"] == 25
    assert j["message"] == "Spotify rate limit"            # countdown is drawn by the browser
    j = c.get("/api/state").json                           # during the backoff
    assert j["status"] == "rate_limited" and 1 <= j["retry_after"] <= 26 and "retrying" not in j["message"]


def _lyrics_error_app(tmp_path):
    app, http = make(tmp_path)
    svc = app.extensions["lyricue"]["lyrics"]
    calls = []

    def failing(q):
        calls.append(time.time())
        return L.Result(L.ERROR, error="LRCLIB: ConnectTimeout")
    svc.fetcher = failing
    c = app.test_client()
    sign_in(app, c, http)
    http.routes["currently-playing"] = PLAYING
    c.get("/api/state")                                    # starts the lookup
    for _ in range(100):
        if c.get("/api/lyrics?key=t1").json["kind"] == "error":
            break
        time.sleep(0.01)
    return app, c, svc, calls


def test_lyrics_error_reports_seconds_until_retry(tmp_path):
    app, c, svc, calls = _lyrics_error_app(tmp_path)
    j = c.get("/api/state").json
    assert j["lyrics"]["kind"] == "error" and 28 <= j["lyrics"]["retry_in"] <= 30
    lj = c.get("/api/lyrics?key=t1").json
    assert lj["kind"] == "error" and 28 <= lj["retry_in"] <= 30


def test_retry_now_starts_a_new_lookup_but_not_too_often(tmp_path):
    app, c, svc, calls = _lyrics_error_app(tmp_path)
    assert len(calls) == 1
    # right after the failure: ignored (at most one forced lookup per 5 s)
    assert c.get("/api/lyrics?key=t1&retry=1").json["kind"] == "error"
    assert len(calls) == 1
    # 6 s later "Retry now" works: the lookup runs again (and succeeds this time)
    svc._errors["t1"].fetched_at -= 6
    svc.fetcher = lambda q: L.Result(L.SYNCED, [L.lrc.Line(1000, "placeholder line")])
    assert c.get("/api/lyrics?key=t1&retry=1").json["kind"] == "loading"
    for _ in range(100):
        j = c.get("/api/lyrics?key=t1").json
        if j["kind"] != "loading":
            break
        time.sleep(0.01)
    assert j["kind"] == "synced" and "retry_in" not in j


def test_retry_now_ignored_for_unknown_tracks(tmp_path):
    app, http = make(tmp_path)
    assert app.test_client().get("/api/lyrics?key=never-seen&retry=1").status_code == 404


def test_page_has_retry_buttons(tmp_path):
    app, _ = make(tmp_path)
    page = app.test_client().get("/").data
    assert b'id="msg-retry"' in page and b'id="foot-retry"' in page
