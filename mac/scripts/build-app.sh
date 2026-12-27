#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_DIR="$ROOT/build/NanitMac.app"
CONTENTS="$APP_DIR/Contents"

VERSION="${VERSION:-1.4.0}"
BUILD_NUMBER="${BUILD_NUMBER:-4}"
UNIVERSAL="${UNIVERSAL:-0}"
MAKE_DMG="${MAKE_DMG:-0}"
FEED_URL="${SPARKLE_FEED_URL:-https://github.com/noahpresler/nanit-bridge/releases/latest/download/appcast.xml}"
# Public half of the release signing key (private half is the SPARKLE_PRIVATE_ED_KEY repo secret).
# Baked into every build so anyone who installs NanitMac gets automatic updates.
SPARKLE_PUBLIC_KEY="${SPARKLE_PUBLIC_ED_KEY:-Sg8+s04U1aHR5qqyqaNVTAR4Hs7Q5Gp9r9BDsPgRpDc=}"

echo "Building NanitMac ${VERSION} (build ${BUILD_NUMBER}, universal=${UNIVERSAL})..."
cd "$ROOT"

if [ "$UNIVERSAL" = "1" ]; then
  swift build -c release --arch arm64 --arch x86_64
  BIN_DIR="$ROOT/.build/apple/Products/Release"
else
  swift build -c release
  BIN_DIR="$(swift build -c release --show-bin-path)"
fi

BIN="$BIN_DIR/NanitMac"
BUNDLE_RES="$BIN_DIR/NanitMac_NanitMac.bundle"

rm -rf "$APP_DIR"
mkdir -p "$CONTENTS/MacOS" "$CONTENTS/Resources" "$CONTENTS/Frameworks"

cp "$BIN" "$CONTENTS/MacOS/NanitMac"
if [ -d "$BUNDLE_RES" ]; then
  cp -R "$BUNDLE_RES" "$CONTENTS/Resources/"
fi
cp "$ROOT/Branding/NanitMac.icns" "$CONTENTS/Resources/NanitMac.icns"

# Embed Sparkle.framework if present in SwiftPM build output or artifacts
SPARKLE_FW=""
for candidate in \
  "$BIN_DIR/Sparkle.framework" \
  "$ROOT/.build/artifacts/sparkle/Sparkle/Sparkle.xcframework/macos-arm64_x86_64/Sparkle.framework"; do
  if [ -d "$candidate" ]; then
    SPARKLE_FW="$candidate"
    break
  fi
done

if [ -n "$SPARKLE_FW" ]; then
  cp -R "$SPARKLE_FW" "$CONTENTS/Frameworks/"
  install_name_tool -add_rpath "@executable_path/../Frameworks" "$CONTENTS/MacOS/NanitMac" 2>/dev/null || true
fi

BRIDGE_URL="${BRIDGE_URL:-}"
BRIDGE_FALLBACKS="${BRIDGE_FALLBACKS:-}"
BRIDGE_TOKEN="${BRIDGE_TOKEN:-}"

EXTRA_PLIST=""
if [ -n "$BRIDGE_URL" ]; then
  EXTRA_PLIST+="  <key>NanitBridgeURL</key><string>${BRIDGE_URL}</string>"$'\n'
fi
if [ -n "$BRIDGE_FALLBACKS" ]; then
  EXTRA_PLIST+="  <key>NanitBridgeFallbacks</key><string>${BRIDGE_FALLBACKS}</string>"$'\n'
fi
if [ -n "$BRIDGE_TOKEN" ]; then
  EXTRA_PLIST+="  <key>NanitBridgeToken</key><string>${BRIDGE_TOKEN}</string>"$'\n'
fi
if [ -n "$SPARKLE_PUBLIC_KEY" ]; then
  EXTRA_PLIST+="  <key>SUFeedURL</key><string>${FEED_URL}</string>"$'\n'
  EXTRA_PLIST+="  <key>SUPublicEDKey</key><string>${SPARKLE_PUBLIC_KEY}</string>"$'\n'
  EXTRA_PLIST+="  <key>SUEnableAutomaticChecks</key><true/>"$'\n'
  EXTRA_PLIST+="  <key>SUAutomaticallyUpdate</key><true/>"$'\n'
  EXTRA_PLIST+="  <key>SUScheduledCheckInterval</key><integer>21600</integer>"$'\n'
fi

