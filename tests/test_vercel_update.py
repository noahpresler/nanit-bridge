"""vercel_update.py: no network, throwaway Ed25519 key."""
import base64
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import vercel_update as vu  # noqa: E402

from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

KEY = Ed25519PrivateKey.generate()
PUB = base64.b64encode(KEY.public_key().public_bytes(
    serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode()


def make_tar(files, top="nanit-bridge-1.5.0", extra=None):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        d = tarfile.TarInfo(top + "/")
        d.type = tarfile.DIRTYPE
        d.mode = 0o755
        t.addfile(d)
        for rel, data in files.items():
            ti = tarfile.TarInfo(f"{top}/{rel}")
            ti.size = len(data)
            ti.mode = 0o755 if rel.endswith(".sh") else 0o644
            t.addfile(ti, io.BytesIO(data))
        for ti in extra or []:
            t.addfile(ti)
    return buf.getvalue()


def make_assets(dirpath, version, files, sign=True, key=KEY, tamper_tar=False, extra=None):
    tar = make_tar(files, extra=extra)
    meta = {"version": version, "commit": "a" * 40, "sha256": vu.sha(tar), "size": len(tar)}
    bj = json.dumps(meta).encode()
    with open(os.path.join(dirpath, "bridge.json"), "wb") as f:
        f.write(bj)
    with open(os.path.join(dirpath, "bridge.json.sig"), "wb") as f:
        f.write(base64.b64encode(key.sign(bj)) if sign else b"AAAA")
    if tamper_tar:
        tar = tar + b"x"
    with open(os.path.join(dirpath, "nanit-bridge.tar.gz"), "wb") as f:
        f.write(tar)


def sh(cwd, *a):
    return subprocess.run(a, cwd=cwd, check=True, capture_output=True, text=True).stdout


V1 = {"app.py": b"app1\n", "bridge.py": b"b1\n", "version.py": b'VERSION = "1.4.0"\n', "run.sh": b"#!/bin/sh\n", "old.py": b"old\n"}
V2 = {"app.py": b"app2\n", "bridge.py": b"b2\n", "version.py": b'VERSION = "1.5.0"\n', "run.sh": b"#!/bin/sh\n", "new.py": b"new\n"}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.assets = os.path.join(self.tmp.name, "assets")
        os.mkdir(self.assets)
        self.repo = os.path.join(self.tmp.name, "repo")
        os.mkdir(self.repo)

    def write(self, files):
        for rel, data in files.items():
            p = os.path.join(self.repo, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(data)

    def read(self, rel):
        with open(os.path.join(self.repo, rel), "rb") as f:
            return f.read()

    def exists(self, rel):
        return os.path.exists(os.path.join(self.repo, rel))

    def go(self, **kw):
        kw.setdefault("history_url", getattr(self, "history_url", os.path.join(self.tmp.name, "no-such-history.git")))
        return vu.run(self.repo, self.assets, public_key=PUB, **kw)

    def make_upstream(self, commits, merge=False):
        """A bare repo standing in for noahpresler/nanit-bridge main.
        commits: list of {path: bytes}; each is the full tree of one commit.
        merge=True adds a side branch merged in before the last commit."""
        work = os.path.join(self.tmp.name, "upstream-work")
        os.mkdir(work)
        sh(work, "git", "init", "-q", "-b", "main")
        for k, v in (("user.name", "U"), ("user.email", "u@example.com")):
            sh(work, "git", "config", k, v)

        def put(tree):
            for f in os.listdir(work):
                if f != ".git":
                    os.remove(os.path.join(work, f))
            for rel, data in tree.items():
                with open(os.path.join(work, rel), "wb") as f:
                    f.write(data)
            sh(work, "git", "add", "-A")
            sh(work, "git", "commit", "-q", "--allow-empty", "-m", "c")

        for i, tree in enumerate(commits):
            if merge and i == len(commits) - 1:
                sh(work, "git", "checkout", "-q", "-b", "side", "HEAD~1")
                put(dict(commits[i - 1], **{"side.py": b"side\n"}))
                sh(work, "git", "checkout", "-q", "main")
                sh(work, "git", "merge", "-q", "--no-ff", "-m", "m", "side")
            put(tree)
        self.history_url = os.path.join(self.tmp.name, "upstream.git")
        sh(self.tmp.name, "git", "clone", "-q", "--bare", work, self.history_url)


class Verify(Base):
    def test_bad_signature(self):
        make_assets(self.assets, "1.5.0", V2, sign=False)
        with self.assertRaisesRegex(vu.UpdateError, "signature"):
            self.go()

    def test_wrong_key(self):
        make_assets(self.assets, "1.5.0", V2, key=Ed25519PrivateKey.generate())
        with self.assertRaisesRegex(vu.UpdateError, "does not match"):
            self.go()

    def test_edited_bridge_json(self):
        make_assets(self.assets, "1.5.0", V2)
        p = os.path.join(self.assets, "bridge.json")
        with open(p, "rb") as f:
            b = f.read()
        with open(p, "wb") as f:
            f.write(b + b" ")  # one extra byte breaks the signature
        with self.assertRaises(vu.UpdateError):
            self.go()

    def test_tarball_hash_mismatch_nothing_written(self):
        self.write(V1)
        make_assets(self.assets, "1.5.0", V2, tamper_tar=True)
        with self.assertRaisesRegex(vu.UpdateError, "tarball"):
            self.go()
        self.assertEqual(self.read("app.py"), b"app1\n")

    def test_downgrade_refused(self):
        self.write(V1)
        make_assets(self.assets, "1.3.0", V2)
        with self.assertRaisesRegex(vu.UpdateError, "older"):
            self.go()

    def test_path_escape_refused(self):
        for name in ("../evil", "/abs", "a/../../b"):
            tar = io.BytesIO()
            with tarfile.open(fileobj=tar, mode="w:gz") as t:
                ti = tarfile.TarInfo(name)
                ti.size = 1
                t.addfile(ti, io.BytesIO(b"x"))
            with self.assertRaises(vu.UpdateError, msg=name):
                vu.read_release_files(tar.getvalue())

    def test_links_refused(self):
        for typ in (tarfile.SYMTYPE, tarfile.LNKTYPE):
            ti = tarfile.TarInfo("nanit-bridge-1.5.0/link")
            ti.type = typ
            ti.linkname = "/etc/passwd"
            with self.assertRaises(vu.UpdateError):
                vu.read_release_files(make_tar(V2, extra=[ti]))

    def test_two_top_folders_refused(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as t:
            for n in ("a/x", "b/y"):
                ti = tarfile.TarInfo(n)
                ti.size = 1
                t.addfile(ti, io.BytesIO(b"x"))
        with self.assertRaises(vu.UpdateError):
            vu.read_release_files(buf.getvalue())


class Overlay(Base):
    def test_no_manifest_stops_on_files_that_were_never_upstream(self):
        # An older copy: no version.py, no manifest. A file whose content was
        # never upstream's at that path is the owner's edit.
        self.make_upstream([V1])
        self.write({"app.py": b"mine\n", "bridge.py": b"b2\n"})
        make_assets(self.assets, "1.5.0", V2)
        out = self.go()
        self.assertEqual(out["status"], "conflict")
        self.assertEqual(out["conflicts"], ["app.py"])
        self.assertFalse(out["baseline"])
        self.assertEqual(self.read("app.py"), b"mine\n")
        self.assertFalse(self.exists("new.py"))
        self.assertFalse(self.exists(vu.MANIFEST))

    def test_no_manifest_history_unavailable_is_an_error(self):
        self.write({"app.py": b"mine\n"})
        make_assets(self.assets, "1.5.0", V2)
        with self.assertRaisesRegex(vu.UpdateError, "history"):
            self.go()
        self.assertEqual(self.read("app.py"), b"mine\n")

    def test_adopt_replaces_and_records_manifest(self):
        self.write({"app.py": b"mine\n"})
        make_assets(self.assets, "1.5.0", V2)
        out = self.go(adopt=True)
        self.assertEqual(out["status"], "updated")
        self.assertEqual(self.read("app.py"), b"app2\n")
        m = vu.load_manifest(self.repo)
        self.assertEqual(m["version"], "1.5.0")
        self.assertEqual(m["files"]["app.py"], vu.sha(b"app2\n"))

    def test_copy_identical_to_release_just_records_baseline(self):
        self.write(V2)
        make_assets(self.assets, "1.5.0", V2)
        out = self.go()
        self.assertEqual(out["status"], "updated")
        self.assertIsNotNone(vu.load_manifest(self.repo))
        self.assertEqual(self.go()["status"], "current")

    def test_clean_update_then_current(self):
        make_assets(self.assets, "1.4.0", V1)
        self.go()  # fresh copy: everything is new
        make_assets(self.assets, "1.5.0", V2)
        out = self.go()
        self.assertEqual(out["status"], "updated")
        self.assertEqual(self.read("app.py"), b"app2\n")
        self.assertTrue(self.exists("new.py"))
        self.assertFalse(self.exists("old.py"))  # the updater put it there, so it goes
        self.assertTrue(os.access(os.path.join(self.repo, "run.sh"), os.X_OK))
        self.assertEqual(self.go()["status"], "current")

    def test_owner_edit_conflicts_nothing_else_written(self):
        make_assets(self.assets, "1.4.0", V1)
        self.go()
        self.write({"app.py": b"mine\n"})
        make_assets(self.assets, "1.5.0", V2)
        out = self.go()
        self.assertEqual(out["status"], "conflict")
        self.assertEqual(out["conflicts"], ["app.py"])
        self.assertTrue(out["baseline"])
        self.assertEqual(self.read("app.py"), b"mine\n")
        self.assertEqual(self.read("bridge.py"), b"b1\n")
        self.assertFalse(self.exists("new.py"))
        self.assertEqual(vu.load_manifest(self.repo)["version"], "1.4.0")

    def test_edit_to_file_the_release_leaves_alone_is_kept(self):
        v2 = dict(V2, **{"bridge.py": V1["bridge.py"]})
        make_assets(self.assets, "1.4.0", V1)
        self.go()
        self.write({"bridge.py": b"mine-b\n"})
        make_assets(self.assets, "1.5.0", v2)
        out = self.go()
        self.assertEqual(out["status"], "updated")
        self.assertEqual(self.read("bridge.py"), b"mine-b\n")
        self.assertEqual(self.read("app.py"), b"app2\n")
        # The edit is still an edit next time: the baseline is the release's hash.
        self.assertEqual(vu.load_manifest(self.repo)["files"]["bridge.py"], vu.sha(b"b1\n"))

    def test_edited_file_the_release_removed_is_kept(self):
        make_assets(self.assets, "1.4.0", V1)
        self.go()
        self.write({"old.py": b"edited\n"})
        make_assets(self.assets, "1.5.0", V2)
        self.go()
        self.assertEqual(self.read("old.py"), b"edited\n")

    def test_user_files_never_touched_or_removed(self):
        make_assets(self.assets, "1.4.0", V1)
        self.go()
        self.write({"notes.txt": b"mine\n", ".env": b"SECRET=1\n"})
        make_assets(self.assets, "1.5.0", V2)
        self.go()
        self.assertEqual(self.read("notes.txt"), b"mine\n")
        self.assertEqual(self.read(".env"), b"SECRET=1\n")

    def test_workflows_left_alone_and_reported(self):
        wf = ".github/workflows/update-from-upstream.yml"
        self.write({wf: b"old\n"})
        make_assets(self.assets, "1.5.0", dict(V2, **{wf: b"new\n"}))
        out = self.go(adopt=True)
        self.assertEqual(out["workflow_changed"], [wf])
        self.assertEqual(self.read(wf), b"old\n")

    def test_symlinked_dir_in_copy_does_not_redirect_writes(self):
        outside = os.path.join(self.tmp.name, "outside")
        os.mkdir(outside)
        os.symlink(outside, os.path.join(self.repo, "sub"))
        make_assets(self.assets, "1.5.0", dict(V2, **{"sub/x.py": b"x\n"}))
        with self.assertRaises(vu.UpdateError):
            self.go(adopt=True)
        self.assertEqual(os.listdir(outside), [])


class FreshCopy(Base):
    """A copy made by the Deploy button: a plain snapshot of some upstream
    commit, no manifest, no shared history."""

    MID = {"app.py": b"app-mid\n", "bridge.py": b"b1\n", "old.py": b"old\n", "run.sh": b"#!/bin/sh\n"}

    def snapshot(self, files):
        sh(self.repo, "git", "init", "-q", "-b", "main")
        for k, v in (("user.name", "Owner"), ("user.email", "1+owner@users.noreply.github.com")):
            sh(self.repo, "git", "config", k, v)
        self.write(files)
        sh(self.repo, "git", "add", "-A")
        sh(self.repo, "git", "commit", "-q", "-m", "copy")

    def test_copy_from_a_commit_between_tags_updates_cleanly(self):
        self.make_upstream([V1, self.MID, V2])
        self.snapshot(dict(self.MID, **{"notes.txt": b"mine\n"}))
        make_assets(self.assets, "1.5.0", V2)
        out = self.go()
        self.assertEqual(out["status"], "updated")
        self.assertEqual(self.read("app.py"), b"app2\n")
        self.assertEqual(self.read("bridge.py"), b"b2\n")
        self.assertTrue(self.exists("new.py"))
        self.assertFalse(self.exists("old.py"))      # upstream's own file, gone from the release
        self.assertEqual(self.read("notes.txt"), b"mine\n")  # never upstream's: left alone
        self.assertTrue(self.exists(vu.MANIFEST))

    def test_one_edited_file_conflicts_alone(self):
        self.make_upstream([V1, self.MID, V2])
        self.snapshot(dict(self.MID, **{"app.py": b"app-mine\n"}))
        make_assets(self.assets, "1.5.0", V2)
        out = self.go()
        self.assertEqual(out["status"], "conflict")
        self.assertEqual(out["conflicts"], ["app.py"])
        self.assertEqual(self.read("bridge.py"), b"b1\n")   # nothing written
        self.assertTrue(self.exists("old.py"))

    def test_history_with_a_merge_is_read(self):
        self.make_upstream([V1, self.MID, V2], merge=True)
        self.snapshot(self.MID)
        make_assets(self.assets, "1.5.0", V2)
        self.assertEqual(self.go()["status"], "updated")

    def test_line_endings_do_not_count_as_an_edit(self):
        self.make_upstream([V1, self.MID, V2])
        self.snapshot(dict(self.MID, **{"app.py": b"app-mid\r\n"}))
        make_assets(self.assets, "1.5.0", V2)
        self.assertEqual(self.go()["status"], "updated")

    def test_exec_bit_does_not_count_as_an_edit(self):
        self.make_upstream([V1, self.MID, V2])
        self.snapshot(self.MID)
        os.chmod(os.path.join(self.repo, "run.sh"), 0o644)
        make_assets(self.assets, "1.5.0", dict(V2, **{"run.sh": b"#!/bin/sh\necho\n"}))
        self.assertEqual(self.go()["status"], "updated")
        self.assertTrue(os.access(os.path.join(self.repo, "run.sh"), os.X_OK))

    def test_history_unavailable_changes_nothing(self):
        self.snapshot(self.MID)
        make_assets(self.assets, "1.5.0", V2)
        with self.assertRaisesRegex(vu.UpdateError, "history"):
            self.go()
        self.assertEqual(self.read("app.py"), b"app-mid\n")
        self.assertFalse(self.exists(vu.MANIFEST))


class EndToEnd(Base):
    """A bare remote and a copy, the way the workflow runs the script."""

    def setUp(self):
        super().setUp()
        self.remote = os.path.join(self.tmp.name, "remote.git")
        sh(self.tmp.name, "git", "init", "-q", "--bare", self.remote)
        sh(self.remote, "git", "symbolic-ref", "HEAD", "refs/heads/main")
        sh(self.tmp.name, "git", "clone", "-q", self.remote, "copy")
        self.repo = os.path.join(self.tmp.name, "copy")
        for k, v in (("user.name", "Owner"), ("user.email", "1+owner@users.noreply.github.com")):
            sh(self.repo, "git", "config", k, v)
        make_assets(self.assets, "1.4.0", V1)
        self.go()
        sh(self.repo, "git", "add", "-A")
        sh(self.repo, "git", "commit", "-q", "-m", "copy")
        sh(self.repo, "git", "push", "-q", "origin", "HEAD:main")

    def remote_log(self):
        return sh(self.remote, "git", "log", "--format=%an <%ae>|%cn|%s", "main").splitlines()

    def test_clean_update_pushes_one_commit_authored_by_owner(self):
        make_assets(self.assets, "1.5.0", V2)
        out = self.go(push=True, branch="main", author_name="owner", author_email="42+owner@users.noreply.github.com")
        self.assertEqual(out["status"], "updated")
        log = self.remote_log()
        self.assertEqual(len(log), 2)
        self.assertEqual(log[0], "owner <42+owner@users.noreply.github.com>|owner|Update nanit-bridge to 1.5.0")
        self.assertIn("app2", sh(self.remote, "git", "show", "main:app.py"))

    def test_fresh_copy_without_manifest_pushes_one_update(self):
        # Drop the manifest the setUp run made: a copy straight from the Deploy button.
        sh(self.repo, "git", "rm", "-q", vu.MANIFEST)
        sh(self.repo, "git", "commit", "-qm", "as cloned")
        sh(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        self.make_upstream([V1, V2])
        make_assets(self.assets, "1.5.0", V2)
        out = self.go(push=True, branch="main", author_name="owner", author_email="42+owner@users.noreply.github.com")
        self.assertEqual(out["status"], "updated")
        self.assertEqual(len(self.remote_log()), 3)
        self.assertIn(vu.MANIFEST, sh(self.remote, "git", "ls-tree", "--name-only", "main"))
        self.assertNotIn("old.py", sh(self.remote, "git", "ls-tree", "--name-only", "main"))

    def test_already_current_makes_no_commit(self):
        out = self.go(push=True, branch="main")
        self.assertEqual(out["status"], "current")
        self.assertEqual(len(self.remote_log()), 1)

    def test_conflict_pushes_nothing_and_has_issue_text(self):
        self.write({"app.py": b"mine\n"})
        sh(self.repo, "git", "commit", "-qam", "owner edit")
        sh(self.repo, "git", "push", "-q", "origin", "HEAD:main")
        make_assets(self.assets, "1.5.0", V2)
        out = self.go(push=True, branch="main")
        self.assertEqual(out["status"], "conflict")
        self.assertEqual(len(self.remote_log()), 2)
        body = vu.issue_body(out["conflicts"], out["baseline"], out["latest"])
        self.assertIn("`app.py`", body)
        self.assertEqual(self.read("app.py"), b"mine\n")

    def test_bad_signature_pushes_nothing(self):
        make_assets(self.assets, "1.5.0", V2, sign=False)
        with self.assertRaises(vu.UpdateError):
            self.go(push=True, branch="main")
        self.assertEqual(len(self.remote_log()), 1)
        self.assertEqual(sh(self.repo, "git", "status", "--porcelain").strip(), "")

    def test_cli_refuses_a_release_not_signed_by_the_real_key(self):
        make_assets(self.assets, "1.5.0", V2)  # signed by the throwaway key
        rc = vu.main(["run", "--repo", self.repo, "--assets-dir", self.assets, "--push", "--branch", "main"])
        self.assertEqual(rc, 1)
        self.assertEqual(len(self.remote_log()), 1)


if __name__ == "__main__":
    unittest.main()
