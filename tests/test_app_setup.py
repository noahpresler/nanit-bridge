import asyncio
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app_setup  # noqa: E402
import bridge  # noqa: E402
import nanit  # noqa: E402
from tests.test_bridge import CHILD, T0, FakeHttp, Resp  # noqa: E402

PASSWORD = "hunter2-very-secret"
BABIES = [nanit.Baby("u1", "Juniper (sample)", "cam1")]


def run_step(step, stdin="", **kw):
    out = io.StringIO()
    code = app_setup.run(step, stdin=io.StringIO(stdin), out=out, **kw)
    lines = [json.loads(line) for line in out.getvalue().splitlines()]
    return code, lines, out.getvalue()


class EnvCase(unittest.TestCase):
    KEYS = ("MIARA_TOKEN", "MIARA_CHILD_ID", "MIARA_CHILDREN", "MIARA_BASE", "NANIT_LOCAL_TOKEN",
            "NANIT_LOCAL_PORT", "NANIT_LOCAL_HOST", "NANIT_BONJOUR")

    def setUp(self):
        self.old = {k: os.environ.get(k) for k in self.KEYS}
        for k in self.KEYS:
            os.environ.pop(k, None)
        os.environ["MIARA_BASE"] = "https://example.test/api/v1"
        self.tmp = tempfile.TemporaryDirectory()
        self.env = Path(self.tmp.name) / ".env"

    def tearDown(self):
        for k, v in self.old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.tmp.cleanup()


class NanitStepTests(EnvCase):
    def test_sign_in_without_a_code_step(self):
        async def fake(email, password, mfa_token=None, code=None):
            return {"babies": BABIES}

        with mock.patch.object(nanit, "sign_in", fake):
            code, lines, _ = run_step("nanit-sign-in", json.dumps({"email": "a@b.c", "password": PASSWORD}))
        self.assertEqual(code, 0)
        self.assertEqual(lines, [{"status": "signed_in", "babies": [{"uid": "u1", "name": "Juniper (sample)"}]}])

    def test_mfa_path_sends_a_code_then_signs_in(self):
        calls = []

        async def fake(email, password, mfa_token=None, code=None):
            calls.append((email, password, mfa_token, code))
            return {"mfa_token": "mfa-1"} if mfa_token is None else {"babies": BABIES}

        with mock.patch.object(nanit, "sign_in", fake):
            _, first, _ = run_step("nanit-sign-in", json.dumps({"email": "a@b.c", "password": PASSWORD}))
            _, second, _ = run_step("nanit-code", json.dumps(
                {"email": "a@b.c", "password": PASSWORD, "mfa_token": "mfa-1", "code": " 123456 "}))
        self.assertEqual(first, [{"status": "code_sent", "mfa_token": "mfa-1"}])
        self.assertEqual(second[0]["status"], "signed_in")
        self.assertEqual(calls[1], ("a@b.c", PASSWORD, "mfa-1", "123456"))

    def test_wrong_password_and_wrong_code_are_plain_sentences(self):
        async def fake(email, password, mfa_token=None, code=None):
            raise nanit.NanitError("Nanit didn't accept that code. Codes expire quickly: sign in again.")

        with mock.patch.object(nanit, "sign_in", fake):
            code, lines, _ = run_step("nanit-code", json.dumps(
                {"email": "a@b.c", "password": PASSWORD, "mfa_token": "m", "code": "000000"}))
        self.assertEqual(code, 0)
        self.assertEqual(lines[0]["status"], "error")
        self.assertIn("didn't accept that code", lines[0]["message"])

    def test_network_failure_has_no_traceback(self):
        async def fake(*a, **k):
            raise OSError("boom at /usr/lib/python/x.py line 3")

        with mock.patch.object(nanit, "sign_in", fake):
            _, lines, raw = run_step("nanit-sign-in", json.dumps({"email": "a@b.c", "password": PASSWORD}))
        self.assertEqual(lines[0]["status"], "error")
        self.assertNotIn("boom", raw)
        self.assertNotIn("Traceback", raw)

    def test_missing_fields_and_bad_stdin_are_errors_not_crashes(self):
        for step, stdin in (("nanit-sign-in", "{}"), ("nanit-code", json.dumps({"email": "a", "password": "b"})),
                            ("nanit-sign-in", "not json"), ("nanit-sign-in", "[1]")):
            code, lines, _ = run_step(step, stdin)
            self.assertEqual(code, 0)
            self.assertEqual(lines[0]["status"], "error")

    def test_the_password_never_reaches_env_or_output(self):
        async def fake(email, password, mfa_token=None, code=None):
            return {"babies": BABIES}

        with mock.patch.object(nanit, "sign_in", fake), mock.patch.object(bridge, "ENV_FILE", self.env):
            _, _, raw = run_step("nanit-sign-in", json.dumps({"email": "a@b.c", "password": PASSWORD}))
        self.assertNotIn(PASSWORD, raw)
        self.assertFalse(self.env.exists() and PASSWORD in self.env.read_text())

    def test_real_sign_in_saves_tokens_only(self):
        """Through nanit.sign_in itself, with Nanit's client faked: what's saved is the session, not the password."""
        import aionanit

        saved = []

        class FakeClient:
            def __init__(self, http):
                self.token_manager = mock.Mock()

            async def async_login(self, email, password):
                return {"access_token": "acc", "refresh_token": "ref"}

        class FakeNanitObj:
            def _tokens_refreshed(self, *a):
                pass

            async def babies(self):
                return BABIES

        with mock.patch.object(aionanit, "NanitClient", FakeClient), \
                mock.patch.object(nanit, "save_session", saved.append), \
                mock.patch.object(nanit, "Nanit", FakeNanitObj):
            res = asyncio.run(nanit.sign_in("a@b.c", PASSWORD))
        self.assertEqual(res["babies"], BABIES)
        self.assertEqual(saved, [{"access_token": "acc", "refresh_token": "ref"}])
        self.assertNotIn(PASSWORD, json.dumps(saved))


