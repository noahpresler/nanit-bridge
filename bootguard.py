"""Standard library only, imports nothing from this project: it runs first, before any code that an
update could have broken.

A new version is "pending" until it is healthy. Each start of `bridge.py watch` while pending adds one
to `starts` in .update/pending.json; the third start finds two unhealthy ones behind it, puts the
previous version back (plain folder: the files in .update/previous; git clone: the previous commit),
remembers the bad version in .update/bad.json and starts again. `healthy()` ends the wait.
"""
import json
import os
import shutil
import subprocess
import sys

LIMIT = 2  # starts that may end without becoming healthy before the update is undone
REQUIREMENTS = ("requirements.txt", "requirements-video.txt")


def _dir(folder):
    return os.path.join(str(folder), ".update")


def _read(path):
    try:
        with open(path) as f:
            value = json.load(f)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def _write(path, value):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(value, f)
    os.replace(tmp, path)


def pending(folder):
    return _read(os.path.join(_dir(folder), "pending.json"))


def bad_versions(folder):
    value = _read(os.path.join(_dir(folder), "bad.json")) or {}
    return [str(v) for v in value.get("versions", [])]


def mark_bad(folder, version):
    if version and version not in bad_versions(folder):
        _write(os.path.join(_dir(folder), "bad.json"), {"versions": bad_versions(folder) + [str(version)]})


def healthy(folder):
    """The new version works: stop watching it and drop the copy of the old one."""
    p = os.path.join(_dir(folder), "pending.json")
    if os.path.exists(p):
        try:
            os.remove(p)
        except OSError:
            pass
        shutil.rmtree(os.path.join(_dir(folder), "previous"), ignore_errors=True)


def forgive(folder):
    """The start ended in a handled error (no Nanit, no internet), not a crash: it doesn't count."""
    pend = pending(folder)
    if pend and int(pend.get("starts", 0)) > 0:
        pend["starts"] = int(pend["starts"]) - 1
        _write(os.path.join(_dir(folder), "pending.json"), pend)


def install_requirements(folder, files_from=None, names=REQUIREMENTS):
    """Install the requirements files (from `files_from`, default `folder`) into `folder`'s venv:
    pip, or uv when the venv has no pip."""
    folder = str(folder)
    files_from = str(files_from or folder)
    py = os.path.join(folder, ".venv", "bin", "python")
    py = py if os.access(py, os.X_OK) else sys.executable
    ok = True
    for name in names:
        path = os.path.join(files_from, name)
        if not os.path.exists(path):
            continue
        cmd = [py, "-m", "pip", "install", "-q", "-r", path]
        pip = subprocess.run([py, "-m", "pip", "--version"], capture_output=True).returncode == 0
        if not pip:
            uv = os.path.join(folder, "tools", "uv")
            uv = uv if os.path.exists(uv) else shutil.which("uv")
            if not uv:
                ok = ok and name != REQUIREMENTS[0]
                continue
            cmd = [uv, "pip", "install", "-q", "-p", py, "-r", path]
        done = subprocess.run(cmd, capture_output=True)
        if done.returncode != 0 and name == REQUIREMENTS[0]:
            ok = False
    return ok


def _git(folder, *args):
    return subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True)


def rollback(folder, pend, mark=True):
    """Put the previous version back. Returns True if it did. `mark` remembers the version as bad."""
    folder = str(folder)
    if mark:
        mark_bad(folder, pend.get("version"))
    if pend.get("kind") == "git":
        prev = pend.get("previous_commit")
        if not prev or _git(folder, "reset", "--hard", prev).returncode != 0:
            return False
    else:
        prev_dir = os.path.join(_dir(folder), "previous")
        for rel in pend.get("restore", []):
            src = os.path.join(prev_dir, rel)
            dst = os.path.join(folder, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst + ".new")
            os.replace(dst + ".new", dst)
        for rel in pend.get("added", []):
            try:
                os.remove(os.path.join(folder, rel))
            except OSError:
                pass
        if pend.get("previous_manifest") is not None:
            _write(os.path.join(_dir(folder), "manifest.json"), pend["previous_manifest"])
        else:
            try:
                os.remove(os.path.join(_dir(folder), "manifest.json"))
            except OSError:
                pass
    if pend.get("requirements_changed"):
        install_requirements(folder)
        try:
            os.remove(os.path.join(_dir(folder), "requirements.sha"))
        except OSError:
            pass
    healthy(folder)
    return True


def run(folder, argv=None, reexec=os.execv):
    """Called first thing by `bridge.py watch`. Counts this start, or undoes the update and starts again."""
    argv = sys.argv if argv is None else argv
    if "watch" not in argv[1:]:
        return False
    pend = pending(folder)
    if not pend:
        return False
    starts = int(pend.get("starts", 0))
    if starts >= LIMIT:
        if rollback(folder, pend):
            print("The update didn't start, so the bridge went back to the version before it.", file=sys.stderr, flush=True)
            reexec(sys.executable, [sys.executable] + list(argv))
            return True
        return False
    pend["starts"] = starts + 1
    _write(os.path.join(_dir(folder), "pending.json"), pend)
    return False
