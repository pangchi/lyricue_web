"""Auto-updater: version logic, safe extraction, and the full update/rollback flow against a
fake GitHub (local HTTP server) with a fake system runner (no systemd/pip needed)."""
import importlib.util
import io
import json
import os
import sys
import tarfile
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="updater is for the Pi (Linux)")


def load_updater():
    spec = importlib.util.spec_from_file_location("lyricue_update", ROOT / "updater/lyricue_update.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["lyricue_update"] = mod          # dataclasses look the module up here
    spec.loader.exec_module(mod)
    return mod


U = load_updater() if sys.platform != "win32" else None
REPO = "pangchi/lyricue_web"


# ---- fake GitHub ------------------------------------------------------------------
def make_tarball(version, sha, extra=None, top=None, mutate=None):
    """A GitHub-style source tarball: everything under one top-level folder."""
    top = top or f"pangchi-lyricue_web-{sha[:7]}"
    files = {f: "" for f in U.REQUIRED_FILES}
    files["app/config.py"] = f'VERSION = "{version}"\n'
    files["lyricue-web.service"] = f"[Service]\n# {version}\n"
    files["updater/lyricue_update.py"] = f"# updater {version}\n"
    files["updater/lyricue-web-update.service"] = "[Service]\n"
    files["updater/lyricue-web-update.timer"] = "[Timer]\n"
    files.update(extra or {})
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        d = tarfile.TarInfo(top)
        d.type = tarfile.DIRTYPE
        d.mode = 0o755
        tf.addfile(d)
        for name, text in files.items():
            data = text.encode()
            ti = tarfile.TarInfo(f"{top}/{name}")
            ti.size = len(data)
            ti.mode = 0o644
            if mutate:
                mutate(ti)
            tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


class FakeGitHub:
    def __init__(self):
        self.tags = []                      # [(name, sha)]
        self.branch = None                  # (sha, version, committed_at)
        self.tarballs = {}                  # sha -> bytes
        self.requests = []
        self.api_up = True                  # False: REST API answers 403 (rate limit / blocked)
        gh = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def send(self, code, body, ctype="application/json"):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                gh.requests.append(self.path)
                p = self.path
                if p == f"/git/{REPO}.git/info/refs?service=git-upload-pack":
                    lines = [b"001e# service=git-upload-pack\n0000"]
                    if gh.branch:
                        lines.append(f"{gh.branch[0]} refs/heads/main\0multi_ack\n".encode())
                    for n, sha in gh.tags:          # annotated: tag object + peeled commit
                        lines.append(f"{'e' * 40} refs/tags/{n}\n".encode())
                        lines.append(f"{sha} refs/tags/{n}^{{}}\n".encode())
                    return self.send(200, b"".join(lines) + b"0000", "application/x-git-upload-pack-advertisement")
                if p.startswith(f"/api/repos/{REPO}/commits/") and gh.branch:
                    if not gh.api_up:
                        return self.send(403, b'{"message":"rate limit"}')
                    sha, _, when = gh.branch
                    return self.send(200, json.dumps({"sha": sha, "commit": {"committer": {"date": when}}}).encode())
                if p.startswith(f"/raw/{REPO}/") and p.endswith("/app/config.py") and gh.branch:
                    return self.send(200, f'VERSION = "{gh.branch[1]}"\n'.encode(), "text/plain")
                if p.startswith(f"/codeload/{REPO}/tar.gz/"):
                    sha = p.rsplit("/", 1)[1]
                    if sha in gh.tarballs:
                        return self.send(200, gh.tarballs[sha], "application/gzip")
                return self.send(404, b'{"message":"Not Found"}')

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self):
        self.srv.shutdown()


class FakeRunner:
    def __init__(self, smoke_ok=True, healthy=lambda version: True):
        self.smoke_ok = smoke_ok
        self.healthy_fn = healthy
        self.cmds = []

    def run(self, args, user=None, timeout=0, cwd=None):
        self.cmds.append(list(map(str, args)))
        if args[1:3] == ["-m", "venv"]:
            Path(args[3], "bin").mkdir(parents=True)
        return ""

    def smoke(self, release, version, user):
        self.cmds.append(["smoke", version])
        if not self.smoke_ok:
            raise U.ReleaseBroken("new release exited during smoke test")

    def systemctl(self, *args):
        self.cmds.append(["systemctl", *args])

    def healthy(self, port, version, wait_s=45):
        return self.healthy_fn(version)


