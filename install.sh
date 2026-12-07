#!/usr/bin/env bash
# Install Lyricue Web on Raspberry Pi OS Bookworm.
#   sudo bash install.sh         # service only (bash: works even without the executable bit)
#   sudo bash install.sh --kiosk # + Chromium kiosk on the attached screen, CJK fonts, no blanking
#   sudo bash install.sh --no-auto-update   # don't enable the daily GitHub update timer
#   sudo bash install.sh --uninstall
#
# Layout: /opt/lyricue-web/releases/<version>/ (code + venv), current -> releases/<version>,
# and compatibility links /opt/lyricue-web/{kiosk,deploy} -> current/... The auto-updater
# (lyricue-web-update, daily timer) adds new releases from GitHub and switches 'current'.
set -euo pipefail

APP_DIR=/opt/lyricue-web
CONF_DIR=/etc/lyricue-web
DATA_DIR=/var/lib/lyricue-web
SVC_USER=lyricue
SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
KIOSK=0
UNINSTALL=0
AUTO_UPDATE=1
for a in "$@"; do
  case "$a" in
    --kiosk) KIOSK=1 ;;
    --uninstall) UNINSTALL=1 ;;
    --no-auto-update) AUTO_UPDATE=0 ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "unknown option: $a" >&2; exit 1 ;;
  esac
done

[ "$(id -u)" -eq 0 ] || { echo "Run with sudo." >&2; exit 1; }

if [ "$UNINSTALL" = 1 ]; then
  systemctl disable --now lyricue-web-update.timer lyricue-web.service 2>/dev/null || true
  rm -f /etc/systemd/system/lyricue-web.service /etc/systemd/system/lyricue-web-update.service \
        /etc/systemd/system/lyricue-web-update.timer /usr/local/bin/lyricue-web /usr/local/sbin/lyricue-web-update
  systemctl daemon-reload
  rm -rf "$APP_DIR"
  echo "Removed the service and $APP_DIR. Kept $CONF_DIR and $DATA_DIR (delete them by hand)."
  echo "Remove the kiosk line from ~/.config/labwc/autostart if you added it."
  exit 0
fi

echo "==> Packages"
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip avahi-daemon curl >/dev/null

echo "==> Service user '$SVC_USER'"
id "$SVC_USER" >/dev/null 2>&1 || useradd --system --home-dir "$DATA_DIR" --no-create-home \
  --shell /usr/sbin/nologin "$SVC_USER"

VERSION=$(sed -n 's/^VERSION = "\(.*\)"/\1/p' "$SRC_DIR/app/config.py")
[ -n "$VERSION" ] || { echo "Can't read VERSION from $SRC_DIR/app/config.py" >&2; exit 1; }
# Unique name per install: venvs hard-code their own path, so a release folder is
# built where it will live and never renamed (a reinstall gets a new folder).
REL_NAME="$VERSION-local-$(date +%Y%m%d%H%M%S)"
REL="$APP_DIR/releases/$REL_NAME"
mkdir -p "$APP_DIR/releases"

# Old (pre-0.2.6) layout had the code directly in $APP_DIR: clear it out.
if [ -d "$APP_DIR/app" ] && [ ! -L "$APP_DIR/current" ]; then
  echo "==> Migrating $APP_DIR to the releases/current layout"
  systemctl stop lyricue-web.service 2>/dev/null || true
  rm -rf "$APP_DIR/app" "$APP_DIR/venv" "$APP_DIR/kiosk" "$APP_DIR/deploy" "$APP_DIR/updater" \
         "$APP_DIR/requirements.txt" "$APP_DIR/README.md" "$APP_DIR/CHANGELOG.md" \
         "$APP_DIR/config.example.toml" "$APP_DIR/gunicorn.conf.py"
fi

echo "==> Release $REL_NAME"
mkdir -p "$REL"
trap 'rm -rf "$REL"' ERR                      # don't leave a half-built release behind
tar -C "$SRC_DIR" --exclude=.git --exclude=data --exclude='.venv*' --exclude=__pycache__ \
    --exclude=.pytest_cache -cf - . | tar -C "$REL" -xf -
# GitHub web uploads drop the executable bit: restore it on every script with a shebang
grep -rlI --exclude-dir=venv '^#!' "$REL" 2>/dev/null | while read -r f; do
  head -c2 "$f" | grep -q '#!' && chmod 755 "$f"
done

echo "==> Python venv (in the release)"
python3 -m venv "$REL/venv"
"$REL/venv/bin/pip" install -q --disable-pip-version-check --upgrade pip
"$REL/venv/bin/pip" install -q --disable-pip-version-check -r "$REL/requirements.txt"
printf '{"name": "%s", "version": "%s", "sha": "", "source": "local", "installed_at": "%s"}\n' \
  "$REL_NAME" "$VERSION" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$REL/.release.json"
chown -R root:root "$REL"; chmod 755 "$REL"
trap - ERR

PREV=$(readlink "$APP_DIR/current" 2>/dev/null || true)
ln -sfn "releases/$REL_NAME" "$APP_DIR/.current.tmp" && mv -T "$APP_DIR/.current.tmp" "$APP_DIR/current"
# keep the release we just replaced (for rollback) and prune older ones, max 3
if [ -n "$PREV" ]; then   # remember it for 'lyricue-web-update rollback' (merge, keep the rest)
  python3 - "$APP_DIR/update-state.json" "$(basename "$PREV")" <<'PY'
import json, sys
p, prev = sys.argv[1], sys.argv[2]
try:
    st = json.load(open(p))
except (OSError, ValueError):
    st = {}
