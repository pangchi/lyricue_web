"""Configuration: defaults < config.toml < LYRICUE_* environment variables.

No credentials ever live here. Spotify client IDs and tokens are stored only
in each browser's encrypted cookie.
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, fields
from pathlib import Path

VERSION = "0.2.13"
PROJECT_URL = "https://github.com/pangchi/lyricue_web"   # app/static/github-qr.svg encodes this


@dataclass
class Config:
    host: str = "0.0.0.0"
    port: int = 5000
    poll_playing_ms: int = 3000        # browser poll interval while playing
    poll_idle_ms: int = 10000          # ...while paused / nothing playing
    coalesce_ms: int = 2000            # reuse a browser's Spotify result this long (0 = off)
    offset_ms: int = 250               # default lyric offset (+ shows lines earlier)
    idle_dim_minutes: int = 5          # 0 disables idle dimming
    browse_resume_s: int = 6           # after swiping through lyrics, return to live after this
    plain_pace_s: int = 0              # unsynced lyrics: seconds per line (0 = fit to song length)
    cache_size: int = 500              # lyrics kept in memory (and in SQLite)
    cache_db: str = "lyrics-cache.sqlite3"   # relative to data_dir; "" disables
    data_dir: str = "data"             # server key + lyrics cache
    public_url: str = ""               # e.g. https://example.com/lyricue (optional HTTPS)
    url_prefix: str = ""               # e.g. /lyricue when served under a sub-path
    trust_proxy: bool = False          # honour X-Forwarded-* from a local reverse proxy
    admin_from_lan: bool = False       # allow "Forget all browsers" from non-loopback clients
    lrclib_base: str = "https://lrclib.net/api"
    user_agent: str = f"Lyricue-Web/{VERSION} (self-hosted Raspberry Pi lyrics display)"
    threads: int = 8                   # waitress worker threads

    @property
    def data_path(self) -> Path:
        return Path(self.data_dir).expanduser()

    @property
    def key_path(self) -> Path:
        return self.data_path / "server.key"

    @property
    def cache_db_path(self) -> Path | None:
        if not self.cache_db:
            return None
        p = Path(self.cache_db).expanduser()
        return p if p.is_absolute() else self.data_path / p

    @property
    def loopback_redirect_uri(self) -> str:
        return f"http://127.0.0.1:{self.port}/callback"

    @property
    def public_redirect_uri(self) -> str:
        return self.public_url.rstrip("/") + "/callback" if self.public_url else ""


def normalise_prefix(p: str) -> str:
    p = (p or "").strip().strip("/")
    return "/" + p if p else ""


def _coerce(value, typ):
    if typ is bool or typ == "bool":
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes", "on")
    if typ is int or typ == "int":
        return int(value)
    return str(value)


def load(path: str | None = None, **overrides) -> Config:
    cfg = Config()
    types = {f.name: f.type for f in fields(Config)}
    path = path or os.environ.get("LYRICUE_CONFIG")
    if path and Path(path).is_file():
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
        for k, v in data.items():
            if k in types:
                setattr(cfg, k, _coerce(v, types[k]))
    for name, typ in types.items():
        env = os.environ.get("LYRICUE_" + name.upper())
        if env is not None:
            setattr(cfg, name, _coerce(env, typ))
    for k, v in overrides.items():
        if v is not None and k in types:
            setattr(cfg, k, v)
    cfg.url_prefix = normalise_prefix(cfg.url_prefix)
    return cfg