class MiaraLinkTests(EnvCase):
    def link_http(self, status, kids=()):
        return FakeHttp(
            Resp(200, {"token": "miara_tok", "code": "ABCD-1234", "url": "https://miara.test/link/x",
                       "expires_in": 600, "interval": 1}),
            Resp(200, {"status": "pending"}),
            Resp(200, {"status": status}),
            Resp(200, {"children": list(kids)}),
        )

    def test_approved_with_one_child_writes_token_and_child(self):
        http = self.link_http("approved", [{"id": CHILD, "name": "Juniper"}])
        _, lines, _ = run_step("miara-link", json.dumps({"name": "Noah's Mac"}), http=http, sleep=lambda s: None,
                               env_file=self.env)
        self.assertEqual(lines[0], {"status": "open", "url": "https://miara.test/link/x", "code": "ABCD-1234",
                                    "expires_in": 600})
        self.assertEqual(lines[1], {"status": "approved", "children": [{"id": CHILD, "name": "Juniper"}]})
        self.assertEqual(http.calls[0]["body"]["name"], "Noah's Mac")
        text = self.env.read_text()
        self.assertIn("MIARA_TOKEN=miara_tok", text)
        self.assertIn(f"MIARA_CHILD_ID={CHILD}", text)
        self.assertEqual(oct(self.env.stat().st_mode & 0o777), "0o600")

    def test_two_children_write_the_token_only(self):
        kids = [{"id": "k1", "name": "A"}, {"id": "k2", "name": "B"}]
        _, lines, _ = run_step("miara-link", "{}", http=self.link_http("approved", kids), sleep=lambda s: None,
                               env_file=self.env)
        self.assertEqual(len(lines[1]["children"]), 2)
        self.assertNotIn("MIARA_CHILD_ID", self.env.read_text())

    def test_denied_and_expired_write_nothing(self):
        for status in ("denied", "expired"):
            _, lines, _ = run_step("miara-link", "{}", http=self.link_http(status), sleep=lambda s: None,
                                   env_file=self.env)
            self.assertEqual(lines[-1], {"status": status})
            self.assertFalse(self.env.exists())

    def test_unreachable_miara_is_a_sentence(self):
        http = FakeHttp(OSError("down"))
        code, lines, raw = run_step("miara-link", "{}", http=http, sleep=lambda s: None, env_file=self.env)
        self.assertEqual(code, 0)
        self.assertEqual(lines[0]["status"], "error")
        self.assertNotIn("Traceback", raw)

    def test_never_opens_a_browser(self):
        with mock.patch("webbrowser.open") as opened:
            run_step("miara-link", "{}", http=self.link_http("denied"), sleep=lambda s: None, env_file=self.env)
        opened.assert_not_called()


