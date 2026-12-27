"""Updates the bridge to the newest signed release, and goes back if the new one doesn't start.

  python updater.py check --folder F       is there a newer release?
  python updater.py apply --folder F       install it
  python updater.py apply --folder F --source DIR
                                           install an unpacked release someone else already verified
                                           (this is how Nanit Notch updates a bridge that has no updater yet)
  bridge.py update [--check] [--keep-updated]   the same, from the bridge

One JSON object per line on stdout, exit 0 whenever the answer was handled:
  {"status": "current"|"available"|"downloading"|"installing"|"updated"|"error", "version", "latest", "message"?}

Needs the standard library, plus `cryptography` to check a download's signature (not needed with --source).
Imports nothing else from the folder it updates; it only reads files there. Contract:
https://github.com/noahpresler/nanit-bridge/issues/44
"""
from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import json
import os
import platform
import random
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import bootguard

RELEASE_BASE = "https://github.com/noahpresler/nanit-bridge/releases/latest/download/"
# Sparkle's public key, the same one as in mac/scripts/build-app.sh. A release is only trusted if its
# bridge.json was signed by the matching private key.
PUBLIC_KEY = "Sg8+s04U1aHR5qqyqaNVTAR4Hs7Q5Gp9r9BDsPgRpDc="
MAX_MANIFEST = 64 * 1024
MAX_TARBALL = 200 * 1024 * 1024
MAX_UNPACKED = 600 * 1024 * 1024
LABEL = "local.nanit-bridge"  # the launchd label (same as guide.LABEL)
SYSTEMD_UNIT = "nanit-bridge.service"
DAY = 24 * 3600

# Never overwritten or removed, whatever a release contains.
PROTECTED_TOP = {".env", ".installed", ".source-version", "bridge.log", ".venv", "tools", ".update", ".git"}


class UpdateError(Exception):
    """Something to tell the person, in plain words."""


class Unsupported(UpdateError):
    """This copy of the bridge can't update itself, and why."""


# ---------------------------------------------------------------------------
# versions
# ---------------------------------------------------------------------------

def parse_version(text) -> tuple:
    if not re.fullmatch(r"\d+(\.\d+){1,3}", str(text).strip()):
        raise UpdateError(f"The release has a version this bridge can't read: {str(text)[:20]!r}.")
    return tuple(int(x) for x in str(text).strip().split("."))


def version_in(folder: Path) -> str | None:
    """The version in a folder's version.py, read as text: no code from it is run."""
    try:
        m = re.search(r'^VERSION\s*=\s*["\']([^"\']+)["\']', (Path(folder) / "version.py").read_text(), re.M)
    except OSError:
        return None
    return m.group(1) if m else None


def installed_version(folder: Path) -> str:
    v = version_in(folder)
    if v:
        return v
    try:
        text = (Path(folder) / ".source-version").read_text().strip()
        parse_version(text)
        return text
    except (OSError, UpdateError):
        return "0.0"


# ---------------------------------------------------------------------------
# the signed release
# ---------------------------------------------------------------------------