@pytest.fixture
def env(tmp_path):
    gh = FakeGitHub()
    root = tmp_path / "opt"
    (root / "releases").mkdir(parents=True)
    unit_dir = tmp_path / "units"
    unit_dir.mkdir()
    sbin = tmp_path / "sbin"
    sbin.mkdir()
    s = U.Settings.load(str(tmp_path / "none.toml"), root=root, git_base=gh.base + "/git",
                        api_base=gh.base + "/api",
                        raw_base=gh.base + "/raw", codeload_base=gh.base + "/codeload",
                        unit_dir=unit_dir, sbin_path=sbin / "lyricue-web-update", python="python3")
    yield s, gh
    gh.close()


def install_local(s, version):
    """What install.sh leaves behind: releases/<v>-local + current symlink."""
    rel = s.releases / f"{version}-local"
    (rel / "app").mkdir(parents=True)
    (rel / "app/config.py").write_text(f'VERSION = "{version}"\n')
    (rel / ".release.json").write_text(json.dumps({"name": rel.name, "version": version, "source": "local"}))
    U.switch_current(s, rel.name)
    return rel


OLD = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat().replace("+00:00", "Z")
FRESH = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
SHA1, SHA2 = "a" * 40, "b" * 40


# ---- version + resolve ---------------------------------------------------------------
def test_parse_version():
    assert U.parse_version("v0.2.10") == (0, 2, 10) > U.parse_version("0.2.9")
    assert U.parse_version("0.3.0-beta") is None and U.parse_version("") is None


def test_resolve_branch_when_no_tags(env):
    s, gh = env
    gh.branch = (SHA1, "0.2.6", OLD)
    cand, where = U.resolve(s, U.GitHub(s))
    assert (cand.version, cand.sha, cand.source) == ("0.2.6", SHA1, "branch:main")


def test_resolve_prefers_highest_tag(env):
    s, gh = env
    gh.tags = [("v0.2.9", SHA1), ("v0.2.10", SHA2), ("junk", "c" * 40), ("v1.0.0-rc1", "d" * 40)]
    gh.branch = (SHA1, "9.9.9", OLD)                 # ignored once tags exist
    cand, _ = U.resolve(s, U.GitHub(s))
    assert (cand.version, cand.sha, cand.source) == ("0.2.10", SHA2, "tag:v0.2.10")   # peeled commit
    assert not any(r.startswith("/api/") for r in gh.requests)                         # no REST API needed


def test_fresh_commit_without_api_waits_from_first_seen(env):
    """REST API down (rate limit / blocked): the age rule falls back to when we first saw the
    commit, so a fresh upload still isn't grabbed mid-way."""
    s, gh = env
    install_local(s, "0.2.5")
    gh.api_up = False
    gh.branch = (SHA1, "0.2.6", OLD)
    st = U.State()
    cand, msg = U.check(s, U.GitHub(s), st)
    assert cand is None and "seen here" in msg and SHA1 in st.seen
    st.seen[SHA1] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    assert U.check(s, U.GitHub(s), st)[0].version == "0.2.6"


def test_refs_parsing_real_format():
    """Ref advertisement as GitHub sends it (pkt-lines, capabilities after NUL)."""
    body = (b"001e# service=git-upload-pack\n0000"
            b"0155" + b"a" * 40 + b" HEAD\0multi_ack thin-pack side-band\n"
            b"003f" + b"a" * 40 + b" refs/heads/main\n"
            b"003f" + b"b" * 40 + b" refs/tags/v0.3.0\n"
            b"0042" + b"c" * 40 + b" refs/tags/v0.3.0^{}\n0000")

    class G(U.GitHub):
        def _open(self, url, timeout=30):
            return io.BytesIO(body)
    refs = G(U.Settings()).refs()
    assert refs["refs/heads/main"] == "a" * 40 and refs["refs/tags/v0.3.0"] == "c" * 40


def test_tag_channel_without_tags(env):
    s, gh = env
    gh.branch = (SHA1, "0.2.6", OLD)
    s.channel = "tag"
    cand, why = U.resolve(s, U.GitHub(s))
    assert cand is None and "no vX.Y.Z tags" in why


def test_check_up_to_date_fresh_and_bad(env):
    s, gh = env
    install_local(s, "0.2.5")
    st = U.State()
    gh.branch = (SHA1, "0.2.5", OLD)
    assert U.check(s, U.GitHub(s), st)[0] is None                    # same version
    gh.branch = (SHA1, "0.2.4", OLD)
    assert U.check(s, U.GitHub(s), st)[0] is None                    # never downgrade
    gh.branch = (SHA1, "0.2.6", FRESH)
    cand, msg = U.check(s, U.GitHub(s), st)
    assert cand is None and "waiting" in msg                         # upload may be unfinished
    assert U.check(s, U.GitHub(s), st, force=True)[0].version == "0.2.6"
    gh.branch = (SHA1, "0.2.6", OLD)
    st.bad["0.2.6-aaaaaaa"] = "unhealthy"
    cand, msg = U.check(s, U.GitHub(s), st)
    assert cand is None and "failed before" in msg


