# Lyricue Web

Time-synced lyrics for whatever your Spotify account is playing on any device (phone, PC, car, speaker), served from a Raspberry Pi. You can view them in any browser on your LAN, or full screen in a kiosk on a screen attached to the Pi.

It's the Raspberry Pi / browser port of the ESP32-S3 project **Lyricue**. It uses the same LRCLIB lookup order, LRC parser and 4-line layout. The main change is where credentials live: **the Pi stores no Spotify credentials.** Each browser keeps its own client ID and tokens in an encrypted cookie.

![Lyrics, desktop](docs/lyrics_desktop_1280x720.png)

## How it works

```
browser ──poll /api/state (3 s playing, 10 s idle)──▶ Flask (gunicorn) on the Pi
   │  encrypted HttpOnly cookie: client ID + refresh/access token        │
   │                                             decrypt cookie, refresh token if needed
   │                                             GET /v1/me/player/currently-playing
   │◀── compact JSON: track, progress_ms, is_playing, lyrics kind ───────┘
   │
   └──GET /api/lyrics?key=… ──▶ shared lyrics cache (memory + SQLite) ──▶ LRCLIB
```

* **Position:** the browser counts time forward locally (`progress + (now − fetchedAt)` while playing) and applies a per-browser offset (default +250 ms), so lines move smoothly between polls. It polls again right after a track ends, so the next track shows up promptly.
* **Lyrics lookup** (same as Lyricue), via LRCLIB with a descriptive `User-Agent`:
  1. `/api/get` with the track title, primary artist, album and duration;
  2. the same with a cleaned title (`- Remastered…`, `(feat. …)`, `(with …)`, `[feat. …`, `(From …` stripped);
  3. `/api/search` (track + artist), picking the synced lyrics with the closest duration within 5 s, otherwise plain lyrics within 5 s.

  The result is *Synced*, *Plain*, *Instrumental*, *Not found* or *Error*. Lookups run in a background thread, so polls never wait on LRCLIB. Results are cached per track in memory and in a small SQLite file. *Not found* is re-checked after a day, and errors are never cached and are retried after 30 s.
* **Versions.** LRCLIB often has several entries for one song (album, single, deluxe or live cuts, different timings). Each lookup also keeps a short list of the distinct entries from `/api/search` (metadata only: id, synced/plain, length, album; up to 10, identical lyrics shown once). When the step 1/2 lookup hits directly, that costs one extra `/api/search` per new track. You can pick another entry on the lyrics page; it is fetched with `/api/get/{id}` and cached like any other result.
* **Plain (unsynced) lyrics** scroll roughly in proportion to the track position and are shown in grey.
* **Repeat calls are combined.** All tabs of one browser share one cookie. For 2 s (`coalesce_ms`) they reuse the last Spotify result, with the position moved on by the elapsed time, so the lyrics stay in sync. Concurrent polls from that browser wait for the call already in flight instead of starting their own. The cache is keyed by a hash of the refresh token, holds only track and position (never tokens), and doesn't keep errors or rate limits. Different browsers still make their own calls, because each has its own Spotify sign-in.
* **Spotify edge cases:** 204 or a podcast/ad means nothing is playing. A 401 triggers one forced token refresh and a retry. A 429 makes the server back off for `Retry-After` per client ID, while the browser keeps extrapolating. Timeouts show a status message and polling never stops.

## Credentials: PKCE + encrypted cookies

* **Authorization Code with PKCE**, so there is **no client secret** anywhere. Only the client ID and the refresh token are needed, and both are stored in the browser.
* The cookie `lyricue_s` holds `{client ID, refresh token, access token, expiry}`. It is encrypted and authenticated with **Fernet** (AES-128-CBC + HMAC-SHA256) using a server key generated on first run (`/var/lib/lyricue-web/server.key`, mode 0600, directory 0700). It is `HttpOnly`, `SameSite=Lax`, `Path=/`, `Secure` when served over HTTPS, and lasts 1 year, renewed at most once a day while in use. Typical size is about 1 KB, well under the 4 KB limit.
* During sign-in, a second cookie `lyricue_auth` (10 minutes) holds the `state` and the PKCE verifier, also encrypted.
* **Refresh tokens are single-use (PKCE), so a lost response must not sign you out.** Each refresh returns a new refresh token and retires the old one; the new one goes back in the cookie. If that response never reaches the browser (phone locked mid-request, tab suspended, the Pi restarting after an update), the browser still holds the retired token. So every rotation is also written to a small **recovery journal** (`/var/lib/lyricue-web/token-journal.json`, 0600). Each entry is keyed by a hash of the *old* refresh token and holds the new tokens **encrypted with a key derived from that old token**. A browser that comes back with the old token, even months later or after a restart, unlocks the newer tokens and carries on. Without the browser's cookie the file is useless, server key or not, so the Pi still holds no usable credentials. An entry is deleted as soon as the browser shows it has the new token (usually on the next poll), and none is kept beyond 190 days. Refreshes are also serialised per token, so tabs of one browser never race each other.
* Tokens are never logged and never appear in URLs, HTML, JS or localStorage. The page's JS can't read the cookie (`HttpOnly`). Pages send a strict CSP (`script-src 'self'`, no inline scripts).
* State-changing API calls need a custom `X-Lyricue` header plus a matching `Origin`/`Referer`, which blocks CSRF.

