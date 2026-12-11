"""Lyric versions: candidate lists, choosing another LRCLIB entry, persistence."""
import sqlite3
import time

from app import lyrics as L
from tests.conftest import FakeHttp, FakeResponse

Q = L.TrackQuery("trk1", "Song", "Band", "Album", 200_000)
S1 = "[00:01.00]first take\n[00:03.00]second line\n"
S2 = "[00:02.00]first take\n[00:04.00]second line\n"        # same words, other timing


def recs():
    return [
        {"id": 11, "trackName": "Song", "artistName": "Band", "albumName": "Album", "duration": 200,
         "syncedLyrics": S1, "plainLyrics": "first take\nsecond line"},
        {"id": 12, "trackName": "Song", "artistName": "Band", "albumName": "Single", "duration": 203,
         "syncedLyrics": S2},
        {"id": 13, "trackName": "Song", "artistName": "Band", "albumName": "Live", "duration": 260,
         "syncedLyrics": "[00:01.00]live words"},                       # 60 s off: listed last
        {"id": 14, "trackName": "Song", "artistName": "Band", "albumName": "Album (Deluxe)",
         "duration": 200, "syncedLyrics": S1},                          # same lyrics as 11
        {"id": 15, "trackName": "Song", "artistName": "Band", "albumName": "Acoustic", "duration": 199,
         "plainLyrics": "plain words"},
        {"id": 16, "trackName": "Song", "artistName": "Band", "duration": 200},   # nothing to show
        {"trackName": "no id", "duration": 200, "syncedLyrics": S1},
    ]


def client(routes):
    http = FakeHttp(routes)
    return L.LrclibClient("https://lrclib.test/api", "Test/1.0", http=http), http


def wait(svc, key, kinds=(L.SYNCED, L.PLAIN, L.NOT_FOUND, L.INSTRUMENTAL, L.ERROR), t=3.0):
    end = time.time() + t
    while time.time() < end:
        r = svc.status(key)
        if r is not None and r.kind in kinds:
            return r
        time.sleep(0.01)
    raise AssertionError("lookup did not finish")


def test_build_versions_order_dedupe_and_metadata_only():
    auto, rec = L.LrclibClient.pick_record(recs(), 200_000)
    assert auto.kind == L.SYNCED and auto.source_id == 11 and rec["id"] == 11
    vs = L.LrclibClient.build_versions(recs(), 200_000, auto, rec)
    assert [v["id"] for v in vs] == [11, 12, 15, 13]       # auto, synced ≤5 s, plain ≤5 s, far off
    assert vs[1] == {"id": 12, "kind": "synced", "track": "Song", "artist": "Band", "album": "Single",
                     "duration": 203.0, "diff": 3.0}
    assert vs[2]["kind"] == "plain" and vs[3]["diff"] == 60.0
    assert all("Lyrics" not in k and "lines" not in k for v in vs for k in v)


def test_build_versions_caps_list():
    many = [{"id": i, "duration": 200, "syncedLyrics": f"[00:01.00]words {i}"} for i in range(30)]
    assert len(L.LrclibClient.build_versions(many, 200_000)) == L.MAX_VERSIONS


def test_fetch_exact_hit_also_lists_search_candidates():
    exact = dict(recs()[0])
    c, http = client({"/get": FakeResponse(200, exact), "/search": FakeResponse(200, recs())})
    r = c.fetch(Q)
    assert r.kind == L.SYNCED and r.source_id == 11
    assert [v["id"] for v in r.versions] == [11, 12, 15, 13]


def test_fetch_search_path_reuses_records_no_extra_call():
    c, http = client({"/get": FakeResponse(404, {}), "/search": FakeResponse(200, recs())})
    r = c.fetch(Q)
    assert r.source_id == 11 and len(r.versions) == 4
    assert [u.rsplit("/", 1)[1] for _, u, _ in http.calls] == ["get", "search"]


def test_not_found_still_offers_far_candidates():
    far = [{"id": 31, "duration": 320, "syncedLyrics": "[00:01.00]extended"}]
    c, _ = client({"/get": FakeResponse(404, {}), "/search": FakeResponse(200, far)})
    r = c.fetch(Q)
    assert r.kind == L.NOT_FOUND and [v["id"] for v in r.versions] == [31]


def test_failed_extra_search_keeps_the_lyrics():
    c, _ = client({"/get": FakeResponse(200, recs()[0]), "/search": FakeResponse(500, {})})
    r = c.fetch(Q)
    assert r.kind == L.SYNCED and [v["id"] for v in r.versions] == [11]


