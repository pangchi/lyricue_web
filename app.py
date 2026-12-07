#!/usr/bin/env python3
"""Standalone entry point:  python app.py [--demo | --offline] [--port 5000] [--prefix /lyricue]

For running and testing on any machine (Windows, macOS, Linux) without install.sh
or gunicorn. It runs the same app as production on waitress, with defaults that suit
a single PC:

* listens on 127.0.0.1 only (use --host 0.0.0.0 to let phones on the LAN connect),
* keeps the server key + lyrics cache in ./data next to this file,
* opens the page in your browser once the server is up (--no-browser to skip).

Spotify sign-in is automatic in a browser on the same PC: register
http://127.0.0.1:5000/callback (or .../lyricue/callback with --prefix /lyricue).

All `python -m app` options work here too, e.g.:
    python app.py --offline              demo tracks, no Spotify account, no network
    python app.py --demo                 + 2 real songs looked up live on LRCLIB
    python app.py                        real Spotify: open http://127.0.0.1:5000/setup
    python app.py --prefix /lyricue      served at http://127.0.0.1:5000/lyricue/
    python app.py forget-all             rotate the server key (signs out every browser)

(This file and the app/ package share a name on purpose: Python prefers the package
for `import app`, and this script runs as __main__, so the two never collide.)
"""
import os
import sys

if sys.version_info < (3, 11):
    sys.exit(f"Lyricue Web needs Python 3.11 or newer (this is {sys.version.split()[0]}).")

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

try:
    import flask, waitress, cryptography, requests  # noqa: F401,E401
except ImportError as e:
    req = os.path.join(HERE, "requirements.txt")
    sys.exit(f"Missing dependency: {e.name}\n\nInstall them with:\n"
             f'    "{sys.executable}" -m pip install -r "{req}"')

import threading
import time
import urllib.request
import webbrowser

from app import config as config_mod
from app.__main__ import main


def has_opt(argv, name):
    return any(a == name or a.startswith(name + "=") for a in argv)


def opt_value(argv, name):
    for i, a in enumerate(argv):
        if a == name and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return None


def open_when_ready(url, health, timeout=20.0):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # never via a proxy
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if opener.open(health, timeout=1).status == 200:
                webbrowser.open(url)
                return
        except OSError:
            time.sleep(0.25)


def run(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    browser = "--no-browser" not in argv
    argv = [a for a in argv if a != "--no-browser"]
    if any(a in ("-h", "--help") for a in argv):
        print(__doc__)
        print("Extra option here: --no-browser   don't open the page automatically\n")
        return main(["--help"])

    uses_config = has_opt(argv, "--config") or os.environ.get("LYRICUE_CONFIG")
    # standalone defaults, unless set on the command line, in the environment or a config file
    if not (has_opt(argv, "--host") or os.environ.get("LYRICUE_HOST") or uses_config):
        argv += ["--host", "127.0.0.1"]
    if not (has_opt(argv, "--data-dir") or os.environ.get("LYRICUE_DATA_DIR") or uses_config):
        argv += ["--data-dir", os.path.join(HERE, "data")]

    command = next((a for a in argv if a in ("serve", "genkey", "forget-all")), "serve")
    if command == "serve" and browser:
        port = opt_value(argv, "--port")
        cfg = config_mod.load(opt_value(argv, "--config"), port=int(port) if port else None,
                              url_prefix=opt_value(argv, "--prefix"))
        base = f"http://127.0.0.1:{cfg.port}{cfg.url_prefix}"
        threading.Thread(target=open_when_ready, args=(base + "/", base + "/healthz"),
                         daemon=True).start()
    try:
        return main(argv)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(run())