# ---- safe extraction -----------------------------------------------------------------------
def write(tmp, data):
    p = tmp / "x.tar.gz"
    p.write_bytes(data)
    return p


def test_extract_strips_top_folder(env, tmp_path):
    p = write(tmp_path, make_tarball("0.2.6", SHA1))
    U.safe_extract(p, tmp_path / "out")
    assert (tmp_path / "out/app/config.py").read_text() == 'VERSION = "0.2.6"\n'


@pytest.mark.parametrize("bad", ["../evil", "/etc/evil"])
def test_extract_rejects_bad_paths(env, tmp_path, bad):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        ti = tarfile.TarInfo(f"top/{bad}" if bad.startswith("..") else bad)
        ti.size = 1
        tf.addfile(ti, io.BytesIO(b"x"))
    with pytest.raises(U.UpdateError):
        U.safe_extract(write(tmp_path, buf.getvalue()), tmp_path / "out")


@pytest.mark.parametrize("kind", ["sym-out", "sym-abs", "hard"])
def test_extract_rejects_bad_links(env, tmp_path, kind):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        ti = tarfile.TarInfo("top/link")
        ti.type = tarfile.LNKTYPE if kind == "hard" else tarfile.SYMTYPE
        ti.linkname = {"sym-out": "../../etc/passwd", "sym-abs": "/etc/passwd", "hard": "top/x"}[kind]
        tf.addfile(ti)
    with pytest.raises(U.UpdateError):
        U.safe_extract(write(tmp_path, buf.getvalue()), tmp_path / "out")


# ---- full flow -----------------------------------------------------------------------------
def test_update_installs_switches_and_restarts(env):
    s, gh = env
    old = install_local(s, "0.2.5")
    gh.branch = (SHA1, "0.2.6", OLD)
    gh.tarballs[SHA1] = make_tarball("0.2.6", SHA1)
    r = FakeRunner()
    assert U.do_update(s, U.GitHub(s), r) == 0
    cur = s.current.resolve()
    assert cur.name == "0.2.6-aaaaaaa" and cur.parent == s.releases.resolve()
    meta = json.loads((cur / ".release.json").read_text())
    assert meta["version"] == "0.2.6" and meta["sha"] == SHA1 and meta["source"] == "branch:main"
    assert ["smoke", "0.2.6"] in r.cmds                                  # tested before switching
    assert ["systemctl", "restart", "lyricue-web.service"] in r.cmds
    assert ["systemctl", "daemon-reload"] in r.cmds                       # units refreshed
    assert (s.unit_dir / "lyricue-web.service").read_text().endswith("# 0.2.6\n")
    assert s.sbin_path.read_text() == "# updater 0.2.6\n"                   # updater updated itself
    assert old.is_dir()                                                     # previous kept for rollback
    st = U.State.load(s.state_path)
    assert st.previous == "0.2.5-local" and "updated" in st.last_result
    assert not list(s.releases.glob(".staging-*"))
    # second run: nothing to do
    assert U.do_update(s, U.GitHub(s), FakeRunner()) == 0
    assert "up to date" in U.State.load(s.state_path).last_result


def test_unhealthy_after_restart_rolls_back(env):
    s, gh = env
    install_local(s, "0.2.5")
    gh.branch = (SHA1, "0.2.6", OLD)
    gh.tarballs[SHA1] = make_tarball("0.2.6", SHA1)
    r = FakeRunner(healthy=lambda v: False)
    assert U.do_update(s, U.GitHub(s), r) == 2
    assert s.current.resolve().name == "0.2.5-local"
    assert r.cmds.count(["systemctl", "restart", "lyricue-web.service"]) == 2
    st = U.State.load(s.state_path)
    assert "0.2.6-aaaaaaa" in st.bad and "rolled back" in st.last_result
    assert U.do_update(s, U.GitHub(s), FakeRunner()) == 0                 # bad version skipped
    assert s.current.resolve().name == "0.2.5-local"


