"""Lyricue Web: synced Spotify lyrics served from a Raspberry Pi.

The Pi stores no Spotify credentials. Each browser keeps its own client ID and
tokens in an encrypted, HttpOnly cookie; this server only holds the key that
lets it read those cookies.
"""
from __future__ import annotations

import hmac
import ipaddress
import logging
import re
import time
from urllib.parse import parse_qs, urlparse

import requests
from flask import (Flask, abort, jsonify, make_response, redirect, render_template, request,
                   url_for)

from . import config as config_mod
from . import lyrics as lyr
from . import spotify
from .crypto import KeyStore
from .demo import DemoPlayer, demo_by_id, demo_fetcher
from .session import (AUTH_COOKIE, AUTH_MAX_AGE, SESSION_COOKIE, SESSION_MAX_AGE, SIGNIN_LIFETIME_S,
                      PlaybackCache, RotationJournal, Session, TokenBroker, load_session, seal_session)

log = logging.getLogger("lyricue")
CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9]{20,64}$")


def _is_loopback(addr: str | None) -> bool:
    try:
        return ipaddress.ip_address((addr or "").split("%")[0]).is_loopback
    except ValueError:
        return False


def _mask(cid: str) -> str:
    return cid[:4] + "…" + cid[-4:] if len(cid) > 10 else cid


class PrefixMiddleware:
    """Serve the app under ``prefix`` (e.g. /lyricue).

    Works whether the reverse proxy passes the full path (/lyricue/api/state),
    strips it and sends X-Forwarded-Prefix (handled by ProxyFix first), or the
    request comes straight to gunicorn/waitress without the prefix (e.g. the
    kiosk on http://127.0.0.1:5000/), which is then served at the root.
    """

    def __init__(self, wsgi_app, prefix: str):
        self.app = wsgi_app
        self.prefix = prefix

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "")
        p = self.prefix
        if path == p or path.startswith(p + "/"):
            environ["PATH_INFO"] = path[len(p):] or "/"
            script = environ.get("SCRIPT_NAME", "").rstrip("/")
            if not script.endswith(p):
                environ["SCRIPT_NAME"] = script + p
        return self.app(environ, start_response)


FORWARD_HEADERS = ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Real-IP", "Forwarded")


