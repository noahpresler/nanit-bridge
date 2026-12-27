#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_SRC="$ROOT/build/Nanit Notch.app"
APP_DST="/Applications/Nanit Notch.app"
PLIST="$HOME/Library/LaunchAgents/com.getmiara.nanitmac.plist"

if [ ! -d "$APP_SRC" ]; then
  "$ROOT/scripts/build-app.sh"
fi

echo "Installing to $APP_DST..."
rm -rf "$APP_DST"
cp -R "$APP_SRC" "$APP_DST"

mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.getmiara.nanitmac</string>
  <key>ProgramArguments</key>
  <array><string>/Applications/Nanit Notch.app/Contents/MacOS/NanitMac</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><false/>
</dict>
</plist>
PLIST

launchctl bootout "gui/$(id -u)/com.getmiara.nanitmac" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "Installed and launched NanitMac (starts automatically at login)."