def test_smoke_failure_never_switches(env):
    s, gh = env
    install_local(s, "0.2.5")
    gh.branch = (SHA1, "0.2.6", OLD)
    gh.tarballs[SHA1] = make_tarball("0.2.6", SHA1)
    r = FakeRunner(smoke_ok=False)
    assert U.do_update(s, U.GitHub(s), r) == 1
    assert s.current.resolve().name == "0.2.5-local"
    assert not any(c[0] == "systemctl" for c in r.cmds)
    assert not list(s.releases.glob(".staging-*")) and not (s.releases / "0.2.6-aaaaaaa").exists()
    st = U.State.load(s.state_path)
    assert "0.2.6-aaaaaaa" in st.bad and "rejected before switching" in st.last_result
    r2 = FakeRunner()
    assert U.do_update(s, U.GitHub(s), r2) == 0 and r2.cmds == []          # not rebuilt every night


def test_version_mismatch_and_missing_files_rejected(env):
    s, gh = env
    install_local(s, "0.2.5")
    gh.branch = (SHA1, "0.2.6", OLD)
    gh.tarballs[SHA1] = make_tarball("0.2.7", SHA1)                       # tarball disagrees
    assert U.do_update(s, U.GitHub(s), FakeRunner()) == 1
    assert "expected 0.2.6" in U.State.load(s.state_path).last_result
    assert "0.2.6-aaaaaaa" in U.State.load(s.state_path).bad          # remembered as broken
    # a newer upload that drops a required file
    gh.branch = (SHA2, "0.2.7", OLD)
    data = make_tarball("0.2.7", SHA2)
    buf = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(data)) as src, tarfile.open(fileobj=buf, mode="w:gz") as dst:
        for m in src.getmembers():
            if not m.name.endswith("app/wsgi.py"):
                dst.addfile(m, src.extractfile(m) if m.isfile() else None)
    gh.tarballs[SHA2] = buf.getvalue()
    assert U.do_update(s, U.GitHub(s), FakeRunner()) == 1
    assert "missing app/wsgi.py" in U.State.load(s.state_path).last_result
    assert s.current.resolve().name == "0.2.5-local"


def test_auto_update_off_only_reports(env):
    s, gh = env
    s.auto_update = False
    install_local(s, "0.2.5")
    gh.branch = (SHA1, "0.2.6", OLD)
    gh.tarballs[SHA1] = make_tarball("0.2.6", SHA1)
    r = FakeRunner()
    assert U.do_update(s, U.GitHub(s), r) == U.EXIT_UPDATE_AVAILABLE
    assert r.cmds == [] and s.current.resolve().name == "0.2.5-local"
    assert U.do_update(s, U.GitHub(s), r, force=True) == 0
    assert s.current.resolve().name == "0.2.6-aaaaaaa"


def test_tag_release_and_cleanup_keeps_n(env):
    s, gh = env
    s.keep = 2
    install_local(s, "0.2.5")
    for v, sha in (("0.2.6", SHA1), ("0.2.7", SHA2), ("0.2.8", "c" * 40)):
        gh.tags.append((f"v{v}", sha))
        gh.tarballs[sha] = make_tarball(v, sha)
        assert U.do_update(s, U.GitHub(s), FakeRunner()) == 0
    names = sorted(p.name for p in s.releases.iterdir() if not p.name.startswith("."))
    assert s.current.resolve().name == "0.2.8-ccccccc"
    assert "0.2.7-bbbbbbb" in names and len(names) == 2                      # current + previous


def test_manual_rollback(env):
    s, gh = env
    install_local(s, "0.2.5")
    gh.branch = (SHA1, "0.2.6", OLD)
    gh.tarballs[SHA1] = make_tarball("0.2.6", SHA1)
    U.do_update(s, U.GitHub(s), FakeRunner())
    r = FakeRunner()
    assert U.do_rollback(s, r) == 0
    assert s.current.resolve().name == "0.2.5-local"
    assert ["systemctl", "restart", "lyricue-web.service"] in r.cmds
    assert "0.2.6-aaaaaaa" in U.State.load(s.state_path).bad                 # not re-installed tonight


def test_github_unreachable_is_an_error_not_a_crash(env):
    s, gh = env
    install_local(s, "0.2.5")
    s.git_base = s.api_base = "http://127.0.0.1:9"                            # nothing listens
    assert U.do_update(s, U.GitHub(s), FakeRunner()) == 1
    st = U.State.load(s.state_path)
    assert "can't reach GitHub" in st.last_result and st.bad == {}            # retried next run


