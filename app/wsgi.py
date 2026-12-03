"""WSGI entry point for gunicorn:  gunicorn -c gunicorn.conf.py app.wsgi:application

Configuration comes from LYRICUE_CONFIG / LYRICUE_* env vars as usual.
LYRICUE_DEMO=1 (or =offline) starts demo mode.
"""
import logging
import os

from . import config, create_app

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("urllib3").setLevel(logging.WARNING)   # would log URLs incl. OAuth codes

_demo = os.environ.get("LYRICUE_DEMO", "").strip().lower()
application = create_app(config.load(), demo=_demo in ("1", "true", "yes", "offline"),
                         offline=_demo == "offline")