## Setup

### 1. Spotify app (once)

1. On <https://developer.spotify.com/dashboard>, create an app and tick **Web API**.
2. Add the Redirect URI **`http://127.0.0.1:5000/callback`** exactly. If you set up HTTPS, also add `https://<your-host>/callback`.
3. Copy the **Client ID**. You don't need the client secret.

**Development Mode limits (since February 2026):** the app owner needs Spotify **Premium**, a developer can have one Development Mode client ID, and each app allows at most **5 authorized users**. To let other people use it, add their Spotify accounts under *User Management* in the dashboard.

### 2. Install on the Pi

Requires Raspberry Pi OS Bookworm (64-bit), Python 3.11+, and a Pi 3B+, 4 or 5. A Zero 2 W works for the server, but a kiosk browser on it is slow.

```bash
unzip lyricue-web.zip && cd lyricue-web
sudo bash install.sh            # service only
sudo bash install.sh --kiosk    # + full-screen Chromium on the Pi's screen
```

`install.sh` does the following:

* creates the system user `lyricue`;
* copies the app to `/opt/lyricue-web/releases/<version>-local-<time>/`, builds its venv there and points `/opt/lyricue-web/current` at it (migrating an older install in place);
* writes `/etc/lyricue-web/config.toml` (only on first install);
* generates the server key;
* installs and starts `lyricue-web.service` (gunicorn on port 5000, one worker with 8 threads, with systemd hardening);
* adds the `lyricue-web` command;
* installs the auto-updater (`lyricue-web-update` + a daily timer, see [Auto-update from GitHub](#auto-update-from-github)).

`sudo bash install.sh` works whether or not the file is executable. Files uploaded through the GitHub website lose their executable bit, which is why `./install.sh` can say "Permission denied". The installer and the auto-updater both restore it on every script that starts with `#!`, and the kiosk autostart runs its script through `sh`, so web uploads are fine. If you push with git instead, you can store the bits in the repo once:

```bash
git update-index --chmod=+x install.sh kiosk/lyricue-kiosk.sh updater/lyricue_update.py app.py
git commit -m "Make scripts executable" && git push
```

With `--kiosk` it also installs `fonts-noto-cjk`, adds the kiosk script to the desktop user's labwc autostart (and to Wayfire's, if that config exists), and turns off screen blanking.

Open **`http://<hostname>.local:5000/`**. mDNS comes from `avahi-daemon`, which Pi OS has by default.

### 3. Sign in (on each browser)

> **Spotify ends every sign-in after 6 months** (refresh-token expiry, introduced in 2026). The setup page shows "Sign-in valid until …", and during the last week the lyrics screen's footer shows a reminder. Signing in again resets the date. A sign-out for any other reason says so ("Spotify ended this sign-in…"), and the reason is logged: `journalctl -u lyricue-web | grep -E "sign-in ended|token refresh failed"`.

Open **Setup** (the ⚙ button at the top right, or `/setup`; the **← Lyrics** button there takes you back); its last card links to this GitHub project, with a QR code to scan). Enter the client ID, then **Sign in with Spotify**.

Spotify only accepts HTTPS or loopback (`http://127.0.0.1:PORT`) redirect URIs, so `http://<pi-ip>:5000/callback` is rejected. How sign-in works depends on where the browser is:

