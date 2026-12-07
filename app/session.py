"""Per-browser credentials in encrypted cookies, and access-token refresh.

Cookie ``lyricue_s`` (1 year, refreshed on use):
    {"v": 1, "cid": client_id, "rt": refresh_token, "at": access_token, "exp": unix_s}
Cookie ``lyricue_auth`` (10 min, only during sign-in):
    {"v": 1, "state": ..., "ver": pkce_verifier, "cid": ..., "ru": redirect_uri}

Both are Fernet tokens (encrypted + HMAC), HttpOnly, SameSite=Lax, Path=/,
Secure when the request came over HTTPS.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Optional

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import spotify
from .crypto import KeyStore

SESSION_COOKIE = "lyricue_s"
SIGNIN_LIFETIME_S = 182 * 24 * 3600      # Spotify ends refresh tokens after 6 months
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
        self.signed_in_at: int = int(data.get("sa") or 0)     # when this browser last signed in
        self.present = bool(data)
        self.dirty = False

    def signin_days_left(self) -> Optional[int]:
        """Days until Spotify's 6-month refresh-token limit, if we know when they signed in."""
        if not (self.signed_in and self.signed_in_at):
            return None
        return int((self.signed_in_at + SIGNIN_LIFETIME_S - time.time()) // 86400)

    @property
    def signed_in(self) -> bool:
        return bool(self.client_id and self.refresh_token)

    def clear_tokens(self) -> None:
        self.refresh_token = self.access_token = ""
        self.expires_at = 0
        self.signed_in_at = 0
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
            if self.signed_in_at:
                d["sa"] = self.signed_in_at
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


class RotationJournal:
    """Bridges refresh-token rotation when a response never reaches the browser.

    With PKCE, Spotify refresh tokens are single-use: refreshing returns a new one and
    retires the old one. If the response carrying the new cookie is lost (phone locked
    mid-request, tab suspended, server restarted), the browser comes back with a token
    Spotify no longer accepts, and would have to sign in again.

    So each rotation is recorded as an entry keyed by a hash of the OLD refresh token,
    holding the new tokens encrypted (AES-256-GCM) with a key derived from the OLD
    refresh token. Only a browser that still has that old token (in its cookie) can
    unlock the entry; the file alone, even with the server key, reveals nothing usable.
    An entry is deleted as soon as a request shows the browser has the new token, so
    normally entries live for one poll; lost ones are kept up to ``ttl_s``.
    """

    TTL_S = 190 * 24 * 3600            # refresh tokens expire after 6 months anyway
    MAX_ENTRIES = 500
    MAX_HOPS = 10

    def __init__(self, path=None, ttl_s: int = TTL_S):
        self.path = Path(path) if path else None
        self.ttl_s = ttl_s
        self._lock = threading.Lock()
        self._entries: dict = {}       # id(old rt) -> {"n": nonce, "c": ciphertext, "next": id(new rt), "t": time}
        self._load()

    @staticmethod
    def _id(rt: str) -> str:
        return hashlib.sha256(b"lyricue-journal-id\0" + rt.encode()).hexdigest()

    @staticmethod
    def _key(rt: str) -> bytes:
        return hashlib.sha256(b"lyricue-journal-key\0" + rt.encode()).digest()

    def _load(self) -> None:
        if not self.path or not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text())
            self._entries = {k: v for k, v in data.items() if isinstance(v, dict)}
        except (OSError, ValueError):
            self._entries = {}
        self._prune()

    def _save(self) -> None:
        if not self.path:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as fh:
                json.dump(self._entries, fh)
            os.replace(tmp, self.path)
        except OSError:
            pass                       # best effort: the in-memory copy still works

    def _prune(self) -> bool:
        cutoff = time.time() - self.ttl_s
        old = [k for k, v in self._entries.items() if v.get("t", 0) < cutoff]
        for k in old:
            del self._entries[k]
        if len(self._entries) > self.MAX_ENTRIES:
            for k in sorted(self._entries, key=lambda k: self._entries[k].get("t", 0))[:len(self._entries) - self.MAX_ENTRIES]:
                del self._entries[k]
            return True
        return bool(old)

    def record(self, old_rt: str, t: spotify.Tokens) -> None:
        """Remember that ``old_rt`` was exchanged for ``t``."""
        if not old_rt or not t.refresh_token or t.refresh_token == old_rt:
            return
        nonce = os.urandom(12)
        payload = json.dumps({"rt": t.refresh_token, "at": t.access_token, "exp": t.expires_at}).encode()
        ct = AESGCM(self._key(old_rt)).encrypt(nonce, payload, b"lyricue-journal")
        with self._lock:
            self._entries[self._id(old_rt)] = {"n": base64.b64encode(nonce).decode(),
                                               "c": base64.b64encode(ct).decode(),
                                               "next": self._id(t.refresh_token), "t": int(time.time())}
            self._prune()
            self._save()

    def confirm(self, rt: str) -> None:
        """The browser has ``rt`` now: drop the entries that led to it."""
        if not rt or not self._entries:
            return
        rid = self._id(rt)
        with self._lock:
            stale = [k for k, v in self._entries.items() if v.get("next") == rid]
            if stale:
                for k in stale:
                    del self._entries[k]
                self._save()

    def resolve(self, rt: str):
        """Newest tokens reachable from ``rt`` (following lost rotations), or None."""
        found = None
        cur = rt
        with self._lock:
            for _ in range(self.MAX_HOPS):
                e = self._entries.get(self._id(cur))
                if not e:
                    break
                try:
                    raw = AESGCM(self._key(cur)).decrypt(base64.b64decode(e["n"]), base64.b64decode(e["c"]),
                                                         b"lyricue-journal")
                    d = json.loads(raw)
                except Exception:          # corrupt entry: ignore it
                    break
                found = spotify.Tokens(d["at"], int(d["exp"]), d["rt"])
                cur = d["rt"]
        return found

    def __len__(self) -> int:
        return len(self._entries)


