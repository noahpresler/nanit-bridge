# nanit-bridge

Python bridge (repo root) plus the NanitMac app (`mac/`, shown as "Nanit Notch" on its website).

## Shipping NanitMac

1. Merge to `main` with green CI (`mac-tests`, `python-tests`).
2. Bump `VERSION` in `mac/scripts/build-app.sh` and `version.py` (the release fails if they differ), and the `default:` in `.github/workflows/release-mac.yml`, and add a line to the release notes in that workflow.
3. Tag `mac-vX.Y.Z` on `main` and push the tag. `release-mac.yml` signs with Developer ID, notarizes, builds the DMG (dmgbuild) and publishes the Sparkle appcast to the GitHub release. The same release carries the signed bridge update (`nanit-bridge.tar.gz`, `bridge.json`, `bridge.json.sig`) that bridges and Vercel copies install by themselves, so a release reaches every bridge with updates on. Every install updates itself from `releases/latest/download/appcast.xml`. The app's "On this Mac" setup downloads this repo's source at that same tag, so bridge changes it needs must be merged before tagging.
4. Check it: the release run passed, `spctl -a -vv -t open --context context:primary-signature NanitNotch.dmg` says "Notarized Developer ID", and the appcast's `shortVersionString` is the new version.
5. **Update the website: https://presler.me/nanit-notch.** Its source is `app/nanit-notch/` in github.com/noahpresler/Portfolio. The download button already points to `releases/latest`, but the copy, the feature demo (countdown seconds, setup steps), the pairing command and the agent prompt must match what shipped. Change it in a Portfolio worktree, run `npm run build`, open a PR and merge it on green. Vercel project `presler-me` deploys `main` to production by itself; confirm the page returns 200 and shows the new copy.

Local builds by an agent: run `CODESIGN_IDENTITY=- ./scripts/build-app.sh`. Developer ID signing on the Mac mini waits on a keychain prompt nobody can click; CI signs releases.

## The live bridge on the owner's Mac mini

`~/Documents/Github/nanit-bridge` runs the live bridge (launchd `local.nanit-bridge`). Never edit or check out branches there; use a worktree and chain `&&` after `cd`. After bridge changes merge: `git pull --ff-only` there, then `launchctl kickstart -k gui/$(id -u)/local.nanit-bridge`, only when no nap is active. Never run `bridge.py app-setup start` on that Mac, because it replaces that launch agent.