def fetch(name: str, limit: int) -> bytes:
    """One asset of the latest release. The URL is fixed here: nothing outside this file picks it."""
    req = urllib.request.Request(RELEASE_BASE + name, headers={"User-Agent": "nanit-bridge-updater"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = resp.read(limit + 1)
    except Exception as exc:  # no internet, GitHub down, 404
        raise UpdateError("Couldn't reach GitHub to look for an update.") from exc
    if len(data) > limit:
        raise UpdateError("The download was bigger than expected, so it was dropped.")
    return data


def verify_manifest(raw: bytes, sig_b64: bytes | str, key_b64: str = PUBLIC_KEY) -> dict:
    """bridge.json's bytes, checked against its Ed25519 signature. Returns the parsed manifest."""
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError as exc:
        raise Unsupported("This bridge can't check signatures yet: run bridge.py update --keep-updated.") from exc
    try:
        sig = base64.b64decode(sig_b64.strip(), validate=True)
        Ed25519PublicKey.from_public_bytes(base64.b64decode(key_b64)).verify(sig, raw)
    except (InvalidSignature, ValueError, TypeError) as exc:
        raise UpdateError("The release's signature didn't match, so it was not installed.") from exc
    try:
        m = json.loads(raw)
        parse_version(m["version"])
        if not (isinstance(m["commit"], str) and re.fullmatch(r"[0-9a-f]{40}", m["commit"])):
            raise ValueError
        if not (isinstance(m["sha256"], str) and re.fullmatch(r"[0-9a-f]{64}", m["sha256"])):
            raise ValueError
        if not (isinstance(m["size"], int) and 0 < m["size"] <= MAX_TARBALL):
            raise ValueError
    except UpdateError:
        raise
    except (ValueError, KeyError, TypeError) as exc:
        raise UpdateError("The release's details were malformed, so it was not installed.") from exc
    return m


def latest_release(fetcher=None) -> dict:
    fetcher = fetcher or fetch
    return verify_manifest(fetcher("bridge.json", MAX_MANIFEST), fetcher("bridge.json.sig", 4096))


def read_tarball(fetcher, manifest: dict) -> bytes:
    data = fetcher("nanit-bridge.tar.gz", manifest["size"])
    if len(data) != manifest["size"] or hashlib.sha256(data).hexdigest() != manifest["sha256"]:
        raise UpdateError("The download didn't match the signed release, so it was not installed.")
    return data


def unpack(tar_path: Path, dest: Path) -> None:
    """Unpack a release into `dest`, dropping its single top folder. Only plain files and folders;
    anything that would land outside `dest` (absolute path, `..`, a link) stops the whole thing."""
    dest.mkdir(parents=True, exist_ok=True)
    total = 0
    with tarfile.open(tar_path, "r:gz") as tar:
        members = tar.getmembers()
        tops = {m.name.split("/", 1)[0] for m in members if m.name not in ("", ".")}
        if len(tops) != 1:
            raise UpdateError("The download wasn't laid out as expected, so it was not installed.")
        for m in members:
            parts = m.name.split("/")
            if m.name.startswith("/") or ".." in parts or "\\" in m.name or "\x00" in m.name:
                raise UpdateError("The download had a file outside its folder, so it was not installed.")
            if not (m.isfile() or m.isdir()):
                raise UpdateError("The download had a link or special file, so it was not installed.")
        for m in members:
            rel = "/".join(m.name.split("/")[1:])
            if not rel:
                continue
            target = dest / rel
            if m.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            total += m.size
            if total > MAX_UNPACKED:
                raise UpdateError("The download unpacked bigger than expected, so it was dropped.")
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "wb") as out:
                shutil.copyfileobj(tar.extractfile(m), out)
            os.chmod(target, 0o755 if m.mode & 0o111 else 0o644)


# ---------------------------------------------------------------------------
# the folder being updated
# ---------------------------------------------------------------------------

def protected(rel: str) -> bool:
    parts = rel.split("/")
    top = parts[0]
    if top in PROTECTED_TOP or "__pycache__" in parts:
        return True
    return len(parts) == 1 and (top.startswith(".env.") or re.fullmatch(r"state.*\.(json|tmp)", top) is not None)


def release_files(src: Path) -> list[str]:
    out = []
    for root, dirs, files in os.walk(src):
        for d in dirs:
            if (Path(root) / d).is_symlink():
                raise UpdateError("The new version had a link, so it was not installed.")
        for name in files:
            full = Path(root) / name
            if full.is_symlink() or not full.is_file():
                raise UpdateError("The new version had a link or special file, so it was not installed.")
            rel = full.relative_to(src).as_posix()
            if not protected(rel):
                out.append(rel)
    return sorted(out)


def venv_python(folder: Path) -> str:
    py = Path(folder) / ".venv" / "bin" / "python"
    return str(py) if os.access(py, os.X_OK) else sys.executable


def _update_dir(folder: Path) -> Path:
    d = Path(folder) / ".update"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write_json(path: Path, value) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value))
    os.replace(tmp, path)


@contextmanager
def lock(folder: Path):
    f = open(_update_dir(folder) / "lock", "w")
    try:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise UpdateError("An update is already running.") from exc
        yield
    finally:
        f.close()


