# Changelog

All notable changes to this project are documented here.

## [0.2.13] - 2026-12-13

### Added
- **Project link and QR code on the setup page.** A new *About Lyricue Web* card at the bottom shows the version, a link to https://github.com/pangchi/lyricue_web and a QR code for it, so someone looking at the Pi's screen can scan it with a phone camera. The QR code is a static SVG in the repo (`app/static/github-qr.svg`, made with `segno`), so there is no new dependency and nothing loads from outside the Pi. If you change `PROJECT_URL` in `app/config.py`, regenerate the SVG.
- 1 test: the setup page has the link and the QR file is served (153 pytest).

## [0.2.12] - 2026-12-13

### Changed
- **Bigger setup button on the lyrics screen.** The gear is now a 56 px target with a 32 px icon (was 40 px / 22 px), and it rests at 60 % opacity instead of 45 %, so it's easier to see and hit on a phone or car screen. The title keeps clear of it. It is still hidden in kiosk mode.
- **Bigger "← Lyrics" button on the setup page.** The plain text link is now a 48 px tall pill button (18 px bold text, larger arrow), with a hover and focus style.

## [0.2.11] - 2026-12-11

### Added
- **Switch between lyrics versions** when LRCLIB has more than one entry for a song.
  - **Footer button:** "3 versions", "Version 2 of 3" (a pick, in green) or "1 other version" (nothing matched the track's length, but LRCLIB has something).
  - **The list** opens by tapping the button or pressing V: *Automatic (best match)* plus each entry, showing synced/plain, length and difference from the track (+3 s), album and its own title when different. Keys: ↑ ↓, Enter, Esc. It works on the kiosk touchscreen too.
  - **The pick is per track, saved on the Pi** (new `choices` table in the lyrics cache file), survives restarts and updates, and every screen follows it within a poll. *Automatic* removes it.
- **Server side:**
  - Each lookup keeps a metadata-only candidate list from `/api/search` (deduplicated by lyrics text, automatic pick first, then within 5 s, synced before plain, closest first; up to 10). It reuses the search when the lookup already ran one; otherwise it costs one extra `/api/search` per new track. If that extra search fails, the lyrics still show, just without alternatives.
  - The picked entry is fetched with LRCLIB `/api/get/{id}` and cached under its own key.
  - `/api/state` reports `versions`, `selected`, `vid` and `vindex`; `/api/lyrics` adds `versions`, `auto_id`, `selected` and `vid`.
  - New `POST /api/lyrics/choose {key, id|null}`: needs `X-Lyricue` + same origin + a signed-in browser (or the demo), and only accepts ids from that track's own list, so the server is still not an open LRCLIB proxy.
  - Caches from 0.2.10 and older are migrated in place (two new columns). Their entries gain a version list the first time the track plays again, in the background.
- **Demo:** *Paper Lanterns* has three versions (re-timed and plain-text variants of the same fictional lyrics) and *Unreleased Demo* has one far-off-length version.
- **Tests:** `tests/test_versions.py` (17 tests: candidate order, dedupe and cap, exact hit plus extra search, failed extra search, `get_by_id`, choose and automatic, only-listed ids, cache across restart, old-cache upgrade, failed version fetch, API, CSRF, sign-in) and 1 Node test for the labels. Total: 152 pytest + 12 Node tests.

### Fixed
- **Demo mode:** every click anywhere on the lyrics page also sent `POST /api/demo/1` (a harmless 400), because the demo-button selector `[data-demo]` also matched `<body data-demo="1">`. It now matches buttons only.

### Verified
- In Chromium against the offline demo, with two screens open (16 checks, no page errors):
  - picking "2" on one screen re-times the lyrics, and the other screen follows;
  - picking the plain-text version shows unsynced lyrics; *Automatic* goes back;
  - the not-found track offers its alternative;
  - tracks with a single entry show no button.
- The swipe and retry-countdown browser checks still pass.
- Live LRCLIB couldn't be reached from the build sandbox. `/api/get/{id}` and the search record fields were checked against LRCLIB's API docs.

## [0.2.10] - 2026-12-10

### Added
- **A countdown on every error that retries,** replacing the static "Retrying…":
  - **Pi unreachable:** "Can't reach the Pi · retrying in N s", following the browser's backoff (2 s, 4 s, … up to 30 s).
  - **Spotify error:** "… · retrying in N s" until the next poll.
  - **Rate limit:** "Spotify rate limit · retrying in N s", counting down Spotify's `Retry-After`.
  - **Failed lyrics lookup:** "Lyrics lookup failed · retrying in N s". The server now reports `retry_in` for an error result in `/api/state` and `/api/lyrics`.
  - The countdown appears in the message screen, or in the footer when a track stays on screen.
- **"Retry now" button** next to the countdown (message screen and footer):
  - polls immediately;
  - for a failed lyrics lookup, calls `/api/lyrics?retry=1`, which clears the error and starts a new LRCLIB lookup. Only for tracks a signed-in poll has reported, and at most once every 5 s per track.
  - Not shown during a rate limit, where retrying early would only extend it.
- `retryLabel()` in `lyrics-core.js` (1 Node test) and `tests/test_retry.py` (5 tests): 135 pytest + 11 Node tests in total.

### Changed
- The server's messages no longer carry their own retry text ("Spotify rate limit", "Can't reach Spotify to renew the sign-in"); the browser adds the live countdown.

### Fixed (found while testing)
- A long footer status could push the new "Retry now" button out of view. The status text now shrinks with an ellipsis and the button stays pinned at the end of the line, so a ticking countdown doesn't move it.

### Verified
- In Chromium against the offline demo, with failures injected (12 checks, no page errors):
  - the countdown ticks (2 s → 1 s);
  - "Retry now" polls at once, and the page recovers once the Pi answers;
  - a Spotify error shows in the footer with a track and on the full screen without one;
  - the rate limit counts down from 20 s with no button;
  - a failed lyrics lookup shows its countdown in both places, and "Retry now" sends `retry=1`.

## [0.2.9] - 2026-12-07

### Fixed
- **Random sign-outs: "Sign in to Spotify" after opening the page.**
  - **Cause:** Spotify PKCE refresh tokens are single-use. Each refresh retires the old token, and the new one travels back in the cookie. When that response was lost (phone locked mid-request, tab suspended, the server restarting after an update), the browser kept a retired token. The old bridge only lasted 120 s in memory, so the next open failed with `invalid_grant`.
  - **Fix:** a recovery journal (`token-journal.json` in the data folder, 0600). Each rotation is stored under a hash of the old refresh token, with the new tokens encrypted (AES-256-GCM) under a key derived from that old token. A browser returning with the old token, after any delay or restart, gets the newest tokens; chains of several lost responses are followed. Entries are deleted once the browser shows the new token, and none is kept beyond 190 days. The file is useless without a browser's cookie, server key or not.
- **Glitches no longer sign you out.** A 400/401 with an empty or unknown error body used to count as "revoked". Now only an explicit `invalid_grant`/`invalid_client` does; anything else keeps the tokens, shows "Can't reach Spotify to renew the sign-in. Retrying…" and retries on the next poll.
- **Journal wiring bug (found by the new tests):** `TokenBroker(journal or RotationJournal())` swapped an empty on-disk journal for a new in-memory one, because an empty journal is falsy. Recovery would only have worked until the next restart.

### Added
- **Spotify's 6-month sign-in limit is shown in advance.**
  - The cookie records when the browser signed in.
  - The setup page shows "Sign-in valid until …"; the pill turns amber in the last 14 days.
  - The lyrics footer shows "Spotify sign-in expires in N days" in the last week.
  - When it does end, the message says "Spotify ends sign-ins after 6 months".
- Refresh failures and sign-outs are logged with Spotify's status, error code and sign-in age, never tokens: `journalctl -u lyricue-web | grep -E "sign-in ended|token refresh failed"`.
- `tests/test_journal.py` (10 tests, 130 total), against a fake token endpoint with single-use refresh tokens:
  - a lost response;
  - recovery after a restart and 6 hours;
  - two lost responses in a row;
  - entry clean-up;
  - no plaintext or 0600 mode in the file;
  - TTL;
  - empty 400 → retry, not a sign-out;
  - the 6-month countdown and message;
  - early revocation message;
  - the wiring regression.

## [0.2.8] - 2026-12-05

### Fixed
- **Scripts uploaded through the GitHub website weren't executable** (stored as `100644`), so `./install.sh` failed with "Permission denied". After an auto-update, the kiosk script would also have lost its bit, and the kiosk would silently not start at the next boot.
  - The updater sets `0755` on every file in a new release that starts with `#!`, right after unpacking.
  - `install.sh` does the same for the release it builds.
  - The kiosk autostart now runs `sh /opt/lyricue-web/kiosk/lyricue-kiosk.sh &` (labwc) / `lyricue = sh …` (Wayfire), so it no longer depends on the bit. `install.sh --kiosk` rewrites an existing autostart line to this form and leaves other entries alone.
- Docs and the installer's help use `sudo bash install.sh`, which works without the executable bit.

### Changed
- The executable bits are also set in the git index for `install.sh`, `kiosk/lyricue-kiosk.sh`, `updater/lyricue_update.py` and `app.py` (for anyone pushing with git).
- 1 test (120 total): a release uploaded with every file at `0644` gets `0755` on its shebang scripts only.

## [0.2.7] - 2026-12-04

### Added
- **Browse the lyrics.** The lyric area is now a list of all lines, with the current line held in focus (at 36% of the area's height). Dimming and size follow the distance from the focus line, and the list glides between lines.
  - **Input:** swipe up/down with touch or mouse drag (momentum, snaps to the nearest line, rubber-band at the ends), mouse wheel or trackpad, ↑ ↓ PgUp PgDn Home End.
  - **Synced lyrics:** while browsing, each line shows its timestamp and the line being sung is marked green. After `browse_resume_s` seconds without interaction (default 6, 2–30 per browser), the list glides back to the live line. The countdown pauses while a finger is down. Return immediately with the "Back to live" pill (countdown ring), Esc/Enter, or a double-tap.
  - **Unsynced lyrics:** they advance at `plain_pace_s` seconds per line, or, at 0 (the default), spread over the song length as before. After you move them, they continue from the chosen line; in the spread mode the pace re-fits to the rest of the track. A double-tap resets to the song-length estimate.
  - A new track always starts live, and an intro "• • •" line gives the time before the first sung line a place in the list.
  - `prefers-reduced-motion` turns the glide and fade off. A screen-reader live region announces the current line.
- **Setup page:** "Browsing the lyrics" card with the return-to-live delay and the unsynced pace ("spread over the song" / "at a fixed pace", 2–12 s per line). Per browser (localStorage), with `browse_resume_s` / `plain_pace_s` in config.toml as defaults.
- `app/static/lyrics-core.js`: pure position logic (active line, intro line, unsynced pacing with the swipe anchor, drag snapping with momentum, rubber-band, countdown, wheel steps), with 10 Node unit tests in `tests/js/core.test.js`, run in CI.
- A test that the new settings and script reach the pages (119 pytest tests in total).

### Changed
- The lyrics page renders the full line list instead of the fixed 4-line window. Message screens ("Nothing playing", "Instrumental", …) use their own box.

### Verified
- In Chromium against the offline demo (15 scripted checks, no page errors):
  - wheel +3 with the live line marked;
  - auto-return after 3 s;
  - arrow keys and Esc;
  - mouse drag;
  - a real touch swipe (CDP touch events), double-tap and the pill;
  - reset on track change;
  - unsynced lyrics at 2 s/line, then browsed with End/Home and continuing from the chosen line at the same pace.
- Screenshots at 1000×640, 390×844 (phone) and 800×480 (kiosk). On phones in demo mode the pill sits above the demo buttons (checked at 360, 390 and 430 px wide).

## [0.2.6] - 2026-12-04

### Added
- **Auto-update from GitHub** (`pangchi/lyricue_web`) on the Pi, using `updater/lyricue_update.py` (installed as `lyricue-web-update`; standard library only) and a daily systemd timer (around 04:00 ± 45 min, `Persistent=true`). Commands: `status`, `check`, `run [--force]`, `rollback`.
  - **Version-gated:** installs only when `VERSION` in `app/config.py` (or the tag) is higher than the installed one, and never downgrades.
  - **Channels:** `auto` (highest `vX.Y.Z` tag if the repo has any, otherwise `main`), `tag` or `branch`. On `main`, commits younger than `update_min_age_hours` (default 1 h) are skipped so half-finished web uploads aren't picked up. The age comes from the commit date, or from first-seen time when the REST API isn't reachable.
  - Branches and tags are read through git's smart-HTTP endpoint (no REST API rate limit); the API is only used, best effort, for commit dates.
  - **Safe install:** HTTPS from github.com only; download size cap; safe tar extraction (rejects absolute paths, `..`, escaping or hard links, devices); required files and version checked; a per-release venv; a smoke test of the new code (offline demo on a spare port, as the `lyricue` user) before anything is switched.
  - **Atomic switch and automatic rollback:** the `current` symlink is swapped in one step. If the service isn't healthy with the new version within 45 s, or anything fails after the switch (e.g. `systemctl` errors or times out), it goes back to the previous release.
  - A failed release is remembered as bad and not retried (a newer version is). Network errors are retried. A lock file prevents overlapping runs, and the updater never exits with a traceback.
  - It refreshes the systemd units and itself from each new release, and keeps `update_keep` (3) releases.
  - Settings: `auto_update`, `update_repo`, `update_channel`, `update_branch`, `update_min_age_hours`, `update_keep`, `update_token_file`.
- `install.sh --no-auto-update`.
- `tests/test_updater.py` (28 tests, 118 total): version logic, tag and branch resolution (including peeled annotated tags and the real ref-advertisement format), the age rule with and without the API, safe extraction, and the full update, smoke-failure, rollback, restart-failure, bad-version, interrupted-release, auto_update-off, cleanup, manual-rollback, lock, unreachable-GitHub and settings paths, against a fake GitHub.

### Changed
- **New install layout:** `/opt/lyricue-web/releases/<version>-…/` (code + venv) with `current` pointing to the running one. The service runs from `/opt/lyricue-web/current/…`. Compatibility links `/opt/lyricue-web/{kiosk,deploy}` keep existing kiosk autostart and Apache/nginx `Include` paths working. Re-running `install.sh` migrates a pre-0.2.6 install in place.
- `install.sh` builds each release in its final folder (unique name per install) and remembers the previous release for `lyricue-web-update rollback`.
- The `config.example.toml` documents the update settings.

### Fixed (found during end-to-end testing)
- Venvs must be built in their final folder: venv scripts (gunicorn, pip) hard-code the venv's absolute path, so a build-then-rename left a service that couldn't start.
- A `systemctl` timeout after the switch crashed the updater before its health check. It's now an ordinary error that triggers the rollback.

### Verified
- End to end on this machine, with a small stand-in for systemd:
  - v0.2.5 was installed with its own old `install.sh`; the new `install.sh` migrated it in place, keeping the server key and the browser session.
  - The real updater installed new versions from a fake GitHub in about 9 s each. It rolled back a release that passed the smoke test but crashed under gunicorn, refused a release with a syntax error before switching, skipped both on later runs, pruned old releases, and rolled back by hand.
- `lyricue-web-update check` against the real `pangchi/lyricue_web` (read-only) read `main@338c8cf` = 0.2.5 through smart-HTTP, refused to downgrade a newer install, waited the hour (first-seen) from an older one, and reported "no tags yet".
- Not verified here: downloading a tarball from the real codeload.github.com (blocked in this sandbox; it works from a normal network) and real systemd on a Pi.

## [0.2.5] - 2026-12-04

Builds on 0.2.3. (0.2.4, the Unix-socket version, is parked on branch `socket-v0.2.4` and isn't included.)

### Added
- **Repeat Spotify calls are combined.** All tabs of one browser share one cookie and so one refresh token, and now share one `currently-playing` call per `coalesce_ms` window (default 2000 ms; `0` turns it off).
  - Cached results are returned with the position moved on by the elapsed time while playing, capped at the track length. Paused positions stay as they are.
  - Concurrent polls from the same browser wait for the call already in flight (single-flight per key).
  - The cache is keyed by SHA-256 of the refresh token, holds playback state only (never tokens), and is capped at 64 entries. Errors and rate limits aren't cached. A sign-in error still signs the browser out as before.
- `coalesce_ms` setting (config.toml / `LYRICUE_COALESCE_MS`).
- `tests/test_coalesce.py`, 12 tests (90 total): reuse and position, paused, track-end cap, window expiry, separate browsers, errors not cached, off switch, concurrent single-flight, exceptions, no tokens held, and through the app (5 polls → 1 Spotify call).

## [0.2.3] - 2026-12-03

### Added
- **Apache 2.4 reverse-proxy support** for gunicorn at `https://example.com/lyricue`:
  - `deploy/apache-lyricue.conf` is an include for an existing HTTPS vhost: `ProxyPass` of the full `/lyricue/` path, `ProxyPreserveHost`, `X-Forwarded-Proto: https` (overwriting any client-sent value), `X-Forwarded-Prefix` stripped, a `/lyricue` → `/lyricue/` redirect, and a `lyricue_nolog` flag that keeps `/lyricue/callback?code=` out of the access log.
  - `deploy/apache-vhost-example.conf` is a complete standalone vhost (HTTP→HTTPS, Let's Encrypt paths).
- A test for Apache-style forwarding headers (78 tests total): appended `X-Forwarded-Host`/`-For` and `X-Forwarded-Server`. The spoofed first value is ignored, the Secure cookie and HTTPS redirect URI are kept, and CSRF and admin requests are still refused.

### Verified
- End to end with Apache 2.4.58 + mod_ssl in front of gunicorn (demo and real mode):
  - routing, the 301 for `/lyricue`, and 404 outside the prefix;
  - automatic HTTPS sign-in mode with the redirect URI `https://…/lyricue/callback`;
  - `Secure; HttpOnly; Path=/lyricue/; SameSite=Lax` cookies;
  - 403 for a foreign Origin and for the admin action;
  - spoofed `X-Forwarded-Proto`/`-Host` neutralised;
  - the OAuth code absent from the Apache access log;
  - the lyrics and setup pages working in Chromium.

## [0.2.2] - 2026-12-02

### Added
- **`app.py`, a standalone entry point:** `python app.py [--demo|--offline] [--port N] [--prefix /lyricue]`.
  - Defaults: listens on 127.0.0.1 only, keeps its data in `data/` next to `app.py` (from any working directory), and opens the page in the browser once the server answers (`--no-browser` to skip).
  - `--config` and `LYRICUE_*` variables replace those defaults.
  - It checks for Python 3.11+ and prints a pip command if a dependency is missing.
- `--prefix` option for `python -m app` / `app.py`.
- 2 tests (77 total): `app.py` started from another folder under a prefix, and its defaults and browser opening (mocked).

### Changed
- The startup log line includes the URL prefix.

## [0.2.1] - 2026-12-01

### Added
- **Windows testing support:**
  - `windows\run.ps1` finds Python 3.11+ (`py -3`, `python` or `python3`), creates `.venv-win`, and reinstalls only when the requirements change. Options: `-Demo`, `-Offline`, `-Prefix`, `-Port`, `-Lan`, `-Test` and `-ForgetAll`.
  - `run.bat` (double-click for the offline demo) and `test.bat`.
- The server key file's ACL is limited to the current user with `icacls` on Windows, where `chmod 0600` has no effect. This is best effort.
- `tests/test_smoke.py` starts the real server (`python -m app --offline`) in a subprocess and checks pages, API, CJK JSON, CSRF, cookies, the prefix and `forget-all` over real HTTP, on any OS.
- `.github/workflows/tests.yml`: pytest on Ubuntu and Windows (Python 3.11 and 3.13), a JS syntax check, and `windows\run.ps1 -Test`.
- `.gitattributes`: LF for shell scripts and the service file, CRLF for `.ps1`/`.bat`.
- `LyricsCache.close()`.
- 75 tests in total.

### Changed
- `gunicorn` is only installed on non-Windows systems (environment marker in `requirements.txt`).

### Fixed
- **Sign-in under a URL prefix on 127.0.0.1** (a Windows run with `-Prefix /lyricue`, or a kiosk at `http://127.0.0.1:5000/lyricue/`). The loopback redirect went to `/callback`, outside the `/lyricue/` cookie path, so the sign-in cookie wasn't sent and sign-in failed. The loopback redirect URI now includes the prefix the browser is using, and the setup page shows the URI to register.

## [0.2.0] - 2026-12-01

### Added
- **gunicorn deployment:** `app/wsgi.py` (`app.wsgi:application`) and `gunicorn.conf.py`:
  - one gthread worker, so in-memory token and backoff state stays consistent;
  - bind address from config;
  - no access log, so OAuth codes aren't written to disk;
  - `LYRICUE_DEMO=1|offline` for demo mode.
- **Sub-path support** with the `url_prefix` setting (e.g. `/lyricue`). It works whether the proxy passes the full path or strips it and sends `X-Forwarded-Prefix`. Direct requests without the prefix (the kiosk on `127.0.0.1:5000`) are still served at the root.
- `deploy/nginx-lyricue.conf`, `deploy/lyricue-proxy.conf` and `deploy/Caddyfile` for `https://example.com/lyricue`.
- 7 tests for the prefix and reverse-proxy behaviour (69 total).

### Changed
- `lyricue-web.service` runs gunicorn instead of waitress. `python -m app` still uses waitress for development and the demo.
- Cookies are scoped to the prefix path (`Path=/lyricue/`).
- `public_url` may include a path (`https://example.com/lyricue`). The redirect URI becomes `<public_url>/callback`.
- The JS calls the API through a `data-base` prefix.
- `install.sh` also copies `gunicorn.conf.py` and `deploy/`.

### Security
- A request that came through a reverse proxy (any `X-Forwarded-*` or `Forwarded` header) never counts as "on the Pi". Otherwise every proxied request, which arrives from 127.0.0.1, could use *Forget all browsers* or trigger the loopback sign-in flow.

### Fixed
- `lyrics.js` logs code errors to the console instead of treating them as network failures.

## [0.1.0] - 2026-12-01

First release: the Raspberry Pi / browser port of the ESP32-S3 project Lyricue (v0.3.3).

### Added
- **Flask app served by waitress** on port 5000. It polls Spotify's `currently-playing` endpoint for each browser, and the browser extrapolates the playback position between polls (3 s while playing, 10 s when idle) with a configurable offset (default +250 ms).
- **Spotify sign-in with Authorization Code + PKCE.** No client secret is used.
- **Credentials live only in the browser,** in a Fernet-encrypted, authenticated cookie (`HttpOnly`, `SameSite=Lax`, `Secure` over HTTPS, 1 year, renewed while in use).
  - The server key is generated on first run (0600).
  - Rotated refresh tokens are always saved back to the cookie.
  - Concurrent refreshes from several tabs are merged into one, in memory only.
- **Redirect URI handling:**
  - automatic sign-in on the Pi itself (`http://127.0.0.1:5000/callback`);
  - copy-paste flow from other LAN devices, with `state` + PKCE verification;
  - optional `public_url` for HTTPS (Tailscale/Caddy).
- **LRCLIB lookup ported from `lyrics.cpp`:**
  - lookup order: exact → cleaned title → search, picking the closest duration within 5 s, synced before plain;
  - background lookups;
  - a shared cache (in memory plus SQLite) that never stores errors and re-checks *not found* daily.
- Ports of `lrc_parse.h` to Python (LRC parser, title cleaning, active-line search) and to JS (active line).
- **Lyrics page** with the Lyricue layout: marquee title, 4-line window with fade-in, progress bar, status footer and message screens. It is responsive from phone to 1080p, supports `?kiosk=1` and idle dimming, and uses a Noto Sans CJK font fallback.
- **Setup page:**
  - client ID entry and the redirect URIs to register;
  - sign-in (automatic or paste);
  - offset slider (localStorage);
  - *Clear credentials on this browser*;
  - *Forget all browsers*, which rotates the server key (loopback only by default).
- `/logout` (confirmation page + POST) and `/healthz`.
- **Error handling:**
  - Spotify 204, podcasts and ads are treated as "Nothing playing";
  - on a 401, one forced refresh and a retry;
  - on a 429, per-client backoff using `Retry-After`;
  - timeouts never stop the poll loop.
- **Security:** CSRF guard (custom header + Origin check), strict CSP with no inline scripts, `no-store` on API responses, and no tokens in logs, URLs, HTML or JS.
- `--demo` / `--offline` mode with the Lyricue demo tracks (plus two real songs looked up live), with on-screen and keyboard controls.
- **Deployment:**
  - `install.sh` (venv, `lyricue` system user, config, server key, hardened systemd unit, `lyricue-web` CLI);
  - `--kiosk` (Chromium on labwc/Wayfire, `fonts-noto-cjk`, screen blanking off);
  - `--uninstall`.
- CLI commands: `serve`, `genkey`, `forget-all`.
- pytest suite (62 tests): parser, title cleaning, active line, LRCLIB selection (mocked HTTP), cache, cookie encryption and tamper rejection, key rotation, PKCE (RFC 7636 vector), token refresh and rotation, sign-in flows, rate limiting and demo mode.
- README with setup, security notes and screenshots.
