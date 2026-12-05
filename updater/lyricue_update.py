#!/usr/bin/env python3
"""Lyricue Web auto-updater (Raspberry Pi / Linux, runs as root from a systemd timer).

    lyricue-web-update check      # what would happen; exit 10 if an update is available
    lyricue-web-update run        # update if one is available (honours auto_update)
    lyricue-web-update run --force    # also when auto_update = false / commit too fresh
    lyricue-web-update status     # installed release, last check, bad versions
    lyricue-web-update rollback   # switch back to the previous release

Layout (created by install.sh):
    /opt/lyricue-web/releases/<name>/   code + its own venv + .release.json
    /opt/lyricue-web/current -> releases/<name>
    /opt/lyricue-web/{kiosk,deploy} -> current/...   (old paths keep working)
    /opt/lyricue-web/update-state.json

Where updates come from (config.toml, all optional):
    update_repo          = "pangchi/lyricue_web"
    update_channel       = "auto"   # "tag": highest vX.Y.Z tag; "branch": update_branch,
                                    # "auto": tags if the repo has any, else the branch
    update_branch        = "main"
    update_min_age_hours = 1        # branch: ignore commits younger than this (half-done uploads)
    update_keep          = 3        # releases kept on disk
    update_token_file    = ""       # GitHub token for a private repo / higher rate limit

Branches and tags are read through git's smart-HTTP endpoint (like `git ls-remote`, no API
rate limit); the REST API is only used, best effort, for commit dates.
    auto_update          = true     # false: the timer only checks and logs

A new release is only installed when its version (app/config.py VERSION, or the tag)
is higher than the installed one. It is smoke-tested on a spare port before the
switch, and rolled back automatically if the service isn't healthy afterwards.
The server key, config and lyrics cache are never touched.

Standard library only (system python3, 3.11+).
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import fcntl
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

USER_AGENT = "Lyricue-Web-Updater/1"
MAX_TARBALL = 50 * 1024 * 1024
REQUIRED_FILES = ("app/__init__.py", "app/config.py", "app/wsgi.py", "requirements.txt",
                  "gunicorn.conf.py", "lyricue-web.service")
VERSION_RE = re.compile(r'^VERSION\s*=\s*"([^"]+)"', re.M)
TAG_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
EXIT_UPDATE_AVAILABLE = 10


class UpdateError(Exception):
    pass


class ReleaseBroken(UpdateError):
    """The release itself is bad (missing files, wrong version, failed smoke test): remember
    it and don't retry it. Network/GitHub errors stay plain UpdateErrors and are retried."""


def log(msg: str) -> None:
    print(msg, flush=True)


def parse_version(v: str):
    m = TAG_RE.match((v or "").strip())
    return tuple(int(x) for x in m.groups()) if m else None


# ---- settings ---------------------------------------------------------------
@dataclass
class Settings:
    root: Path = Path("/opt/lyricue-web")
    config_path: Path = Path("/etc/lyricue-web/config.toml")
    service: str = "lyricue-web.service"
    service_user: str = "lyricue"
    repo: str = "pangchi/lyricue_web"
    channel: str = "auto"
    branch: str = "main"
    min_age_hours: float = 1.0
    keep: int = 3
    token_file: str = ""
    auto_update: bool = True
    port: int = 5000
    python: str = "/usr/bin/python3"
    git_base: str = "https://github.com"
    api_base: str = "https://api.github.com"
    raw_base: str = "https://raw.githubusercontent.com"
    codeload_base: str = "https://codeload.github.com"
    unit_dir: Path = Path("/etc/systemd/system")
    sbin_path: Path = Path("/usr/local/sbin/lyricue-web-update")

    @classmethod
    def load(cls, config_path: str | None = None, **over) -> "Settings":
        s = cls()
        if config_path:
            s.config_path = Path(config_path)
        if s.config_path.is_file():
            with open(s.config_path, "rb") as fh:
                c = tomllib.load(fh)
            mapping = {"update_repo": "repo", "update_channel": "channel", "update_branch": "branch",
                       "update_min_age_hours": "min_age_hours", "update_keep": "keep",
                       "update_token_file": "token_file", "auto_update": "auto_update", "port": "port"}
            for k, attr in mapping.items():
                if k in c:
                    setattr(s, attr, type(getattr(s, attr))(c[k]))
        for k, v in over.items():
            if v is not None:
                setattr(s, k, v)
        s.root = Path(s.root)
        if s.channel not in ("auto", "tag", "branch"):
            raise UpdateError(f"update_channel must be auto, tag or branch (got {s.channel!r})")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", s.repo):
            raise UpdateError(f"update_repo must look like owner/name (got {s.repo!r})")
        return s

    @property
    def releases(self) -> Path:
        return self.root / "releases"

    @property
    def current(self) -> Path:
        return self.root / "current"

    @property
    def state_path(self) -> Path:
        return self.root / "update-state.json"