class TokenBroker:
    """Refreshes access tokens.

    Refreshes are serialised per refresh token (two tabs of one browser can poll at the
    same moment with the same cookie). Every rotation goes into the RotationJournal, so a
    browser still holding a rotated-away token, whether 1 second or 3 months later, or
    after a restart, gets the newest tokens instead of being signed out.
    """

    def __init__(self, http, journal: "RotationJournal | None" = None):
        self.http = http
        # not "journal or …": an empty journal has len() == 0 and would count as false
        self.journal = journal if journal is not None else RotationJournal()
        self._lock = threading.Lock()
        self._locks: "OrderedDict[str, threading.Lock]" = OrderedDict()

    def _lock_for(self, h: str) -> threading.Lock:
        with self._lock:
            lk = self._locks.get(h)
            if lk is None:
                lk = self._locks[h] = threading.Lock()
            self._locks.move_to_end(h)
            while len(self._locks) > 64:
                self._locks.popitem(last=False)
            return lk

    def access_token(self, s: Session, force: bool = False) -> str:
        """Valid access token for ``s``, refreshing if needed. Raises spotify.AuthError."""
        if not s.signed_in:
            raise spotify.AuthError("not signed in", revoked=True)
        if not force and s.access_token and s.expires_at > time.time() + 5:
            return s.access_token
        with self._lock_for(_h(s.refresh_token)):
            # Did this token already get rotated (by another tab, or in a response the
            # browser never received)? Then continue from the newest tokens.
            newer = self.journal.resolve(s.refresh_token)
            if newer is not None:
                stale_at = s.access_token
                s.set_tokens(newer)
                if newer.expires_at > time.time() + 5 and (not force or newer.access_token != stale_at):
                    return s.access_token
            old_rt = s.refresh_token
            t = spotify.refresh(self.http, s.client_id, old_rt)
            self.journal.record(old_rt, t)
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
