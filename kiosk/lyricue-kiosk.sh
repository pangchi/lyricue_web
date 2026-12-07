#!/bin/sh
# Start Chromium full screen on the Lyricue lyrics page once the server answers.
# Launched from the labwc (or wayfire) autostart of the desktop user.
URL="${LYRICUE_KIOSK_URL:-http://127.0.0.1:5000/?kiosk=1}"

# wait up to 60 s for the service
i=0
until curl -fsS -o /dev/null "http://127.0.0.1:${LYRICUE_PORT:-5000}/healthz" || [ $i -ge 60 ]; do
  sleep 1; i=$((i + 1))
done

BROWSER=$(command -v chromium-browser || command -v chromium)
exec "$BROWSER" \
  --kiosk --noerrdialogs --disable-infobars --no-first-run \
  --disable-session-crashed-bubble --disable-features=Translate \
  --password-store=basic --ozone-platform=wayland \
  --check-for-update-interval=31536000 \
  "$URL"
