"""Update a Vercel copy of nanit-bridge from the newest signed release.

Run by .github/workflows/update-from-upstream.yml inside the copy's own
repository checkout. Standard library plus `cryptography`. It imports nothing
from the copy, and nothing downloaded is run: the release is checked first
(Ed25519 signature over the exact bytes of bridge.json, then the tarball's
sha256 and size), and then only read and copied as files.

    python vercel_update.py run --repo . [--push] [--adopt]

Exit status: 0 for current / updated / stopped on a conflict (all handled),
1 for anything that went wrong (bad signature, download failed, ...).
The last stdout line is always one JSON object with "status".
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import tarfile
import urllib.request

# Same public key as SPARKLE_PUBLIC_KEY in mac/scripts/build-app.sh.
PUBLIC_KEY = "Sg8+s04U1aHR5qqyqaNVTAR4Hs7Q5Gp9r9BDsPgRpDc="
UPSTREAM_GIT = "https://github.com/noahpresler/nanit-bridge.git"
BASE_URL = "https://github.com/noahpresler/nanit-bridge/releases/latest/download/"
MANIFEST = ".nanit-release.json"
MAX_TARBALL = 200 * 1024 * 1024
MAX_FILE = 100 * 1024 * 1024
# Never overlaid: the copy's own workflows (GITHUB_TOKEN can't push them), git
# metadata, and this updater's bookkeeping.
SKIP_PREFIXES = (".github/", ".git/")
SKIP_FILES = (MANIFEST,)


class UpdateError(Exception):
    pass


# ---------- verification ----------

def verify_signature(bridge_json: bytes, sig_b64: bytes, public_key_b64: str = PUBLIC_KEY) -> None:
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError as e:
        raise UpdateError("the cryptography package is missing") from e
    try:
        sig = base64.b64decode(sig_b64.strip(), validate=True)
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key_b64))
    except Exception as e:
        raise UpdateError("signature or key is not valid base64") from e
    try:
        key.verify(sig, bridge_json)
    except InvalidSignature as e:
        raise UpdateError("release signature does not match") from e


def parse_release(bridge_json: bytes) -> dict:
    try:
        meta = json.loads(bridge_json)
        version = meta["version"]
        sha = meta["sha256"]
        size = meta["size"]
        commit = meta.get("commit", "")
    except Exception as e:
        raise UpdateError("bridge.json is malformed") from e
    if not (isinstance(version, str) and re.fullmatch(r"\d+(\.\d+){0,3}", version)):
        raise UpdateError("bridge.json has an odd version")
    if not (isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha)):
        raise UpdateError("bridge.json has an odd sha256")
    if not (isinstance(size, int) and not isinstance(size, bool) and 0 < size <= MAX_TARBALL):
        raise UpdateError("bridge.json has an odd size")
    return {"version": version, "sha256": sha, "size": size, "commit": str(commit)}


def verify_tarball(tarball: bytes, meta: dict) -> None:
    if len(tarball) != meta["size"]:
        raise UpdateError("tarball size does not match bridge.json")
    if hashlib.sha256(tarball).hexdigest() != meta["sha256"]:
        raise UpdateError("tarball sha256 does not match bridge.json")


def version_tuple(v: str):
    return tuple(int(p) for p in v.split("."))


def installed_version(repo: str, manifest: dict | None) -> str | None:
    """version.py wins; else the manifest's; else None, which is older than any release."""
    try:
        with open(os.path.join(repo, "version.py"), encoding="utf-8") as f:
            m = re.search(r"""^VERSION\s*=\s*["']([\d.]+)["']""", f.read(), re.M)
        if m:
            return m.group(1)
    except OSError:
        pass
    if manifest and isinstance(manifest.get("version"), str):
        return manifest["version"]
    return None


# ---------- unpacking ----------

def _safe_rel(name: str) -> str:
    if not name or name.startswith("/") or "\\" in name or "\x00" in name:
        raise UpdateError(f"unsafe path in tarball: {name!r}")
    parts = name.rstrip("/").split("/")
    if any(p in ("..", "") for p in parts if p != "."):
        raise UpdateError(f"unsafe path in tarball: {name!r}")
    return "/".join(p for p in parts if p != ".")