| Where the browser is | What happens |
|---|---|
| **On the Pi** (kiosk or desktop at `http://127.0.0.1:5000`) | Spotify redirects to `127.0.0.1:5000/callback`, which is this server, so sign-in completes automatically. |
| **Any other LAN device** | Spotify opens in a new tab. After you approve, that tab goes to `http://127.0.0.1:5000/callback?code=…` and **fails to load** (127.0.0.1 is the phone itself). Copy that address, paste it on the setup page and tap **Finish sign-in**. The server checks `state` and the PKCE verifier from the encrypted cookie. This is the same trick as Lyricue. |
| **HTTPS address** (`public_url` set, see below) | Normal automatic redirect. |

The kiosk is a separate browser with its own cookie, so it signs in on its own. Use a touchscreen or plug in a keyboard and mouse once, open `http://127.0.0.1:5000/setup` and sign in. That's the automatic flow.

`http://localhost:5000` is redirected to `http://127.0.0.1:5000`, because the cookie and the redirect URI must be on the same origin.

### Serving at https://example.com/lyricue (gunicorn behind nginx or Caddy)

The service runs **gunicorn** (`gunicorn -c gunicorn.conf.py app.wsgi:application`). To put it under a sub-path of an HTTPS site:

1. `/etc/lyricue-web/config.toml`:

   ```toml
   host        = "127.0.0.1"                   # only reachable through the proxy ("0.0.0.0" keeps LAN access too)
   port        = 5000
   url_prefix  = "/lyricue"
   public_url  = "https://example.com/lyricue"
   trust_proxy = true                          # proxy on the same machine sends X-Forwarded-*
   ```

