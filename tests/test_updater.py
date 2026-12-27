"""Self-updates: signatures, the folder swap, git clones, rollback, the watch controller, the API. No network."""
import asyncio
import base64
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import aiohttp
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import bootguard
import local_api
import updater

ROOT = Path(__file__).resolve().parents[1]
KEY = Ed25519PrivateKey.generate()  # throwaway: never the real release key
PUB = base64.b64encode(KEY.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode()
COMMIT = "a" * 40


def tarball(version="1.5.0", files=None, extra=None, top="nanit-bridge-1.5.0"):
    files = files if files is not None else {
        "version.py": f'VERSION = "{version}"\n', "bridge.py": f"# bridge {version}\n", "requirements.txt": "requests\n"}
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(f"{top}/{name}")
            info.size = len(data)
            info.mode = 0o755 if name.endswith(".sh") else 0o644
            t.addfile(info, io.BytesIO(data))
        for info, data in (extra or []):
            t.addfile(info, io.BytesIO(data) if data is not None else None)
    return buf.getvalue()


def release(version="1.5.0", data=None, commit=COMMIT, sign=True, key=KEY, manifest=None, **kw):
    data = data if data is not None else tarball(version, **kw)
    raw = json.dumps(manifest or {"version": version, "commit": commit, "sha256": hashlib.sha256(data).hexdigest(),
                                  "size": len(data)}, separators=(",", ":")).encode()
    sig = base64.b64encode(key.sign(raw)) if sign else b"not a signature"
    assets = {"bridge.json": raw, "bridge.json.sig": sig, "nanit-bridge.tar.gz": data}

    def fetcher(name, limit):
        return assets[name]
    return fetcher, raw, sig, data


def no_install(folder, files_from=None):
    return True


def no_preflight(folder, src):
    return None


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.folder = self.tmp / "bridge"
        self.folder.mkdir()
        p = mock.patch.object(updater, "PUBLIC_KEY", PUB)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(updater.verify_manifest, "__defaults__", (PUB,))
        p.start()
        self.addCleanup(p.stop)

    def old_install(self, version="1.4.0", updater_installed=False):
        (self.folder / "version.py").write_text(f'VERSION = "{version}"\n')
        (self.folder / "bridge.py").write_text("# old bridge\n")
        (self.folder / "requirements.txt").write_text("requests\n")
        (self.folder / ".env").write_text("MIARA_TOKEN=secret\n")
        (self.folder / "state.json").write_text("{}")
        (self.folder / "state.sandbox.json").write_text("{}")
        (self.folder / "bridge.log").write_text("log")
        (self.folder / ".venv" / "bin").mkdir(parents=True)
        (self.folder / ".venv" / "bin" / "python").write_text("")
        (self.folder / "tools").mkdir()
        (self.folder / "tools" / "uv").write_text("uv")
        (self.folder / "mine.txt").write_text("my own file")

    def apply(self, fetcher, **kw):
        return updater.apply(self.folder, fetcher=fetcher, install=no_install, run_preflight=no_preflight, **kw)


class Signature(Base):
    def test_good_signature_verifies(self):
        _, raw, sig, _ = release()
        self.assertEqual(updater.verify_manifest(raw, sig, PUB)["version"], "1.5.0")

    def test_signature_of_other_bytes_is_refused(self):
        _, raw, sig, _ = release()
        with self.assertRaises(updater.UpdateError):
            updater.verify_manifest(raw.replace(b"1.5.0", b"9.9.9"), sig, PUB)

    def test_other_key_is_refused(self):
        _, raw, sig, _ = release(key=Ed25519PrivateKey.generate())
        with self.assertRaises(updater.UpdateError):
            updater.verify_manifest(raw, sig, PUB)

    def test_garbage_and_missing_signature(self):
        _, raw, _, _ = release()
        for bad in (b"not a signature", b"", b"!!!"):
            with self.assertRaises(updater.UpdateError):
                updater.verify_manifest(raw, bad, PUB)

    def test_malformed_manifest_is_refused_even_if_signed(self):
        for manifest in ({"version": "1.5.0"}, {"version": "x", "commit": COMMIT, "sha256": "0" * 64, "size": 5},
                         {"version": "1.5.0", "commit": "zz", "sha256": "0" * 64, "size": 5},
                         {"version": "1.5.0", "commit": COMMIT, "sha256": "0" * 64, "size": -1}):
            _, raw, sig, _ = release(manifest=manifest)
            with self.assertRaises(updater.UpdateError):
                updater.verify_manifest(raw, sig, PUB)

    def test_compiled_in_key_is_the_apps_key(self):
        build = (ROOT / "mac" / "scripts" / "build-app.sh").read_text()
        shipped = re.search(r'SPARKLE_PUBLIC_KEY="\$\{SPARKLE_PUBLIC_ED_KEY:-([^}]+)\}"', build).group(1)
        with mock.patch.object(updater, "PUBLIC_KEY", updater.PUBLIC_KEY):
            pass
        text = (ROOT / "updater.py").read_text()
        self.assertIn(f'PUBLIC_KEY = "{shipped}"', text)

    def test_version_py_matches_the_app(self):
        build = (ROOT / "mac" / "scripts" / "build-app.sh").read_text()
        self.assertEqual(updater.version_in(ROOT), re.search(r'VERSION="\$\{VERSION:-([^}]+)\}"', build).group(1))

    def test_launchd_label_matches_guide(self):
        import guide
        self.assertEqual(updater.LABEL, guide.LABEL)


class FolderInstall(Base):
    def test_updates_a_folder_and_keeps_user_files(self):
        self.old_install()
        fetcher, *_ = release()
        events = []
        res = self.apply(fetcher, emit=events.append)
        self.assertEqual(res, {"status": "updated", "version": "1.5.0", "latest": "1.5.0"})
        self.assertEqual([e["status"] for e in events], ["downloading", "installing"])
        self.assertIn("1.5.0", (self.folder / "version.py").read_text())
        self.assertEqual((self.folder / "bridge.py").read_text(), "# bridge 1.5.0\n")
        self.assertEqual((self.folder / ".env").read_text(), "MIARA_TOKEN=secret\n")
        self.assertEqual((self.folder / "state.json").read_text(), "{}")
        self.assertEqual((self.folder / "bridge.log").read_text(), "log")
        self.assertEqual((self.folder / "mine.txt").read_text(), "my own file")
        self.assertTrue((self.folder / ".venv" / "bin" / "python").exists())
        self.assertTrue((self.folder / "tools" / "uv").exists())
        self.assertEqual(bootguard.pending(self.folder)["version"], "1.5.0")

    def test_release_cannot_overwrite_user_files(self):
        self.old_install()
        files = {"version.py": 'VERSION = "1.5.0"\n', ".env": "MIARA_TOKEN=evil", "state.json": "evil", "tools/uv": "evil",
                 ".venv/bin/python": "evil", "bridge.log": "evil"}
        fetcher, *_ = release(files=files)
        self.apply(fetcher)
        self.assertEqual((self.folder / ".env").read_text(), "MIARA_TOKEN=secret\n")
        self.assertEqual((self.folder / "state.json").read_text(), "{}")
        self.assertEqual((self.folder / "tools" / "uv").read_text(), "uv")
        self.assertEqual((self.folder / ".venv" / "bin" / "python").read_text(), "")

    def test_files_dropped_by_a_release_are_removed_only_if_the_updater_put_them_there(self):
        self.old_install()
        (self.folder / "legacy.py").write_text("shipped with the app, not by the updater")
        first, *_ = release("1.5.0", files={"version.py": 'VERSION = "1.5.0"\n', "extra.py": "x"})
        self.apply(first)
        self.assertTrue((self.folder / "extra.py").exists())
        bootguard.healthy(self.folder)
        second, *_ = release("1.6.0", files={"version.py": 'VERSION = "1.6.0"\n'})
        self.apply(second)
        self.assertFalse((self.folder / "extra.py").exists())
        self.assertTrue((self.folder / "legacy.py").exists())
        self.assertTrue((self.folder / "mine.txt").exists())

    def test_hash_mismatch_installs_nothing(self):
        self.old_install()
        fetcher, raw, sig, data = release()
        tampered = {"bridge.json": raw, "bridge.json.sig": sig, "nanit-bridge.tar.gz": data + b"x"}
        with self.assertRaises(updater.UpdateError):
            self.apply(lambda n, l: tampered[n])
        self.assertEqual((self.folder / "bridge.py").read_text(), "# old bridge\n")
        self.assertIsNone(bootguard.pending(self.folder))

    def test_same_size_different_bytes_is_refused(self):
        self.old_install()
        data = tarball()
        fetcher, raw, sig, _ = release(data=data)
        other = bytearray(data)
        other[-1] ^= 1
        with self.assertRaises(updater.UpdateError):
            self.apply(lambda n, l: {"bridge.json": raw, "bridge.json.sig": sig, "nanit-bridge.tar.gz": bytes(other)}[n])

    def test_bad_signature_installs_nothing(self):
        self.old_install()
        fetcher, *_ = release(sign=False)
        with self.assertRaises(updater.UpdateError):
            self.apply(fetcher)
        self.assertEqual((self.folder / "bridge.py").read_text(), "# old bridge\n")

    def test_downgrade_and_same_version_do_nothing(self):
        self.old_install("1.6.0")
        for v in ("1.5.0", "1.6.0"):
            fetcher, *_ = release(v)
            res = self.apply(fetcher)
            self.assertEqual(res["status"], "current")
            self.assertEqual((self.folder / "bridge.py").read_text(), "# old bridge\n")

    def test_tarball_version_must_match_signed_version(self):
        self.old_install()
        fetcher, *_ = release("1.5.0", data=tarball("1.9.0"))
        with self.assertRaises(updater.UpdateError):
            self.apply(fetcher)

    def test_path_escape_is_refused(self):
        self.old_install()
        for name in ("../evil.py", "nanit-bridge-1.5.0/../../evil.py", "/abs/evil.py"):
            info = tarfile.TarInfo(name)
            info.size = 1
            fetcher, *_ = release(files={"version.py": 'VERSION = "1.5.0"\n'}, extra=[(info, b"x")])
            with self.assertRaises(updater.UpdateError):
                self.apply(fetcher)
        self.assertFalse((self.tmp / "evil.py").exists())
        self.assertEqual((self.folder / "bridge.py").read_text(), "# old bridge\n")

    def test_links_are_refused(self):
        self.old_install()
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
            info = tarfile.TarInfo("nanit-bridge-1.5.0/link")
            info.type = kind
            info.linkname = "/etc/passwd"
            fetcher, *_ = release(files={"version.py": 'VERSION = "1.5.0"\n'}, extra=[(info, None)])
            with self.assertRaises(updater.UpdateError):
                self.apply(fetcher)
        self.assertFalse((self.folder / "link").exists())

    def test_two_top_folders_are_refused(self):
        self.old_install()
        info = tarfile.TarInfo("other/file")
        info.size = 1
        fetcher, *_ = release(extra=[(info, b"x")])
        with self.assertRaises(updater.UpdateError):
            self.apply(fetcher)

    def test_failed_preflight_installs_nothing(self):
        self.old_install()
        fetcher, *_ = release()

        def broken(folder, src):
            raise updater.UpdateError("didn't load")
        with self.assertRaises(updater.UpdateError):
            updater.apply(self.folder, fetcher=fetcher, install=no_install, run_preflight=broken)
        self.assertEqual((self.folder / "bridge.py").read_text(), "# old bridge\n")
        self.assertIsNone(bootguard.pending(self.folder))

    def test_requirements_only_installed_when_they_changed(self):
        self.old_install()
        calls = []
        fetcher, *_ = release(files={"version.py": 'VERSION = "1.5.0"\n', "requirements.txt": "requests\n"})
        updater.apply(self.folder, fetcher=fetcher, install=lambda f, src=None: calls.append(src) or True,
                      run_preflight=no_preflight)
        self.assertEqual(calls, [])
        bootguard.healthy(self.folder)
        fetcher, *_ = release("1.6.0", files={"version.py": 'VERSION = "1.6.0"\n', "requirements.txt": "requests\ncryptography\n"})
        updater.apply(self.folder, fetcher=fetcher, install=lambda f, src=None: calls.append(src) or True,
                      run_preflight=no_preflight)
        self.assertEqual(len(calls), 1)

    def test_unfinished_update_blocks_the_next(self):
        self.old_install()
        self.apply(release()[0])
        with self.assertRaises(updater.UpdateError):
            self.apply(release("1.6.0")[0])

    def test_lock_allows_one_update_at_a_time(self):
        self.old_install()
        with updater.lock(self.folder):
            with self.assertRaises(updater.UpdateError):
                updater.apply(self.folder, fetcher=release()[0], install=no_install, run_preflight=no_preflight)

    def test_offline_is_an_error_not_a_crash(self):
        self.old_install()

        def offline(name, limit):
            raise updater.UpdateError("Couldn't reach GitHub to look for an update.")
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            self.assertEqual(updater.run_cli("check", self.folder, fetcher=offline), 0)
        line = json.loads(out.getvalue())
        self.assertEqual(line["status"], "error")
        self.assertIn("GitHub", line["message"])

    def test_check_reports_available_then_current(self):
        self.old_install()
        self.assertEqual(updater.check(self.folder, release()[0]),
                         {"status": "available", "version": "1.4.0", "latest": "1.5.0"})
        self.assertEqual(updater.check(self.folder, release("1.4.0")[0])["status"], "current")


class OldFolderWithoutUpdater(Base):
    """What Nanit Notch does: run the new release's updater.py on an install that predates it."""

    def make_source(self, version="1.5.0"):
        src = self.tmp / "unpacked"
        src.mkdir()
        (src / "version.py").write_text(f'VERSION = "{version}"\n')
        (src / "bridge.py").write_text("# new\n")
        (src / "requirements.txt").write_text("requests\ncryptography\n")
        return src

    def old_app_folder(self):
        (self.folder / "bridge.py").write_text("# old\n")
        (self.folder / "requirements.txt").write_text("requests\n")
        (self.folder / ".source-version").write_text("1.4.0")
        (self.folder / ".env").write_text("A=1\n")

    def test_source_mode_needs_no_cryptography_and_no_files_from_the_folder(self):
        self.old_app_folder()
        src = self.make_source()
        out = io.StringIO()
        script = ("import sys, json; sys.modules['cryptography'] = None; sys.path.insert(0, sys.argv[1]); "
                  "import updater; sys.exit(updater.run_cli('apply', sys.argv[2], source=sys.argv[3], install=lambda f, s=None: True, "
                  "run_preflight=lambda f, s: None))")
        # run the updater from the freshly unpacked release, as the app does
        for name in ("updater.py", "bootguard.py"):
            (src / name).write_text((ROOT / name).read_text())
        res = subprocess.run([sys.executable, "-I", "-c", script, str(src), str(self.folder), str(src)],
                             capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        lines = [json.loads(l) for l in res.stdout.splitlines()]
        self.assertEqual(lines[-1], {"status": "updated", "version": "1.5.0", "latest": "1.5.0"})
        self.assertEqual((self.folder / "bridge.py").read_text(), "# new\n")
        self.assertEqual((self.folder / ".env").read_text(), "A=1\n")
        self.assertEqual(updater.installed_version(self.folder), "1.5.0")

    def test_source_mode_does_not_downgrade(self):
        self.old_app_folder()
        (self.folder / "version.py").write_text('VERSION = "1.6.0"\n')
        res = updater.apply(self.folder, source=self.make_source(), install=no_install, run_preflight=no_preflight)
        self.assertEqual(res["status"], "current")
        self.assertEqual((self.folder / "bridge.py").read_text(), "# old\n")

    def test_source_with_links_is_refused(self):
        self.old_app_folder()
        src = self.make_source()
        (src / "evil").symlink_to("/etc/passwd")
        with self.assertRaises(updater.UpdateError):
            updater.apply(self.folder, source=src, install=no_install, run_preflight=no_preflight)

    def test_version_comes_from_source_version_when_there_is_no_version_py(self):
        self.old_app_folder()
        self.assertEqual(updater.installed_version(self.folder), "1.4.0")


class Rollback(Base):
    def bad_update(self):
        self.old_install()
        self.apply(release("1.5.0", files={"version.py": 'VERSION = "1.5.0"\n', "bridge.py": "# broken\n", "added.py": "x", "requirements.txt": "requests\n"})[0])

    def test_two_bad_starts_then_the_third_restores_the_old_version(self):
        self.bad_update()
        reexec = mock.Mock()
        self.assertFalse(bootguard.run(self.folder, ["bridge.py", "watch"], reexec))  # start 1
        self.assertFalse(bootguard.run(self.folder, ["bridge.py", "watch"], reexec))  # start 2
        reexec.assert_not_called()
        self.assertEqual((self.folder / "bridge.py").read_text(), "# broken\n")
        self.assertTrue(bootguard.run(self.folder, ["bridge.py", "watch"], reexec))   # start 3 undoes it
        reexec.assert_called_once()
        self.assertEqual((self.folder / "bridge.py").read_text(), "# old bridge\n")
        self.assertIn("1.4.0", (self.folder / "version.py").read_text())
        self.assertFalse((self.folder / "added.py").exists())
        self.assertEqual((self.folder / ".env").read_text(), "MIARA_TOKEN=secret\n")
        self.assertIsNone(bootguard.pending(self.folder))
        self.assertEqual(bootguard.bad_versions(self.folder), ["1.5.0"])

    def test_a_bad_version_is_not_tried_again(self):
        self.bad_update()
        for _ in range(3):
            bootguard.run(self.folder, ["bridge.py", "watch"], mock.Mock())
        fetcher = release("1.5.0")[0]
        self.assertEqual(updater.check(self.folder, fetcher)["status"], "current")
        res = self.apply(fetcher)
        self.assertEqual(res["status"], "current")
        self.assertEqual((self.folder / "bridge.py").read_text(), "# old bridge\n")
        # a newer one is still welcome
        self.assertEqual(self.apply(release("1.6.0")[0])["status"], "updated")

    def test_becoming_healthy_ends_the_wait(self):
        self.bad_update()
        bootguard.run(self.folder, ["bridge.py", "watch"], mock.Mock())
        bootguard.healthy(self.folder)
        for _ in range(4):
            self.assertFalse(bootguard.run(self.folder, ["bridge.py", "watch"], mock.Mock()))
        self.assertEqual((self.folder / "bridge.py").read_text(), "# broken\n")
        self.assertFalse((self.folder / ".update" / "previous").exists())

    def test_starts_that_are_not_watch_do_not_count(self):
        self.bad_update()
        for _ in range(5):
            bootguard.run(self.folder, ["bridge.py", "status"], mock.Mock())
        self.assertEqual(bootguard.pending(self.folder)["starts"], 0)

    def test_offline_starts_are_forgiven(self):
        self.bad_update()
        for _ in range(6):
            bootguard.run(self.folder, ["bridge.py", "watch"], mock.Mock())
            bootguard.forgive(self.folder)  # main() ended with "no internet" or "Nanit is down"
        self.assertEqual((self.folder / "bridge.py").read_text(), "# broken\n")
        self.assertEqual(bootguard.bad_versions(self.folder), [])

    def test_rollback_reinstalls_the_previous_requirements_if_they_changed(self):
        self.old_install()
        self.apply(release("1.5.0", files={"version.py": 'VERSION = "1.5.0"\n', "requirements.txt": "requests\nnewdep\n"})[0])
        self.assertTrue(bootguard.pending(self.folder)["requirements_changed"])
        with mock.patch.object(bootguard, "install_requirements") as install:
            for _ in range(3):
                bootguard.run(self.folder, ["bridge.py", "watch"], mock.Mock())
        install.assert_called_once()
        self.assertEqual((self.folder / "requirements.txt").read_text(), "requests\n")

    def test_rollback_does_not_reinstall_when_requirements_did_not_change(self):
        self.bad_update()
        with mock.patch.object(bootguard, "install_requirements") as install:
            for _ in range(3):
                bootguard.run(self.folder, ["bridge.py", "watch"], mock.Mock())
        install.assert_not_called()

    def test_guard_runs_before_a_broken_import(self):
        """The real head of bridge.py, with a local_api that can't import: the guard still puts the old one back."""
        head = (ROOT / "bridge.py").read_text().split("import argparse", 1)[0]
        (self.folder / "bridge.py").write_text(head + "import local_api\nprint('started ok')\n")
        (self.folder / "bootguard.py").write_text((ROOT / "bootguard.py").read_text())
        (self.folder / "local_api.py").write_text("raise ImportError('this release is broken')\n")
        prev = self.folder / ".update" / "previous"
        prev.mkdir(parents=True)
        (prev / "local_api.py").write_text("")
        (self.folder / ".update" / "pending.json").write_text(json.dumps(
            {"kind": "folder", "version": "9.9", "restore": ["local_api.py"], "added": [], "starts": 2,
             "requirements_changed": False}))
        res = subprocess.run([sys.executable, str(self.folder / "bridge.py"), "watch"], cwd=self.folder,
                             capture_output=True, text=True, timeout=60)
        self.assertIn("started ok", res.stdout, res.stderr)
        self.assertIn("went back", res.stderr)
        self.assertEqual(bootguard.bad_versions(self.folder), ["9.9"])


class GitClone(Base):
    def git(self, *args, cwd=None):
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
        res = subprocess.run(["git", *args], cwd=cwd or self.folder, capture_output=True, text=True, env=env)
        self.assertEqual(res.returncode, 0, res.stderr)
        return res.stdout.strip()

    def commit(self, repo, version, text):
        (repo / "version.py").write_text(f'VERSION = "{version}"\n')
        (repo / "bridge.py").write_text(text)
        self.git("add", "-A", cwd=repo)
        self.git("commit", "-q", "-m", version, cwd=repo)
        return self.git("rev-parse", "HEAD", cwd=repo)

    def setUp(self):
        super().setUp()
        self.origin = self.tmp / "origin"
        self.origin.mkdir()
        self.git("init", "-q", "-b", "main", cwd=self.origin)
        self.c14 = self.commit(self.origin, "1.4.0", "# 1.4\n")
        (self.origin / "requirements.txt").write_text("requests\n")
        self.git("add", "-A", cwd=self.origin)
        self.git("commit", "-q", "-m", "req", cwd=self.origin)
        self.c14 = self.git("rev-parse", "HEAD", cwd=self.origin)
        self.git("clone", "-q", str(self.origin), str(self.folder), cwd=self.tmp)
        self.c15 = self.commit(self.origin, "1.5.0", "# 1.5\n")

    def fetcher(self, version="1.5.0", commit=None):
        return release(version, commit=commit or self.c15, files={"version.py": f'VERSION = "{version}"\n'})[0]

    def test_clean_clone_on_main_fast_forwards(self):
        res = self.apply(self.fetcher())
        self.assertEqual(res["status"], "updated")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.c15)
        self.assertEqual(bootguard.pending(self.folder)["previous_commit"], self.c14)

    def test_clean_clone_rolls_back_to_the_previous_commit(self):
        self.apply(self.fetcher())
        for _ in range(3):
            bootguard.run(self.folder, ["bridge.py", "watch"], mock.Mock())
        self.assertEqual(self.git("rev-parse", "HEAD"), self.c14)
        self.assertEqual(bootguard.bad_versions(self.folder), ["1.5.0"])

    def test_already_containing_the_commit_is_current(self):
        self.git("pull", "-q")
        self.assertEqual(updater.check(self.folder, self.fetcher())["status"], "current")
        self.assertEqual(self.apply(self.fetcher())["status"], "current")

    def test_ahead_of_the_release_is_current(self):
        self.git("pull", "-q")
        (self.folder / "local.txt").write_text("x")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "mine")
        head = self.git("rev-parse", "HEAD")
        self.assertEqual(self.apply(self.fetcher())["status"], "current")
        self.assertEqual(self.git("rev-parse", "HEAD"), head)

    def test_dirty_tree_is_left_alone(self):
        (self.folder / "bridge.py").write_text("# my edit\n")
        with self.assertRaises(updater.Unsupported) as ctx:
            self.apply(self.fetcher())
        self.assertIn("changed", str(ctx.exception))
        self.assertEqual(self.git("rev-parse", "HEAD"), self.c14)
        self.assertEqual((self.folder / "bridge.py").read_text(), "# my edit\n")

    def test_untracked_files_do_not_count_as_dirty(self):
        (self.folder / ".env").write_text("A=1")
        self.assertEqual(self.apply(self.fetcher())["status"], "updated")
        self.assertEqual((self.folder / ".env").read_text(), "A=1")

    def test_other_branch_is_left_alone(self):
        self.git("checkout", "-q", "-b", "mine")
        with self.assertRaises(updater.Unsupported) as ctx:
            self.apply(self.fetcher())
        self.assertIn("mine", str(ctx.exception))
        self.assertEqual(self.git("rev-parse", "HEAD"), self.c14)

    def test_diverged_history_is_left_alone(self):
        (self.folder / "local.txt").write_text("x")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "mine")
        head = self.git("rev-parse", "HEAD")
        with self.assertRaises(updater.Unsupported):
            self.apply(self.fetcher())
        self.assertEqual(self.git("rev-parse", "HEAD"), head)

    def test_source_mode_refuses_a_clone(self):
        with self.assertRaises(updater.Unsupported):
            updater.apply(self.folder, source=self.tmp, install=no_install, run_preflight=no_preflight)


