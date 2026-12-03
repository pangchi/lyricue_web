"""Command line: ``python -m app [serve] [--demo] [--offline]``, ``genkey``, ``forget-all``."""
from __future__ import annotations

import argparse
import logging
import sys

from . import config as config_mod


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="lyricue-web", description="Synced Spotify lyrics on a Raspberry Pi")
    p.add_argument("command", nargs="?", default="serve", choices=["serve", "genkey", "forget-all"],
                   help="serve (default); genkey: create the server key if missing; "
                        "forget-all: rotate the key, invalidating every browser's cookie")
    p.add_argument("--config", help="path to config.toml (or set LYRICUE_CONFIG)")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--data-dir")
    p.add_argument("--prefix", help="serve under a sub-path, e.g. /lyricue (config: url_prefix)")
    p.add_argument("--demo", action="store_true", help="fake Spotify playback with the demo tracks")
    p.add_argument("--offline", action="store_true", help="demo without contacting LRCLIB")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # urllib3 debug logs would include request URLs (and thus OAuth codes): keep them quiet.
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    cfg = config_mod.load(a.config, host=a.host, port=a.port, data_dir=a.data_dir,
                          url_prefix=a.prefix)

    from .crypto import KeyStore
    if a.command == "genkey":
        KeyStore(cfg.key_path)
        print(f"server key ready: {cfg.key_path}")
        return 0
    if a.command == "forget-all":
        KeyStore(cfg.key_path).rotate()
        print("server key rotated: every browser must sign in again")
        return 0

    from waitress import serve
    from . import create_app
    app = create_app(cfg, demo=a.demo or a.offline, offline=a.offline)
    mode = " (demo, offline)" if a.offline else (" (demo)" if a.demo else "")
    logging.getLogger("lyricue").info("Lyricue Web %s%s on http://%s:%d%s/", config_mod.VERSION, mode,
                                      cfg.host, cfg.port, cfg.url_prefix)
    serve(app, host=cfg.host, port=cfg.port, threads=cfg.threads, ident="lyricue-web")
    return 0


if __name__ == "__main__":
    sys.exit(main())