def requirements_hash(folder: Path) -> str:
    h = hashlib.sha256()
    for name in bootguard.REQUIREMENTS:
        try:
            h.update((Path(folder) / name).read_bytes())
        except OSError:
            pass
        h.update(b"\0")
    return h.hexdigest()


def _recorded_hash(folder: Path) -> str | None:
    try:
        return (Path(folder) / ".update" / "requirements.sha").read_text().strip() or None
    except OSError:
        return None


def _record_hash(folder: Path, value: str) -> None:
    (_update_dir(folder) / "requirements.sha").write_text(value)


def ensure_requirements(folder: Path, install=None) -> bool:
    """Install the folder's requirements unless they're already what was last installed.
    Returns True if it installed them."""
    install = install or bootguard.install_requirements
    now = requirements_hash(folder)
    if _recorded_hash(folder) == now:
        return False
    if not install(folder):
        raise UpdateError("The bridge's parts couldn't be installed. Check the internet connection and try again.")
    _record_hash(folder, now)
    return True


def preflight(folder: Path, src: Path) -> None:
    """The new source has to import, in this folder's own Python, before anything is replaced."""
    code = ("import sys; sys.path.insert(0, sys.argv[1]); "
            "import bootguard, updater, version, bridge, streamer, local_api")
    try:
        res = subprocess.run([venv_python(folder), "-c", code, str(src)], cwd=str(src), capture_output=True,
                             text=True, timeout=180, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UpdateError("The new version couldn't be tried out here, so it was not installed.") from exc
    if res.returncode != 0:
        raise UpdateError("The new version didn't load on this computer, so it was not installed.")


def _git(folder: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True,
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})


