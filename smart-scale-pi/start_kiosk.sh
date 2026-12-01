#!/bin/sh
set -eu

if command -v chromium >/dev/null 2>&1; then
    browser=chromium
elif command -v chromium-browser >/dev/null 2>&1; then
    browser=chromium-browser
else
    echo "Chromium not found (tried chromium and chromium-browser)." >&2
    exit 1
fi

exec "$browser" --kiosk --noerrdialogs --disable-infobars \
    --no-first-run --no-default-browser-check http://127.0.0.1:8080