def test_download_failure_is_retried_not_marked_bad(env):
    s, gh = env
    install_local(s, "0.2.5")
    gh.branch = (SHA1, "0.2.6", OLD)                                          # but no tarball: 404
    assert U.do_update(s, U.GitHub(s), FakeRunner()) == 1
    assert U.State.load(s.state_path).bad == {}
    gh.tarballs[SHA1] = make_tarball("0.2.6", SHA1)
    assert U.do_update(s, U.GitHub(s), FakeRunner()) == 0


def test_lock_prevents_concurrent_runs(env):
    s, _ = env
    with U.locked(s):
        with pytest.raises(U.UpdateError, match="another update"):
            with U.locked(s):
                pass


def test_settings_from_config(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text('update_repo = "me/fork"\nupdate_channel = "tag"\nauto_update = false\n'
                   'update_keep = 5\nport = 5050\n')
    s = U.Settings.load(str(cfg))
    assert (s.repo, s.channel, s.auto_update, s.keep, s.port) == ("me/fork", "tag", False, 5, 5050)
    cfg.write_text('update_repo = "not a repo"\n')
    with pytest.raises(U.UpdateError):
        U.Settings.load(str(cfg))


def test_interrupted_release_is_rebuilt_in_place(env):
    """A folder without .release.json (power cut mid-update) is discarded and rebuilt, and the
    venv is created at its final path (venv scripts hard-code it; never build-then-rename)."""
    s, gh = env
    install_local(s, "0.2.5")
    gh.branch = (SHA1, "0.2.6", OLD)
    gh.tarballs[SHA1] = make_tarball("0.2.6", SHA1)
    junk = s.releases / "0.2.6-aaaaaaa"
    (junk / "half").mkdir(parents=True)
    r = FakeRunner()
    assert U.do_update(s, U.GitHub(s), r) == 0
    assert not (junk / "half").exists() and (junk / ".release.json").is_file()
    venv_cmd = next(c for c in r.cmds if c[1:3] == ["-m", "venv"])
    assert venv_cmd[3] == str(junk / "venv")                     # final path, not a staging dir


def test_failure_during_restart_rolls_back(env):
    """systemctl hanging or failing after the switch must not leave the new release live."""
    s, gh = env
    install_local(s, "0.2.5")
    gh.branch = (SHA1, "0.2.6", OLD)
    gh.tarballs[SHA1] = make_tarball("0.2.6", SHA1)

    class Hangs(FakeRunner):
        def systemctl(self, *args):
            super().systemctl(*args)
            if args[:1] == ("restart",) and s.current.resolve().name.startswith("0.2.6"):
                raise U.UpdateError("systemctl restart… timed out after 120 s")
    r = Hangs()
    assert U.do_update(s, U.GitHub(s), r) == 2
    assert s.current.resolve().name == "0.2.5-local"
    st = U.State.load(s.state_path)
    assert "timed out" in st.bad["0.2.6-aaaaaaa"] and "rolled back" in st.last_result


def test_runner_turns_timeouts_into_update_errors():
    with pytest.raises(U.UpdateError, match="timed out"):
        U.Runner().run([sys.executable, "-c", "import time; time.sleep(5)"], timeout=1)
    with pytest.raises(U.UpdateError, match="can't run"):
        U.Runner().run(["/nonexistent/binary"])


def test_unexpected_exception_is_recorded_not_raised(env, monkeypatch):
    s, gh = env
    install_local(s, "0.2.5")
    monkeypatch.setattr(U, "resolve", lambda *a: (_ for _ in ()).throw(KeyError("sha")))
    assert U.do_update(s, U.GitHub(s), FakeRunner()) == 1
    assert "unexpected error: KeyError" in U.State.load(s.state_path).last_result


def test_scripts_made_executable_after_web_upload(env):
    """GitHub web uploads store everything as 100644: the updater restores 0755 on scripts
    with a shebang (the kiosk autostart and install.sh need it), and leaves other files alone."""
    s, gh = env
    install_local(s, "0.2.5")
    gh.branch = (SHA1, "0.2.6", OLD)
    gh.tarballs[SHA1] = make_tarball("0.2.6", SHA1, extra={
        "install.sh": "#!/usr/bin/env bash\necho hi\n",
        "kiosk/lyricue-kiosk.sh": "#!/bin/sh\nexit 0\n",
        "README.md": "# not a script\n",
    })
    assert U.do_update(s, U.GitHub(s), FakeRunner()) == 0
    rel = s.current.resolve()
    mode = lambda f: (rel / f).stat().st_mode & 0o777
    assert mode("install.sh") == 0o755 and mode("kiosk/lyricue-kiosk.sh") == 0o755
    assert mode("README.md") == 0o644 and mode("app/config.py") == 0o644