# ---- GitHub -------------------------------------------------------------------
class GitHub:
    def __init__(self, s: Settings):
        self.s = s
        self.headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
        if s.token_file and Path(s.token_file).is_file():
            tok = Path(s.token_file).read_text().strip()
            if tok:
                self.headers["Authorization"] = "Bearer " + tok

    def _open(self, url: str, timeout: int = 30):
        req = urllib.request.Request(url, headers=self.headers)
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code == 403 and e.headers.get("X-RateLimit-Remaining") == "0":
                raise UpdateError("GitHub API rate limit reached; will retry next run") from None
            raise UpdateError(f"GitHub {e.code} for {url}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise UpdateError(f"can't reach GitHub ({e})") from None

    def json(self, path: str):
        with self._open(self.s.api_base + path) as r:
            return json.load(r)

    def refs(self) -> dict:
        """Branch and tag heads via git's smart-HTTP ref advertisement (what `git ls-remote`
        uses): no REST API, no 60/hour limit. Annotated tags are peeled to their commit."""
        url = f"{self.s.git_base}/{self.s.repo}.git/info/refs?service=git-upload-pack"
        with self._open(url) as r:
            body = r.read(5_000_000)
        refs = {}
        for sha, ref in re.findall(rb"([0-9a-f]{40}) (refs/[^\x00\n]+)", body):
            ref = ref.decode("utf-8", "replace")
            if ref.endswith("^{}"):
                refs[ref[:-3]] = sha.decode()          # peeled tag wins
            else:
                refs.setdefault(ref, sha.decode())
        if not refs:
            raise UpdateError(f"no refs found for {self.s.repo} (does the repo exist?)")
        return refs

    def commit_date(self, sha: str) -> str:
        """Best effort (REST API): '' if unavailable; the caller then uses first-seen time."""
        try:
            return self.json(f"/repos/{self.s.repo}/commits/{sha}").get("commit", {}) \
                       .get("committer", {}).get("date", "") or ""
        except (UpdateError, ValueError, AttributeError):
            return ""

    def raw(self, ref: str, path: str) -> str:
        with self._open(f"{self.s.raw_base}/{self.s.repo}/{ref}/{path}") as r:
            return r.read(1_000_000).decode("utf-8", "replace")

    def download_tarball(self, sha: str, dest: Path) -> None:
        url = f"{self.s.codeload_base}/{self.s.repo}/tar.gz/{sha}"
        with self._open(url, timeout=120) as r, open(dest, "wb") as fh:
            total = 0
            while True:
                chunk = r.read(1 << 16)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_TARBALL:
                    raise UpdateError("download larger than 50 MB; refusing")
                fh.write(chunk)


@dataclass
class Candidate:
    version: str
    sha: str
    source: str            # "tag:v0.2.6" or "branch:main"
    committed_at: str = ""

    @property
    def name(self) -> str:
        return f"{self.version}-{self.sha[:7]}"


def resolve(s: Settings, gh: GitHub) -> tuple[Candidate | None, str]:
    """Find the newest available release. Returns (candidate or None, explanation)."""
    refs = gh.refs()
    tags = []
    for ref, sha in refs.items():
        if ref.startswith("refs/tags/"):
            v = parse_version(ref[len("refs/tags/"):])
            if v:
                tags.append((v, ref[len("refs/tags/"):], sha))
    channel = s.channel
    if channel == "auto":
        channel = "tag" if tags else "branch"
    if channel == "tag":
        if not tags:
            return None, "no vX.Y.Z tags in the repo yet"
        v, name, sha = max(tags)
        return Candidate(".".join(map(str, v)), sha, f"tag:{name}"), f"newest tag {name}"
    sha = refs.get(f"refs/heads/{s.branch}")
    if not sha:
        raise UpdateError(f"branch {s.branch!r} not found in {s.repo}")
    m = VERSION_RE.search(gh.raw(sha, "app/config.py"))
    if not m or not parse_version(m.group(1)):
        raise UpdateError(f"no VERSION in app/config.py at {s.branch}@{sha[:7]}")
    return Candidate(m.group(1), sha, f"branch:{s.branch}", gh.commit_date(sha)), f"{s.branch}@{sha[:7]}"


# ---- state + releases ---------------------------------------------------------------
@dataclass
class State:
    bad: dict = field(default_factory=dict)         # release name -> reason
    seen: dict = field(default_factory=dict)        # branch sha -> first time we saw it (UTC ISO)
    previous: str = ""
    last_check: str = ""
    last_result: str = ""

    @classmethod
    def load(cls, path: Path) -> "State":
        try:
            d = json.loads(path.read_text())
            return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})
        except (OSError, ValueError, TypeError):
            return cls()

    def save(self, path: Path) -> None:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2))
        os.replace(tmp, path)