def test_get_by_id():
    c, http = client({"/get/12": FakeResponse(200, recs()[1]), "/get/99": FakeResponse(404, {}),
                      "/get/77": FakeResponse(502, {})})
    r = c.get_by_id(12)
    assert r.kind == L.SYNCED and r.source_id == 12 and r.lines[0].ms == 2000
    assert http.calls[0][1].endswith("/get/12")
    assert c.get_by_id(99).kind == L.NOT_FOUND
    assert c.get_by_id(77).kind == L.ERROR


def make_service(tmp_path, by_id_calls=None):
    c, _ = client({"/get/12": FakeResponse(200, recs()[1]), "/get/15": FakeResponse(200, recs()[4]),
                   "/get": FakeResponse(200, recs()[0]), "/search": FakeResponse(200, recs())})
    calls = by_id_calls if by_id_calls is not None else []

    def by_id(rid):
        calls.append(rid)
        return c.get_by_id(rid)
    cache = L.LyricsCache(50, tmp_path / "cache.sqlite3")
    return L.LyricsService(c.fetch, cache, by_id=by_id), cache


def test_choose_switches_and_back_to_automatic(tmp_path):
    svc, _ = make_service(tmp_path)
    svc.remember(Q)
    assert wait(svc, Q.key).source_id == 11
    assert svc.versions(Q.key)["auto_id"] == 11 and svc.versions(Q.key)["selected"] is None

    assert svc.choose(Q.key, 12)
    assert svc.versions(Q.key)["selected"] == 12
    r = wait(svc, Q.key)
    assert r.source_id == 12 and r.lines[0].ms == 2000

    assert svc.choose(Q.key, 15)
    assert wait(svc, Q.key).kind == L.PLAIN

    assert svc.choose(Q.key, None)
    assert svc.status(Q.key).source_id == 11 and svc.versions(Q.key)["selected"] is None


def test_choosing_the_auto_id_means_automatic(tmp_path):
    svc, _ = make_service(tmp_path)
    svc.remember(Q)
    wait(svc, Q.key)
    assert svc.choose(Q.key, 11) and svc.versions(Q.key)["selected"] is None


def test_only_listed_ids_are_accepted(tmp_path):
    calls = []
    svc, _ = make_service(tmp_path, calls)
    svc.remember(Q)
    wait(svc, Q.key)
    assert not svc.choose(Q.key, 14)          # duplicate of 11: not offered
    assert not svc.choose(Q.key, 999)         # not in the list: no open LRCLIB proxy
    assert not svc.choose("unknown", 12)
    assert calls == []


def test_chosen_version_is_cached_and_survives_restart(tmp_path):
    calls = []
    svc, cache = make_service(tmp_path, calls)
    svc.remember(Q)
    wait(svc, Q.key)
    svc.choose(Q.key, 12)
    wait(svc, Q.key)
    wait(svc, Q.key)
    assert calls == [12]                      # fetched once
    cache.close()

    calls2 = []
    svc2, _ = make_service(tmp_path, calls2)  # same SQLite file: a restart
    svc2.remember(Q)
    assert svc2.versions(Q.key)["selected"] == 12
    r = svc2.status(Q.key)
    assert r.source_id == 12 and calls2 == []
    assert [v["id"] for v in svc2.versions(Q.key)["versions"]] == [11, 12, 15, 13]


def test_old_cache_entries_gain_versions(tmp_path):
    db = tmp_path / "cache.sqlite3"
    con = sqlite3.connect(str(db))              # a v0.2.10 cache file
    con.execute("CREATE TABLE lyrics (key TEXT PRIMARY KEY, kind TEXT, lines TEXT, fetched_at REAL)")
    con.execute("INSERT INTO lyrics VALUES (?,?,?,?)", (Q.key, "synced", '[[1000, "old"]]', time.time()))
    con.commit(); con.close()
    svc, _ = make_service(tmp_path)
    svc.remember(Q)
    r = svc.status(Q.key)
    assert r.lines[0].text == "old" and r.versions is None      # shown at once, upgrade started
    end = time.time() + 3
    while time.time() < end and not svc.versions(Q.key)["versions"]:
        time.sleep(0.01)
    assert svc.versions(Q.key)["auto_id"] == 11