def read_release_files(tarball: bytes) -> dict:
    """{relative path: (bytes, executable)} for a single-top-folder tarball.

    Only regular files and directories are accepted; links, devices and any path
    that could leave the folder make the whole release refused. Nothing is
    written to disk here."""
    files = {}
    tops = set()
    with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:*") as tar:
        for m in tar:
            if m.name == "pax_global_header" or m.type == tarfile.XGLTYPE:
                continue
            if m.issym() or m.islnk() or m.isdev() or m.isfifo():
                raise UpdateError(f"link or device in tarball: {m.name!r}")
            rel_full = _safe_rel(m.name)
            if not rel_full:
                continue
            top, _, rest = rel_full.partition("/")
            tops.add(top)
            if m.isdir():
                continue
            if not m.isreg():
                raise UpdateError(f"unsupported entry in tarball: {m.name!r}")
            if not rest:
                raise UpdateError("file outside the single top folder")
            if m.size > MAX_FILE:
                raise UpdateError(f"file too large in tarball: {rest}")
            if rest in files:
                raise UpdateError(f"duplicate path in tarball: {rest}")
            data = tar.extractfile(m).read()
            files[rest] = (data, bool(m.mode & stat.S_IXUSR))
    if len(tops) != 1:
        raise UpdateError("tarball must have exactly one top folder")
    if not files:
        raise UpdateError("tarball is empty")
    for rel in files:
        _safe_rel(rel)
    return files


# ---------- overlay ----------

def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_manifest(repo: str) -> dict | None:
    try:
        with open(os.path.join(repo, MANIFEST), encoding="utf-8") as f:
            m = json.load(f)
        if isinstance(m, dict) and isinstance(m.get("files"), dict):
            return m
    except (OSError, ValueError):
        pass
    return None


def skipped(rel: str) -> bool:
    return rel in SKIP_FILES or rel.startswith(SKIP_PREFIXES)


def _inside(repo: str, rel: str) -> str:
    root = os.path.realpath(repo)
    path = os.path.realpath(os.path.join(root, rel))
    if os.path.commonpath([root, path]) != root:
        raise UpdateError(f"path escapes the repo: {rel}")
    # A symlinked directory in the copy must not redirect writes.
    cur = root
    for part in rel.split("/")[:-1]:
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            raise UpdateError(f"symlink in the way: {rel}")
    if os.path.islink(os.path.join(root, rel)):
        raise UpdateError(f"symlink in the way: {rel}")
    return os.path.join(root, rel)


def plan_overlay(repo: str, release: dict, manifest: dict | None, adopt: bool, history=None) -> dict:
    """Decide, without writing, what to add/replace/remove and what conflicts.

    baseline = the hash the release before this one shipped for a file, from the
    manifest recorded at the last update. A file is "edited by the owner" when
    it differs from that baseline. With no manifest there is no baseline: a file
    that already exists and differs is treated as possibly edited, and stops the
    update, unless the owner asked to adopt (take the release's version).

    Without a manifest the baseline comes from upstream's git history instead
    (`history.lookup`): a differing file whose git blob id was once upstream's
    content at that path is unedited and is replaced; any other is an edit."""
    base = (manifest or {}).get("files", {})
    have_baseline = manifest is not None
    write, conflicts, kept, remove, notices = [], [], [], [], []
    unknown = {}  # no manifest: rel -> bytes, decided by upstream history below
    for rel in sorted(release):
        if skipped(rel):
            if rel.startswith(".github/"):
                path = os.path.join(repo, rel)
                try:
                    with open(path, "rb") as f:
                        cur = f.read()
                except OSError:
                    cur = None
                if cur != release[rel][0]:
                    notices.append(rel)
            continue
        data, _exe = release[rel]
        path = _inside(repo, rel)
        try:
            with open(path, "rb") as f:
                cur = f.read()
        except FileNotFoundError:
            cur = None
        except (IsADirectoryError, NotADirectoryError):
            conflicts.append(rel)
            continue
        new_h = sha(data)
        if cur is None:
            write.append(rel)
            continue
        cur_h = sha(cur)
        if cur_h == new_h:
            continue
        if adopt:
            write.append(rel)
        elif not have_baseline:
            unknown[rel] = cur
        elif rel not in base:
            conflicts.append(rel)  # file the updater never shipped, now in the release
        elif cur_h == base[rel]:
            write.append(rel)  # unedited since the last update
        elif new_h == base[rel]:
            kept.append(rel)  # release did not change it; owner's edit stays
        else:
            conflicts.append(rel)
    if have_baseline:
        for rel, old_h in sorted(base.items()):
            if rel in release or skipped(rel):
                continue
            path = _inside(repo, rel)
            try:
                with open(path, "rb") as f:
                    cur_h = sha(f.read())
            except OSError:
                continue
            if cur_h == old_h:
                remove.append(rel)
            else:
                kept.append(rel)
    if not have_baseline and not adopt:
        gone = {}  # tracked files the release no longer has
        for rel in _tracked(repo):
            if rel in release or skipped(rel) or rel in unknown:
                continue
            try:
                with open(_inside(repo, rel), "rb") as f:
                    gone[rel] = f.read()
            except (OSError, UpdateError):
                continue
        if unknown or gone:
            if history is None:
                raise UpdateError("upstream history is needed and not available")
            seen = history.lookup(list(unknown) + list(gone))
            for rel, cur in unknown.items():
                (write if _known(cur, seen.get(rel, ())) else conflicts).append(rel)
            for rel, cur in gone.items():
                if _known(cur, seen.get(rel, ())):
                    remove.append(rel)
    return {"write": write, "conflicts": conflicts, "kept": kept, "remove": remove, "workflow_changed": notices}


def blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _known(data: bytes, ids) -> bool:
    """Was this content, or its line-ending twin, ever upstream's at that path?
    (The exec bit is not part of a blob id, so it never matters here.)"""
    if blob_id(data) in ids:
        return True
    lf = data.replace(b"\r\n", b"\n")
    crlf = lf.replace(b"\n", b"\r\n")
    return blob_id(lf) in ids or blob_id(crlf) in ids


def _tracked(repo: str) -> list:
    r = subprocess.run(["git", "-C", repo, "ls-files", "-z"], capture_output=True)
    if r.returncode != 0:
        return []
    return [p for p in r.stdout.decode("utf-8", "replace").split("\0") if p]


class History:
    """Blob ids upstream's main ever had at given paths. Ids only: the clone is
    blobless, bare, in a temp folder, and nothing in it is checked out or run."""

    def __init__(self, url: str):
        self.url = url
        self._dir = None

    def _clone(self):
        import tempfile
        self._dir = tempfile.mkdtemp(prefix="nanit-history-")
        r = subprocess.run(
            ["git", "clone", "--quiet", "--bare", "--filter=blob:none", "--single-branch",
             "--branch", "main", "--no-tags", self.url, self._dir],
            capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            raise UpdateError("could not fetch nanit-bridge history: " + r.stderr.strip()[:200])

    def lookup(self, paths: list) -> dict:
        if self._dir is None:
            self._clone()
        out = {}
        # -m and --full-history: a merge's changes against each parent count.
        r = subprocess.run(
            ["git", "-C", self._dir, "log", "-m", "--full-history", "--raw", "--no-abbrev",
             "--no-renames", "-z", "--format=", "--", *paths],
            capture_output=True, timeout=300)
        if r.returncode != 0:
            raise UpdateError("could not read nanit-bridge history")
        parts = r.stdout.decode("utf-8", "replace").split("\0")
        i = 0
        while i < len(parts):
            meta = parts[i]
            if not meta.startswith(":"):
                i += 1
                continue
            fields = meta[1:].split()
            if len(fields) < 5 or i + 1 >= len(parts):
                i += 1
                continue
            old, new, status = fields[2], fields[3], fields[4]
            path = parts[i + 1]
            out.setdefault(path, set()).update(x for x in (old, new) if set(x) != {"0"})
            i += 2
        return out

    def close(self):
        if self._dir:
            import shutil
            shutil.rmtree(self._dir, ignore_errors=True)
            self._dir = None


def apply_overlay(repo: str, release: dict, plan: dict, meta: dict) -> None:
    for rel in plan["write"]:
        data, exe = release[rel]
        path = _inside(repo, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".nanit-new"
        with open(tmp, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o755 if exe else 0o644)
        os.replace(tmp, path)
    for rel in plan["remove"]:
        path = _inside(repo, rel)
        os.remove(path)
        d = os.path.dirname(path)
        try:
            while os.path.realpath(d) != os.path.realpath(repo):
                os.rmdir(d)
                d = os.path.dirname(d)
        except OSError:
            pass
    files = {rel: sha(release[rel][0]) for rel in release if not skipped(rel)}
    with open(os.path.join(repo, MANIFEST), "w", encoding="utf-8") as f:
        json.dump({"version": meta["version"], "commit": meta["commit"], "files": files}, f, indent=1, sort_keys=True)
        f.write("\n")


# ---------- fetching ----------

def fetch(name: str, assets_dir: str | None) -> bytes:
    if assets_dir:
        with open(os.path.join(assets_dir, name), "rb") as f:
            return f.read()
    # The URL is fixed. Nothing about it can be chosen by the caller.
    req = urllib.request.Request(BASE_URL + name, headers={"User-Agent": "nanit-bridge-vercel-update"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read(MAX_TARBALL + 1)
    if len(data) > MAX_TARBALL:
        raise UpdateError(f"{name} is too large")
    return data


# ---------- git ----------

def git(repo: str, *args: str, env: dict | None = None) -> str:
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, env=env)
    if r.returncode != 0:
        raise UpdateError(f"git {args[0]} failed: {r.stderr.strip()[:300]}")
    return r.stdout


def commit_and_push(repo: str, meta: dict, author_name: str, author_email: str, branch: str | None) -> str | None:
    git(repo, "add", "-A")
    if not git(repo, "status", "--porcelain").strip():
        return None
    env = dict(os.environ)
    # Author = repo owner. Vercel's Hobby plan deploys a private repo's commit
    # only when its author is the team owner.
    env.update(GIT_AUTHOR_NAME=author_name, GIT_AUTHOR_EMAIL=author_email,
               GIT_COMMITTER_NAME=author_name, GIT_COMMITTER_EMAIL=author_email)
    git(repo, "commit", "-q", "-m", f"Update nanit-bridge to {meta['version']}\n\nSigned release, checked by vercel_update.py.", env=env)
    head = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "push", "origin", f"HEAD:{branch or 'main'}")
    return head


# ---------- main flow ----------

def run(repo: str, assets_dir: str | None = None, adopt: bool = False, push: bool = False,
        author_name: str = "", author_email: str = "", branch: str | None = None,
        public_key: str = PUBLIC_KEY, history_url: str = UPSTREAM_GIT) -> dict:
    bridge_json = fetch("bridge.json", assets_dir)
    sig = fetch("bridge.json.sig", assets_dir)
    verify_signature(bridge_json, sig, public_key)
    meta = parse_release(bridge_json)

    manifest = load_manifest(repo)
    have = installed_version(repo, manifest)
    if have is not None:
        try:
            old = version_tuple(have)
        except ValueError:
            old = (0,)
    else:
        old = (0,)
    new = version_tuple(meta["version"])
    if new < old:
        raise UpdateError(f"release {meta['version']} is older than the installed {have}; not installing")
    if new == old and manifest is not None:
        return {"status": "current", "version": have, "latest": meta["version"]}

    tarball = fetch("nanit-bridge.tar.gz", assets_dir)
    verify_tarball(tarball, meta)
    release = read_release_files(tarball)

    history = History(history_url)
    try:
        plan = plan_overlay(repo, release, manifest, adopt, history)
    finally:
        history.close()
    out = {"version": have, "latest": meta["version"], "workflow_changed": plan["workflow_changed"]}
    if plan["conflicts"]:
        out.update(status="conflict", conflicts=plan["conflicts"], baseline=manifest is not None)
        return out
    apply_overlay(repo, release, plan, meta)
    head = None
    if push:
        head = commit_and_push(repo, meta, author_name or "nanit-bridge update",
                               author_email or "update@users.noreply.github.com", branch)
    changed = bool(plan["write"] or plan["remove"] or manifest is None or manifest.get("version") != meta["version"])
    out.update(status="updated" if (head or (changed and not push)) else "current", commit=head,
               written=len(plan["write"]), removed=len(plan["remove"]), kept=plan["kept"])
    return out


def issue_body(conflicts: list, baseline: bool, latest: str) -> str:
    lines = [f"nanit-bridge {latest} is out, and this copy wasn't updated.", ""]
    if baseline:
        lines += ["You changed these files, and the new release changes them too, so nothing was overwritten:", ""]
    else:
        lines += ["This copy has no record of what it was last updated from, so the updater can't tell your edits from older code in these files. Nothing was overwritten:", ""]
    lines += [f"- `{c}`" for c in conflicts]
    lines += ["", "To take the release's version of every file (your changes to the files above are lost), open **Actions**, choose **Update from nanit-bridge**, click **Run workflow**, tick **Replace changed files**, and run it. To keep your changes, merge the new version in by hand from the [release](https://github.com/noahpresler/nanit-bridge/releases/latest). Close this issue when you're done. A new one opens only after this one is closed."]
    return "\n".join(lines)


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--repo", default=".")
    r.add_argument("--assets-dir", help="read the three release files from here (tests)")
    r.add_argument("--adopt", action="store_true", help="take the release's version of changed files")
    r.add_argument("--push", action="store_true")
    r.add_argument("--branch")
    r.add_argument("--author-name", default="")
    r.add_argument("--author-email", default="")
    r.add_argument("--issue-body-file", help="write the issue text here when there is a conflict")
    a = p.parse_args(argv)
    try:
        out = run(a.repo, a.assets_dir, a.adopt, a.push, a.author_name, a.author_email, a.branch)
    except (UpdateError, OSError, subprocess.SubprocessError) as e:
        print(json.dumps({"status": "error", "message": str(e)}))
        return 1
    if out["status"] == "conflict" and a.issue_body_file:
        with open(a.issue_body_file, "w", encoding="utf-8") as f:
            f.write(issue_body(out["conflicts"], out["baseline"], out["latest"]))
    if out.get("workflow_changed"):
        print(f"note: the release changed {', '.join(out['workflow_changed'])}; GITHUB_TOKEN can't push .github, so those were left alone", file=sys.stderr)
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