def current_release(s: Settings) -> dict:
    try:
        return json.loads((s.current / ".release.json").read_text())
    except (OSError, ValueError):
        pass
    try:   # fall back to the code itself
        m = VERSION_RE.search((s.current / "app/config.py").read_text())
        return {"name": s.current.resolve().name, "version": m.group(1) if m else "0.0.0"}
    except OSError:
        return {"name": "", "version": "0.0.0"}


def safe_extract(tar_path: Path, dest: Path) -> None:
    """Extract a GitHub tarball, dropping its top-level folder. Rejects absolute paths,
    '..', links pointing outside, devices and FIFOs."""
    dest.mkdir(parents=True)
    root = dest.resolve()
    with tarfile.open(tar_path, "r:gz") as tf:
        members = []
        for m in tf.getmembers():
            if m.name.startswith("pax_global_header") or m.type == tarfile.XGLTYPE:
                continue
            if os.path.isabs(m.name) or m.name.startswith(("\\", "~")):
                raise ReleaseBroken(f"absolute path in archive: {m.name}")
            parts = Path(m.name).parts
            if len(parts) <= 1:
                continue                                  # the top-level folder itself
            rel = Path(*parts[1:])
            if rel.is_absolute() or ".." in rel.parts:
                raise ReleaseBroken(f"unsafe path in archive: {m.name}")
            if m.isdev() or m.isfifo():
                raise ReleaseBroken(f"device/fifo in archive: {m.name}")
            target = (root / rel).resolve()
            if not str(target).startswith(str(root) + os.sep):
                raise ReleaseBroken(f"path escapes target: {m.name}")
            if m.islnk():
                raise ReleaseBroken(f"hard link in archive: {m.name}")
            if m.issym():
                if os.path.isabs(m.linkname):
                    raise ReleaseBroken(f"absolute symlink in archive: {m.name}")
                link = (target.parent / m.linkname).resolve()
                if not str(link).startswith(str(root) + os.sep):
                    raise ReleaseBroken(f"link escapes target: {m.name} -> {m.linkname}")
            if hasattr(m, "replace"):
                m = m.replace(name=str(rel), deep=False)
            else:
                m = copy.copy(m)
                m.name = str(rel)
            members.append(m)
        kw = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
        tf.extractall(dest, members=members, **kw)


def make_scripts_executable(root: Path) -> list:
    """Files uploaded through the GitHub website lose their executable bit (stored as 100644),
    so set 0755 on every regular file that starts with a shebang (#!)."""
    fixed = []
    for p in root.rglob("*"):
        if p.is_symlink() or not p.is_file() or "venv" in p.relative_to(root).parts[:1]:
            continue
        try:
            with open(p, "rb") as fh:
                if fh.read(2) != b"#!":
                    continue
        except OSError:
            continue
        os.chmod(p, 0o755)
        fixed.append(str(p.relative_to(root)))
    return sorted(fixed)


def free_port() -> int:
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        return so.getsockname()[1]


def http_version(url: str, timeout: float = 2) -> str | None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as r:
            return json.load(r).get("version")
    except (OSError, ValueError):
        return None


