---
name: nanit-setup
description: Walk someone step-by-step through setting up nanit-bridge (sleeps, room readings, and live camera in Miara) and installing or pairing the Miara Mac notch nap monitor (NanitMac) on the same Mac, another Mac on home Wi-Fi, or a remote Mac over Tailscale. Use when someone asks to set up Nanit with Miara, install the Nanit Mac notch viewer, pair a second MacBook, or troubleshoot bridge/WebRTC connectivity.
---

# Guided setup for nanit-bridge and the Mac nap monitor

You are helping a parent connect their Nanit camera to Miara and set up **Miara nap monitor (`NanitMac`)** in their MacBook notch or menu bar. Keep it calm, plain, and one step at a time.

Repo: https://github.com/noahpresler/nanit-bridge  
Latest Mac app download: https://github.com/noahpresler/nanit-bridge/releases/latest

## Rules. Never break these.

1. **Never ask for passwords, 2FA codes, or tokens in chat.** Let the person run `./install.sh` (or `bridge.py setup`) in their own terminal so Nanit credentials stay in `~/.config/nanit-bridge/session.json` (mode `600`) and Miara tokens stay in `.env` (mode `600`).
2. **Never print or commit secrets.** Never dump `.env`, `session.json`, `MIARA_TOKEN`, or `NANIT_LOCAL_TOKEN` into logs, commits, or shared output.
3. **Never interpret vitals.** Breathing rate (BPM), temperature, and humidity are records only. Do not label them normal, high, low, or concerning.
4. **Check before changing.** Inspect what is already installed and running before cloning, overwriting `.env`, or restarting services.
5. **Mention unofficial API once, calmly.** Nanit has no public API; `nanit-bridge` uses the calls the Nanit app makes via `aionanit` and can stop working if Nanit changes them.

## Step 1: Find out what they already have

Ask, briefly (skip anything you can already see on this machine):
- Do they already have `nanit-bridge` running, or are they starting from scratch?
- Which Mac will run the **notch viewer (`NanitMac`)**?
  - **Same Mac** running `nanit-bridge`
  - **Another Mac on home Wi-Fi** (e.g. a Mac mini running the bridge + a MacBook Air on the same network)
  - **Remote Mac over Tailscale** (not on the same Wi-Fi as the Nanit camera)

