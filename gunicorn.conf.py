# gunicorn settings for Lyricue Web:  gunicorn -c gunicorn.conf.py app.wsgi:application
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from app import config as _config  # noqa: E402

_cfg = _config.load()               # same config.toml / LYRICUE_* env as the app

# ONE worker process, several threads. Token-refresh coordination, Spotify rate-limit
# backoff and the "tracks seen" list for /api/lyrics live in process memory, so more
# than one worker would split them. A Pi serves a handful of browsers easily this way.
workers = 1
worker_class = "gthread"
threads = _cfg.threads
preload_app = False                     # create the app (and its lookup thread pool) in the worker

# host/port from config.toml. Behind nginx/Caddy only: host = "127.0.0.1".
# host = "0.0.0.0" also keeps http://<pi>.local:5000/ working on the LAN.
bind = f"{_cfg.host}:{_cfg.port}"

# Trust X-Forwarded-* only from the local proxy
forwarded_allow_ips = "127.0.0.1,::1"

# Long-lived polls are short requests; keep defaults modest for a Pi
timeout = 30
graceful_timeout = 10
keepalive = 5

# No access log: /callback?code=... would otherwise be written to disk.
accesslog = None
errorlog = "-"
loglevel = "info"
proc_name = "lyricue-web"