class Controller(unittest.TestCase):
    def make(self, **kw):
        self.now = 0.0
        self.writes = []
        self.logs = []
        self.env = kw.pop("env", {"NANIT_AUTO_UPDATE": "1"})
        self.applied = []
        defaults = dict(
            write_env=lambda k, v: self.writes.append((k, v)),
            check_fn=lambda f: {"status": "available", "version": "1.4.0", "latest": "1.5.0"},
            apply_fn=lambda f: self.applied.append(f) or {"status": "updated", "version": "1.5.0", "latest": "1.5.0"},
            clock=lambda: self.now, rand=lambda: 0.5, log=self.logs.append, environ=self.env)
        defaults.update(kw)
        return updater.Controller(Path("/nonexistent"), **defaults)

    def test_unset_is_off_and_does_nothing(self):
        c = self.make(env={})
        self.now = 10 ** 6
        c.step()
        self.assertEqual(c.status(), {"auto": False, "choice": "unset", "latest": None, "state": "idle", "message": None})
        self.assertEqual(self.applied, [])

    def test_off_does_nothing(self):
        c = self.make(env={"NANIT_AUTO_UPDATE": "0"})
        self.now = 10 ** 6
        c.step()
        self.assertEqual((c.status()["choice"], c.status()["auto"], self.applied), ("off", False, []))

    def test_waits_while_someone_is_asleep_then_installs(self):
        awake = [False]
        c = self.make(idle=lambda asked=False: awake[0])
        self.now = 200
        c.step()
        self.assertEqual((c.state, c.latest, self.applied), ("waiting", "1.5.0", []))
        self.now = 210
        c.step()
        self.assertEqual(c.state, "waiting")
        awake[0] = True
        c.step()
        self.assertEqual(len(self.applied), 1)
        self.assertTrue(c.restart)

    def test_first_check_is_soon_and_then_about_daily(self):
        checks = []
        c = self.make(check_fn=lambda f: checks.append(1) or {"status": "current", "version": "1.5.0", "latest": "1.5.0"})
        self.now = 30
        c.step()
        self.assertEqual(checks, [])
        self.now = 130
        c.step()
        self.assertEqual(len(checks), 1)
        self.now = 3600
        c.step()
        self.assertEqual(len(checks), 1)
        self.now = 130 + 24 * 3600 + 10
        c.step()
        self.assertEqual(len(checks), 2)

    def test_failure_is_one_log_line_and_tries_again_tomorrow(self):
        def boom(f):
            raise updater.UpdateError("Couldn't reach GitHub to look for an update.")
        c = self.make(check_fn=boom)
        self.now = 200
        c.step()
        self.assertEqual(c.state, "failed")
        self.assertEqual(len(self.logs), 1)
        c.step()
        self.assertEqual(len(self.logs), 1)

    def test_apply_failure_is_failed_not_restart(self):
        def boom(f):
            raise updater.UpdateError("The new version didn't load on this computer, so it was not installed.")
        c = self.make(apply_fn=boom)
        self.now = 200
        c.step()
        self.assertEqual((c.state, c.restart), ("failed", False))
        self.assertIn("didn't load", c.message)

    def test_unsupported_is_reported(self):
        def no(f):
            raise updater.Unsupported("This copy is on the branch mine, not main, so it doesn't update itself.")
        c = self.make(check_fn=no)
        self.now = 200
        c.step()
        self.assertEqual(c.state, "unsupported")
        self.assertIn("mine", c.message)

    def test_now_queues_an_update_even_when_unset_but_still_waits(self):
        awake = [False]
        c = self.make(env={}, idle=lambda asked=False: awake[0])
        self.assertEqual(c.configure(now=True)["choice"], "unset")
        c.step()
        self.assertEqual((c.state, self.applied), ("waiting", []))
        awake[0] = True
        c.step()
        self.assertEqual(len(self.applied), 1)

    def test_choice_is_saved(self):
        c = self.make(env={})
        self.assertEqual(c.configure(auto=True), {"auto": True, "choice": "on", "latest": None, "state": "idle", "message": None})
        self.assertEqual(self.writes, [("NANIT_AUTO_UPDATE", "1")])
        self.assertEqual(c.configure(auto=False)["choice"], "off")
        self.assertEqual(self.writes[-1], ("NANIT_AUTO_UPDATE", "0"))