def git_ready(folder: Path) -> str:
    """HEAD's commit, if this clone is one the updater may move. Otherwise says why not."""
    branch = _git(folder, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if branch != "main":
        where = f"the branch {branch}" if branch and branch != "HEAD" else "no branch"
        raise Unsupported(f"This copy is on {where}, not main, so it doesn't update itself.")
    if _git(folder, "status", "--porcelain", "--untracked-files=no").stdout.strip():
        raise Unsupported("Files in this copy have been changed, so it doesn't update itself.")
    return _git(folder, "rev-parse", "HEAD").stdout.strip()


def git_state(folder: Path, commit: str) -> str:
    """'current' (HEAD has it), 'behind' (a fast-forward gets there); raises Unsupported if diverged."""
    head = git_ready(folder)
    if _git(folder, "cat-file", "-e", commit + "^{commit}").returncode != 0:
        _git(folder, "fetch", "-q", "origin", "main")
        if _git(folder, "cat-file", "-e", commit + "^{commit}").returncode != 0 \
                and _git(folder, "fetch", "-q", "origin", commit).returncode != 0:
            raise UpdateError("Couldn't get the update from GitHub.")
    if _git(folder, "merge-base", "--is-ancestor", commit, head).returncode == 0:
        return "current"
    if _git(folder, "merge-base", "--is-ancestor", head, commit).returncode == 0:
        return "behind"
    raise Unsupported("This copy has changes GitHub's version doesn't, so it doesn't update itself.")


# ---------------------------------------------------------------------------
# check and apply
# ---------------------------------------------------------------------------

def _result(status: str, folder: Path, latest: str | None, message: str | None = None, version: str | None = None) -> dict:
    out = {"status": status, "version": version or installed_version(folder), "latest": latest}
    if message:
        out["message"] = message
    return out


def kind_of(folder: Path) -> str:
    return "git" if (Path(folder) / ".git").exists() else "folder"


def check(folder: Path, fetcher=None) -> dict:
    folder = Path(folder).resolve()
    m = latest_release(fetcher)
    latest, cur = m["version"], installed_version(folder)
    if latest in bootguard.bad_versions(folder):
        return _result("current", folder, latest, f"{latest} didn't start on this computer, so it's skipped.")
    if parse_version(latest) <= parse_version(cur):
        return _result("current", folder, latest)
    if kind_of(folder) == "git" and git_state(folder, m["commit"]) == "current":
        return _result("current", folder, latest)
    return _result("available", folder, latest)


def apply(folder: Path, source: Path | None = None, fetcher=None, emit=None, run_preflight=None,
          install=None) -> dict:
    """Install the newest signed release (or the verified unpacked one in `source`). Returns the final result.
    `install(folder, files_from)` puts requirements in; tests pass their own."""
    folder = Path(folder).resolve()
    with lock(folder):
        return _apply(folder, source, fetcher, emit or (lambda d: None), run_preflight or preflight,
                      install or bootguard.install_requirements)


def _apply(folder, source, fetcher, emit, run_preflight, install) -> dict:
    kind = kind_of(folder)
    cur = installed_version(folder)
    tmp = Path(tempfile.mkdtemp(prefix="staging-", dir=_update_dir(folder)))
    try:
        commit = manifest = None
        if source is not None:
            if kind == "git":
                raise Unsupported("This copy is a git clone: update it with git pull.")
            src = Path(source).resolve()
            new = version_in(src)
            if not new:
                raise UpdateError("That folder isn't a bridge release.")
            parse_version(new)
        else:
            manifest = latest_release(fetcher)
            new, commit = manifest["version"], manifest["commit"]
        if new in bootguard.bad_versions(folder):
            return _result("current", folder, new, f"{new} didn't start on this computer, so it's skipped.")
        if parse_version(new) <= parse_version(cur):
            return _result("current", folder, new)

        if bootguard.pending(folder):
            raise UpdateError("The last update is still being checked. Try again in a few minutes.")
        prev_commit = None
        if source is None:
            src = tmp / "new"
            if kind == "git":
                if git_state(folder, commit) == "current":
                    return _result("current", folder, new)
                prev_commit = git_ready(folder)
                emit(_result("installing", folder, new))
                archive = tmp / "release.tar"
                with open(archive, "wb") as f:
                    if subprocess.run(["git", "-C", str(folder), "archive", "--prefix=r/", commit], stdout=f,
                                      stderr=subprocess.DEVNULL).returncode != 0:
                        raise UpdateError("Couldn't get the update from GitHub.")
                with tarfile.open(archive) as t:
                    if hasattr(tarfile, "data_filter"):
                        t.extractall(tmp / "git", filter="data")
                    else:
                        t.extractall(tmp / "git")
                src = tmp / "git" / "r"
            else:
                emit(_result("downloading", folder, new))
                (tmp / "release.tar.gz").write_bytes(read_tarball(fetcher or fetch, manifest))
                emit(_result("installing", folder, new))
                unpack(tmp / "release.tar.gz", src)
            if version_in(src) != new:
                raise UpdateError("The download's version didn't match the signed release, so it was not installed.")
        else:
            emit(_result("installing", folder, new))

        old_hash = _recorded_hash(folder) or requirements_hash(folder)
        new_hash = requirements_hash(src)
        changed = new_hash != old_hash
        if changed and not install(folder, src):
            raise UpdateError("The new version's parts couldn't be installed. Check the internet connection and try again.")
        run_preflight(folder, src)

        if kind == "git":
            _write_json(_update_dir(folder) / "pending.json", {
                "kind": "git", "version": new, "previous_version": cur, "previous_commit": prev_commit,
                "requirements_changed": changed, "starts": 0, "applied_at": int(time.time())})
            if _git(folder, "merge", "--ff-only", commit).returncode != 0:
                (_update_dir(folder) / "pending.json").unlink(missing_ok=True)
                raise UpdateError("Couldn't move this copy to the new version.")
        else:
            _swap(folder, src, new, cur, changed)
        if changed:
            _record_hash(folder, new_hash)
        return _result("updated", folder, new, version=new)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _swap(folder: Path, src: Path, new: str, cur: str, requirements_changed: bool) -> None:
    files = release_files(src)
    manifest_path = _update_dir(folder) / "manifest.json"
    try:
        old_manifest = json.loads(manifest_path.read_text())
    except (OSError, ValueError):
        old_manifest = None
    old_files = [f for f in (old_manifest or {}).get("files", []) if isinstance(f, str)]
    # Only files an earlier update put here are removed when a release drops them.
    removed = [f for f in old_files if f not in files and not protected(f) and (folder / f).is_file()]
    prev = _update_dir(folder) / "previous"
    shutil.rmtree(prev, ignore_errors=True)
    restore, added = [], []
    for rel in files + removed:
        dst = folder / rel
        if dst.is_dir():
            raise UpdateError("A folder is in the way of a file in the new version, so it was not installed.")
        if dst.is_file():
            (prev / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dst, prev / rel)
            restore.append(rel)
        elif rel in files:
            added.append(rel)
    pend = {"kind": "folder", "version": new, "previous_version": cur, "restore": restore, "added": added,
            "previous_manifest": old_manifest, "requirements_changed": requirements_changed, "starts": 0,
            "applied_at": int(time.time())}
    _write_json(_update_dir(folder) / "pending.json", pend)
    try:
        for rel in files:
            dst = folder / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            part = dst.with_name(dst.name + ".new")
            shutil.copyfile(src / rel, part)
            os.chmod(part, (src / rel).stat().st_mode & 0o777)
            os.replace(part, dst)
        for rel in removed:
            (folder / rel).unlink(missing_ok=True)
            parent = (folder / rel).parent
            while parent != folder and parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent
        _write_json(manifest_path, {"version": new, "files": files})
    except Exception:
        bootguard.rollback(folder, pend, mark=False)
        raise


# ---------------------------------------------------------------------------
# background bridge
# ---------------------------------------------------------------------------

def restart_background(run=subprocess.run, system=platform.system, uid=os.getuid) -> str | None:
    """Restart the bridge if it runs in the background (launchd on a Mac, the systemd user unit on Linux).
    Returns "launchd" or "systemd", or None if nothing was running."""
    try:
        if system() == "Darwin":
            target = f"gui/{uid()}/{LABEL}"
            if run(["launchctl", "print", target], capture_output=True, text=True).returncode != 0:
                return None
            run(["launchctl", "kickstart", "-k", target], capture_output=True, text=True)
            return "launchd"
        if run(["systemctl", "--user", "is-active", "--quiet", SYSTEMD_UNIT],
               capture_output=True, text=True).returncode != 0:
            return None
        run(["systemctl", "--user", "restart", SYSTEMD_UNIT], capture_output=True, text=True)
        return "systemd"
    except OSError:
        return None


def keep_updated(folder: Path, write_env, restart=restart_background, fetcher=None, install=None,
                 run_preflight=None) -> str:
    """`bridge.py update --keep-updated`: turn updates on, finish what a `git pull` left undone, restart.
    Returns the one sentence to print."""
    write_env("NANIT_AUTO_UPDATE", "1")
    folder = Path(folder).resolve()
    parts = []
    try:
        if ensure_requirements(folder, (lambda f: install(f, None)) if install else None):
            parts.append("installed what it needs")
    except UpdateError as exc:
        return f"Updates are on, but the bridge couldn't finish: {str(exc)[0].lower() + str(exc)[1:]}"
    result = None
    try:
        result = apply(folder, fetcher=fetcher, install=install, run_preflight=run_preflight)
    except UpdateError as exc:
        parts.append(f"couldn't look for a newer version ({str(exc).rstrip('.')})")
    if result and result["status"] == "updated":
        parts.insert(0, f"updated to {result['version']}")
    elif result:
        parts.insert(0, f"is on {result['version']}")
    where = restart()
    parts.append("will keep itself up to date")
    if where:
        return "The bridge " + _join(parts + ["restarted in the background"]) + "."
    return ("The bridge " + _join(parts) + ", but it isn't running in the background: start it with ./install.sh, "
            "or run .venv/bin/python bridge.py watch.")


def _join(parts: list[str]) -> str:
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


# ---------------------------------------------------------------------------
# automatic updates inside `watch`
# ---------------------------------------------------------------------------

class Controller:
    """The choice, what's waiting and when to look again. `idle(asked)` says whether it's a good time to
    restart; `asked` is True when a person asked for this update just now."""

    def __init__(self, folder: Path, *, write_env, idle=lambda asked=False: True, check_fn=None, apply_fn=None,
                 clock=time.monotonic, rand=random.random, log=print, environ=None):
        self.folder = Path(folder)
        self.write_env = write_env
        self.idle = idle
        self.check_fn = check_fn or check
        self.apply_fn = apply_fn or apply
        self.clock = clock
        self.rand = rand
        self.log = log
        self.environ = os.environ if environ is None else environ
        self.latest: str | None = None
        self.available = False
        self.requested = False
        self.state = "idle"
        self.message: str | None = None
        self.next_check = clock() + 60 + rand() * 60  # shortly after start
        self.restart = False

    @property
    def choice(self) -> str:
        return {"1": "on", "0": "off"}.get(str(self.environ.get("NANIT_AUTO_UPDATE", "")).strip(), "unset")

    def status(self) -> dict:
        return {"auto": self.choice == "on", "choice": self.choice, "latest": self.latest,
                "state": self.state, "message": self.message}

    def configure(self, auto: bool | None = None, now: bool | None = None) -> dict:
        if auto is not None:
            value = "1" if auto else "0"
            self.write_env("NANIT_AUTO_UPDATE", value)
            self.environ["NANIT_AUTO_UPDATE"] = value
            if auto:
                self.next_check = min(self.next_check, self.clock() + 5)
            else:
                self.available = False
                if not self.requested:
                    self.state, self.message = "idle", None
        if now:
            self.requested = True
            self.next_check = 0.0
        return self.status()

    def step(self) -> None:
        """Look at the clock and the house, once. Blocking: run it in a thread."""
        if self.restart or not (self.choice == "on" or self.requested):
            return
        t = self.clock()
        if not self.available and t >= self.next_check:
            self.next_check = t + DAY + (self.rand() - 0.5) * 4 * 3600
            try:
                res = self.check_fn(self.folder)
            except Unsupported as exc:
                self.state, self.message, self.requested = "unsupported", str(exc), False
                return
            except Exception as exc:
                self._failed(exc)
                return
            self.latest = res.get("latest")
            self.message = res.get("message")
            if res["status"] == "available":
                self.available = True
            else:
                self.state, self.requested = "idle", False
                return
        if not self.available:
            return
        if not self.idle(self.requested):
            self.state = "waiting"
            return
        self.state, self.message = "installing", None
        try:
            res = self.apply_fn(self.folder)
        except Unsupported as exc:
            self.state, self.message, self.available, self.requested = "unsupported", str(exc), False, False
            return
        except Exception as exc:
            self._failed(exc)
            return
        self.available = False
        self.requested = False
        if res.get("status") == "updated":
            self.log(f"Updated to {res['version']}. Restarting to use it.")
            self.restart = True
            self.state = "idle"
        else:
            self.state, self.message = "idle", res.get("message")

    def _failed(self, exc: Exception) -> None:
        self.state, self.message = "failed", str(exc) or "The update didn't work."
        self.available = False
        self.requested = False
        self.next_check = max(self.next_check, self.clock() + DAY)
        self.log(f"Couldn't update ({self.message}). Trying again tomorrow.")


# ---------------------------------------------------------------------------
# command line
# ---------------------------------------------------------------------------

def emit(obj: dict) -> None:
    print(json.dumps(obj, separators=(",", ":")), flush=True)


def run_cli(command: str, folder: Path, source: Path | None = None, fetcher=None, **kw) -> int:
    folder = Path(folder).resolve()
    try:
        if command == "check":
            emit(check(folder, fetcher))
        else:
            emit(apply(folder, source, fetcher, emit=emit, **kw))
    except UpdateError as exc:
        emit(_result("error", folder, None, str(exc)))
    except Exception:
        emit(_result("error", folder, None, "The update didn't work. Nothing was changed."))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="updater.py")
    ap.add_argument("command", choices=["check", "apply"])
    ap.add_argument("--folder", default=str(Path(__file__).resolve().parent))
    ap.add_argument("--source", help="an unpacked release that has already been verified")
    args = ap.parse_args(argv)
    return run_cli(args.command, Path(args.folder), Path(args.source) if args.source else None)


if __name__ == "__main__":
    sys.exit(main())