Check the local machine first if you have shell access:
```sh
launchctl list | grep nanit-bridge || true
ls -la ~/.config/nanit-bridge 2>/dev/null || true
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:18492/local/status 2>/dev/null || true
```
(`200` or `401` means `nanit-bridge`'s local monitor API is already up on this Mac.)

## Step 2: Set up `nanit-bridge` (if not already running)

1. If `nanit-bridge` isn't cloned yet, clone it:
   ```sh
   git clone https://github.com/noahpresler/nanit-bridge.git
   cd nanit-bridge
   ```
2. Have the person run `./install.sh` in **their own terminal** (never ask them to type their Nanit password or code into chat):
   ```sh
   ./install.sh
   ```
   `./install.sh` handles Python 3.10+, installs `requirements.txt` and `requirements-video.txt` (`aiortc`, `av`), signs into Nanit, opens Miara in the browser to approve the connection (including live monitor video), matches the baby to the Miara child, previews the last 2 days, optionally imports older sleep history, and installs the `local.nanit-bridge` macOS LaunchAgent (`KeepAlive`).
3. Verify the bridge is running and serving the local API:
   ```sh
   .venv/bin/python bridge.py status
   tail -15 bridge.log
   ```
   Look for `Local monitor API listening on http://...:18492`.
4. If the Mac running `nanit-bridge` is an always-on home server (like a Mac mini), remind them of the three macOS settings `bridge.py status` checks:
   - **Energy → Prevent automatic sleeping when the display is off**
   - **Energy → Start up automatically after a power failure**
   - **Users & Groups → Automatically log in as** (note FileVault trade-off; `sudo fdesetup authrestart` for planned restarts)

## Step 3: Enable pairing for another Mac (skip if same Mac only)

Run this on the machine hosting `nanit-bridge`:

```sh
cd /path/to/nanit-bridge
.venv/bin/python bridge.py pair
```

What `bridge.py pair` does automatically:
- Ensures `NANIT_LOCAL_HOST=0.0.0.0` and a strong random `NANIT_LOCAL_TOKEN` are saved in `.env` (mode `600`).
- Auto-detects Tailscale Serve HTTPS (`https://<host>.<tailnet>.ts.net:8443`), Tailscale IP (`http://100.x.x.x:18492`), and home LAN IP (`http://192.168.x.x:18492`).
- Prints a one-click `nanitmac://connect?url=…&fallbacks=…&token=…&name=…` pairing link.

If `.env` was just updated, restart the LaunchAgent so it binds `0.0.0.0` with auth and advertises `_nanit-bridge._tcp` via Bonjour:
```sh
launchctl kickstart -k "gui/$(id -u)/local.nanit-bridge"
```

### Extra step for remote Macs over Tailscale (recommended)
If the viewing MacBook is used away from home (not on the same network as Nanit):
1. Confirm Tailscale is running on both Macs (`tailscale status`).
2. On the bridge host (e.g. Mac mini), enable **Tailscale Serve HTTPS** so the Mac app connects over trusted TLS with zero macOS ATS friction:
   ```sh
   tailscale serve --bg --https=8443 http://127.0.0.1:18492
   ```
3. Re-run `.venv/bin/python bridge.py pair` so the printed `nanitmac://connect?…` link puts `https://<host>.<tailnet>.ts.net:8443` first with Tailscale IP and LAN fallbacks.
4. No port forwarding or STUN/TURN server is needed: `nanit-bridge` keeps host-only Tailscale ICE candidates in the SDP answer so WebRTC video and audio stream directly over Tailscale UDP.

## Step 4: Install and onboard `NanitMac` (Miara nap monitor)

On the Mac where the user wants the notch viewer (macOS 14+):

### Option A: Download the latest release (fastest)
1. Download `NanitMac.dmg` (or `NanitMac.zip`) from https://github.com/noahpresler/nanit-bridge/releases/latest.
2. Drag **NanitMac.app** to `/Applications`.
3. If the release is unsigned / ad-hoc signed, clear macOS quarantine once before opening:
   ```sh
   xattr -cr /Applications/NanitMac.app
   open /Applications/NanitMac.app
   ```

### Option B: Build from source (recommended if signing locally with an Apple Development cert)
On macOS 15+, signing with a real Apple Development identity avoids Local Network privacy quirks on ad-hoc binaries:
```sh
cd /path/to/nanit-bridge/mac
./scripts/build-app.sh
cp -R build/NanitMac.app /Applications/
open /Applications/NanitMac.app
```
To pre-bake a bridge URL/token into a zip for a second Mac (so it opens connected with zero typing):
```sh
BRIDGE_URL="https://<host>.<tailnet>.ts.net:8443" \
BRIDGE_FALLBACKS="http://<tailscale-ip>:18492,http://<lan-ip>:18492" \
BRIDGE_TOKEN="<token-from-.env>" \
./scripts/build-app.sh
```

### First-run onboarding
When **Miara nap monitor** opens:
- **Same Mac or home Wi-Fi:** it automatically scans `127.0.0.1:18492` and Bonjour (`_nanit-bridge._tcp`), shows a live crib preview + room readings, lets the user toggle **Start at login**, and finishes in one click (**Open monitor**).
- **Remote Mac:** open or paste the `nanitmac://connect?…` link from `bridge.py pair` (or click **Connect to another Mac or Tailscale**), verify the preview, toggle **Start at login**, and click **Connect**.
- **If macOS prompts for Local Network access:** click **Allow**.

## Step 5: Verify everything works

Walk the user through a 15-second live check:
1. Click the moon icon in the menu bar and confirm **Bridge connected** (green dot).
2. Press **`⌥⌘N`** (or click **Watch live**) to test live video right now even if baby is awake.
3. Hover the notch to verify telemetry (room temperature, humidity, breathing BPM if enabled), click **Listen** / **Mute**, and click **Pin** to verify the moveable floating PiP window (drag it anywhere, then click **Unpin** to snap back to the notch).
4. Check `bridge.log` on the bridge host if troubleshooting — a healthy connection logs `Local monitor session answered in …` followed by `Local monitor WebRTC connected in …`.

## Troubleshooting

| Symptom | Cause & fix |
|---|---|
| **Bridge unreachable / Timed out** on macOS 15+ while `curl` works | macOS Local Network privacy blocked the app (especially ad-hoc signed builds). Turn on **Miara nap monitor** in **System Settings → Privacy & Security → Local Network**, use `tailscale serve` HTTPS, or rebuild with an Apple Development cert. |
| **Token not accepted (401)** | Token in the app doesn't match `NANIT_LOCAL_TOKEN` in `.env`. Run `.venv/bin/python bridge.py pair` on the bridge host and paste the fresh `nanitmac://` link. |
| **Bridge connected**, video stays on **Connecting…** | Check `bridge.log` for `Local monitor session answered` / `Local monitor WebRTC connected`. Make sure `requirements-video.txt` (`aiortc`, `av`) is installed in `.venv` and `nanit-bridge` is up to date (`git pull` + restart LaunchAgent). |
| **Doesn't auto-open immediately when baby falls asleep** | Nanit posts `FELL_ASLEEP` ~13–17 minutes after the sleep starts. Press `⌥⌘N` anytime to peek earlier, or re-authorize the Miara token with `read` scope so naps started manually in Miara also trigger auto-open. |
| **Stale saved URL after re-pairing** | Open the moon menu → **Set up bridge…** (or reset defaults with `defaults delete com.getmiara.nanitmac`). |

## Optional: Setting up automated public releases (for maintainers)

Tagging `mac-vX.Y.Z` triggers `.github/workflows/release-mac.yml`, which builds a universal (`arm64` + `x86_64`) `NanitMac.dmg` and `NanitMac.zip` on GitHub Releases. To add Apple notarization and Sparkle 2 automatic updates (`appcast.xml`), add these GitHub Actions secrets:
- `APPLE_DEVELOPER_ID_P12` (base64 `.p12`), `APPLE_DEVELOPER_ID_PASSWORD`
- `APPLE_NOTARY_KEY_P8` (base64 `.p8`), `APPLE_NOTARY_KEY_ID`, `APPLE_NOTARY_ISSUER_ID`
- `SPARKLE_PUBLIC_ED_KEY`, `SPARKLE_PRIVATE_ED_KEY` (from Sparkle's `generate_keys`)