class LocalApi(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.writes = []
        self.controller = updater.Controller(Path("/nonexistent"), write_env=lambda k, v: self.writes.append((k, v)),
                                             environ={}, check_fn=lambda f: {"status": "current", "latest": "1.5.0"})
        monitor = mock.Mock()
        monitor.local_status_snapshot.return_value = {"ok": True, "babies": []}
        self.server = local_api.LocalMonitorServer(monitor, {}, host="127.0.0.1", port=0, token="secret",
                                                   updates=self.controller)
        self.server._start_bonjour = lambda: None
        await self.server.start()
        self.base = f"http://127.0.0.1:{self.server.bound_port}"
        self.auth = {"Authorization": "Bearer secret"}

    async def asyncTearDown(self):
        await self.server.stop()

    async def post(self, body, headers=None, raw=None):
        async with aiohttp.ClientSession() as s:
            async with s.post(self.base + "/local/update", json=body, data=raw, headers=headers) as r:
                return r.status, await r.json(), dict(r.headers)

    async def test_status_has_version_and_update_block(self):
        async with aiohttp.ClientSession() as s:
            async with s.get(self.base + "/local/status", headers=self.auth) as r:
                data = await r.json()
        self.assertEqual(data["version"], updater.version_in(ROOT))
        self.assertEqual(data["update"], {"auto": False, "choice": "unset", "latest": None, "state": "idle", "message": None})

    async def test_requires_authorization(self):
        with mock.patch.object(local_api, "tailnet_owner_login", return_value=None):
            status, _, _ = await self.post({"auto": True}, {"X-Nanit-Notch": "1"})
        self.assertEqual(status, 401)
        self.assertEqual(self.writes, [])

    async def test_requires_the_notch_header(self):
        status, body, _ = await self.post({"auto": True}, self.auth)
        self.assertEqual(status, 403)
        status, _, _ = await self.post({"auto": True}, {**self.auth, "X-Nanit-Notch": "0"})
        self.assertEqual(status, 403)
        self.assertEqual(self.writes, [])

    async def test_cors_does_not_allow_the_header(self):
        async with aiohttp.ClientSession() as s:
            async with s.options(self.base + "/local/update") as r:
                allowed = r.headers["Access-Control-Allow-Headers"].lower()
        self.assertNotIn("x-nanit-notch", allowed)

    async def test_saves_the_choice_and_returns_the_update_block(self):
        status, body, headers = await self.post({"auto": True, "now": False}, {**self.auth, "X-Nanit-Notch": "1"})
        self.assertEqual(status, 200)
        self.assertEqual(body, {"auto": True, "choice": "on", "latest": None, "state": "idle", "message": None})
        self.assertEqual(self.writes, [("NANIT_AUTO_UPDATE", "1")])

    async def test_now_queues_an_update(self):
        status, _, _ = await self.post({"now": True}, {**self.auth, "X-Nanit-Notch": "1"})
        self.assertEqual(status, 200)
        self.assertTrue(self.controller.requested)

    async def test_bad_bodies_are_400(self):
        h = {**self.auth, "X-Nanit-Notch": "1"}
        for body in ({"auto": "yes"}, {"now": 1}, [1]):
            status, _, _ = await self.post(body, h)
            self.assertEqual(status, 400)
        status, _, _ = await self.post(None, h, raw=b"{nope")
        self.assertEqual(status, 400)

    async def test_caller_cannot_pick_a_url_or_version(self):
        status, _, _ = await self.post({"url": "https://evil.example/x.tgz", "version": "9.9.9", "source": "/tmp"},
                                       {**self.auth, "X-Nanit-Notch": "1"})
        self.assertEqual(status, 200)
        self.assertFalse(self.controller.requested)
        self.assertEqual(self.writes, [])


class KeepUpdated(Base):
    def run_it(self, restart=lambda: "launchd", **kw):
        written = []
        sentence = updater.keep_updated(self.folder, lambda k, v: written.append((k, v)), restart=restart,
                                        fetcher=release("1.4.0")[0], install=kw.get("install", no_install),
                                        run_preflight=no_preflight)
        return sentence, written

    def test_turns_updates_on_installs_changed_requirements_and_restarts(self):
        self.old_install()
        installed = []
        sentence, written = self.run_it(install=lambda f, src=None: installed.append(f) or True)
        self.assertEqual(written, [("NANIT_AUTO_UPDATE", "1")])
        self.assertEqual(len(installed), 1)
        self.assertEqual(sentence, "The bridge is on 1.4.0, installed what it needs, will keep itself up to date and restarted in the background.")
        # nothing changed since: it doesn't install again
        installed.clear()
        self.run_it(install=lambda f, src=None: installed.append(f) or True)
        self.assertEqual(installed, [])

    def test_says_so_when_nothing_runs_in_the_background(self):
        self.old_install()
        sentence, _ = self.run_it(restart=lambda: None)
        self.assertIn("isn't running in the background", sentence)
        self.assertIn("./install.sh", sentence)
        self.assertEqual(sentence.count("\n"), 0)

    def test_updates_too_when_a_newer_release_is_out(self):
        self.old_install()
        written = []
        sentence = updater.keep_updated(self.folder, lambda k, v: written.append((k, v)), restart=lambda: "systemd",
                                        fetcher=release("1.5.0")[0], install=no_install, run_preflight=no_preflight)
        self.assertIn("updated to 1.5.0", sentence)

    def test_still_works_when_github_is_unreachable(self):
        self.old_install()

        def offline(name, limit):
            raise updater.UpdateError("Couldn't reach GitHub to look for an update.")
        sentence = updater.keep_updated(self.folder, lambda k, v: None, restart=lambda: "launchd", fetcher=offline,
                                        install=no_install, run_preflight=no_preflight)
        self.assertIn("will keep itself up to date", sentence)
        self.assertIn("couldn't look for a newer version", sentence)

    def test_restarts_launchd_without_touching_the_real_one(self):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        self.assertEqual(updater.restart_background(run, system=lambda: "Darwin", uid=lambda: 501), "launchd")
        self.assertEqual(calls, [["launchctl", "print", "gui/501/local.nanit-bridge"],
                                 ["launchctl", "kickstart", "-k", "gui/501/local.nanit-bridge"]])

    def test_launchd_not_loaded_means_nothing_to_restart(self):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 113, "", "")
        self.assertIsNone(updater.restart_background(run, system=lambda: "Darwin", uid=lambda: 501))
        self.assertEqual(len(calls), 1)

    def test_restarts_the_systemd_user_unit(self):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        self.assertEqual(updater.restart_background(run, system=lambda: "Linux"), "systemd")
        self.assertEqual(calls[-1], ["systemctl", "--user", "restart", "nanit-bridge.service"])

    def test_inactive_systemd_unit_means_nothing_to_restart(self):
        def run(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 3, "", "")
        self.assertIsNone(updater.restart_background(run, system=lambda: "Linux"))

    def test_no_launchctl_or_systemctl_installed(self):
        def run(cmd, **kw):
            raise FileNotFoundError(cmd[0])
        self.assertIsNone(updater.restart_background(run, system=lambda: "Linux"))