def test_failed_version_fetch_reports_error_and_retries(tmp_path, monkeypatch):
    svc, _ = make_service(tmp_path)
    svc.remember(Q)
    wait(svc, Q.key)
    svc.by_id = lambda rid: L.Result(L.ERROR, error="LRCLIB HTTP 502")
    svc.choose(Q.key, 12)
    r = wait(svc, Q.key, kinds=(L.ERROR,))
    assert svc.retry_in(r) is not None
    assert svc.choose(Q.key, None) and svc.status(Q.key).source_id == 11


# ---- HTTP API ---------------------------------------------------------------
from tests.test_app import H, ITEM, make, sign_in  # noqa: E402


def lyrics_ready(c, key):
    for _ in range(300):
        j = c.get("/api/lyrics?key=" + key).json
        if j["kind"] != "loading":
            return j
        time.sleep(0.01)
    raise AssertionError("lyrics never loaded")


def test_demo_versions_api_and_switching(tmp_path):
    app, _ = make(tmp_path, demo=True)
    c = app.test_client()
    key = c.get("/api/state").json["lyrics"]["key"]            # demo1 "Paper Lanterns"
    j = lyrics_ready(c, key)
    assert j["kind"] == "synced" and j["auto_id"] == -101 and j["selected"] is None and j["vid"] == -101
    assert [v["id"] for v in j["versions"]] == [-101, -102, -103]      # -104 duplicates -101
    info = c.get("/api/state").json["lyrics"]
    assert info["versions"] == 3 and info["vid"] == -101

    r = c.post("/api/lyrics/choose", json={"key": key, "id": -102}, headers=H)
    assert r.json["ok"] and r.json["selected"] == -102
    assert c.get("/api/state").json["lyrics"]["vid"] == -102           # other screens notice
    j = lyrics_ready(c, key)
    assert j["vid"] == -102 and j["lines"][0][0] == 5500                # re-timed +1.5 s

    c.post("/api/lyrics/choose", json={"key": key, "id": -103}, headers=H)
    assert lyrics_ready(c, key)["kind"] == "plain"
    c.post("/api/lyrics/choose", json={"key": key, "id": None}, headers=H)
    j = lyrics_ready(c, key)
    assert j["vid"] == -101 and j["kind"] == "synced" and j["selected"] is None


def test_demo_not_found_offers_alternative(tmp_path):
    app, _ = make(tmp_path, demo=True)
    c = app.test_client()
    c.post("/api/demo/track", json={"value": 4}, headers=H)         # "Unreleased Demo"
    key = c.get("/api/state").json["lyrics"]["key"]
    j = lyrics_ready(c, key)
    assert j["kind"] == "not_found" and j["auto_id"] is None and [v["id"] for v in j["versions"]] == [-501]
    c.post("/api/lyrics/choose", json={"key": key, "id": -501}, headers=H)
    assert lyrics_ready(c, key)["kind"] == "synced"


def test_choose_rejects_bad_requests(tmp_path):
    app, _ = make(tmp_path, demo=True)
    c = app.test_client()
    key = c.get("/api/state").json["lyrics"]["key"]
    lyrics_ready(c, key)
    assert c.post("/api/lyrics/choose", json={"key": key, "id": -102}).status_code == 403   # no header
    assert c.post("/api/lyrics/choose", json={"key": key, "id": -102}, 
                  headers={**H, "Origin": "http://evil.example"}).status_code == 403
    assert c.post("/api/lyrics/choose", json={"key": "nope", "id": -102}, headers=H).status_code == 404
    assert c.post("/api/lyrics/choose", json={"key": key, "id": "x"}, headers=H).status_code == 400
    assert c.post("/api/lyrics/choose", json={"key": key, "id": True}, headers=H).status_code == 400
    assert c.post("/api/lyrics/choose", json={"key": key, "id": 4242}, headers=H).status_code == 400


def test_choose_needs_sign_in(tmp_path):
    app, http = make(tmp_path)
    c = app.test_client()
    app.extensions["lyricue"]["lyrics"].remember(L.TrackQuery("t1", "Test Song", "A1", "Alb", 180000))
    r = c.post("/api/lyrics/choose", json={"key": "t1", "id": None}, headers=H)
    assert r.status_code == 403
    sign_in(app, c, http)
    http.routes["currently-playing"] = FakeResponse(200, {"is_playing": True, "progress_ms": 1, "item": ITEM})
    c.get("/api/state")
    assert c.post("/api/lyrics/choose", json={"key": "t1", "id": None}, headers=H).json["ok"]
