"""Per-browser credentials in encrypted cookies, and access-token refresh.

Cookie ``lyricue_s`` (1 year, refreshed on use):
    {"v": 1, "cid": client_id, "rt": refresh_token, "at": access_token, "exp": unix_s}
Cookie ``lyricue_auth`` (10 min, only during sign-in):
    {"v": 1, "state": ..., "ver": pkce_verifier, "cid": ..., "ru": redirect_uri}

Both are Fernet tokens (encrypted + HMAC), HttpOnly, SameSite=Lax, Path=/,
Secure when the request came over HTTPS.
"""
from __future__ import annotations

import hashlib
import threading
import time
from collections import OrderedDict
from typing import Optional

from . import spotify
from .crypto import KeyStore

SESSION_COOKIE = "lyricue_s"
AUTH_COOKIE = "lyricue_auth"
SESSION_MAX_AGE = 365 * 24 * 3600
AUTH_MAX_AGE = 600
REISSUE_AFTER = 24 * 3600          # re-set the session cookie (new expiry) at most daily
COOKIE_LIMIT = 4000


class Session:
    """Decrypted cookie contents for one request. ``dirty`` = cookie must be re-sent."""

    def __init__(self, data: Optional[dict] = None):
        data = data or {}
        self.client_id: str = data.get("cid") or ""
        self.refresh_token: str = data.get("rt") or ""
        self.access_token: str = data.get("at") or ""
        self.expires_at: int = int(data.get("exp") or 0)
        self.issued_at: Optional[int] = data.get("_iat")
        self.present = bool(data)
        self.dirty = False

    @property
    def signed_in(self) -> bool:
        return bool(self.client_id and self.refresh_token)

    def clear_tokens(self) -> None:
        self.refresh_token = self.access_token = ""
        self.expires_at = 0
        self.dirty = True

    def set_tokens(self, t: spotify.Tokens) -> None:
        self.access_token = t.access_token
        self.expires_at = t.expires_at
        if t.refresh_token:
            self.refresh_token = t.refresh_token
        self.dirty = True

    def needs_reissue(self) -> bool:
        if self.dirty:
            return True
        return bool(self.present and self.issued_at and time.time() - self.issued_at > REISSUE_AFTER)

    def to_dict(self) -> dict:
        d = {"v": 1, "cid": self.client_id}
        if self.refresh_token:
            d.update(rt=self.refresh_token, at=self.access_token, exp=self.expires_at)
        return d


def load_session(keys: KeyStore, cookie_value: Optional[str]) -> Session:
    return Session(keys.open(cookie_value, max_age=SESSION_MAX_AGE + 7 * 24 * 3600))


def seal_session(keys: KeyStore, s: Session) -> str:
    v = keys.seal(s.to_dict())
    if len(v) > COOKIE_LIMIT:            # should never happen (~1 KB typical)
        s.access_token, s.expires_at = "", 0
        v = keys.seal(s.to_dict())
    return v


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class TokenBroker:
    """Refreshes access tokens.

    Two tabs of the same browser can poll at the same moment with the same
    cookie. If Spotify rotates the refresh token, the second refresh with the
    old token could fail, so refreshes are serialised per refresh token and the
    result is kept in memory (only) for a short grace period and handed to
    concurrent requests carrying the old cookie. Nothing is written to disk.
    """

    GRACE_S = 120

    def __init__(self, http):
        self.http = http
        self._lock = threading.Lock()
        self._locks: "OrderedDict[str, threading.Lock]" = OrderedDict()
        self._recent: "OrderedDict[str, tuple]" = OrderedDict()

    def _lock_for(self, h: str) -> threading.Lock:
        with self._lock:
            lk = self._locks.get(h)
            if lk is None:
                lk = self._locks[h] = threading.Lock()
            self._locks.move_to_end(h)
            while len(self._locks) > 64:
                self._locks.popitem(last=False)
            return lk

    def _purge(self) -> None:
        cutoff = time.time() - self.GRACE_S
        while self._recent:
            k, (t, at) = next(iter(self._recent.items()))
            if at >= cutoff:
                break
            self._recent.popitem(last=False)

    def access_token(self, s: Session, force: bool = False) -> str:
        """Valid access token for ``s``, refreshing if needed. Raises spotify.AuthError."""
        if not s.signed_in:
            raise spotify.AuthError("not signed in", revoked=True)
        if not force and s.access_token and s.expires_at > time.time() + 5:
            return s.access_token
        h = _h(s.refresh_token)
        with self._lock_for(h):
            with self._lock:
                self._purge()
                hit = self._recent.get(h)
            if hit and (not force or hit[0].access_token != s.access_token):
                s.set_tokens(hit[0])
                return s.access_token
            t = spotify.refresh(self.http, s.client_id, s.refresh_token)
            with self._lock:
                self._recent[h] = (t, time.time())
            s.set_tokens(t)
            return s.access_token


class PlaybackCache:
    """Combine repeat Spotify calls from the same browser.

    Several tabs (or a fast poller) of one browser share one cookie, so one refresh
    token. Within ``window_s`` they reuse the last currently-playing result, with the
    position moved on by the elapsed time while playing. Concurrent requests with the
    same key wait for the one call already in flight instead of starting their own.

    Holds playback state only (track, position), keyed by SHA-256 of the refresh
    token: never tokens. Errors and rate limits are not cached.
    """

    CACHEABLE = ("playing", "idle")

    def __init__(self, window_s: float = 2.0, max_entries: int = 64):
        self.window_s = max(0.0, float(window_s))
        self.max_entries = max_entries
        self._lock = threading.Lock()
        self._locks: "OrderedDict[str, threading.Lock]" = OrderedDict()
        self._entries: "OrderedDict[str, tuple]" = OrderedDict()   # key -> (Playback, monotonic t)
        self.calls = 0                                             # Spotify fetches made

    def _lock_for(self, key: str) -> threading.Lock:
        with self._lock:
            lk = self._locks.get(key)
            if lk is None:
                lk = self._locks[key] = threading.Lock()
            self._locks.move_to_end(key)
            while len(self._locks) > self.max_entries:
                self._locks.popitem(last=False)
            return lk

    def _fresh(self, key: str):
        with self._lock:
            hit = self._entries.get(key)
        if hit is None:
            return None
        pb, t = hit
        age = time.monotonic() - t
        if age >= self.window_s:
            return None
        if pb.kind != "playing" or not pb.is_playing:
            return pb
        pos = pb.progress_ms + int(age * 1000)
        if pb.track and pb.track.duration_ms:
            pos = min(pos, pb.track.duration_ms)
        return spotify.Playback(pb.kind, track=pb.track, progress_ms=pos, is_playing=True)

    def get(self, refresh_token: str, fetch):
        """Return a fresh-enough Playback for this browser, calling ``fetch()`` at most
        once per window. Exceptions from ``fetch`` propagate (nothing is cached)."""
        if self.window_s <= 0 or not refresh_token:
            self.calls += 1
            return fetch()
        key = _h(refresh_token)
        pb = self._fresh(key)
        if pb is not None:
            return pb
        with self._lock_for(key):
            pb = self._fresh(key)                 # another request may have just fetched it
            if pb is not None:
                return pb
            self.calls += 1
            pb = fetch()
            if pb.kind in self.CACHEABLE:
                with self._lock:
                    self._entries[key] = (pb, time.monotonic())
                    self._entries.move_to_end(key)
                    while len(self._entries) > self.max_entries:
                        self._entries.popitem(last=False)
            return pb
