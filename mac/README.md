# Nanit Notch for Mac

A native macOS notch / Dynamic Island viewer for your Nanit camera, powered by [nanit-bridge](https://github.com/noahpresler/nanit-bridge).

## Features

- **Auto-opens during naps:** Appears as quiet matte-black wings flanking the MacBook hardware notch (or a top-center floating pill on external displays) whenever a nap is active, and hides cleanly when baby is awake.
- **Zero extra Nanit connections:** Connects to `nanit-bridge`'s shared `MediaRelay` over direct WebRTC, never stealing the camera stream from Miara iOS.
- **Grows on motion or sound:** Muted by default with live waveform bars. Gentle movement expands the monitor in warm amber without unmuting; sustained crying expands in clay and, by default, unmutes after a 5-second countdown with a one-click **Stay muted** cancel (or choose to always stay muted).
- **Only on home Wi-Fi:** Away from home, naps don’t open the monitor and offline errors stay hidden; ⌥⌘N still opens it. No Location Services prompt.
- **Pause alerts:** 30 min, 1 hour, 2 hours or rest of day from the menu bar moon, with one-click Resume now.
- **Moveable pinned mode:** Click **Pin** to detach into a floating PiP window you can drag anywhere on screen; click **Unpin** to snap back to the notch.
- **Setup in the notch:** first launch opens a larger island in the notch to find the bridge, confirm the two defaults, and show how it works.
- **Zero-config discovery:** Auto-discovers `nanit-bridge` on this Mac (`127.0.0.1:18492`) or home Wi-Fi (`_nanit-bridge._tcp`), or pairs remotely over Tailscale in one click using `python bridge.py pair` (`nanitmac://connect?…`).
- **Automatic updates:** Built with [Sparkle 2](https://sparkle-project.org/) for automatic updates from GitHub Releases. When the bridge is older than the app, it asks once to update it; after that the bridge keeps itself up to date.

## Install

1. Download **`NanitNotch.dmg`** from [GitHub Releases](https://github.com/noahpresler/nanit-bridge/releases/latest) and drag **Nanit Notch** to **Applications**.
2. Open **Nanit Notch** — if `nanit-bridge` is running on this Mac or your home Wi-Fi, onboarding finds it automatically in one click.
3. For a **remote Mac (over Tailscale)**: on the computer running `nanit-bridge`, run:
   ```sh
   .venv/bin/python bridge.py pair
   ```
   Then open or paste the printed `nanitmac://connect?…` link on your other Mac.

*(If a preview release isn't Apple-notarized yet, run `xattr -cr "/Applications/Nanit Notch.app"` once before opening.)*

## Build from source

Requires macOS 14+ and Xcode 15.3+ / Swift 5.10+:

```sh
cd mac
swift test
./scripts/build-app.sh
open "build/Nanit Notch.app"
```

## License

MIT (same as `nanit-bridge`).
