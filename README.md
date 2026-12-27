# nanit-bridge

A self-hosted bridge for your Nanit camera. It runs on a computer you leave on (or free on Vercel, if you only want it for Miara) and does two things. Use either one, or both:

- **[Nanit Notch](#nanit-notch-for-mac):** a Mac app that puts the live camera in your MacBook's notch and opens when a nap starts. You don't need a Miara account.
- **[Miara](https://getmiara.com) (optional):** a free baby tracker. The bridge can log sleeps there as they happen, with the nursery's temperature and humidity.

> **Unofficial.** Nanit has no public API. This uses the calls the Nanit app makes, as mapped by the [ha-nanit](https://github.com/wealthystudent/ha-nanit) project (it uses that project's `aionanit` library). Nanit can change them at any time, and this stops working until someone catches up. Nanit's terms may not allow it. Use it for your own account, and don't make it your only monitor.

## Nanit Notch for Mac

The notch opens when a nap starts, grows when the baby moves or cries, and closes when the nap ends. It's muted by default. If crying lasts, it counts down five seconds and turns the sound on, unless you click **Stay muted** or switch that off. You can pin the video as a window and put it anywhere. On a display without a notch it's a small pill at the top.

1. Download [`NanitNotch.dmg`](https://github.com/noahpresler/nanit-bridge/releases/latest/download/NanitNotch.dmg) and drag **Nanit Notch** to **Applications**. It needs macOS 14 or later.
2. Open it. It looks for a bridge on this Mac and your home Wi-Fi. If there isn't one, it can set one up on this Mac, no Terminal needed.
3. When it offers to connect Miara, connect it or skip it. The camera works either way.

Opening on its own needs a Nanit plan with sleep tracking (Nanit Insights). Live video needs the bridge on [a computer that stays on](#on-a-computer-that-stays-on), not Vercel.

- **On another Mac:** install the app there too. It looks for your bridge on home Wi-Fi and your [Tailscale](https://tailscale.com). If it doesn't find it, run `.venv/bin/python bridge.py pair` on the computer running the bridge and open the `nanitmac://connect?…` link it prints on the other Mac.
- **Away from home:** both computers need Tailscale.
- **With a coding agent:** the [`nanit-setup` skill](skills/nanit-setup/SKILL.md) walks it through the bridge, pairing and the app.
- **Build it yourself:** see [mac/README.md](mac/README.md).

## What it sends to Miara

Only if you connect it.

- **Sleeps.** When Nanit sees the baby fall asleep, Miara shows a sleep that's still going. When Nanit sees them wake, the sleep gets its end. Once Nanit finishes its own record of that sleep, Miara takes Nanit's final times. It stays one entry the whole way through.
- **What you log in the Nanit app.** Diapers (wet, dirty, mixed or dry), bottles (amount and formula or breast milk), nursing (each side's time), pumping, and naps typed in by hand. Change one in Nanit within two days and it changes in Miara too. Setup asks whether you want these. Log each one in one app, not both: Miara can't tell that a diaper logged twice is the same one.
- **Room.** Temperature and humidity from the camera, every 10 minutes (and every minute while you're watching live).
- **Live monitor and snapshots.** On a computer running `watch`, Miara can open a live WebRTC video and audio stream from your Nanit camera on demand (sharing one upstream Nanit stream when both parents watch at once) and pull fresh still snapshots. On Vercel (or with `NANIT_VIDEO=0`), the bridge runs in snapshot-only mode: still snapshots refresh on each check, with no live video.
- **Not sent:** Nanit's sleep scores, recorded clips, or who logged an entry. A comment typed on an entry in the Nanit app comes across as the entry's note. Solids, medicine, temperatures and growth can't come from a bridge yet.
- **Deleted in Nanit:** a bridge can't delete in Miara. Delete it in Miara too.

Built from the [miara-bridge](https://github.com/noahpresler/miara-bridge) template.

## Pick where it runs

The difference is how often it can look at Nanit. On a computer, the bridge keeps running and watches. On Vercel, it can't keep running: Vercel wakes it on a schedule, it checks once and stops. Vercel's free plan allows that at most every 15 minutes, and may start each check up to 15 minutes after its slot.

| | [On Vercel](#on-vercel-free-no-computer-needed) | [On a computer that stays on](#on-a-computer-that-stays-on) |
|---|---|---|
| Cost | Free (Vercel's Hobby plan, for personal use) | Free, if you already have a Mac, Raspberry Pi or home server that's always on |
| Setup | About 15 minutes in a web browser | About 10 minutes in a terminal |
| Baby falls asleep | Shows in Miara 15 to 30 minutes later | Shows within a minute or two |
| Baby wakes | Sleep ends in Miara 15 to 30 minutes later. Until then it still looks asleep. | Ends within a minute |
| A nap shorter than about 15 minutes | Can arrive only once it's over, already finished | Shows while it happens |
| Someone opens Miara | Nothing changes until the next check | Checks Nanit right away |
| Room temperature and humidity | Every 15 to 30 minutes | Every 10 minutes (every minute while watching live) |
| Live monitor | Still snapshots only (no live video) | Live WebRTC video & audio on demand, plus still snapshots (`NANIT_VIDEO=0` for snapshots only) |
| Keeping it running | Nothing to do | The computer has to stay on and awake; after a power cut or restart, see [below](#through-restarts-and-power-cuts-mac) |

The times on each sleep end up the same either way: once Nanit finishes its own record, Miara takes Nanit's times. Only how soon you see it changes. Pick Vercel if you mostly look back at the day. Pick a computer if you check Miara to see whether the baby is still asleep.

You can start on Vercel and move to a computer later. Stop the Vercel one first (see **To stop it** under [On Vercel](#on-vercel-free-no-computer-needed)), so the two don't both send.

Either way you need a Nanit camera. Logging sleeps needs Nanit's sleep tracking (Nanit Insights; without it you get room readings only) and the Miara app, signed in to your family. On Vercel, Miara is required, because there's no live video for Nanit Notch to show.

## On Vercel: free, no computer needed

> **Unofficial.** Nanit has no public API, and its terms may not allow this. It stops working whenever Nanit changes something. Use it for your own account only. (The full note is at the top of this page.)

[![Deploy with Vercel](https://vercel.com/button)](https://vercel.com/new/clone?repository-url=https%3A%2F%2Fgithub.com%2Fnoahpresler%2Fnanit-bridge&project-name=nanit-bridge&repository-name=nanit-bridge&env=CRON_SECRET&envDescription=Make%20up%20a%20password%20of%2012%20or%20more%20characters.%20You%27ll%20type%20it%20on%20the%20setup%20page.&stores=%5B%7B%22type%22%3A%22blob%22%2C%22access%22%3A%22private%22%7D%5D)

You'll need about 15 minutes, once. Everything happens in a web browser.

1. **Make two free accounts**, if you don't have them. First [GitHub](https://github.com/signup). Then [Vercel](https://vercel.com/signup): choose **Continue with GitHub**, and pick the **Hobby** plan (the free one) when it asks.
2. **Click the Deploy button above.** Vercel opens a page called "Create a Git Repository".
3. **Fill in the first screen.** Leave **GitHub** chosen, and leave the repository name as `nanit-bridge`. Keep **Create private Git repository** on. Click **Create**.
4. **Add the storage.** Vercel asks to create a **Blob** store. It's already set to private. Accept the name and region it suggests, and click **Create**, then **Connect** if it asks. This is where your sign-ins are kept, in your own Vercel account.
5. **Choose your password.** Vercel asks for `CRON_SECRET`. Make up a password of 12 or more characters (a short sentence works well) and type it in. Save it somewhere safe: you'll type it on the setup page, and anyone who has it can see the bridge's status and change its setup. Click **Deploy**.
6. **Wait about a minute** until Vercel shows "Congratulations!". Click the picture of the site, or **Continue to Dashboard** and then **Visit**. That's your setup page. Bookmark it.
7. **Follow the four steps on the page.** Type your password first.
   1. **Sign in to Nanit.** Your email and password, then the code Nanit sends you.
   2. **Connect to Miara.** Click **Open Miara to approve**. In Miara, sign in, check that the code matches the one on the page, choose your child and approve. Come back to the page: it moves on by itself. (If that doesn't work, **Paste a token instead** is there.)
   3. **Choose the child.** It matches Nanit's baby to the Miara child with the same name, or asks. It also asks whether to add what you log by hand in the Nanit app (diapers, bottles, nursing, pumping, naps). Log each one in one app, not both.
   4. **Check, then start.** It shows the last two days from Nanit. Nothing has gone to Miara yet. Click **Add these and start**. You can also open **Import older sleep history** right there (or anytime later on the status page) to pull past days or months from Nanit — sleeps overlapping ones already in Miara are skipped.
8. **Check that it works.** After the next nap, wait up to 30 minutes, then open Miara. The sleep should be there. The setup page shows when it last checked and whether anything went wrong.

**Where things are kept.** The Nanit sign-in and the Miara connection live in the private Blob store in your own Vercel account, and nowhere else. Your Nanit password is never saved. The password you chose in step 5 is the only thing standing between the setup page and anyone who finds its address, so make it a good one.

**To update it:** a copy made after this was added updates itself. Once a day a GitHub Action in your copy checks for a new signed release, adds it as one commit to your repository, and Vercel redeploys on its own. Nothing about your sign-ins or settings changes, because those live in Vercel, not in the files. The Action checks the release's signature before it uses anything from it, and never installs an older version. To see what it did, open **Actions** in your repository, then **Update from nanit-bridge**. To turn it off, add a repository variable named `NANIT_AUTO_UPDATE` set to `0` (**Settings**, **Secrets and variables**, **Actions**, **Variables**).

If you changed one of the files yourself and a new release changes it too, the Action doesn't overwrite it. It opens one issue in your repository naming the files, and waits. To take the release's version anyway, open **Actions**, **Update from nanit-bridge**, **Run workflow**, tick **Replace changed files**, and run it. It can't change the files in `.github/workflows` (GitHub doesn't let it), so a change to the Action itself needs the manual step below.

**Update a copy made before this existed.** Your copy doesn't have the Action yet, so do this once, in a terminal. It adds the two files the Action needs, and the Action brings in the rest on its first run. Clone your copy, then run these inside it:

```sh
mkdir -p .github/workflows
curl -L -o .github/workflows/update-from-upstream.yml https://raw.githubusercontent.com/noahpresler/nanit-bridge/main/.github/workflows/update-from-upstream.yml
curl -L -o vercel_update.py https://raw.githubusercontent.com/noahpresler/nanit-bridge/main/vercel_update.py
git add -A && git commit -m "Add the update workflow" && git push
```

Then open **Actions**, **Update from nanit-bridge**, **Run workflow**. If you'd rather not use a terminal, delete the project (below), click the Deploy button again, and redo step 7: a fresh copy has the Action from the start.

The first time the Action runs, it has no record of what your copy looked like, so it compares each file with the history of this repository. A file that matches something this repository once had is replaced. A file that doesn't match anything it ever had is yours: the Action leaves it, stops, and opens the issue above. If it can't reach GitHub it just tries again the next day.

**Check one thing once.** Vercel's free plan only deploys a private repository's commit when you are the commit's author, so the Action authors its commits as your GitHub account. After the first automatic update, open **Deployments** in your Vercel project and check that a new one started. If none did, update by hand as above and [open an issue](https://github.com/noahpresler/nanit-bridge/issues).

**To stop it:** in Vercel, open the project, then **Settings**, scroll to the bottom, and **Delete Project**. Or on the setup page, click **Disconnect**, which deletes the saved sign-ins and stops the checks. Then, in Miara, open the connection and tap **Undo everything it added** if you want the sleeps it added gone, and turn the connection off. To delete the Blob store too: Vercel, then **Storage**, open it, and delete it.

| You see | Do this |
|---|---|
| The setup page says it's locked | `CRON_SECRET` is missing or shorter than 12 characters. In Vercel: your project, **Settings**, **Environment Variables**. Fix it, then **Deployments**, the top one, **Redeploy**. |
| "That isn't the password you chose in Vercel" | Type `CRON_SECRET` exactly. It's in Vercel under **Settings**, **Environment Variables** (click the eye to show it). |
| A Vercel login page appears instead of the setup page | Open the address that ends in `.vercel.app` shown under **Domains** in the project's **Settings**. Addresses of older deployments are private to you. |
| Nanit says the code wasn't accepted | Codes expire in a minute or two. Sign in again and use the newest one. |
| "The last check didn't work: Nanit signed this bridge out" | Open the setup page and click **Sign in to Nanit again**. |
| "A check is running right now" | Wait a minute and try again. |
| Nothing shows up in Miara | The page says when it last checked. If that's more than an hour ago, open the project in Vercel, then **Logs**. A check runs about every 15 minutes, and the first can take up to 30. |
| The project's **Cron Jobs** list is empty | Redeploy. The schedule is set when a deployment is created. |

Everything else in [When something goes wrong](#when-something-goes-wrong) applies here too.

## On a computer that stays on

You need a computer that stays on: a Mac, a Raspberry Pi, a home server.


```sh
git clone https://github.com/noahpresler/nanit-bridge.git
cd nanit-bridge
./install.sh
```

It gets Python ready if this computer needs it, then walks you through setup. After you sign in to Nanit, it asks whether to log to Miara too. Say no and it skips steps 2 to 4 and only asks whether to keep running in the background.

1. **Sign in to Nanit.** Email, password, and the code Nanit sends you. The password is used once and never saved. What's saved is the sign-in Nanit gives back, in `~/.config/nanit-bridge/session.json`, readable only by you. That sign-in is full access to your Nanit account, so don't copy it anywhere. If you think it leaked, change your Nanit password and run `./install.sh` again.
2. **Connect to Miara.** It opens Miara in your browser (over SSH or with no screen, it prints the link to open elsewhere). Sign in, check the code, choose the child and approve. Pasting a token made in the app still works if that fails.
3. **Choose the child.** It matches Nanit's baby to the Miara child of the same name, or asks.
4. **Check, then start.** It shows the sleeps from the last two days and asks before adding them, offers to import older sleep history (7 days, 30 days, or all available), and asks whether to keep running in the background (on a Mac it starts again at login).

Run `./install.sh` again any time to change something. It keeps what's done and asks before changing it.

To try it first with made-up data, sending an invented baby's sleeps to Miara's public sandbox family: `.venv/bin/python bridge.py --sandbox --dry-run`.

## Once it's running on a computer

| When | It checks Nanit |
|---|---|
| A sleep is going on | every minute, so the wake shows up quickly |
| The baby is in bed but not asleep yet | every minute, so the sleep shows up as soon as Nanit posts it |
| Something happened in the last two hours | every 2 minutes |
| Quiet | every 10 minutes |
| Someone opens Miara | right away |

Each check reads the last two days and sends only what changed. (On Vercel the schedule is one check about every 15 minutes, whatever is going on.)

```sh
.venv/bin/python bridge.py status            # running? when did it last check?
.venv/bin/python bridge.py import --days 30  # import older sleep history (skips overlaps in Miara)
.venv/bin/python bridge.py stop              # stop it, and don't start at login
```

### Updates

The bridge can update itself to the newest release. It only does that when nobody is asleep, no live view is open and nothing has happened for 10 minutes. Then it restarts, about a second. It looks about once a day, and a bit after it starts.

Setup (`./install.sh`, or the Mac app) turns this on. A bridge set up before updates existed leaves it off until you say yes: Nanit Notch asks once, or run this in the bridge's folder:

```sh
git pull && .venv/bin/python bridge.py update --keep-updated   # a git clone
.venv/bin/python bridge.py update --keep-updated               # any other install
```

`--keep-updated` turns updates on, installs anything the new version needs, then restarts the bridge if it runs in the background (launchd on a Mac, the `nanit-bridge.service` user unit on Linux). It prints one line saying what it did. If nothing is running in the background, it says so and how to start it.

To turn it off, set `NANIT_AUTO_UPDATE=0` in `.env`. To update by hand: `bridge.py update --check` says if a newer one is out, and `bridge.py update` installs it. Both print JSON, one line per step.

How it stays safe:

- Every release is signed. The bridge checks the signature and the download's hash against the public key built into it, and never installs anything unsigned, damaged or older than what it has.
- A git clone updates only if it is on `main` with no changes and the new commit is ahead of yours. Otherwise it leaves everything alone and the app says why. Any other install is replaced file by file. `.env`, `state*.json`, `bridge.log`, `.venv`, `tools/` and files of yours stay as they are.
- The new version has to load in your Python before anything is replaced. If it then fails to start twice, the bridge puts the old one back, reinstalls what the old one needed, and skips that version from then on. No internet or a Nanit outage doesn't count as a failed start.
- Only the bridge's own release on GitHub is ever downloaded. Nothing, not even the app, can point it somewhere else.

### Importing older sleep history

Setup offers to pull older history when you connect, and you can also run it any time without re-running setup:

```sh
.venv/bin/python bridge.py import --days 30 --dry-run  # preview count and date range; sends nothing
.venv/bin/python bridge.py import --days 30            # import the last 30 days
.venv/bin/python bridge.py import --all                # all available history (up to Miara's 3-year limit)
.venv/bin/python bridge.py import --days 30 --sleeps-only
```

How far back Nanit keeps history depends on your Nanit Insights plan (2 days on Sleep, 30 days on Memories, unlimited on Milestones; Miara accepts up to 3 years). By default, `import` skips sleeps that overlap ones already logged in Miara (`--on-overlap skip`) so Timeline isn't flooded with "Two versions" prompts (pass `--on-overlap suggest` if you want them). Progress is saved after each 500-entry batch: if a large backfill hits Miara's 2,000-entry daily limit, run the same command again tomorrow to finish.

On Linux, `./install.sh` sets everything up except the background part: use `schedule/nanit-bridge.service`.

### Through restarts and power cuts (Mac)

On a Mac it starts again whenever you log in. For a Mac that's always on, like a Mac mini, setup and `status` check three things and tell you which to change:

- **Sleep.** System Settings → Energy → turn on "Prevent automatic sleeping when the display is off".
- **Power cuts.** System Settings → Energy → turn on "Start up automatically after a power failure".
- **Logging in after a restart.** System Settings → Users & Groups → "Automatically log in as". With FileVault on, macOS can't log in by itself. Updates still unlock and come back on their own, and for a restart of your own, `sudo fdesetup authrestart` does the same. After any other restart, log in once and it carries on.

After a restart, `.venv/bin/python bridge.py status` says whether it's running and when it last checked Nanit.

## How it decides what a sleep is

- A sleep starts at Nanit's **fell asleep** (or **put down asleep**) and ends at its **woke up** (or **taken out asleep**).
- A wake shorter than 5 minutes doesn't end the sleep, in the live entry or in Nanit's finished record, which splits a night at every wake.
- Nanit posts **fell asleep** 13–17 minutes after the time it gives it, and **woke up** about 4 minutes after. Miara shows the sleep from Nanit's time, so it can show up already 15 minutes long.
- When Nanit's own finished record arrives, usually soon after the wake, its times replace the live ones on the same entry.
- If someone already logged that sleep in Miara, the bridge's version doesn't become a second entry. Miara asks them whether to use Nanit's times.
- A sleep whose wake Nanit never reported is treated as over after 16 hours, and Nanit's finished record corrects it when it arrives.

## Several children

List each baby: `MIARA_CHILDREN=uidA=childA,uidB=childB`. One token can write to all of them if it's limited to those children.

## When something goes wrong

| You see | Do this |
|---|---|
| `Not signed in to Nanit` or `Nanit signed this bridge out` | Run `./install.sh` again. |
| `Nanit answered 4xx/5xx for /babies/…` | Nanit changed something or is down. The bridge keeps trying. Check [ha-nanit's issues](https://github.com/wealthystudent/ha-nanit/issues) for news. |
| `doesn't know which Miara child` | Run `./install.sh` again. |
| `Daily limit reached` | It waits and carries on. Nothing is lost: the next check sends the rest. |
| `not read: … Nanit bottle_feed` | Nanit logged something in a way this bridge doesn't know. Run `python bridge.py probe` and open an issue with its output. |
| No room readings | The camera is off or in sleep mode. Setting `NANIT_CAMERA_IP` (the camera's address on your network) can help. |

`python bridge.py probe` prints the shape of what Nanit returns: field names and event types, with no times, names or values. Paste it into an issue if Nanit's answers change.

To take back everything this bridge wrote: in Miara, open the connection and tap **Undo everything it added**.

## Tests

```sh
.venv/bin/python -m unittest                                       # offline (the Vercel tests need fastapi: pip install fastapi httpx)
MIARA_LIVE=1 .venv/bin/python -m unittest tests.test_live_sandbox  # against the public sandbox
```

## License

MIT, like the template. `aionanit` is MIT too.