2. Configure your web server; pick one:
   * **Apache 2.4:**
     1. Run `sudo a2enmod proxy proxy_http headers setenvif`.
     2. In the HTTPS `<VirtualHost *:443>` for example.com, add `Include /opt/lyricue-web/deploy/apache-lyricue.conf`.
     3. Append `env=!lyricue_nolog` to that vhost's `CustomLog` line, so the one-time OAuth code isn't logged.

     `deploy/apache-vhost-example.conf` is a complete vhost (HTTP→HTTPS redirect plus Let's Encrypt paths) if the host serves nothing else.
   * **nginx:** add the locations from `deploy/nginx-lyricue.conf` to the `server { listen 443 ssl; server_name example.com; }` block, and copy `deploy/lyricue-proxy.conf` to `/etc/nginx/snippets/`.
   * **Caddy:** see `deploy/Caddyfile`.
3. In the Spotify dashboard, add the redirect URI **`https://example.com/lyricue/callback`**.
4. Restart: `sudo systemctl restart lyricue-web`, then reload the web server (`sudo apachectl configtest && sudo systemctl reload apache2`, or `sudo nginx -s reload`).

**Apache notes:**
* **`X-Forwarded-Proto` has to be set by the config.** Apache's `ProxyPass` adds `X-Forwarded-For`, `-Host` and `-Server` on its own, but not the scheme. `apache-lyricue.conf` sets it with `RequestHeader set X-Forwarded-Proto "https"`, which also overwrites any value a client sends. Without it the app thinks the page is plain HTTP, drops the `Secure` cookie flag and fails the CSRF origin check.
* **Client-sent forwarding headers are ignored.** Apache appends its own values to any `X-Forwarded-Host`/`-For` the client sent, and the app trusts only the last value, so those can't be spoofed either.
* **Apache must be on the same machine as gunicorn.** gunicorn trusts forwarding headers only from 127.0.0.1 (`forwarded_allow_ips` in `gunicorn.conf.py`). If Apache runs on another machine, add its IP there and change `ProxyPass` to point at gunicorn's address.

Every device that opens `https://example.com/lyricue/` then signs in with a normal automatic redirect, with no copy-paste step.

How the prefix works:

* **Links and paths.** Page links, the JS API calls (`data-base` on `<body>`) and redirects all include `/lyricue`. The proxy can pass the full path (as in the shipped configs) or strip it and send `X-Forwarded-Prefix`; both work.
* **Cookies.** They are scoped to `Path=/lyricue/`, so other apps on example.com never receive them. They're `Secure` because the proxy reports HTTPS.
* **Admin and automatic sign-in.** A request that carries forwarding headers never counts as "on the Pi". Every proxied request reaches gunicorn from 127.0.0.1, and without this rule anyone on the internet could press *Forget all browsers*. Over HTTPS, use `sudo lyricue-web forget-all` instead.
* **Direct access without the prefix still works.** Requests that go straight to gunicorn (`http://127.0.0.1:5000/`) are served at the root. If the server is a Pi with a screen, the kiosk keeps using `http://127.0.0.1:5000/?kiosk=1` and the loopback redirect URI. Keep both redirect URIs registered. If the server is a VPS, point any kiosk at `https://example.com/lyricue/?kiosk=1`.
* **One worker, on purpose.** `gunicorn.conf.py` pins `workers = 1` with 8 threads. Token-refresh coordination, rate-limit backoff and the list of tracks seen for `/api/lyrics` live in process memory, and separate workers would split them.
* **Logs.** Gunicorn's access log is off, and the nginx config turns off the access log for `/lyricue/callback`, so one-time OAuth codes aren't written to disk.

**Public internet note:** anyone who can reach the page can enter *their own* Spotify client ID and use your Pi to look up lyrics. They never see your credentials, and your app's 5-user limit still applies to your client ID. If you want it private, put the location behind nginx `auth_basic`, Tailscale or an IP allow-list.

### Optional: HTTPS without a domain

You don't need this, but with HTTPS every device gets the automatic redirect. Two easy ways:

* **Tailscale:** run `sudo tailscale serve --bg 5000`, which gives `https://<pi>.<tailnet>.ts.net`.
* **Caddy** with a real domain: `lyrics.example.com { reverse_proxy 127.0.0.1:5000 }`.

Then, in `/etc/lyricue-web/config.toml`:

```toml
public_url = "https://pi.your-tailnet.ts.net"
trust_proxy = true        # proxy is on the same machine
```

Register `https://pi.your-tailnet.ts.net/callback` as a second redirect URI and restart the service (`sudo systemctl restart lyricue-web`). Cookies get the `Secure` flag automatically over HTTPS.

## Auto-update from GitHub

On the Pi, a daily systemd timer (`lyricue-web-update.timer`, around 04:00 ± 45 min) keeps the install in step with **<https://github.com/pangchi/lyricue_web>**. `install.sh` sets it up; `sudo bash install.sh --no-auto-update` skips the timer.

**How to publish an update:** bump `VERSION` in `app/config.py` and push or upload to `main`. That's all. The updater only installs when that version is **higher** than the installed one, so a commit that doesn't bump it changes nothing, and it never downgrades. It also waits until the newest commit is at least an hour old (`update_min_age_hours`), so a multi-file upload through the GitHub web page isn't picked up halfway. Once you start tagging releases (`v0.2.7`, …), it switches to the **highest `vX.Y.Z` tag** automatically and ignores untagged commits on `main` (`update_channel = "auto"`). Set `update_channel = "tag"` to require tags from the start.

**What an update does:**
1. Reads the branch and tags through git's smart-HTTP endpoint (like `git ls-remote`: no API rate limit) and the new `VERSION` from the raw file. Commit dates come from the REST API when it answers; otherwise the hour is counted from when the updater first saw the commit.
2. Downloads the source tarball at that exact commit and unpacks it safely (no absolute paths, `..`, links pointing outside, or devices) into `/opt/lyricue-web/releases/<version>-<sha7>/`. It checks the required files are there and that `app/config.py` matches the expected version.
3. Builds that release's own venv and installs `requirements.txt`.
4. **Smoke test:** starts the new code (offline demo, as the `lyricue` user) on a spare port and waits for `/healthz` to report the new version. If it fails, nothing is switched and the live service isn't touched.
5. Switches `/opt/lyricue-web/current` to the new release in one step (atomic symlink), refreshes the systemd units and the updater itself if they changed, and restarts `lyricue-web`.
6. **Health check:** if the service doesn't report the new version within 45 s, or anything fails after the switch, it **rolls back** to the previous release and restarts it.
7. Keeps the last 3 releases (`update_keep`) for rollback and removes older ones.

Sessions survive updates: the server key (`/var/lib/lyricue-web`) and `/etc/lyricue-web/config.toml` are never touched, so nobody has to sign in again. Expect a restart gap of a couple of seconds; open pages keep counting the position forward and catch up.

A release that fails (rejected by the smoke test, or rolled back) is remembered as **bad** and not retried; the next higher version will be. Network or GitHub errors aren't remembered, so they're simply retried the next night.

```bash
sudo lyricue-web-update status     # installed release, previous, last result, bad versions
sudo lyricue-web-update check      # what would happen (exit code 10 = update available)
sudo lyricue-web-update run        # update now (still respects the 1-hour wait)
sudo lyricue-web-update run --force    # ignore auto_update = false and the 1-hour wait
sudo lyricue-web-update rollback   # back to the previous release (and mark this one bad)
journalctl -u lyricue-web-update   # what the timer did
systemctl list-timers lyricue-web-update.timer
```

Settings in `/etc/lyricue-web/config.toml`: `auto_update` (false = check and log only), `update_repo`, `update_channel` (`auto` / `tag` / `branch`), `update_branch`, `update_min_age_hours`, `update_keep`, `update_token_file` (a GitHub token, file mode 0600, only needed for a private repo).

**Layout:**

```
/opt/lyricue-web/releases/<version>-<sha7>/   code + venv + .release.json (one per version)
/opt/lyricue-web/current -> releases/…        what the service runs
/opt/lyricue-web/kiosk, deploy -> current/…   old paths keep working
/opt/lyricue-web/update-state.json            previous release, bad versions, last result
```

Installs from before 0.2.6 (code directly in `/opt/lyricue-web`) are migrated by running the new `install.sh` once. The kiosk autostart line and the Apache/nginx `Include /opt/lyricue-web/deploy/…` paths keep working through the compatibility links.

**Security:** whoever can push to `pangchi/lyricue_web` can run code on the Pi. The updater runs as root, and the app as the `lyricue` user. Protect the GitHub account with 2FA (or a passkey). If you want to review every release, set `update_channel = "tag"` and only tag what you've checked, or set `auto_update = false` and run `sudo lyricue-web-update run --force` by hand. Downloads only come from github.com over HTTPS. GitHub source tarballs aren't signed, so the trust anchor is your GitHub account plus HTTPS.

The updater is for the Pi (Linux + systemd). On Windows or with `python app.py`, update by pulling the repo.

## Pages

* **`/`** is the lyrics screen. Dark and full screen, as on Lyricue:
  * title (scrolls as a marquee if it's too long) and artists at the top;
  * a 4-line window: previous line dim, **current line** large and white with a short fade-in, next two lines dim;
  * a Spotify-green progress bar, the time, and a status footer: *Synced lyrics · LRCLIB*, *Paused · …*, *Lyrics not time-synced*, *Instrumental*, *No lyrics found* or *Looking up lyrics…*;
  * message screens: *Set up Spotify*, *Sign in to Spotify*, *Nothing playing*, *Spotify error*, *Can't reach the Pi*.

  **Errors show when the next retry happens:** "Can't reach the Pi · retrying in 8 s", "Spotify rate limit · retrying in 25 s", "Lyrics lookup failed · retrying in 12 s", as a live countdown in the message or in the footer. Where retrying early makes sense, a **Retry now** button sits next to it: it polls at once, or, for a failed lyrics lookup, asks the server to try LRCLIB again (at most once every 5 s). There's no button during a rate limit, because asking Spotify sooner would only prolong it.

  It is responsive from phone portrait up to 800×480 and 1080p. `?kiosk=1` hides the cursor and the controls. After `idle_dim_minutes` (default 5) of nothing playing, the screen dims.
* **Browsing the lyrics** works on the lyrics page in any browser, including the kiosk's touchscreen:
  * **Look ahead or back** by swiping up/down (touch or mouse drag, with momentum, snapping to lines), scrolling the wheel or trackpad, or pressing ↑ ↓ PgUp PgDn Home End.
  * **Synced lyrics** show each line's timestamp while you browse, and keep the line being sung **marked in green**. After 6 s without touching (`browse_resume_s`; per browser on the setup page, 2–30 s) the list glides back to the live line. While your finger is down the countdown waits. The **"Back to live · 4 s"** pill (with a countdown ring), Esc/Enter, or a double-tap return immediately.
  * **Unsynced lyrics** move forward on their own, either *spread over the song* (default: the lines are spaced across the track length) or *at a fixed pace* (`plain_pace_s` seconds per line). If you move them, they **carry on from the line you left** once you stop. When spread over the song, the pace re-fits so the last line still lands at the end. A double-tap goes back to the song-length estimate.
  * A **new track** always starts live. Motion is reduced if the device asks for it (`prefers-reduced-motion`).
* **Switching lyrics versions.** When LRCLIB has more than one entry for the song, a button appears in the footer: **"3 versions"** (automatic pick), **"Version 2 of 3"** (your pick, in green) or **"1 other version"** (nothing matched the track's length, but LRCLIB has something). Tap it, or press **V**, to open the list:
  * **Automatic (best match)** goes back to the normal choice (closest length, synced first);
  * each entry shows *Synced* or *Plain text*, its length and how far that is from the track (*+3 s*), and its album, plus its own title when it differs (*Radio Edit*, *Live*). Entries with identical lyrics are listed once.
  * **The pick is saved on the Pi for that track** (in the lyrics cache file, so it survives restarts and updates) and **every screen follows it**, including the kiosk: switch from your phone and the Pi's display changes within a poll. It applies every time that track plays, until you choose *Automatic* again.
  * Keys: **V** open/close, ↑ ↓ to move, Enter to pick, Esc to close. Only signed-in browsers (or the demo) can change it, and only to an id from that track's own list.

  | Versions on desktop | Phone, when nothing matched the length |
  |---|---|
  | ![versions](docs/versions_desktop.png) | ![versions phone](docs/versions_phone.png) |

  | Browsing on desktop (line being sung in green) | Phone |
  |---|---|
  | ![browse](docs/browse_desktop.png) | ![browse phone](docs/browse_phone.png) |

* **`/setup`** has the client ID, sign-in (automatic or paste), status, the offset slider, the browsing settings (return-to-live delay, unsynced pace) (all stored in localStorage; not secret), **Clear credentials on this browser** and **Forget all browsers**.
* **`/logout`** asks for confirmation, then clears this browser's cookies (`POST /logout`).
* `/healthz` returns a JSON health check.

| Phone | Setup |
|---|---|
| ![phone](docs/lyrics_phone_390x844.png) | ![setup](docs/setup_lan.png) |

| 800×480 kiosk, plain lyrics | 1080p, Chinese |
|---|---|
| ![plain](docs/lyrics_plain_800x480.png) | ![cjk](docs/lyrics_desktop_cjk_1920x1080.png) |

**CJK:** the CSS uses system fonts with a Noto Sans CJK fallback stack. On the kiosk, run `sudo apt install fonts-noto-cjk` (`--kiosk` does this for you). Phones and PCs already have CJK fonts.

No build step and no CDNs: it's vanilla JS and CSS, so it works offline on the LAN.

## Clearing and revoking access

* **This browser:** Setup → *Clear credentials on this browser* (with confirmation), or `/logout`.
* **Every browser at once:** Setup → *Forget all browsers*, or `sudo lyricue-web forget-all` over SSH. This rotates the server key, so no existing cookie can be decrypted any more. The running server notices the new key file immediately. By default the button only works from the Pi itself (`127.0.0.1`). Set `admin_from_lan = true` to allow it from other devices.
* **At Spotify:** <https://www.spotify.com/account/apps/>. Removing your app there revokes every refresh token it has issued.

## Configuration

Settings come from `/etc/lyricue-web/config.toml` (see `config.example.toml`) and can be overridden by environment variables named `LYRICUE_<KEY>`. The config never contains credentials.

| Key | Default | |
|---|---|---|
| `host` / `port` | `0.0.0.0` / `5000` | gunicorn bind address. If you change the port, change the loopback redirect URI too |
| `poll_playing_ms` / `poll_idle_ms` | `3000` / `10000` | How often the browser polls |
| `coalesce_ms` | `2000` | Reuse a browser's Spotify result this long; `0` = off |
| `offset_ms` | `250` | Default lyric offset (positive shows lines earlier) |
| `idle_dim_minutes` | `5` | `0` disables dimming |
| `browse_resume_s` | `6` | After browsing, synced lyrics return to the live line after this many seconds |
| `plain_pace_s` | `0` | Unsynced lyrics: seconds per line; `0` = spread over the song |
| `cache_size` / `cache_db` | `500` / `lyrics-cache.sqlite3` | Set `cache_db = ""` to keep the cache in memory only |
| `data_dir` | `/var/lib/lyricue-web` | Server key and cache |
| `url_prefix` | `""` | Sub-path, e.g. `/lyricue` |
| `public_url`, `trust_proxy` | off | HTTPS address including the prefix; trust X-Forwarded-* from a local proxy |
| `threads` | `8` | gunicorn threads (always 1 worker) |
| `admin_from_lan` | `false` | Allow *Forget all browsers* from non-loopback clients |
| `user_agent` | `Lyricue-Web/<ver> (…)` | Sent to LRCLIB |

## Run it standalone: `python app.py`

The quickest way to try it on any PC (Windows, macOS, Linux), with no install script, gunicorn or config file:

```bash
pip install -r requirements.txt
python app.py --offline          # demo tracks: no Spotify account, no network
python app.py                    # real Spotify (register http://127.0.0.1:5000/callback)
python app.py --prefix /lyricue  # served at http://127.0.0.1:5000/lyricue/, like example.com
```

`app.py` runs the same app as production, on waitress, with defaults that suit a single PC:

* it listens on **127.0.0.1 only** (add `--host 0.0.0.0` to let phones on the LAN connect);
* the server key and lyrics cache go in **`data/` next to `app.py`**, whatever folder you run it from;
* it **opens the page in your browser** once the server is up (`--no-browser` to skip).

All `python -m app` options work: `--demo`, `--offline`, `--port`, `--prefix`, `--host`, `--data-dir`, `--config`, `-v`, and the `forget-all` / `genkey` commands. A `--config`, or `LYRICUE_*` environment variables, replace the standalone defaults. Spotify sign-in is automatic in a browser on the same PC. On Windows you can also double-click `app.py`, but it runs in real-Spotify mode; use `windows\run.bat` for a double-click demo.

## Testing on Windows

`python app.py` (above) is the simplest way. The scripts below also create a venv for you.

Production runs on the Pi under gunicorn. Gunicorn needs Unix, so on Windows the same app runs on **waitress** instead. That's fine for testing: the code, pages and sign-in flows are identical. You need Python 3.11+ (from python.org, ticking *Add to PATH*, or `winget install Python.Python.3.12`).

| | |
|---|---|
| Double-click `windows\run.bat` | Demo mode, offline: no Spotify account or network needed |
| `windows\test.bat` | Runs the full pytest suite |
| `windows\run.bat -Demo` | Demo plus 2 real songs looked up live on LRCLIB |
| `windows\run.bat` with no `-Demo` from a terminal, e.g. `windows\run.bat -Port 5000` | Real Spotify. Open `http://127.0.0.1:5000/setup`; sign-in is **automatic** in a browser on the same PC |
| `windows\run.bat -Prefix /lyricue` | Served at `http://127.0.0.1:5000/lyricue/`, like example.com |
| `windows\run.bat -Lan` | Listen on all interfaces so phones on the LAN can connect (Windows Firewall will ask) |
| `windows\run.bat -ForgetAll` | Rotate the server key |

`run.ps1` creates `.venv-win\` in the project folder on first run and reinstalls only when `requirements*.txt` change. The server key and lyrics cache go in `%LOCALAPPDATA%\LyricueWeb`. On Windows `chmod 0600` doesn't apply, so the key file's ACL is limited to your user with `icacls`.

For real-Spotify testing, register the redirect URI the setup page shows. That's `http://127.0.0.1:5000/callback`, or `http://127.0.0.1:5000/lyricue/callback` with `-Prefix /lyricue`. A Spotify app can hold all of these alongside `https://example.com/lyricue/callback`.

**CI:** `.github/workflows/tests.yml` runs the suite on Ubuntu and Windows (Python 3.11 and 3.13), and also runs `windows\run.ps1 -Test` on Windows, on every push. `.gitattributes` keeps `*.sh` files LF and `*.ps1`/`*.bat` files CRLF whatever OS checks the repo out, so `install.sh` doesn't break after a Windows checkout.

## Demo mode (no Spotify account)

```bash
python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements-dev.txt
python -m app --demo --port 5000 --data-dir ./data      # + 2 real songs looked up live on LRCLIB
python -m app --offline --port 5000 --data-dir ./data   # demo tracks only, no network
# under gunicorn and a prefix, like production:
LYRICUE_DEMO=offline LYRICUE_URL_PREFIX=/lyricue LYRICUE_DATA_DIR=./data gunicorn -c gunicorn.conf.py app.wsgi:application
```

`python -m app` uses waitress, which is fine for development and the demo. The service uses gunicorn.

The demo plays the Lyricue demo tracks: fictional songs with original lyrics covering synced English, synced Chinese, plain-only, instrumental and not-found cases. *Paper Lanterns* has three versions (a re-timed "radio edit" and a plain-text one, made from the same fictional lyrics) and *Unreleased Demo* has one that doesn't match its length, to try the version switcher. Without `--offline` it also plays two real songs whose lyrics are fetched live from LRCLIB. Use the controls at the top right or the keyboard: `←`/`→` seek 5 s, `space` pause, `N`/`P` next or previous track, `S` toggle "nothing playing".

## Development

```bash
pip install -r requirements-dev.txt
python -m pytest -q
node --test tests/js/core.test.js     # lyric-position logic (Node 18+)
```

| Path | |
|---|---|
| `app/lrc.py` | LRC parser, title cleaning, active-line search (port of `lrc_parse.h`) |
| `app/lyrics.py` | LRCLIB client + selection logic (port of `lyrics.cpp`), cache, background lookups |
| `app/spotify.py` | PKCE helpers, token exchange/refresh, currently-playing parsing |
| `app/crypto.py` | Server key file + Fernet seal/open |
| `app/session.py` | Cookie session, token broker (refresh, rotation, concurrency) |
| `app/demo.py` | Demo player + canned LRCLIB answers (port of `sim/demo.cpp`) |
| `app.py` | Standalone entry point (`python app.py`) |
| `app/__init__.py` | Flask routes, prefix middleware |
| `app/wsgi.py`, `gunicorn.conf.py` | gunicorn entry point + settings (1 worker, gthread, no access log) |
| `deploy/` | Apache / nginx / Caddy configs for `https://example.com/lyricue` |
| `app/templates`, `app/static` | Pages, `lyrics.js` (polling, list, swipe/scroll/keys), `lyrics-core.js` (pure position logic: pacing, snapping, countdown; shared with the Node tests), `setup.js`, `style.css` |
| `tests/` | pytest: parser, title cleaning, active line, LRCLIB selection and lyrics versions (mocked HTTP), cookie encrypt/decrypt + tamper rejection, token refresh, PKCE, routes, prefix/proxy, and a smoke test that starts the real server |
| `windows/` | `run.ps1`, `run.bat`, `test.bat` |
| `.github/workflows/tests.yml` | CI on Ubuntu + Windows |
| `install.sh`, `lyricue-web.service`, `kiosk/` | Pi deployment |
| `updater/` | `lyricue_update.py` (the `lyricue-web-update` command, standard library only) + its systemd service and timer |

Logs: `journalctl -u lyricue-web -f`. Gunicorn's access log is off and `urllib3` logging is kept at WARNING, so OAuth codes never end up in the journal.

## Security notes

* **Use the HTTPS address** (`https://example.com/lyricue`) where you can. Cookies are encrypted either way, but **direct LAN access on port 5000 is plain HTTP**. Anyone who can sniff your Wi-Fi traffic could capture a cookie and replay it against this Pi, and while they can reach the Pi it would let them read what's playing. The tokens inside are encrypted, so they can't be used against Spotify directly, and the scopes are read-only (`user-read-currently-playing user-read-playback-state`). Use HTTPS (Tailscale/Caddy) if your network isn't trusted.
* **The recovery journal** holds only entries that need the old refresh token from a browser's cookie to decrypt, so it is useless on its own, even with the server key. Glitches such as an empty 400 or a 5xx from Spotify never sign anyone out: only Spotify's explicit `invalid_grant`/`invalid_client` does.
* **Anyone with the browser profile has the session.** Use *Clear credentials* on shared computers.
* **The server key decrypts every cookie.** It lives in `/var/lib/lyricue-web/server.key` (0600, owned by `lyricue`). Whoever has root on the Pi plus a copy of a cookie could read the tokens in it. Rotating the key (*Forget all browsers*) invalidates every cookie. Revoking the app at spotify.com/account/apps invalidates the tokens themselves.
* While someone is signing in, the one-time authorization code appears in the browser's address bar and history. It expires within minutes and is useless without the PKCE verifier from the encrypted cookie.
* The lyrics cache is shared between users and contains no credentials. A lyrics lookup needs a track that a signed-in browser has already reported, so the server isn't an open LRCLIB proxy. The same goes for versions: `POST /api/lyrics/choose` needs the `X-Lyricue` header, a same-origin request and a signed-in browser, and only accepts ids from that track's own candidate list. Version picks are shared by everyone using this Pi (they're about the song, not the person).

## Credits

Lyrics come from [LRCLIB](https://lrclib.net), a free and open lyrics database. Playback state comes from the Spotify Web API. This project isn't affiliated with or endorsed by Spotify or LRCLIB.