class BridgeWiring(unittest.TestCase):
    def test_restart_reexecs_the_same_command(self):
        import bridge
        calls = []
        with mock.patch.object(sys, "argv", ["bridge.py", "watch"]):
            bridge.restart_into_new_version(lambda exe, args: calls.append((exe, args)))
        self.assertEqual(calls[0][1][1:], [str(bridge.HERE / "bridge.py"), "watch"])

    def test_failed_reexec_exits_quietly(self):
        import bridge

        def fail(exe, args):
            raise OSError("nope")
        self.assertEqual(bridge.restart_into_new_version(fail), 0)

    def test_new_setups_turn_updates_on_unless_chosen(self):
        import bridge
        with tempfile.TemporaryDirectory() as d:
            env = Path(d) / ".env"
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("NANIT_AUTO_UPDATE", None)
                bridge.default_auto_update(env)
                self.assertIn("NANIT_AUTO_UPDATE=1", env.read_text())
                os.environ["NANIT_AUTO_UPDATE"] = "0"
                bridge.default_auto_update(env)
                self.assertIn("NANIT_AUTO_UPDATE=1", env.read_text())  # unchanged: 0 was chosen, nothing rewritten
                os.environ.pop("NANIT_AUTO_UPDATE")

    def test_update_check_command_prints_json(self):
        import bridge
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch.object(updater, "check",
                                                              return_value={"status": "current", "version": "1.4.0", "latest": "1.4.0"}):
            self.assertEqual(bridge.main(["update", "--check"]), 0)
        self.assertEqual(json.loads(out.getvalue())["status"], "current")


if __name__ == "__main__":
    unittest.main()
