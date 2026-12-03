"""Start the real server (waitress, `python -m app --offline`) in a subprocess and talk to it
over HTTP. Runs on Linux and Windows; it's the closest thing to double-clicking run.bat."""
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]
H = {"X-Lyricue": "1", "Content-Type": "application/json"}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def server(tmp_path):
    procs = []

    def start(prefix=""):
        port = free_port()
        env = dict(os.environ, LYRICUE_URL_PREFIX=prefix, PYTHONIOENCODING="utf-8")
        env.pop("LYRICUE_CONFIG", None)
        p = subprocess.Popen(
            [sys.executable, "-m", "app", "--offline", "--host", "127.0.0.1", "--port", str(port),
             "--data-dir", str(tmp_path / f"data{port}")],
            cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        procs.append(p)
        s = requests.Session()
        s.trust_env = False                       # never send localhost traffic through a proxy
        base = f"http://127.0.0.1:{port}{prefix}"
        for _ in range(150):
            if p.poll() is not None:
                raise RuntimeError("server exited:\n" + p.stdout.read().decode("utf-8", "replace"))
            try:
                if s.get(base + "/healthz", timeout=1).ok:
                    return s, base
            except requests.ConnectionError:
                time.sleep(0.1)
        raise RuntimeError("server didn't start within 15 s")

    yield start
    for p in procs:
        p.terminate()
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()
        p.stdout.close()


def wait_lyrics(s, base, key):
    for _ in range(100):
        j = s.get(base + "/api/lyrics", params={"key": key}, timeout=5).json()
        if j["kind"] != "loading":
            return j
        time.sleep(0.05)
    raise AssertionError("lyrics stayed in 'loading'")


def test_server_end_to_end(server):
    s, base = server()
    assert s.get(base + "/healthz").json()["demo"] is True
    page = s.get(base + "/").text
    assert "lyrics.js" in page and 'data-base=""' in page
    assert "Lyricue setup" in s.get(base + "/setup").text
    assert s.get(base + "/static/style.css").status_code == 200

    st = s.get(base + "/api/state").json()
    assert st["status"] == "playing" and st["track"]["title"] == "Paper Lanterns"
    assert wait_lyrics(s, base, st["lyrics"]["key"])["kind"] == "synced"

    # CJK demo track survives JSON + UTF-8 on every platform
    assert s.post(base + "/api/demo/track", json={"value": 1}, headers=H).ok
    st = s.get(base + "/api/state").json()
    assert st["track"]["title"] == "月光小路"
    lines = wait_lyrics(s, base, st["lyrics"]["key"])["lines"]
    assert lines and all(isinstance(t, str) and t for _, t in lines)

    # CSRF guard holds on the real server too
    assert s.post(base + "/api/demo/next").status_code == 403

    # cookies: client ID saved encrypted, then cleared
    r = s.post(base + "/api/client-id", json={"client_id": "0123456789abcdef0123456789abcdef"}, headers=H)
    assert r.ok and "HttpOnly" in r.headers["Set-Cookie"]
    assert s.post(base + "/api/clear", headers=H).ok
    assert not s.cookies.get("lyricue_s")


def test_server_under_prefix(server):
    s, base = server("/lyricue")
    assert base.endswith("/lyricue")
    assert 'data-base="/lyricue"' in s.get(base + "/").text
    assert s.get(base + "/api/state").json()["status"] == "playing"
    r = s.post(base + "/api/client-id", json={"client_id": "0123456789abcdef0123456789abcdef"}, headers=H)
    assert "Path=/lyricue/" in r.headers["Set-Cookie"]


def test_cli_forget_all(tmp_path):
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    run = lambda *a: subprocess.run([sys.executable, "-m", "app", *a, "--data-dir", str(tmp_path)],
                                    cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert run("genkey").returncode == 0
    key1 = (tmp_path / "server.key").read_bytes()
    r = run("forget-all")
    assert r.returncode == 0 and "rotated" in r.stdout
    assert (tmp_path / "server.key").read_bytes() != key1


def test_standalone_app_py(tmp_path):
    """`python app.py` from another folder: 127.0.0.1 only, data/ next to app.py unless given."""
    port = free_port()
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    for k in ("LYRICUE_CONFIG", "LYRICUE_HOST", "LYRICUE_DATA_DIR", "LYRICUE_URL_PREFIX"):
        env.pop(k, None)
    p = subprocess.Popen([sys.executable, str(ROOT / "app.py"), "--offline", "--no-browser",
                          "--port", str(port), "--prefix", "/lyricue", "--data-dir", str(tmp_path)],
                         cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        s = requests.Session()
        s.trust_env = False
        base = f"http://127.0.0.1:{port}/lyricue"
        for _ in range(150):
            assert p.poll() is None, p.stdout.read().decode("utf-8", "replace")
            try:
                if s.get(base + "/healthz", timeout=1).ok:
                    break
            except requests.ConnectionError:
                time.sleep(0.1)
        assert s.get(base + "/api/state").json()["status"] == "playing"
        assert (tmp_path / "server.key").exists()
    finally:
        p.terminate()
        p.wait(timeout=10)
        p.stdout.close()


def test_app_py_defaults_and_browser(monkeypatch, tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("lyricue_standalone", ROOT / "app.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for k in ("LYRICUE_CONFIG", "LYRICUE_HOST", "LYRICUE_DATA_DIR"):
        monkeypatch.delenv(k, raising=False)
    seen = {}
    monkeypatch.setattr(mod, "main", lambda argv: seen.setdefault("argv", argv) and 0)
    monkeypatch.setattr(mod.threading, "Thread",
                        lambda target, args, daemon: type("T", (), {"start": lambda self: seen.update(open=args)})())
    mod.run(["--offline", "--port", "5123", "--prefix", "lyricue"])
    a = seen["argv"]
    assert a[a.index("--host") + 1] == "127.0.0.1"
    assert a[a.index("--data-dir") + 1] == str(ROOT / "data")
    assert seen["open"] == ("http://127.0.0.1:5123/lyricue/", "http://127.0.0.1:5123/lyricue/healthz")
    # explicit options and --no-browser are respected
    seen.clear()
    mod.run(["--host", "0.0.0.0", "--data-dir", str(tmp_path), "--no-browser"])
    a = seen["argv"]
    assert a.count("--host") == 1 and "0.0.0.0" in a and a.count("--data-dir") == 1
    assert "open" not in seen and "--no-browser" not in a