st["previous"] = prev
json.dump(st, open(p, "w"), indent=2)
PY
fi
ls -1dt "$APP_DIR"/releases/*/ 2>/dev/null | tail -n +4 | while read -r old; do
  case "$old" in *"/$REL_NAME/"|*"/$(basename "${PREV:-x}")/") ;; *) rm -rf "$old" ;; esac
done
# old paths (kiosk autostart, Apache/nginx Include lines) keep working
for d in kiosk deploy; do ln -sfn "current/$d" "$APP_DIR/$d"; done

echo "==> Config $CONF_DIR/config.toml"
mkdir -p "$CONF_DIR"
[ -f "$CONF_DIR/config.toml" ] || cp "$APP_DIR/current/config.example.toml" "$CONF_DIR/config.toml"
chmod 644 "$CONF_DIR/config.toml"

echo "==> Data dir + server key ($DATA_DIR, 0700 / 0600)"
install -d -m 0700 -o "$SVC_USER" -g "$SVC_USER" "$DATA_DIR"
sudo -u "$SVC_USER" env LYRICUE_CONFIG="$CONF_DIR/config.toml" LYRICUE_DATA_DIR="$DATA_DIR" \
  "$APP_DIR/current/venv/bin/python" -I -c "import sys; sys.path.insert(0, '$APP_DIR/current'); from app.__main__ import main; sys.exit(main(['genkey']))"

echo "==> CLI wrapper /usr/local/bin/lyricue-web"
cat > /usr/local/bin/lyricue-web <<EOF
#!/bin/sh
# lyricue-web forget-all | genkey | serve --demo ...
cd $APP_DIR/current && exec sudo -u $SVC_USER env LYRICUE_CONFIG=$CONF_DIR/config.toml LYRICUE_DATA_DIR=$DATA_DIR \\
  $APP_DIR/current/venv/bin/python -m app "\$@"
EOF
chmod 755 /usr/local/bin/lyricue-web

echo "==> systemd service"
install -m 644 "$APP_DIR/current/lyricue-web.service" /etc/systemd/system/lyricue-web.service

echo "==> Auto-updater (lyricue-web-update + daily timer)"
install -m 755 "$APP_DIR/current/updater/lyricue_update.py" /usr/local/sbin/lyricue-web-update
install -m 644 "$APP_DIR/current/updater/lyricue-web-update.service" /etc/systemd/system/
install -m 644 "$APP_DIR/current/updater/lyricue-web-update.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now lyricue-web.service
systemctl restart lyricue-web.service
if [ "$AUTO_UPDATE" = 1 ]; then
  systemctl enable --now lyricue-web-update.timer
else
  systemctl disable --now lyricue-web-update.timer 2>/dev/null || true
  echo "    Auto-update timer disabled (check by hand: sudo lyricue-web-update check)"
fi

if [ "$KIOSK" = 1 ]; then
  DESK_USER="${SUDO_USER:-}"
  [ -n "$DESK_USER" ] && [ "$DESK_USER" != root ] || { echo "Run --kiosk via sudo from the desktop user." >&2; exit 1; }
  DESK_HOME=$(getent passwd "$DESK_USER" | cut -d: -f6)
  echo "==> Kiosk for $DESK_USER"
  apt-get install -y -qq fonts-noto-cjk >/dev/null
  command -v chromium-browser >/dev/null || command -v chromium >/dev/null || apt-get install -y -qq chromium-browser >/dev/null || apt-get install -y -qq chromium >/dev/null
  AUTOSTART="$DESK_HOME/.config/labwc/autostart"
  sudo -u "$DESK_USER" mkdir -p "$(dirname "$AUTOSTART")"
  # run through sh, so the kiosk still starts if an update arrives without the executable bit
  if grep -qs lyricue-kiosk.sh "$AUTOSTART"; then
    sudo -u "$DESK_USER" sed -i "s#^[^#]*lyricue-kiosk\.sh.*#sh $APP_DIR/kiosk/lyricue-kiosk.sh \&#" "$AUTOSTART"
  else
    echo "sh $APP_DIR/kiosk/lyricue-kiosk.sh &" | sudo -u "$DESK_USER" tee -a "$AUTOSTART" >/dev/null
  fi
  WF="$DESK_HOME/.config/wayfire.ini"
  if [ -f "$WF" ]; then
    if grep -qs '^lyricue *=' "$WF"; then
      sudo -u "$DESK_USER" sed -i "s#^lyricue *=.*#lyricue = sh $APP_DIR/kiosk/lyricue-kiosk.sh#" "$WF"
    else
      printf '\n[autostart]\nlyricue = sh %s/kiosk/lyricue-kiosk.sh\n' "$APP_DIR" | sudo -u "$DESK_USER" tee -a "$WF" >/dev/null
    fi
  fi
  if command -v raspi-config >/dev/null; then
    raspi-config nonint do_blanking 1 || true      # 1 = disable screen blanking
  fi
  echo "    Kiosk starts at next desktop login (reboot to test)."
fi

HOST=$(hostname)
IP=$(hostname -I 2>/dev/null | awk '{print $1}')
cat <<EOF

Lyricue Web is running.
  Lyrics:  http://$HOST.local:5000/     (or http://$IP:5000/)
  Setup:   http://$HOST.local:5000/setup
  On the Pi: http://127.0.0.1:5000/setup  (automatic Spotify sign-in)
  Redirect URI to register in the Spotify dashboard:  http://127.0.0.1:5000/callback
  Behind nginx at https://example.com/lyricue: see $APP_DIR/deploy/ and the README
  Logs:    journalctl -u lyricue-web -f
  Sign out every browser:  sudo lyricue-web forget-all
  Updates: daily from GitHub (sudo lyricue-web-update status | check | run | rollback)
EOF
