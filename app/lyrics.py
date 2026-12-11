"""LRCLIB lookup (port of Lyricue/lyrics.cpp) + a shared lyrics cache.

Lookup order:
  1. /api/get with track, primary artist, album, duration (s)
  2. the same with a cleaned title (only if cleaning changed it)
  3. /api/search (cleaned track + artist): closest synced within 5 s, else plain within 5 s

Versions: LRCLIB often has several entries for one song (album/single/live cuts, different
timings). Every lookup also keeps a short, metadata-only list of the distinct candidates from
/api/search, so the browser can switch to another one. The choice is per track, stored on the
Pi and shared by every screen; the chosen entry is fetched with /api/get/{id}.

The cache holds lyrics only (no credentials) and is shared by all browsers.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import sqlite3
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Tuple

import requests

from . import lrc

log = logging.getLogger("lyricue.lyrics")

SYNCED, PLAIN, INSTRUMENTAL, NOT_FOUND, ERROR, LOADING = (
    "synced", "plain", "instrumental", "not_found", "error", "loading")
DURATION_TOLERANCE_S = 5.0
TIMEOUT = (5, 10)
NOT_FOUND_TTL = 24 * 3600      # re-check "not found" once a day
ERROR_RETRY_S = 30             # transient errors are retried after this
MANUAL_RETRY_MIN_S = 5         # "Retry now" in the browser: at most one forced lookup per 5 s
MAX_VERSIONS = 10              # candidates offered per track
MAX_CHOICES = 2000             # remembered per-track choices


@dataclass
class TrackQuery:
    key: str
    title: str
    artist: str            # primary artist
    album: str
    duration_ms: int


@dataclass
class Result:
    kind: str
    lines: List[lrc.Line] = field(default_factory=list)
    error: str = ""
    fetched_at: float = field(default_factory=time.time)
    source_id: Optional[int] = None          # LRCLIB record id the lines came from
    versions: Optional[list] = None          # candidates (metadata only); None = not gathered yet

    def to_json(self) -> dict:
        return {"kind": self.kind, "lines": [[l.ms, l.text] for l in self.lines], "error": self.error}


# ---- LRCLIB -----------------------------------------------------------------
class LrclibClient:
    def __init__(self, base: str, user_agent: str, http=None):
        self.base = base.rstrip("/")
        self.http = http or requests.Session()
        self.headers = {"User-Agent": user_agent, "Lrclib-Client": user_agent}

    def _get(self, path: str, params: dict):
        """Returns (status, json|None). status <= 0 on transport/JSON errors."""
        try:
            r = self.http.get(self.base + path, params=params, headers=self.headers, timeout=TIMEOUT)
        except requests.RequestException as e:
            return -1, f"LRCLIB: {type(e).__name__}"
        if r.status_code != 200:
            return r.status_code, None
        try:
            return 200, r.json()
        except ValueError:
            return -2, "LRCLIB: bad JSON"

    @staticmethod
    def _rec_id(rec) -> Optional[int]:
        v = rec.get("id") if isinstance(rec, dict) else None
        return v if isinstance(v, int) and not isinstance(v, bool) else None

    @staticmethod
    def from_record(rec: dict, plain_only: bool = False) -> Optional[Result]:
        if not isinstance(rec, dict):
            return None
        rid = LrclibClient._rec_id(rec)
        if rec.get("instrumental") and not plain_only:
            return Result(INSTRUMENTAL, source_id=rid)
        if not plain_only:
            synced = lrc.parse(rec.get("syncedLyrics") or "")
            if synced:
                return Result(SYNCED, synced, source_id=rid)
        plain = lrc.parse_plain(rec.get("plainLyrics") or "")
        if plain:
            return Result(PLAIN, plain, source_id=rid)
        return None

    def _exact(self, q: TrackQuery, title: str, errs: list) -> Tuple[Optional[Result], Optional[dict]]:
        code, body = self._get("/get", {
            "track_name": title, "artist_name": q.artist, "album_name": q.album,
            "duration": (q.duration_ms + 500) // 1000,
        })
        if code == 200:
            r = self.from_record(body)
            return r, (body if r is not None else None)
        if code != 404:
            errs.append(body if isinstance(body, str) else f"LRCLIB HTTP {code}")
        return None, None

    @staticmethod
    def pick_record(records, duration_ms: int) -> Tuple[Optional[Result], Optional[dict]]:
        """Closest synced record within 5 s of the track length, else closest plain."""
        if not isinstance(records, list):
            return None, None
        want = duration_ms / 1000.0
        best_s = best_p = None
        ds = dp = float("inf")
        for rec in records:
            if not isinstance(rec, dict):
                continue
            try:
                d = abs(float(rec.get("duration") or 0) - want)
            except (TypeError, ValueError):
                continue
            if rec.get("syncedLyrics") and d < ds:
                best_s, ds = rec, d
            if rec.get("plainLyrics") and d < dp:
                best_p, dp = rec, d
        if best_s is not None and ds <= DURATION_TOLERANCE_S:
            r = LrclibClient.from_record({"syncedLyrics": best_s.get("syncedLyrics"), "id": best_s.get("id")})
            if r:
                return r, best_s
        if best_p is not None and dp <= DURATION_TOLERANCE_S:
            r = LrclibClient.from_record(best_p, plain_only=True)
            return r, (best_p if r else None)
        return None, None

    @staticmethod
    def pick(records, duration_ms: int) -> Optional[Result]:
        return LrclibClient.pick_record(records, duration_ms)[0]

    def _search_records(self, q: TrackQuery, title: str, errs: list) -> Optional[list]:
        code, body = self._get("/search", {"track_name": title, "artist_name": q.artist})
        if code == 200:
            return body if isinstance(body, list) else []
        if code != 404:
            errs.append(body if isinstance(body, str) else f"LRCLIB HTTP {code}")
            return None
        return []

    @staticmethod
    def version_of(rec, want_s: float, kind: Optional[str] = None) -> Optional[dict]:
        """Metadata for one candidate (no lyrics text), or None if it has nothing to show."""
        rid = LrclibClient._rec_id(rec)
        if rid is None:
            return None
        synced = (rec.get("syncedLyrics") or "").strip()
        plain = (rec.get("plainLyrics") or "").strip()
        if kind is None:
            if synced and lrc.parse(synced):
                kind = SYNCED
            elif plain:
                kind = PLAIN
            elif rec.get("instrumental"):
                kind = INSTRUMENTAL
            else:
                return None
        try:
            dur = float(rec.get("duration") or 0)
        except (TypeError, ValueError):
            dur = 0.0
        text = {SYNCED: synced, PLAIN: plain}.get(kind, "")
        h = hashlib.sha1((kind + "\0" + " ".join(text.split())).encode("utf-8")).hexdigest()[:16]
        return {"id": rid, "kind": kind, "track": str(rec.get("trackName") or "")[:120],
                "artist": str(rec.get("artistName") or "")[:120],
                "album": str(rec.get("albumName") or "")[:120],
                "duration": round(dur, 1), "diff": round(dur - want_s, 1), "_h": h}

    @staticmethod
    def build_versions(records, duration_ms: int, auto: Optional[Result] = None,
                       auto_rec: Optional[dict] = None) -> list:
        """Distinct candidates: the automatic pick first, then those within 5 s, synced before
        plain, closest length first. Entries with identical lyrics are shown once."""
        want = duration_ms / 1000.0
        out, seen_ids, seen_h = [], set(), set()

        def add(v):
            if v is None or v["id"] in seen_ids or v["_h"] in seen_h:
                return
            seen_ids.add(v["id"]); seen_h.add(v["_h"]); out.append(v)

        if auto is not None and auto_rec is not None and auto.kind in (SYNCED, PLAIN, INSTRUMENTAL):
            add(LrclibClient.version_of(auto_rec, want, auto.kind))
        rank = {SYNCED: 0, PLAIN: 1, INSTRUMENTAL: 2}
        cands = [LrclibClient.version_of(r, want) for r in (records or []) if isinstance(r, dict)]
        cands = [c for c in cands if c is not None]
        cands.sort(key=lambda c: (abs(c["diff"]) > DURATION_TOLERANCE_S, rank[c["kind"]], abs(c["diff"]), c["id"]))
        for c in cands:
            add(c)
        for v in out:
            v.pop("_h", None)
        return out[:MAX_VERSIONS]

    def fetch(self, q: TrackQuery) -> Result:
        errs: list = []
        cleaned = lrc.clean_title(q.title)
        search_title = cleaned or q.title
        r, rec = self._exact(q, q.title, errs)
        if r is None and cleaned and cleaned != q.title:
            r, rec = self._exact(q, cleaned, errs)
        records = None
        if r is None:
            records = self._search_records(q, search_title, errs)
            r, rec = self.pick_record(records, q.duration_ms)
        if r is None and errs:
            return Result(ERROR, error=errs[-1])
        if records is None:
            # found directly: one extra search lists the other entries (best effort)
            records = self._search_records(q, search_title, [])
        if r is None:
            r = Result(NOT_FOUND)
        r.versions = self.build_versions(records or [], q.duration_ms, r, rec)
        return r

    def get_by_id(self, rid: int, plain_only: bool = False) -> Result:
        """One LRCLIB entry by id (a version the user picked)."""
        code, body = self._get(f"/get/{int(rid)}", {})
        if code == 200:
            return self.from_record(body, plain_only=plain_only) or Result(NOT_FOUND)
        if code == 404:
            return Result(NOT_FOUND)
        return Result(ERROR, error=body if isinstance(body, str) else f"LRCLIB HTTP {code}")


# ---- cache ------------------------------------------------------------------
class LyricsCache:
    """In-memory LRU, optionally backed by a small SQLite file. Also keeps the per-track
    version choices (track key -> LRCLIB id), which never expire."""

    def __init__(self, size: int = 500, db_path: Optional[Path] = None):
        self.size = max(10, int(size))
        self._mem: "OrderedDict[str, Result]" = OrderedDict()
        self._choices: "OrderedDict[str, int]" = OrderedDict()
        self._lock = threading.Lock()
        self._db = None
        if db_path:
            try:
                Path(db_path).parent.mkdir(parents=True, exist_ok=True)
                self._db = sqlite3.connect(str(db_path), check_same_thread=False)
                self._db.execute("CREATE TABLE IF NOT EXISTS lyrics (key TEXT PRIMARY KEY, kind TEXT,"
                                 " lines TEXT, fetched_at REAL)")
                cols = {row[1] for row in self._db.execute("PRAGMA table_info(lyrics)")}
                if "source_id" not in cols:          # caches from v0.2.10 and older
                    self._db.execute("ALTER TABLE lyrics ADD COLUMN source_id INTEGER")
                if "versions" not in cols:
                    self._db.execute("ALTER TABLE lyrics ADD COLUMN versions TEXT")
                self._db.execute("CREATE TABLE IF NOT EXISTS choices (key TEXT PRIMARY KEY,"
                                 " id INTEGER NOT NULL, chosen_at REAL)")
                self._db.commit()
                for k, i in self._db.execute("SELECT key, id FROM choices ORDER BY chosen_at"):
                    self._choices[k] = int(i)
            except sqlite3.Error as e:
                log.warning("lyrics cache DB disabled: %s", e)
                self._db = None

    @staticmethod
    def _fresh(r: Result) -> bool:
        if r.kind == NOT_FOUND:
            return time.time() - r.fetched_at < NOT_FOUND_TTL
        return r.kind in (SYNCED, PLAIN, INSTRUMENTAL)

    def get(self, key: str) -> Optional[Result]:
        with self._lock:
            r = self._mem.get(key)
            if r is not None:
                self._mem.move_to_end(key)
                return r if self._fresh(r) else None
            if self._db is None:
                return None
            try:
                row = self._db.execute("SELECT kind, lines, fetched_at, source_id, versions FROM lyrics"
                                       " WHERE key=?", (key,)).fetchone()
            except sqlite3.Error:
                return None
            if not row:
                return None
            try:
                versions = json.loads(row[4]) if row[4] is not None else None
            except ValueError:
                versions = None
            r = Result(row[0], [lrc.Line(int(a), str(b)) for a, b in json.loads(row[1] or "[]")],
                       fetched_at=row[2], source_id=row[3], versions=versions)
            if not self._fresh(r):
                return None
            self._put_mem(key, r)
            return r

    def _put_mem(self, key: str, r: Result) -> None:
        self._mem[key] = r
        self._mem.move_to_end(key)
        while len(self._mem) > self.size:
            self._mem.popitem(last=False)

    def put(self, key: str, r: Result) -> None:
        if r.kind not in (SYNCED, PLAIN, INSTRUMENTAL, NOT_FOUND):
            return                      # errors are never cached
        with self._lock:
            self._put_mem(key, r)
            if self._db is None:
                return
            try:
                self._db.execute("INSERT OR REPLACE INTO lyrics (key, kind, lines, fetched_at, source_id,"
                                 " versions) VALUES (?,?,?,?,?,?)",
                                 (key, r.kind, json.dumps([[l.ms, l.text] for l in r.lines],
                                                          ensure_ascii=False), r.fetched_at, r.source_id,
                                  None if r.versions is None else json.dumps(r.versions, ensure_ascii=False)))
                self._db.execute("DELETE FROM lyrics WHERE key NOT IN (SELECT key FROM lyrics"
                                 " ORDER BY fetched_at DESC LIMIT ?)", (self.size,))
                self._db.commit()
            except sqlite3.Error as e:
                log.warning("lyrics cache write failed: %s", e)

    # ---- version choices ----
    def choice(self, key: str) -> Optional[int]:
        with self._lock:
            return self._choices.get(key)

    def set_choice(self, key: str, rid: Optional[int]) -> None:
        with self._lock:
            if rid is None:
                self._choices.pop(key, None)
            else:
                self._choices[key] = int(rid)
                self._choices.move_to_end(key)
                while len(self._choices) > MAX_CHOICES:
                    self._choices.popitem(last=False)
            if self._db is None:
                return
            try:
                if rid is None:
                    self._db.execute("DELETE FROM choices WHERE key=?", (key,))
                else:
                    self._db.execute("INSERT OR REPLACE INTO choices VALUES (?,?,?)", (key, int(rid), time.time()))
                    self._db.execute("DELETE FROM choices WHERE key NOT IN (SELECT key FROM choices"
                                     " ORDER BY chosen_at DESC LIMIT ?)", (MAX_CHOICES,))
                self._db.commit()
            except sqlite3.Error as e:
                log.warning("lyrics choice write failed: %s", e)

    def __len__(self) -> int:
        return len(self._mem)

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None


# ---- background lookups -----------------------------------------------------
def version_key(key: str, rid: int) -> str:
    """Cache key for a version the user picked."""
    return f"{key}\x1fv{int(rid)}"      # unit separator: never in a track key


class LyricsService:
    """Looks lyrics up in a worker thread so polls never block on LRCLIB."""

    def __init__(self, fetcher: Callable[[TrackQuery], Result], cache: LyricsCache, workers: int = 2,
                 by_id: Optional[Callable[[int], Result]] = None):
        self.fetcher = fetcher
        self.by_id = by_id
        self.cache = cache
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="lrclib")
        self._lock = threading.Lock()
        self._pending: set = set()
        self._errors: dict = {}            # cache key -> Result (recent error, not cached)
        self._queries: "OrderedDict[str, TrackQuery]" = OrderedDict()

    def remember(self, q: TrackQuery) -> None:
        """Record track metadata seen in a signed-in poll, so /api/lyrics/<key> can look it up."""
        with self._lock:
            self._queries[q.key] = q
            self._queries.move_to_end(q.key)
            while len(self._queries) > 200:
                self._queries.popitem(last=False)

    def known(self, key: str) -> Optional[TrackQuery]:
        with self._lock:
            return self._queries.get(key)

    def retry_in(self, r: Optional[Result]) -> Optional[int]:
        """Seconds until a failed lookup is tried again (for the browser's countdown)."""
        if r is None or r.kind != ERROR:
            return None
        return max(1, math.ceil(ERROR_RETRY_S - (time.time() - r.fetched_at)))

    def _selected(self, key: str) -> Optional[int]:
        return self.cache.choice(key) if self.by_id is not None else None

    def _effective_key(self, key: str) -> str:
        rid = self._selected(key)
        return key if rid is None else version_key(key, rid)

    def retry_now(self, key: str) -> bool:
        """Forget a recent error so the next status() starts a new lookup. Ignored for unknown
        tracks and for errors younger than MANUAL_RETRY_MIN_S, so LRCLIB isn't hammered."""
        ck = self._effective_key(key)
        with self._lock:
            err = self._errors.get(ck)
            if err is None or key not in self._queries:
                return False
            if time.time() - err.fetched_at < MANUAL_RETRY_MIN_S:
                return False
            del self._errors[ck]
            return True

    def _lookup(self, ck: str, job: Callable[[], Result]) -> Result:
        """Recent error, or LOADING after starting the job (once)."""
        with self._lock:
            err = self._errors.get(ck)
            if err is not None and time.time() - err.fetched_at < ERROR_RETRY_S:
                return err
            if ck not in self._pending:
                self._pending.add(ck)
                self._pool.submit(self._run, ck, job)
        return Result(LOADING)

    def _auto(self, key: str) -> Optional[Result]:
        r = self.cache.get(key)
        q = self.known(key)
        if r is not None:
            if r.versions is None and q is not None and self.by_id is not None:
                self._upgrade(q)            # cached by v0.2.10 or older: gather versions once
            return r
        if q is None:
            return None
        return self._lookup(key, lambda: self.fetcher(q))

    def status(self, key: str) -> Optional[Result]:
        """Lyrics to show: the chosen version, or the automatic pick. Cached result, a recent
        error, LOADING (lookup started), or None (unknown track)."""
        auto = self._auto(key)              # also keeps the version list available
        rid = self._selected(key)
        if rid is None or auto is None:
            return auto
        ck = version_key(key, rid)
        r = self.cache.get(ck)
        if r is not None:
            return r
        return self._lookup(ck, lambda: self.by_id(rid))

    def versions(self, key: str) -> dict:
        """{versions: [...], auto_id, selected} for the browser's switcher."""
        auto = self.cache.get(key)
        vs = list(auto.versions or []) if auto is not None else []
        return {"versions": vs, "auto_id": auto.source_id if auto is not None else None,
                "selected": self._selected(key)}

    def choose(self, key: str, rid: Optional[int]) -> bool:
        """Pick a version for a track (shared by every screen), or None for automatic.
        Only ids from the track's own candidate list are accepted."""
        if self.by_id is None:
            return False
        info = self.versions(key)
        if rid is not None and rid == info["auto_id"]:
            rid = None
        if rid is not None and rid not in {v.get("id") for v in info["versions"]}:
            return False
        self.cache.set_choice(key, rid)
        with self._lock:
            if rid is not None:
                self._errors.pop(version_key(key, rid), None)
        return True

    def _upgrade(self, q: TrackQuery) -> None:
        ck = q.key + "#versions"
        with self._lock:
            if ck in self._pending:
                return
            self._pending.add(ck)

        def job():
            try:
                r = self.fetcher(q)
            except Exception:
                log.exception("version lookup crashed")
                r = Result(ERROR)
            old = self.cache.get(q.key)
            if r.kind == ERROR or old is None:
                if old is not None:
                    old.versions = []        # don't retry on every poll; next fresh lookup will
                return
            if r.versions is None:
                r.versions = []
            self.cache.put(q.key, r)
        self._pool.submit(self._run, ck, job)

    def _run(self, ck: str, job: Callable[[], Optional[Result]]) -> None:
        try:
            r = job()
        except Exception as e:             # never let a lookup kill the worker
            log.exception("lyrics lookup crashed")
            r = Result(ERROR, error=type(e).__name__)
        with self._lock:
            self._pending.discard(ck)
            if r is None:
                return
            if r.kind == ERROR:
                self._errors[ck] = r
            else:
                self._errors.pop(ck, None)
        if r.kind != ERROR:
            if r.versions is None and self.known(ck) is not None:
                r.versions = []             # automatic lookup without a candidate list
            self.cache.put(ck, r)
