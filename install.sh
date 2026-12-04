#!/usr/bin/env bash
# Install Lyricue Web on Raspberry Pi OS Bookworm.
#   sudo ./install.sh            # service only
#   sudo ./install.sh --kiosk    # + Chromium kiosk on the attached screen, CJK fonts, no blanking
#   sudo ./install.sh --uninstall
set -euo pipefail

APP_DIR=/opt/lyricue-web
CONF_DIR=/etc/lyricue-web
DATA_DIR=/var/lib/lyricue-web
SVC_USER=lyricue
SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
KIOSK=0
UNINSTALL=0
for a in "$@"; do
  case "$a" in
    --kiosk) KIOSK=1 ;;
    --uninstall) UNINSTALL=1 ;;
    -h|--help) sed -n '2,6p' "$0"; exit 0 ;;
    *) echo "unknown option: $a" >&2; exit 1 ;;
  esac
done

[ "$(id -u)" -eq 0 ] || { echo "Run with sudo." >&2; exit 1; }

if [ "$UNINSTALL" = 1 ]; then
  systemctl disable --now lyricue-web.service 2>/dev/null || true
  rm -f /etc/systemd/system/lyricue-web.service /usr/local/bin/lyricue-web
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

echo "==> Copying app to $APP_DIR"
mkdir -p "$APP_DIR"
cp -r "$SRC_DIR/app" "$SRC_DIR/kiosk" "$SRC_DIR/deploy" "$SRC_DIR/requirements.txt" "$SRC_DIR/README.md" \
      "$SRC_DIR/CHANGELOG.md" "$SRC_DIR/config.example.toml" "$SRC_DIR/gunicorn.conf.py" "$APP_DIR/"
find "$APP_DIR" -name '__pycache__' -prune -exec rm -rf {} +
chmod 755 "$APP_DIR/kiosk/lyricue-kiosk.sh"

echo "==> Python venv"
[ -x "$APP_DIR/venv/bin/python" ] || python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install -q --upgrade pip
"$APP_DIR/venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"
chown -R root:root "$APP_DIR"

echo "==> Config $CONF_DIR/config.toml"
mkdir -p "$CONF_DIR"
[ -f "$CONF_DIR/config.toml" ] || cp "$APP_DIR/config.example.toml" "$CONF_DIR/config.toml"
chmod 644 "$CONF_DIR/config.toml"

echo "==> Data dir + server key ($DATA_DIR, 0700 / 0600)"
install -d -m 0700 -o "$SVC_USER" -g "$SVC_USER" "$DATA_DIR"
sudo -u "$SVC_USER" env LYRICUE_CONFIG="$CONF_DIR/config.toml" LYRICUE_DATA_DIR="$DATA_DIR" \
  "$APP_DIR/venv/bin/python" -I -c "import sys; sys.path.insert(0, '$APP_DIR'); from app.__main__ import main; sys.exit(main(['genkey']))"

echo "==> CLI wrapper /usr/local/bin/lyricue-web"
cat > /usr/local/bin/lyricue-web <<EOF
#!/bin/sh
# lyricue-web forget-all | genkey | serve --demo ...
cd $APP_DIR && exec sudo -u $SVC_USER env LYRICUE_CONFIG=$CONF_DIR/config.toml LYRICUE_DATA_DIR=$DATA_DIR \\
  $APP_DIR/venv/bin/python -m app "\$@"
EOF
chmod 755 /usr/local/bin/lyricue-web

echo "==> systemd service"
install -m 644 "$SRC_DIR/lyricue-web.service" /etc/systemd/system/lyricue-web.service
systemctl daemon-reload
systemctl enable --now lyricue-web.service
systemctl restart lyricue-web.service

if [ "$KIOSK" = 1 ]; then
  DESK_USER="${SUDO_USER:-}"
  [ -n "$DESK_USER" ] && [ "$DESK_USER" != root ] || { echo "Run --kiosk via sudo from the desktop user." >&2; exit 1; }
  DESK_HOME=$(getent passwd "$DESK_USER" | cut -d: -f6)
  echo "==> Kiosk for $DESK_USER"
  apt-get install -y -qq fonts-noto-cjk >/dev/null
  command -v chromium-browser >/dev/null || command -v chromium >/dev/null || apt-get install -y -qq chromium-browser >/dev/null || apt-get install -y -qq chromium >/dev/null
  AUTOSTART="$DESK_HOME/.config/labwc/autostart"
  sudo -u "$DESK_USER" mkdir -p "$(dirname "$AUTOSTART")"
  grep -qs lyricue-kiosk.sh "$AUTOSTART" || echo "$APP_DIR/kiosk/lyricue-kiosk.sh &" | sudo -u "$DESK_USER" tee -a "$AUTOSTART" >/dev/null
  if [ -f "$DESK_HOME/.config/wayfire.ini" ] && ! grep -qs lyricue "$DESK_HOME/.config/wayfire.ini"; then
    printf '\n[autostart]\nlyricue = %s/kiosk/lyricue-kiosk.sh\n' "$APP_DIR" | sudo -u "$DESK_USER" tee -a "$DESK_HOME/.config/wayfire.ini" >/dev/null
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
EOF
