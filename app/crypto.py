"""Server key + encrypted, authenticated cookies (Fernet: AES-128-CBC + HMAC-SHA256).

The key file is the only secret on the Pi and it holds no Spotify credentials:
it only lets this server read the cookies it issued. Rotating it ("Forget all
browsers") makes every existing cookie undecryptable.
"""
from __future__ import annotations

import getpass
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken


def _restrict_windows(path: Path) -> None:
    """chmod 0600 is a no-op on Windows; limit the ACL to the current user instead.
    Best effort: the key file still works if icacls isn't available."""
    if sys.platform != "win32":
        return
    try:
        subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{getpass.getuser()}:F"],
                       capture_output=True, timeout=10, check=False,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        pass


def _write_key(path: Path, key: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, key + b"\n")
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    _restrict_windows(tmp)
    os.replace(tmp, path)


class KeyStore:
    """Loads the server key, creating it on first run, and reloads it when the
    file changes (so `python -m app forget-all` takes effect without a restart)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._fernet: Optional[Fernet] = None
        self._mtime = None
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            _write_key(self.path, Fernet.generate_key())
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        key = self.path.read_bytes().strip()
        self._fernet = Fernet(key)
        self._mtime = self.path.stat().st_mtime_ns

    def fernet(self) -> Fernet:
        with self._lock:
            try:
                m = self.path.stat().st_mtime_ns
            except FileNotFoundError:
                m = None
            if m != self._mtime:
                self._load()
            return self._fernet

    def rotate(self) -> None:
        with self._lock:
            _write_key(self.path, Fernet.generate_key())
            self._load()

    # ---- JSON helpers ----------------------------------------------------
    def seal(self, obj: dict) -> str:
        raw = json.dumps(obj, separators=(",", ":")).encode()
        return self.fernet().encrypt(raw).decode("ascii")

    def open(self, token: Optional[str], max_age: Optional[int] = None) -> Optional[dict]:
        """Decrypt + verify. Returns None for missing, tampered, foreign-key or
        expired tokens. Adds the issue time as ``_iat``."""
        if not token:
            return None
        f = self.fernet()
        try:
            raw = f.decrypt(token.encode("ascii"), ttl=max_age)
            iat = f.extract_timestamp(token.encode("ascii"))
            obj = json.loads(raw)
        except (InvalidToken, ValueError, UnicodeError, TypeError):
            return None
        if not isinstance(obj, dict):
            return None
        obj["_iat"] = iat
        return obj


def now() -> int:
    return int(time.time())