cat > "$CONTENTS/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key>
  <string>NanitMac</string>
  <key>CFBundleDisplayName</key>
  <string>Miara nap monitor</string>
  <key>CFBundleIdentifier</key>
  <string>com.getmiara.nanitmac</string>
  <key>CFBundleVersion</key>
  <string>${BUILD_NUMBER}</string>
  <key>CFBundleShortVersionString</key>
  <string>${VERSION}</string>
  <key>CFBundleIconFile</key>
  <string>NanitMac</string>
  <key>CFBundleExecutable</key>
  <string>NanitMac</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>LSMinimumSystemVersion</key>
  <string>14.0</string>
  <key>LSUIElement</key>
  <true/>
  <key>NSLocalNetworkUsageDescription</key>
  <string>Miara nap monitor discovers and connects to nanit-bridge on your home Wi-Fi or Tailscale to show live nap status and video.</string>
  <key>NSBonjourServices</key>
  <array>
    <string>_nanit-bridge._tcp</string>
  </array>
  <key>CFBundleURLTypes</key>
  <array>
    <dict>
      <key>CFBundleURLName</key>
      <string>com.getmiara.nanitmac.pair</string>
      <key>CFBundleURLSchemes</key>
      <array>
        <string>nanitmac</string>
      </array>
    </dict>
  </array>
  <key>NSAppTransportSecurity</key>
  <dict>
    <key>NSAllowsArbitraryLoads</key>
    <true/>
    <key>NSAllowsLocalNetworking</key>
    <true/>
  </dict>
${EXTRA_PLIST}</dict>
</plist>
PLIST

SIGN_ID="${CODESIGN_IDENTITY:-}"
if [ -z "$SIGN_ID" ]; then
  SIGN_ID="$(security find-identity -v -p codesigning 2>/dev/null | awk -F'"' '/Developer ID Application/{print $2; exit}' || true)"
  [ -z "$SIGN_ID" ] && SIGN_ID="$(security find-identity -v -p codesigning 2>/dev/null | awk -F'"' '/Apple Development/{print $2; exit}' || true)"
fi

if [ -n "$SIGN_ID" ]; then
  echo "Signing with: $SIGN_ID"
  CODESIGN_FLAGS=(--force --deep --options runtime --sign "$SIGN_ID")
  # Ad-hoc/Apple Development without hardened runtime entitlements works cleaner without --options runtime unless Developer ID
  case "$SIGN_ID" in
    "Developer ID Application"*)
      codesign --force --deep --options runtime --timestamp --sign "$SIGN_ID" "$APP_DIR"
      ;;
    *)
      codesign --force --deep --sign "$SIGN_ID" "$APP_DIR"
      ;;
  esac
else
  codesign --force --deep --sign - "$APP_DIR" 2>/dev/null || true
fi

rm -f "$ROOT/build/NanitMac.zip"
(cd "$ROOT/build" && ditto -c -k --sequesterRsrc --keepParent NanitMac.app NanitMac.zip)
echo "Built $APP_DIR and $ROOT/build/NanitMac.zip"

if [ "$MAKE_DMG" = "1" ]; then
  DMG_OUT="$ROOT/build/NanitMac.dmg"
  rm -f "$DMG_OUT"
  DMGBUILD="${DMGBUILD:-$(command -v dmgbuild || true)}"
  if [ -n "$DMGBUILD" ]; then
    # Porcelain window: app on the left, Applications on the right, "drag, then open" steps.
    "$DMGBUILD" -s "$ROOT/scripts/dmg-settings.py" -D app="$APP_DIR" "Miara nap monitor" "$DMG_OUT"
  else
    echo "dmgbuild not found (pip install dmgbuild); building a plain DMG."
    DMG_STAGE="$ROOT/build/dmg-stage"
    rm -rf "$DMG_STAGE"
    mkdir -p "$DMG_STAGE"
    cp -R "$APP_DIR" "$DMG_STAGE/"
    ln -s /Applications "$DMG_STAGE/Applications"
    hdiutil create -volname "Miara nap monitor" -srcfolder "$DMG_STAGE" -ov -format UDZO "$DMG_OUT" >/dev/null
    rm -rf "$DMG_STAGE"
  fi
  case "$SIGN_ID" in
    "Developer ID Application"*)
      codesign --force --timestamp --sign "$SIGN_ID" "$DMG_OUT"
      ;;
  esac
  echo "Built $DMG_OUT"
fi