def create_app(cfg: config_mod.Config | None = None, demo: bool = False, offline: bool = False,
               http=None, lrclib_http=None) -> Flask:
    cfg = cfg or config_mod.load()
    app = Flask(__name__)
    app.config["LYRICUE"] = cfg
    app.config["JSON_AS_ASCII"] = False
    app.json.ensure_ascii = False

    cfg.url_prefix = config_mod.normalise_prefix(cfg.url_prefix)
    if cfg.url_prefix:
        app.wsgi_app = PrefixMiddleware(app.wsgi_app, cfg.url_prefix)
    if cfg.trust_proxy:
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

    keys = KeyStore(cfg.key_path)
    http = http or requests.Session()
    journal = RotationJournal(cfg.data_path / "token-journal.json")
    broker = TokenBroker(http, journal)
    playback_cache = PlaybackCache(cfg.coalesce_ms / 1000)
    lrclib = lyr.LrclibClient(cfg.lrclib_base, cfg.user_agent, http=lrclib_http)
    fetcher = demo_fetcher(lrclib.fetch, offline) if demo else lrclib.fetch
    by_id = demo_by_id(lrclib.get_by_id, offline) if demo else lrclib.get_by_id
    cache = lyr.LyricsCache(cfg.cache_size, cfg.cache_db_path)
    lyrics = lyr.LyricsService(fetcher, cache, by_id=by_id)
    player = DemoPlayer(offline=offline) if demo else None
    backoff: dict = {}                       # client_id -> unix time until which we don't poll

    app.extensions["lyricue"] = dict(keys=keys, broker=broker, lyrics=lyrics, cache=cache,
                                     player=player, backoff=backoff, playback=playback_cache,
                                     journal=journal)

    # ---- helpers -----------------------------------------------------------
    def get_session() -> Session:
        return load_session(keys, request.cookies.get(SESSION_COOKIE))

    def cookie_path() -> str:
        # scope cookies to /lyricue so other apps on the same host never see them
        return (request.script_root or "") + "/"

    def cookie_kw(max_age: int) -> dict:
        return dict(max_age=max_age, httponly=True, samesite="Lax", secure=request.is_secure,
                    path=cookie_path())

    def drop_cookie(resp, name):
        resp.delete_cookie(name, path=cookie_path(), httponly=True, samesite="Lax",
                           secure=request.is_secure)

    def save_session(resp, s: Session):
        if s.client_id or s.refresh_token:
            resp.set_cookie(SESSION_COOKIE, seal_session(keys, s), **cookie_kw(SESSION_MAX_AGE))
        else:
            drop_cookie(resp, SESSION_COOKIE)
        return resp

    def clear_cookies(resp):
        for name in (SESSION_COOKIE, AUTH_COOKIE):
            drop_cookie(resp, name)
        return resp

    def same_origin() -> bool:
        """CSRF guard for state-changing requests: Origin/Referer must match this host."""
        src = request.headers.get("Origin") or request.headers.get("Referer")
        if not src:
            return True                   # non-browser client; cookies still SameSite=Lax
        u = urlparse(src)
        return f"{u.scheme}://{u.netloc}" == request.host_url.rstrip("/")

    def require_api_post():
        if request.headers.get("X-Lyricue") != "1" or not same_origin():
            abort(403)

    def request_host() -> str:
        return (request.host or "").rsplit(":", 1)[0].strip("[]").lower()

    def proxied() -> bool:
        """True if the request came through a reverse proxy (any forwarding header).
        ProxyFix reads these headers but leaves them in place, so this works either way."""
        return any(request.headers.get(h) for h in FORWARD_HEADERS)

    def direct_local() -> bool:
        """Browser on the Pi itself talking straight to gunicorn/waitress (the kiosk)."""
        return request_host() == "127.0.0.1" and not proxied()

    def loopback_uri() -> str:
        # include the prefix the browser is using, so the callback lands under the
        # same cookie path (/lyricue/) as the sign-in cookie
        return f"http://127.0.0.1:{cfg.port}{request.script_root or ''}/callback"

    def redirect_mode() -> tuple[str, str]:
        """(mode, redirect_uri). mode: 'auto' (loopback), 'https' (public_url) or 'paste'."""
        if direct_local():
            return "auto", loopback_uri()
        if cfg.public_url:
            pu = urlparse(cfg.public_url)
            here = request.host_url.rstrip("/").lower() + (request.script_root or "")
            if f"{pu.scheme}://{pu.netloc}{pu.path.rstrip('/')}".lower() == here.lower():
                return "https", cfg.public_redirect_uri
        return "paste", loopback_uri()

    def admin_allowed() -> bool:
        # Behind a reverse proxy every request arrives from 127.0.0.1, so a proxied
        # request never counts as "on the Pi" (unless admin_from_lan is set).
        return cfg.admin_from_lan or (_is_loopback(request.remote_addr) and not proxied())

    def finish_sign_in(code: str, state: str):
        """Verify state + PKCE verifier from the auth cookie and exchange the code.
        Returns (Session|None, error message)."""
        pending = keys.open(request.cookies.get(AUTH_COOKIE), max_age=AUTH_MAX_AGE)
        if not pending:
            return None, ("This sign-in wasn't started in this browser, or it took longer than "
                          "10 minutes. Start again from Setup in the same browser.")
        if not state or not hmac.compare_digest(str(pending.get("state", "")), state):
            return None, "Sign-in state didn't match (possible CSRF). Please start again."
        try:
            t = spotify.exchange_code(http, pending["cid"], code, pending["ru"], pending["ver"])
        except spotify.AuthError as e:
            log.warning("code exchange failed: %s", e)
            return None, f"Spotify refused the sign-in ({e}). Check the client ID and redirect URI."
        s = get_session()
        s.client_id = pending["cid"]
        s.set_tokens(t)
        s.signed_in_at = int(time.time())
        return s, ""

    @app.after_request
    def headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        if request.path.startswith("/api/") or request.path in ("/callback", "/setup", "/logout"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    def page_ctx(**kw):
        return dict(version=config_mod.VERSION, project_url=config_mod.PROJECT_URL, demo=demo, cfg=cfg, **kw)

    # ---- pages -------------------------------------------------------------
    @app.get("/")
    def index():
        return render_template("index.html", **page_ctx(kiosk=request.args.get("kiosk") == "1"))

    @app.get("/setup")
    def setup():
        if request_host() == "localhost" and not proxied():   # cookies + callback share 127.0.0.1
            return redirect(request.url.replace("://localhost", "://127.0.0.1", 1))
        s = get_session()
        mode, ru = redirect_mode()
        uris = [loopback_uri()] + ([cfg.public_redirect_uri] if cfg.public_url else [])
        resp = make_response(render_template(
            "setup.html", **page_ctx(
                signed_in=s.signed_in, has_client=bool(s.client_id), client_masked=_mask(s.client_id),
                signin_days_left=s.signin_days_left(),
                signin_until=(time.strftime("%d %b %Y", time.localtime(s.signed_in_at + SIGNIN_LIFETIME_S))
                              if s.signed_in and s.signed_in_at else ""),
                mode=mode, redirect_uri=ru, redirect_uris=uris, admin=admin_allowed(),
                message=request.args.get("msg", "")[:200], ok=request.args.get("ok") == "1",
                default_offset=cfg.offset_ms)))
        return resp

    @app.get("/login")
    def login():
        s = get_session()
        if not s.client_id:
            return redirect(url_for("setup", msg="Enter your Spotify client ID first."))
        if request_host() == "localhost" and not proxied():
            return redirect(request.url.replace("://localhost", "://127.0.0.1", 1))
        mode, ru = redirect_mode()
        state, verifier = spotify.make_state(), spotify.make_verifier()
        resp = redirect(spotify.authorize_url(s.client_id, ru, state, verifier))
        resp.set_cookie(AUTH_COOKIE, keys.seal({"v": 1, "state": state, "ver": verifier,
                                                "cid": s.client_id, "ru": ru}),
                        **cookie_kw(AUTH_MAX_AGE))
        return resp

    @app.get("/callback")
    def callback():
        if request.args.get("error"):
            resp = redirect(url_for("setup", msg="Spotify sign-in was cancelled: "
                                    + request.args.get("error", "")[:60]))
            drop_cookie(resp, AUTH_COOKIE)
            return resp
        code, state = request.args.get("code", ""), request.args.get("state", "")
        if not code:
            return redirect(url_for("setup"))
        if not keys.open(request.cookies.get(AUTH_COOKIE), max_age=AUTH_MAX_AGE):
            # e.g. sign-in started on pi.local:5000 in a browser on the Pi itself:
            # the redirect landed on 127.0.0.1, a different cookie jar. Ask for a paste.
            return render_template("orphan.html", **page_ctx()), 400
        s, err = finish_sign_in(code, state)
        resp = redirect(url_for("setup", ok="1") if s else url_for("setup", msg=err))
        drop_cookie(resp, AUTH_COOKIE)
        if s:
            save_session(resp, s)
        return resp

    @app.route("/logout", methods=["GET", "POST"])
    def logout():
        if request.method == "GET":
            return render_template("logout.html", **page_ctx())
        if not same_origin():
            abort(403)
        return clear_cookies(redirect(url_for("setup", msg="Credentials cleared on this browser.")))

    @app.get("/healthz")
    def healthz():
        return jsonify(ok=True, version=config_mod.VERSION, demo=demo, cached_lyrics=len(cache))

    # ---- API ---------------------------------------------------------------
    @app.post("/api/client-id")
    def api_client_id():
        require_api_post()
        cid = str((request.get_json(silent=True) or {}).get("client_id", "")).strip()
        if not CLIENT_ID_RE.match(cid):
            return jsonify(ok=False, error="That doesn't look like a Spotify client ID "
                                           "(32 letters/digits from the app's dashboard)."), 400
        s = get_session()
        if cid != s.client_id:
            s.client_id = cid
            s.clear_tokens()                # tokens belong to the old app
        s.dirty = True
        return save_session(jsonify(ok=True, client=_mask(cid)), s)

    @app.post("/api/paste")
    def api_paste():
        require_api_post()
        raw = str((request.get_json(silent=True) or {}).get("url", "")).strip()
        q = parse_qs(urlparse(raw).query) if "?" in raw else parse_qs(raw)
        if q.get("error"):
            return jsonify(ok=False, error="Spotify reported: " + q["error"][0][:60]), 400
        code, state = (q.get("code") or [""])[0], (q.get("state") or [""])[0]
        if not code:
            return jsonify(ok=False, error="No ?code= found. Copy the whole address from the page "
                                           "that failed to load."), 400
        s, err = finish_sign_in(code, state)
        if not s:
            return jsonify(ok=False, error=err), 400
        resp = jsonify(ok=True)
        drop_cookie(resp, AUTH_COOKIE)
        return save_session(resp, s)

    @app.post("/api/clear")
    def api_clear():
        require_api_post()
        return clear_cookies(jsonify(ok=True))

    @app.post("/api/admin/forget-all")
    def api_forget_all():
        require_api_post()
        if not admin_allowed():
            return jsonify(ok=False, error="Only allowed from the Pi itself (127.0.0.1). "
                                           "Or run: sudo -u lyricue lyricue-web forget-all"), 403
        keys.rotate()
        log.warning("server key rotated: all browser sessions invalidated")
        return clear_cookies(jsonify(ok=True))

    @app.post("/api/demo/<action>")
    def api_demo(action):
        require_api_post()
        if player is None:
            abort(404)
        if action not in ("next", "prev", "pause", "stop", "seek", "track"):
            abort(400)
        player.control(action, int((request.get_json(silent=True) or {}).get("value", 0)))
        return jsonify(ok=True)

    def state_json(pb: spotify.Playback, started: float) -> dict:
        out = {"status": "idle", "demo": demo}
        if pb.kind == "playing" and pb.track:
            t = pb.track
            q = lyr.TrackQuery(t.key, t.title, t.primary_artist, t.album, t.duration_ms)
            lyrics.remember(q)
            r = lyrics.status(t.key)
            info = {"key": t.key, "kind": r.kind if r else lyr.LOADING}
            v = lyrics.versions(t.key)
            if v["versions"]:
                # vid changes when any screen picks another version, so every screen reloads
                vid = v["selected"] if v["selected"] is not None else v["auto_id"]
                ids = [x.get("id") for x in v["versions"]]
                info.update(versions=len(ids), selected=v["selected"], vid=vid,
                            vindex=ids.index(vid) + 1 if vid in ids else 0)
            if lyrics.retry_in(r) is not None:
                info["retry_in"] = lyrics.retry_in(r)          # browser shows a countdown
            out.update(status="playing" if pb.is_playing else "paused", track=t.to_json(),
                       progress_ms=pb.progress_ms, is_playing=pb.is_playing,
                       age_ms=int((time.monotonic() - started) * 1000), lyrics=info)
        elif pb.kind == "rate_limited":
            # the browser counts down retry_after itself; the message stays static
            out.update(status="rate_limited", retry_after=pb.retry_after, message="Spotify rate limit")
        elif pb.kind == "error":
            out.update(status="error", message=pb.error)
        return out

    @app.get("/api/state")
    def api_state():
        started = time.monotonic()
        if player is not None:
            return jsonify(state_json(player.playback(), started))
        s = get_session()
        if not s.client_id:
            return save_session(jsonify(status="no_client", demo=False), s)
        if not s.signed_in:
            return save_session(jsonify(status="signed_out", demo=False), s)

        journal.confirm(s.refresh_token)
        until = backoff.get(s.client_id, 0)
        if until > time.time():
            ra = int(until - time.time()) + 1
            return jsonify(status="rate_limited", retry_after=ra, message="Spotify rate limit")
        def fetch() -> spotify.Playback:
            pb = None
            for attempt in (0, 1):
                token = broker.access_token(s, force=attempt == 1)
                pb = spotify.currently_playing(http, token)
                if pb.kind != "unauthorized":
                    break
            if pb.kind == "unauthorized":
                pb = spotify.Playback("error", error="Spotify rejected the access token")
            return pb

        try:
            # tabs of the same browser share one Spotify call per coalesce window
            pb = playback_cache.get(s.refresh_token, fetch)
        except spotify.AuthError as e:
            if e.revoked:
                age_d = (time.time() - s.signed_in_at) / 86400 if s.signed_in_at else None
                log.warning("sign-in ended by Spotify (%s; signed in %s days ago); signing this browser out",
                            e, f"{age_d:.0f}" if age_d is not None else "?")
                if age_d is not None and age_d >= SIGNIN_LIFETIME_S / 86400 - 7:
                    msg = "Spotify ends sign-ins after 6 months. Sign in again in Setup."
                else:
                    msg = "Spotify ended this sign-in (revoked, or the app's access changed). Sign in again in Setup."
                s.clear_tokens()
                return save_session(jsonify(status="signed_out", demo=False, message=msg), s)
            log.warning("token refresh failed, will retry: %s", e)
            pb = spotify.Playback("error", error="Can't reach Spotify to renew the sign-in")
        except Exception:                       # never break the poll loop
            log.exception("state poll failed")
            pb = spotify.Playback("error", error="Server error")
        if pb.kind == "rate_limited":
            backoff[s.client_id] = time.time() + pb.retry_after
        out = state_json(pb, started)
        days = s.signin_days_left()
        if days is not None:
            out["signin_days_left"] = days
        resp = jsonify(out)
        if s.needs_reissue():
            save_session(resp, s)
        return resp

    @app.get("/api/lyrics")
    def api_lyrics():
        key = request.args.get("key", "")
        if key and request.args.get("retry") == "1":
            lyrics.retry_now(key)                 # "Retry now" after a failed lookup
        r = lyrics.status(key) if key else None
        if r is None:
            return jsonify(key=key, kind="unknown", lines=[]), 404
        out = dict(key=key, **r.to_json())
        if lyrics.retry_in(r) is not None:
            out["retry_in"] = lyrics.retry_in(r)
        v = lyrics.versions(key)
        out.update(v, vid=v["selected"] if v["selected"] is not None else v["auto_id"])
        return jsonify(out)

    @app.post("/api/lyrics/choose")
    def api_lyrics_choose():
        """Pick another LRCLIB entry for a track (id from its version list), or null for
        automatic. The choice is stored on the Pi and shared by every screen."""
        require_api_post()
        if player is None and not get_session().signed_in:
            return jsonify(ok=False, error="Sign in first"), 403
        j = request.get_json(silent=True) or {}
        key, rid = j.get("key"), j.get("id")
        if not isinstance(key, str) or lyrics.known(key) is None:
            return jsonify(ok=False, error="Unknown track"), 404
        if rid is not None and (not isinstance(rid, int) or isinstance(rid, bool)):
            return jsonify(ok=False, error="Bad version id"), 400
        if not lyrics.choose(key, rid):
            return jsonify(ok=False, error="Not one of this track's versions"), 400
        log.info("lyrics version for a track set to %s", "automatic" if rid is None else rid)
        return jsonify(ok=True, **lyrics.versions(key))

    return app
