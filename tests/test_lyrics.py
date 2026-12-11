import time

import requests

from app import lyrics as L
from app.lrc import Line
from tests.conftest import FakeHttp, FakeResponse

SYNCED = "[00:01.00]hello there\n[00:03.00]general test line\n"
Q = L.TrackQuery("k1", "My Song (feat. Guest)", "Main Artist", "Album", 200_400)


def client(routes):
    http = FakeHttp(routes)
    return L.LrclibClient("https://lrclib.test/api", "Test/1.0", http=http), http


def test_exact_get_synced_and_request_params():
    c, http = client({"/get": FakeResponse(200, {"syncedLyrics": SYNCED, "plainLyrics": "x"})})
    r = c.fetch(Q)
    assert r.kind == L.SYNCED
    assert r.lines == [Line(1000, "hello there"), Line(3000, "general test line")]
    _, url, kw = http.calls[0]
    assert url.endswith("/get")
    assert kw["params"] == {"track_name": "My Song (feat. Guest)", "artist_name": "Main Artist",
                            "album_name": "Album", "duration": 200}
    assert kw["headers"]["User-Agent"] == "Test/1.0"
    # found directly: one extra /search lists the other versions (FakeHttp answers 404 here)
    assert [u.rsplit("/", 1)[1] for _, u, _ in http.calls] == ["get", "search"]
    assert http.calls[1][2]["params"] == {"track_name": "My Song", "artist_name": "Main Artist"}


def test_falls_back_to_cleaned_title():
    def get(method, url, kw):
        if kw["params"]["track_name"] == "My Song":
            return FakeResponse(200, {"plainLyrics": "line a\nline b"})
        return FakeResponse(404, {"code": 404})
    c, http = client({"/get": get})
    r = c.fetch(Q)
    assert r.kind == L.PLAIN and [l.text for l in r.lines] == ["line a", "line b"]
    assert [k["params"]["track_name"] for _, _, k in http.calls] == ["My Song (feat. Guest)", "My Song", "My Song"]


def test_skips_cleaned_retry_when_title_unchanged():
    q = L.TrackQuery("k", "Plain", "A", "B", 100_000)
    c, http = client({"/get": FakeResponse(404, {}), "/search": FakeResponse(200, [])})
    assert c.fetch(q).kind == L.NOT_FOUND
    assert [u.rsplit("/", 1)[1] for _, u, _ in http.calls] == ["get", "search"]


def test_instrumental():
    c, _ = client({"/get": FakeResponse(200, {"instrumental": True, "syncedLyrics": None})})
    assert c.fetch(Q).kind == L.INSTRUMENTAL


def test_search_picks_closest_synced_within_5s():
    recs = [
        {"duration": 210, "syncedLyrics": "[00:01.00]far away"},       # 9.6 s off
        {"duration": 203, "syncedLyrics": "[00:01.00]close one"},      # 2.6 s off
        {"duration": 200, "plainLyrics": "plain closest"},             # plain only, 0.4 s off
        {"duration": 201, "syncedLyrics": "[00:01.00]closest synced"},  # 0.6 s off
    ]
    r = L.LrclibClient.pick(recs, 200_400)
    assert r.kind == L.SYNCED and r.lines[0].text == "closest synced"


def test_search_falls_back_to_plain_within_5s():
    recs = [{"duration": 230, "syncedLyrics": "[00:01.00]too far"},
            {"duration": 197, "plainLyrics": "near plain", "syncedLyrics": None}]
    r = L.LrclibClient.pick(recs, 200_000)
    assert r.kind == L.PLAIN and r.lines[0].text == "near plain"


def test_search_plain_from_record_with_far_synced_uses_plain_only():
    # synced text exists but is out of tolerance in another record; the plain pick
    # must not be upgraded to synced from its own record
    recs = [{"duration": 198, "plainLyrics": "p", "syncedLyrics": ""}]
    assert L.LrclibClient.pick(recs, 200_000).kind == L.PLAIN


def test_search_nothing_within_tolerance():
    recs = [{"duration": 150, "syncedLyrics": "[00:01.00]x", "plainLyrics": "x"}]
    assert L.LrclibClient.pick(recs, 200_000) is None
    assert L.LrclibClient.pick("not a list", 1) is None


def test_search_request_uses_cleaned_title():
    c, http = client({"/get": FakeResponse(404, {}),
                      "/search": FakeResponse(200, [{"duration": 200, "syncedLyrics": "[00:02.00]s"}])})
    r = c.fetch(Q)
    assert r.kind == L.SYNCED
    _, url, kw = http.calls[-1]
    assert url.endswith("/search") and kw["params"] == {"track_name": "My Song", "artist_name": "Main Artist"}


def test_transport_error_gives_error_kind():
    c, _ = client({"/get": requests.ConnectionError("down"), "/search": requests.Timeout("slow")})
    r = c.fetch(Q)
    assert r.kind == L.ERROR and "Timeout" in r.error


def test_server_error_gives_error_but_404_gives_not_found():
    c, _ = client({"/get": FakeResponse(500), "/search": FakeResponse(200, [])})
    assert c.fetch(Q).kind == L.ERROR
    c, _ = client({"/get": FakeResponse(404, {}), "/search": FakeResponse(200, [])})
    assert c.fetch(Q).kind == L.NOT_FOUND


def test_cache_memory_and_sqlite(tmp_path):
    db = tmp_path / "c.sqlite3"
    c1 = L.LyricsCache(10, db)
    c1.put("a", L.Result(L.SYNCED, [Line(1, "x")]))
    c1.put("err", L.Result(L.ERROR, error="boom"))
    assert c1.get("a").lines == [Line(1, "x")]
    assert c1.get("err") is None                    # errors are never cached
    c1.close()
    c2 = L.LyricsCache(10, db)                      # fresh process: read back from SQLite
    assert c2.get("a").kind == L.SYNCED
    c2.close()


def test_cache_lru_eviction():
    c = L.LyricsCache(10)
    for i in range(15):
        c.put(str(i), L.Result(L.PLAIN, [Line(0, str(i))]))
    assert c.get("0") is None and c.get("14") is not None and len(c) == 10


def test_not_found_expires():
    c = L.LyricsCache(10)
    c.put("n", L.Result(L.NOT_FOUND, fetched_at=time.time() - L.NOT_FOUND_TTL - 1))
    assert c.get("n") is None


def test_service_background_lookup():
    calls = []

    def fetch(q):
        calls.append(q.key)
        return L.Result(L.SYNCED, [Line(0, "ok")])
    svc = L.LyricsService(fetch, L.LyricsCache(10))
    assert svc.status("unknown") is None
    svc.remember(Q)
    assert svc.status("k1").kind == L.LOADING
    for _ in range(100):
        r = svc.status("k1")
        if r.kind != L.LOADING:
            break
        time.sleep(0.01)
    assert r.kind == L.SYNCED and calls == ["k1"]


def test_service_survives_fetcher_crash():
    def fetch(q):
        raise RuntimeError("bug")
    svc = L.LyricsService(fetch, L.LyricsCache(10))
    svc.remember(Q)
    svc.status("k1")
    for _ in range(100):
        r = svc.status("k1")
        if r.kind != L.LOADING:
            break
        time.sleep(0.01)
    assert r.kind == L.ERROR
