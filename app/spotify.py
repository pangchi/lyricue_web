"""Spotify Web API: Authorization Code with PKCE (no client secret) + currently-playing.

All functions take an ``http`` object with requests-style ``get``/``post`` so
tests can pass a fake. Tokens are never logged.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import List, Optional
from urllib.parse import urlencode

import requests

log = logging.getLogger("lyricue.spotify")

AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
PLAYING_URL = "https://api.spotify.com/v1/me/player/currently-playing"
SCOPES = "user-read-currently-playing user-read-playback-state"
TIMEOUT = (5, 10)


# ---- PKCE ------------------------------------------------------------------
def make_verifier() -> str:
    """64-char code_verifier from the RFC 7636 unreserved alphabet."""
    return secrets.token_urlsafe(48)


def challenge_for(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def make_state() -> str:
    return secrets.token_urlsafe(24)


def authorize_url(client_id: str, redirect_uri: str, state: str, verifier: str) -> str:
    q = {
        "response_type": "code",
        "client_id": client_id,
        "scope": SCOPES,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge_method": "S256",
        "code_challenge": challenge_for(verifier),
    }
    return AUTHORIZE_URL + "?" + urlencode(q)


# ---- tokens ----------------------------------------------------------------
class AuthError(Exception):
    """Token request failed. ``revoked`` = the refresh token is no longer valid."""

    def __init__(self, msg: str, revoked: bool = False):
        super().__init__(msg)
        self.revoked = revoked


@dataclass
class Tokens:
    access_token: str
    expires_at: int            # unix seconds (already shortened by a safety margin)
    refresh_token: Optional[str]


def _token_request(http, data: dict) -> Tokens:
    try:
        r = http.post(TOKEN_URL, data=data, timeout=TIMEOUT,
                      headers={"Content-Type": "application/x-www-form-urlencoded"})
    except requests.RequestException as e:
        raise AuthError(f"token request failed: {type(e).__name__}") from None
    try:
        j = r.json()
    except ValueError:
        j = {}
    if r.status_code != 200:
        err = j.get("error", "") if isinstance(j, dict) else ""
        desc = j.get("error_description", "") if isinstance(j, dict) else ""
        # Only an explicit invalid_grant / invalid_client means the sign-in is gone (expired after
        # 6 months, revoked, or app deleted). Anything else (an empty 400, a 5xx, odd HTML)
        # is treated as temporary: keep the tokens and try again on the next poll.
        revoked = r.status_code in (400, 401) and err in ("invalid_grant", "invalid_client")
        raise AuthError(f"token: HTTP {r.status_code} {err} {desc}".strip(), revoked=revoked)
    at = j.get("access_token")
    if not at:
        raise AuthError("token: no access_token in response")
    expires_in = int(j.get("expires_in") or 3600)
    margin = 60 if expires_in > 120 else 0
    return Tokens(at, int(time.time()) + expires_in - margin, j.get("refresh_token") or None)


def exchange_code(http, client_id: str, code: str, redirect_uri: str, verifier: str) -> Tokens:
    t = _token_request(http, {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "code_verifier": verifier,
    })
    if not t.refresh_token:
        raise AuthError("token: no refresh_token returned")
    return t


def refresh(http, client_id: str, refresh_token: str) -> Tokens:
    """Refresh the access token. Spotify may rotate the refresh token: the
    returned ``refresh_token`` is the new one (or the old one if none came back)."""
    t = _token_request(http, {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
    })
    if not t.refresh_token:
        t.refresh_token = refresh_token
    return t


# ---- playback --------------------------------------------------------------
@dataclass
class Track:
    key: str
    id: Optional[str]
    title: str
    artists: List[str] = field(default_factory=list)
    album: str = ""
    duration_ms: int = 0

    @property
    def primary_artist(self) -> str:
        return self.artists[0] if self.artists else ""

    def to_json(self) -> dict:
        return {"key": self.key, "id": self.id, "title": self.title,
                "artists": self.artists, "album": self.album, "duration_ms": self.duration_ms}


@dataclass
class Playback:
    kind: str                       # "playing" | "idle" | "unauthorized" | "rate_limited" | "error"
    track: Optional[Track] = None
    progress_ms: int = 0
    is_playing: bool = False
    retry_after: int = 0
    error: str = ""


def track_from_item(item: dict) -> Optional[Track]:
    if not isinstance(item, dict) or item.get("type", "track") != "track":
        return None
    title = item.get("name") or ""
    artists = [a.get("name", "") for a in item.get("artists") or [] if isinstance(a, dict)]
    artists = [a for a in artists if a]
    album = (item.get("album") or {}).get("name", "") if isinstance(item.get("album"), dict) else ""
    dur = int(item.get("duration_ms") or 0)
    tid = item.get("id")
    # local files have no id: build a stable key from metadata
    key = tid or item.get("uri") or f"local:{title}|{','.join(artists)}|{dur}"
    return Track(key=key, id=tid, title=title, artists=artists, album=album, duration_ms=dur)


def parse_playing(status: int, body: Optional[dict], headers=None) -> Playback:
    headers = headers or {}
    if status == 204:
        return Playback("idle")
    if status == 401:
        return Playback("unauthorized", error="access token expired or revoked")
    if status == 429:
        try:
            ra = int(headers.get("Retry-After", "5"))
        except (TypeError, ValueError):
            ra = 5
        return Playback("rate_limited", retry_after=max(1, ra))
    if status != 200 or not isinstance(body, dict):
        return Playback("error", error=f"Spotify HTTP {status}")
    if body.get("currently_playing_type", "track") != "track":
        return Playback("idle")         # podcast / ad / unknown: treat as nothing playing
    track = track_from_item(body.get("item"))
    if track is None:
        return Playback("idle")
    return Playback("playing", track=track, progress_ms=int(body.get("progress_ms") or 0),
                    is_playing=bool(body.get("is_playing")))


def currently_playing(http, access_token: str) -> Playback:
    try:
        r = http.get(PLAYING_URL, timeout=TIMEOUT,
                     headers={"Authorization": "Bearer " + access_token})
    except requests.RequestException as e:
        return Playback("error", error=f"Can't reach Spotify ({type(e).__name__})")
    body = None
    if r.status_code == 200:
        try:
            body = r.json()
        except ValueError:
            return Playback("error", error="Spotify sent bad JSON")
    return parse_playing(r.status_code, body, r.headers)