class Runner:
    """Runs system commands. Tests replace it."""

    def run(self, args, user: str | None = None, timeout: int = 900, cwd=None):
        if user and os.geteuid() == 0:
            args = ["runuser", "-u", user, "--"] + list(args)
        try:
            r = subprocess.run(args, cwd=cwd, timeout=timeout, capture_output=True, text=True)
        except subprocess.TimeoutExpired:
            raise UpdateError(f"{' '.join(map(str, args[:4]))}… timed out after {timeout} s") from None
        except OSError as e:
            raise UpdateError(f"can't run {args[0]}: {e}") from None
        if r.returncode != 0:
            raise UpdateError(f"{' '.join(map(str, args[:4]))}… failed ({r.returncode}): "
                              f"{(r.stderr or r.stdout).strip()[-600:]}")
        return r.stdout

    def smoke(self, release: Path, version: str, user: str | None) -> None:
        """Start the new code in offline demo mode on a spare port and check /healthz."""
        port = free_port()
        with tempfile.TemporaryDirectory(prefix="lyricue-smoke-") as data:
            if user and os.geteuid() == 0:
                shutil.chown(data, user)
            args = [str(release / "venv/bin/python"), "-m", "app", "--offline", "--host", "127.0.0.1",
                    "--port", str(port), "--data-dir", data]
            if user and os.geteuid() == 0:
                args = ["runuser", "-u", user, "--"] + args
            env = {k: v for k, v in os.environ.items() if not k.startswith("LYRICUE_")}
            p = subprocess.Popen(args, cwd=release, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            try:
                for _ in range(150):
                    if p.poll() is not None:
                        out = p.stdout.read().decode("utf-8", "replace")[-800:]
                        raise ReleaseBroken(f"new release exited during smoke test:\n{out}")
                    got = http_version(f"http://127.0.0.1:{port}/healthz", timeout=1)
                    if got is not None:
                        if got != version:
                            raise ReleaseBroken(f"smoke test reports version {got}, expected {version}")
                        return
                    time.sleep(0.2)
                raise ReleaseBroken("new release didn't answer /healthz within 30 s")
            finally:
                p.terminate()
                try:
                    p.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    p.kill()
                p.stdout.close()

    def systemctl(self, *args) -> None:
        self.run(["systemctl", *args], timeout=120)

    def healthy(self, port: int, version: str, wait_s: float = 45) -> bool:
        end = time.monotonic() + wait_s
        while time.monotonic() < end:
            if http_version(f"http://127.0.0.1:{port}/healthz") == version:
                return True
            time.sleep(1)
        return False


# ---- the update itself ----------------------------------------------------------------------
def switch_current(s: Settings, name: str) -> None:
    tmp = s.root / ".current.tmp"
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    tmp.symlink_to(Path("releases") / name)
    os.replace(tmp, s.current)                     # atomic


def install_system_files(s: Settings, release: Path, runner: Runner) -> None:
    """Refresh the systemd units and the updater itself from the new release."""
    changed = False
    for name, src in ((s.service, release / "lyricue-web.service"),
                      ("lyricue-web-update.service", release / "updater/lyricue-web-update.service"),
                      ("lyricue-web-update.timer", release / "updater/lyricue-web-update.timer")):
        dst = s.unit_dir / name
        if src.is_file() and (not dst.is_file() or dst.read_bytes() != src.read_bytes()):
            shutil.copyfile(src, dst)
            os.chmod(dst, 0o644)
            changed = True
    if changed:
        runner.systemctl("daemon-reload")
    upd = release / "updater/lyricue_update.py"
    if upd.is_file() and s.sbin_path.parent.is_dir():
        tmp = s.sbin_path.with_suffix(".tmp")
        shutil.copyfile(upd, tmp)
        os.chmod(tmp, 0o755)
        os.replace(tmp, s.sbin_path)


def cleanup(s: Settings, keep_names: set) -> list:
    rels = sorted((p for p in s.releases.iterdir() if p.is_dir() and not p.name.startswith(".")),
                  key=lambda p: p.stat().st_mtime, reverse=True)
    removed = []
    for p in rels[max(s.keep, 1):]:
        if p.name not in keep_names:
            shutil.rmtree(p, ignore_errors=True)
            removed.append(p.name)
    cur = s.current.resolve()
    for p in s.releases.iterdir():
        if p.is_dir() and p.resolve() != cur and (p.name.startswith(".staging-") or
                                                  not (p / ".release.json").is_file()):
            shutil.rmtree(p, ignore_errors=True)
    return removed


def prepare_release(s: Settings, gh: GitHub, cand: Candidate, runner: Runner) -> Path:
    """Download, verify, build and smoke-test a release in place.

    The venv is built in its final folder because venv scripts (gunicorn, pip) hard-code
    the absolute path of the venv: a staged-then-renamed venv would point nowhere.
    A release counts as complete only once .release.json is written; an incomplete
    folder left by an interrupted run is removed and rebuilt."""
    s.releases.mkdir(parents=True, exist_ok=True)
    final = s.releases / cand.name
    if (final / ".release.json").is_file():
        log(f"release {cand.name} already prepared")
        return final
    if final.resolve() == s.current.resolve():
        raise UpdateError(f"{cand.name} is the running release but has no .release.json")
    shutil.rmtree(final, ignore_errors=True)
    try:
        with tempfile.TemporaryDirectory(prefix="lyricue-dl-") as tmpd:
            tgz = Path(tmpd) / "src.tar.gz"
            log(f"downloading {s.repo}@{cand.sha[:7]}")
            gh.download_tarball(cand.sha, tgz)
            safe_extract(tgz, final)
        make_scripts_executable(final)
        missing = [f for f in REQUIRED_FILES if not (final / f).is_file()]
        if missing:
            raise ReleaseBroken(f"release is missing {', '.join(missing)}")
        m = VERSION_RE.search((final / "app/config.py").read_text())
        if not m or m.group(1) != cand.version:
            raise ReleaseBroken(f"app/config.py says {m.group(1) if m else '?'}, expected {cand.version}")
        log("creating venv + installing requirements")
        runner.run([s.python, "-m", "venv", str(final / "venv")])
        runner.run([str(final / "venv/bin/pip"), "install", "--disable-pip-version-check", "-q",
                    "-r", str(final / "requirements.txt")])
        os.chmod(final, 0o755)
        log("smoke test (offline demo on a spare port)")
        runner.smoke(final, cand.version, s.service_user)
        meta = {"name": cand.name, "version": cand.version, "sha": cand.sha, "source": cand.source,
                "committed_at": cand.committed_at,
                "installed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        tmp = final / ".release.json.tmp"
        tmp.write_text(json.dumps(meta, indent=2))
        os.replace(tmp, final / ".release.json")          # marks the release complete
        return final
    except BaseException:
        shutil.rmtree(final, ignore_errors=True)
        raise


def check(s: Settings, gh: GitHub, state: State, force: bool = False):
    """Returns (candidate or None, message)."""
    cur = current_release(s)
    cand, where = resolve(s, gh)
    if cand is None:
        return None, where
    curv, newv = parse_version(cur.get("version", "")) or (0, 0, 0), parse_version(cand.version)
    if newv <= curv:
        return None, f"up to date: installed {cur.get('version')} ({cur.get('name')}), {where} is {cand.version}"
    if cand.name in state.bad and not force:
        return None, f"{cand.name} failed before ({state.bad[cand.name]}); skipping until a newer version"
    if cand.source.startswith("branch:") and not force:
        # don't grab a commit mid-upload: wait until it's min_age old (commit date from the API,
        # or, when the API isn't reachable, since we first saw this commit)
        now = datetime.now(timezone.utc)
        first = state.seen.setdefault(cand.sha, now.isoformat(timespec="seconds"))
        state.seen = {k: v for k, v in state.seen.items() if k == cand.sha}     # keep it small
        stamp, basis = (cand.committed_at, "old") if cand.committed_at else (first, "seen here")
        try:
            age_h = (now - datetime.fromisoformat(stamp.replace("Z", "+00:00"))).total_seconds() / 3600
        except ValueError:
            age_h = 1e9
        if age_h < s.min_age_hours:
            return None, (f"{cand.version} on {where} is only {age_h * 60:.0f} min {basis}; "
                          f"waiting {s.min_age_hours:g} h in case the upload isn't finished")
    return cand, f"update available: {cur.get('version')} -> {cand.version} ({where})"


def do_update(s: Settings, gh: GitHub, runner: Runner, force: bool = False) -> int:
    state = State.load(s.state_path)
    state.last_check = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        cand, msg = check(s, gh, state, force)
        log(msg)
        if cand is None:
            state.last_result = msg
            return 0
        if not s.auto_update and not force:
            state.last_result = msg + " (auto_update = false: not installing)"
            log("auto_update = false: not installing (use: lyricue-web-update run --force)")
            return EXIT_UPDATE_AVAILABLE
        prev = current_release(s).get("name", "")
        try:
            new = prepare_release(s, gh, cand, runner)
        except ReleaseBroken as e:
            first = str(e).splitlines()[0][:200]
            state.bad[cand.name] = first
            state.last_result = f"{cand.version} rejected before switching: {first}"
            log(f"error: {e}")
            log(f"{cand.name} marked bad; it won't be retried (a newer version will be)")
            return 1
        log(f"switching current -> {new.name}")
        switch_current(s, new.name)
        try:                    # from here on, any failure means: put the old release back
            install_system_files(s, new, runner)
            runner.systemctl("restart", s.service)
            ok, why = runner.healthy(s.port, cand.version), "unhealthy after restart"
        except Exception as e:
            ok, why = False, f"{type(e).__name__}: {e}"
        if not ok:
            log(f"{new.name} failed ({why}): rolling back to {prev}")
            try:
                if prev and (s.releases / prev).is_dir():
                    switch_current(s, prev)
                    install_system_files(s, s.releases / prev, runner)
                    runner.systemctl("restart", s.service)
            except Exception as e:
                log(f"rollback restart failed too: {e} (current is {prev}; check: systemctl status {s.service})")
            state.bad[cand.name] = why[:200]
            state.last_result = f"update to {cand.version} failed ({why[:120]}); rolled back to {prev}"
            return 2
        state.previous = prev
        removed = cleanup(s, {new.name, prev})
        state.last_result = f"updated {prev or '?'} -> {new.name}" + (f"; removed {', '.join(removed)}" if removed else "")
        log(state.last_result)
        return 0
    except UpdateError as e:
        state.last_result = f"error: {e}"
        log(f"error: {e}")
        return 1
    except Exception as e:                       # never die with a traceback from the timer
        state.last_result = f"unexpected error: {type(e).__name__}: {e}"
        log(state.last_result)
        return 1
    finally:
        try:
            state.save(s.state_path)
        except OSError:
            pass


def do_rollback(s: Settings, runner: Runner) -> int:
    state = State.load(s.state_path)
    cur = current_release(s)
    prev = state.previous
    if not prev or not (s.releases / prev).is_dir():
        log("no previous release to roll back to")
        return 1
    switch_current(s, prev)
    install_system_files(s, s.releases / prev, runner)
    runner.systemctl("restart", s.service)
    state.bad[cur.get("name", "")] = "rolled back by hand"
    state.previous = cur.get("name", "")
    state.last_result = f"rolled back {cur.get('name')} -> {prev}"
    state.save(s.state_path)
    log(state.last_result)
    return 0


@contextlib.contextmanager
def locked(s: Settings):
    s.root.mkdir(parents=True, exist_ok=True)
    with open(s.root / ".update.lock", "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise UpdateError("another update is running") from None
        yield


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="lyricue-web-update", description=__doc__.split("\n\n")[0])
    p.add_argument("command", nargs="?", default="run", choices=["check", "run", "status", "rollback"])
    p.add_argument("--force", action="store_true", help="install even if auto_update = false / commit is fresh")
    p.add_argument("--config", help="config.toml (default /etc/lyricue-web/config.toml)")
    p.add_argument("--root", help="install root (default /opt/lyricue-web)")
    p.add_argument("--channel", choices=["auto", "tag", "branch"])
    a = p.parse_args(argv)
    try:
        s = Settings.load(a.config, root=Path(a.root) if a.root else None, channel=a.channel)
        if a.command == "status":
            cur = current_release(s)
            st = State.load(s.state_path)
            print(json.dumps({"installed": cur, "repo": s.repo, "channel": s.channel,
                              "auto_update": s.auto_update, "previous": st.previous,
                              "last_check": st.last_check, "last_result": st.last_result,
                              "bad": st.bad}, indent=2))
            return 0
        if a.command == "check":
            st = State.load(s.state_path)
            cand, msg = check(s, GitHub(s), st, a.force)
            log(msg)
            with contextlib.suppress(OSError):
                st.save(s.state_path)
            return EXIT_UPDATE_AVAILABLE if cand else 0
        with locked(s):
            if a.command == "rollback":
                return do_rollback(s, Runner())
            return do_update(s, GitHub(s), Runner(), a.force)
    except UpdateError as e:
        log(f"error: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