class StartStatusTests(EnvCase):
    def test_start_installs_the_login_item_and_reports_the_local_api(self):
        import guide

        os.environ["NANIT_LOCAL_TOKEN"] = "loc"
        os.environ["MIARA_TOKEN"] = "t"
        with mock.patch.object(guide, "start_in_background") as started:
            _, lines, _ = run_step("start", env_file=self.env)
        started.assert_called_once()
        self.assertEqual(lines, [{"status": "running", "local_url": "http://127.0.0.1:18492", "token": "loc",
                                  "miara": True}])

    def test_start_without_miara_or_token(self):
        import guide

        with mock.patch.object(guide, "start_in_background"):
            _, lines, _ = run_step("start", env_file=self.env)
        self.assertEqual(lines[0]["token"], None)
        self.assertIs(lines[0]["miara"], False)

    def test_start_failure_is_an_error_line(self):
        import guide

        with mock.patch.object(guide, "start_in_background", side_effect=bridge.BridgeError("macOS didn't start it: x")):
            code, lines, _ = run_step("start", env_file=self.env)
        self.assertEqual(code, 0)
        self.assertEqual(lines[0], {"status": "error", "message": "macOS didn't start it: x"})

    def test_status(self):
        import guide

        os.environ["MIARA_TOKEN"] = "t"
        with mock.patch.object(nanit, "load_session", side_effect=nanit.NanitError("Not signed in")), \
                mock.patch.object(guide, "running", return_value=True):
            _, lines, _ = run_step("status")
        self.assertEqual(lines, [{"status": "ok", "nanit": False, "miara": True, "running": True}])
        with mock.patch.object(nanit, "load_session", return_value={"refresh_token": "r"}), \
                mock.patch.object(guide, "running", return_value=False):
            os.environ.pop("MIARA_TOKEN")
            _, lines, _ = run_step("status")
        self.assertEqual(lines, [{"status": "ok", "nanit": True, "miara": False, "running": False}])

    def test_bridge_main_routes_app_setup(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch("sys.stdin", io.StringIO("")), \
                mock.patch.object(nanit, "load_session", side_effect=nanit.NanitError("x")):
            import guide
            with mock.patch.object(guide, "running", return_value=False):
                self.assertEqual(bridge.main(["app-setup", "status"]), 0)
        self.assertEqual(json.loads(out.getvalue())["status"], "ok")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(bridge.main(["app-setup", "nope"]), 0)
        self.assertEqual(json.loads(out.getvalue())["status"], "error")


class MonitorOnlyTests(EnvCase):
    def test_watch_without_a_token_runs_monitor_only(self):
        seen = {}

        async def fake_watch(n, client, state, state_path, children, monitor=None):
            seen.update(client=client, children=children)
            return 0

        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(bridge, "watch", fake_watch), \
                contextlib.redirect_stdout(out):
            code = bridge.main(["watch", "--state", str(Path(tmp) / "s.json")], now=T0, nanit_rest=bridge.SampleNanit(T0))
        self.assertEqual(code, 0)
        self.assertIsNone(seen["client"])
        self.assertEqual(out.getvalue().count(bridge.MONITOR_ONLY_NOTICE), 1)
        self.assertEqual(bridge.MONITOR_ONLY_NOTICE,
                         "Monitor only: not logging to Miara. Run bridge.py setup to connect it.")

    def test_sync_and_import_still_need_a_token(self):
        for cmd in ("sync", "import"):
            with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stderr(io.StringIO()) as err:
                code = bridge.main([cmd, "--state", str(Path(tmp) / "s.json")], now=T0,
                                   nanit_rest=bridge.SampleNanit(T0))
            self.assertEqual(code, 1)
            self.assertIn("No Miara token", err.getvalue())

    def test_a_sync_without_a_client_tracks_sleep_and_sends_nothing(self):
        async def go():
            state = {}
            async with nanit.Nanit(rest=bridge.SampleNanit(T0)) as n:
                await bridge.sync_once(n, None, state, {"*": bridge.MONITOR_ONLY_CHILD}, T0, quiet=True)
            return state

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            state = asyncio.run(go())
        self.assertTrue(state["open"])  # the sample baby is asleep
        self.assertEqual(out.getvalue(), "")

    def test_watch_loop_never_calls_miara_without_a_client(self):
        calls = []

        async def go():
            state = {}
            async with nanit.Nanit(rest=bridge.SampleNanit(T0)) as n:
                with mock.patch.object(bridge, "wait_for_next", side_effect=lambda *a: calls.append(a)), \
                        mock.patch.object(bridge.local_api, "configured_local_port", return_value=0):
                    task = asyncio.create_task(bridge.watch(n, None, state, Path(self.tmp.name) / "s.json",
                                                            {"*": bridge.MONITOR_ONLY_CHILD}))
                    await asyncio.sleep(1.5)
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            return state

        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            state = asyncio.run(go())
        self.assertEqual(calls, [])
        self.assertTrue(state.get("last_sync"))


if __name__ == "__main__":
    unittest.main()
