"""LRCLIB lookup (port of Lyricue/lyrics.cpp) + a shared lyrics cache.

Lookup order:
  1. /api/get with track, primary artist, album, duration (s)
  2. the same with a cleaned title (only if cleaning changed it)
  3. /api/search (cleaned track + artist): closest synced within 5 s, else plain within 5 s

The cache holds lyrics only (no credentials) and is shared by all browsers.
"""
from __future__ import annotations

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
from typing import Callable, List, Optional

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
    def from_record(rec: dict, plain_only: bool = False) -> Optional[Result]:
        if not isinstance(rec, dict):
            return None
        if rec.get("instrumental") and not plain_only:
            return Result(INSTRUMENTAL)
        if not plain_only:
            synced = lrc.parse(rec.get("syncedLyrics") or "")
            if synced:
                return Result(SYNCED, synced)
        plain = lrc.parse_plain(rec.get("plainLyrics") or "")
        if plain:
            return Result(PLAIN, plain)
        return None

    def _exact(self, q: TrackQuery, title: str, errs: list) -> Optional[Result]:
        code, body = self._get("/get", {
            "track_name": title, "artist_name": q.artist, "album_name": q.album,
            "duration": (q.duration_ms + 500) // 1000,
        })
        if code == 200:
            return self.from_record(body)
        if code != 404:
            errs.append(body if isinstance(body, str) else f"LRCLIB HTTP {code}")
        return None

    @staticmethod
    def pick(records, duration_ms: int) -> Optional[Result]:
        """Closest synced record within 5 s of the track length, else closest plain."""
        if not isinstance(records, list):
            return None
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
            r = LrclibClient.from_record({"syncedLyrics": best_s.get("syncedLyrics")})
            if r:
                return r
        if best_p is not None and dp <= DURATION_TOLERANCE_S:
            return LrclibClient.from_record(best_p, plain_only=True)
        return None

    def _search(self, q: TrackQuery, title: str, errs: list) -> Optional[Result]:
        code, body = self._get("/search", {"track_name": title, "artist_name": q.artist})
        if code == 200:
            return self.pick(body, q.duration_ms)
        if code != 404:
            errs.append(body if isinstance(body, str) else f"LRCLIB HTTP {code}")
        return None

    def fetch(self, q: TrackQuery) -> Result:
        errs: list = []
        cleaned = lrc.clean_title(q.title)
        r = self._exact(q, q.title, errs)
        if r is None and cleaned and cleaned != q.title:
            r = self._exact(q, cleaned, errs)
        if r is None:
            r = self._search(q, cleaned or q.title, errs)
        if r is not None:
            return r
        if errs:
            return Result(ERROR, error=errs[-1])
        return Result(NOT_FOUND)


# ---- cache ------------------------------------------------------------------
class LyricsCache:
    """In-memory LRU, optionally backed by a small SQLite file."""

    def __init__(self, size: int = 500, db_path: Optional[Path] = None):
        self.size = max(10, int(size))
        self._mem: "OrderedDict[str, Result]" = OrderedDict()
        self._lock = threading.Lock()
        self._db = None
        if db_path:
            try:
                Path(db_path).parent.mkdir(parents=True, exist_ok=True)
                self._db = sqlite3.connect(str(db_path), check_same_thread=False)
                self._db.execute("CREATE TABLE IF NOT EXISTS lyrics (key TEXT PRIMARY KEY, kind TEXT,"
                                 " lines TEXT, fetched_at REAL)")
                self._db.commit()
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
                row = self._db.execute("SELECT kind, lines, fetched_at FROM lyrics WHERE key=?",
                                       (key,)).fetchone()
            except sqlite3.Error:
                return None
            if not row:
                return None
            r = Result(row[0], [lrc.Line(int(a), str(b)) for a, b in json.loads(row[1] or "[]")],
                       fetched_at=row[2])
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
                self._db.execute("INSERT OR REPLACE INTO lyrics VALUES (?,?,?,?)",
                                 (key, r.kind, json.dumps([[l.ms, l.text] for l in r.lines],
                                                          ensure_ascii=False), r.fetched_at))
                self._db.execute("DELETE FROM lyrics WHERE key NOT IN (SELECT key FROM lyrics"
                                 " ORDER BY fetched_at DESC LIMIT ?)", (self.size,))
                self._db.commit()
            except sqlite3.Error as e:
                log.warning("lyrics cache write failed: %s", e)

    def __len__(self) -> int:
        return len(self._mem)

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None


# ---- background lookups -----------------------------------------------------
class LyricsService:
    """Looks lyrics up in a worker thread so polls never block on LRCLIB."""

    def __init__(self, fetcher: Callable[[TrackQuery], Result], cache: LyricsCache, workers: int = 2):
        self.fetcher = fetcher
        self.cache = cache
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="lrclib")
        self._lock = threading.Lock()
        self._pending: set = set()
        self._errors: dict = {}            # key -> Result (recent error, not cached)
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

    def retry_now(self, key: str) -> bool:
        """Forget a recent error so the next status() starts a new lookup. Ignored for unknown
        tracks and for errors younger than MANUAL_RETRY_MIN_S, so LRCLIB isn't hammered."""
        with self._lock:
            err = self._errors.get(key)
            if err is None or key not in self._queries:
                return False
            if time.time() - err.fetched_at < MANUAL_RETRY_MIN_S:
                return False
            del self._errors[key]
            return True

    def status(self, key: str) -> Optional[Result]:
        """Cached result, a recent error, LOADING (lookup started), or None (unknown track)."""
        r = self.cache.get(key)
        if r is not None:
            return r
        q = self.known(key)
        if q is None:
            return None
        with self._lock:
            err = self._errors.get(key)
            if err is not None and time.time() - err.fetched_at < ERROR_RETRY_S:
                return err
            if key not in self._pending:
                self._pending.add(key)
                self._pool.submit(self._run, q)
        return Result(LOADING)

    def _run(self, q: TrackQuery) -> None:
        try:
            r = self.fetcher(q)
        except Exception as e:             # never let a lookup kill the worker
            log.exception("lyrics lookup crashed")
            r = Result(ERROR, error=type(e).__name__)
        with self._lock:
            self._pending.discard(q.key)
            if r.kind == ERROR:
                self._errors[q.key] = r
            else:
                self._errors.pop(q.key, None)
        self.cache.put(q.key, r)
