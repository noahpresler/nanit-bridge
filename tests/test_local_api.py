import asyncio
import json
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

import aiohttp

import local_api
import nanit
import streamer


class FakeTrack:
    def __init__(self, kind: str = "video"):
        self.kind = kind
        self.readyState = "live"

    def stop(self) -> None:
        self.readyState = "ended"


class FakeRelay:
    def subscribe(self, track, buffered=False):
        return track


class FakePlayer:
    def __init__(self):
        self.video = FakeTrack("video")
        self.audio = FakeTrack("audio")


class FakePC:
    def __init__(self, ice_servers):
        self.ice_servers = ice_servers
        self.tracks = []
        self.handlers = {}
        self.iceGatheringState = "complete"
        self.connectionState = "new"
        self.iceConnectionState = "new"
        self.localDescription = None
        self.closed = False

    def on(self, event, fn):
        self.handlers[event] = fn

    def addTrack(self, track):
        self.tracks.append(track)

    async def setRemoteDescription(self, desc):
        self.remote = desc

    async def createAnswer(self):
        return SimpleNamespace(sdp="v=0\r\na=candidate:1 1 udp 1 127.0.0.1 9 typ host\r\n", type="answer")

    async def setLocalDescription(self, desc):
        self.localDescription = desc

    async def close(self):
        self.closed = True


class FakeNanit:
    def __init__(self):
        self._motion_cb = None
        self._sound_cb = None
        self._motion = {}
        self._sound = {}
        self._room = {"b1": (21.4, 46.0)}
        self._nv = {"b1": True}
        self._sleep_mode = {"b1": False}

    def set_motion_callback(self, cb):
        self._motion_cb = cb

    def set_sound_callback(self, cb):
        self._sound_cb = cb

    def set_sting_callback(self, cb):
        self._sting_cb = cb

    def motion_active(self, uid):
        return self._motion.get(uid, False)

    def sound_active(self, uid):
        return self._sound.get(uid, False)

    def last_room(self, uid):
        return self._room.get(uid, (None, None))

    def night_vision(self, baby):
        return self._nv.get(baby.uid)

    def camera_sleep_mode(self, baby):
        return self._sleep_mode.get(baby.uid)

    async def start_stream(self, baby, **kw):
        return "rtmps://example.invalid/live", 200

    async def stop_stream(self, baby, **kw):
        return True

    async def snapshot(self, baby):
        return b"\xff\xd8\xff\xe0fakejpeg"


class FakeMiaraClient:
    def __init__(self, *, allow_read: bool = False, entries=None):
        self.allow_read = allow_read
        self.entries = entries or []
        self.calls = []

    def request(self, method, path, body=None, key=None):
        self.calls.append((method, path))
        if path.startswith("/events?"):
            if not self.allow_read:
                raise RuntimeError("scope: this connection has no read access")
            return {"entries": self.entries}
        if path == "/monitors:sessions":
            return {"sessions": [], "ice_servers": []}
        return {}


class LocalApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake_nanit = FakeNanit()
        self.fake_client = FakeMiaraClient(allow_read=False)
        self.state = {
            "open": {"b1": {"key": "nanit:b1:1", "start": "2026-12-26T15:48:21Z"}},
            "last_sync": "2026-12-26T16:50:00Z",
        }
        self.monitor = streamer.MonitorStreamer(
            self.fake_nanit,
            self.fake_client,
            {"b1": "child-1"},
            state=self.state,
            pc_factory=FakePC,
            player_factory=lambda url, **kw: FakePlayer(),
            relay_factory=FakeRelay,
            sdp_factory=lambda sdp, typ: SimpleNamespace(sdp=sdp, type=typ),
            local_rtmp=False,
            player_in_thread=False,
            idle_stop_grace=0.0,
        )
        self.baby = nanit.Baby(uid="b1", name="Maya", camera_uid="cam1")
        self.monitor.set_babies([self.baby])
        self.monitor.set_sleeping_babies({"b1"})
        self.monitor.set_crib_presence({"b1": ("in_crib", datetime(2026, 12, 26, 16, 40, tzinfo=timezone.utc), None)})
        self.refreshed = 0
        self.server = local_api.LocalMonitorServer(
            self.monitor,
            self.state,
            client=self.fake_client,
            trigger_sync=self._bump_refresh,
            port=0,
        )
        await self.server.start()
        self.base = f"http://127.0.0.1:{self.server.bound_port}"

    def _bump_refresh(self):
        self.refreshed += 1

    async def asyncTearDown(self):
        await self.server.stop()
        await self.monitor.close_all()

    async def test_status_snapshot_and_refresh(self):
        async with aiohttp.ClientSession() as http:
            async with http.get(f"{self.base}/local/status") as r:
                self.assertEqual(r.status, 200)
                data = await r.json()
                self.assertTrue(data["ok"])
                self.assertEqual(len(data["babies"]), 1)
                b = data["babies"][0]
                self.assertEqual(b["name"], "Maya")
                self.assertTrue(b["nap_active"])
                self.assertTrue(b["asleep"])
                self.assertEqual(b["sleep_started_at"], "2026-12-26T15:48:21Z")
                self.assertEqual(b["room_temp_c"], 21.4)
                self.assertEqual(b["humidity"], 46)

            async with http.get(f"{self.base}/local/snapshot/b1") as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(r.content_type, "image/jpeg")
                self.assertTrue((await r.read()).startswith(b"\xff\xd8"))

            async with http.post(f"{self.base}/local/refresh") as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(self.refreshed, 1)

    async def test_sleep_ended_in_miara_is_not_a_nap(self):
        # Nanit still has the sleep open, but someone ended it in Miara: the notch stops the nap.
        self.state["kept"] = {"nanit:b1:1": {
            "fields": ["started_at", "ended_at"],
            "started_at": "2026-12-26T15:40:00Z", "ended_at": "2026-12-26T16:20:00Z"}}
        self.monitor.set_sleeping_babies(set())  # the bridge's sync reads the same rule (sleeping_baby_uids)
        async with aiohttp.ClientSession() as http:
            async with http.get(f"{self.base}/local/status") as r:
                b = (await r.json())["babies"][0]
        self.assertFalse(b["asleep"])
        self.assertIsNone(b["sleep_started_at"])
        self.assertIsNone(b["sleep_source"])

    async def test_sleep_with_only_start_changed_in_miara_stays_a_nap(self):
        self.state["kept"] = {"nanit:b1:1": {
            "fields": ["started_at"], "started_at": "2026-12-26T15:40:00Z", "ended_at": None}}
        async with aiohttp.ClientSession() as http:
            async with http.get(f"{self.base}/local/status") as r:
                b = (await r.json())["babies"][0]
        self.assertTrue(b["asleep"])

    async def test_local_webrtc_survives_reconcile_and_closes_cleanly(self):
        offer = "v=0\r\na=candidate:1 1 udp 1 127.0.0.1 9 typ host\r\n"
        async with aiohttp.ClientSession() as http:
            async with http.post(
                f"{self.base}/local/webrtc/offer",
                json={"baby_uid": "b1", "offer_sdp": offer},
            ) as r:
                self.assertEqual(r.status, 200)
                res = await r.json()
                sid = res["session_id"]
                self.assertTrue(sid.startswith("local-"))
                self.assertIn("typ host", res["answer_sdp"])

            # Miara server reconcile returns empty server sessions; local session must remain alive.
            await self.monitor.reconcile_sessions()
            self.assertIn(sid, self.monitor.active_session_ids)

            async with http.delete(f"{self.base}/local/webrtc/{sid}") as r:
                self.assertEqual(r.status, 200)
            self.assertNotIn(sid, self.monitor.active_session_ids)

    async def test_websocket_receives_initial_status_and_motion_sound_events(self):
        async with aiohttp.ClientSession() as http:
            async with http.ws_connect(f"{self.base}/local/events") as ws:
                first = json.loads((await ws.receive(timeout=2)).data)
                self.assertEqual(first["type"], "status")
                self.assertEqual(first["babies"][0]["name"], "Maya")

                self.fake_nanit._motion_cb("b1", datetime(2026, 12, 26, 16, 55, tzinfo=timezone.utc))
                ev_m = json.loads((await ws.receive(timeout=2)).data)
                self.assertEqual(ev_m["type"], "motion")
                self.assertEqual(ev_m["baby_uid"], "b1")

                self.fake_nanit._sound_cb("b1", datetime(2026, 12, 26, 16, 56, tzinfo=timezone.utc))
                ev_s = json.loads((await ws.receive(timeout=2)).data)
                self.assertEqual(ev_s["type"], "sound")
                self.assertEqual(ev_s["baby_uid"], "b1")

    async def test_miara_read_scope_disables_cleanly_on_403_and_works_when_allowed(self):
        # Default client refuses read scope -> disables polling without crashing
        await self.server.poll_miara_open_sleeps_once()
        self.assertFalse(self.server._miara_read_supported)

        # Client with read scope surfaces a manually-started Miara sleep even when Nanit state has no open sleep
        self.state["open"] = {}
        self.monitor.set_sleeping_babies(set())
        self.monitor.set_crib_presence({"b1": ("empty", None, None)})
        self.server.client = FakeMiaraClient(
            allow_read=True,
            entries=[{"kind": "sleep", "started_at": "2026-12-26T16:59:00Z", "ended_at": None}],
        )
        self.server._miara_read_supported = True
        changed = await self.server.poll_miara_open_sleeps_once()
        self.assertTrue(changed)
        snap = self.server._status_payload()
        self.assertTrue(snap["babies"][0]["nap_active"])
        self.assertEqual(snap["babies"][0]["sleep_source"], "miara")
        self.assertEqual(snap["babies"][0]["sleep_started_at"], "2026-12-26T16:59:00Z")

    async def test_token_auth_and_cgnat_ice_filter(self):
        self.server.token = "secret-token-123"
        async with aiohttp.ClientSession() as http:
            async with http.get(f"{self.base}/local/status") as r:
                self.assertEqual(r.status, 401)
            async with http.get(
                f"{self.base}/local/status",
                headers={"Authorization": "Bearer secret-token-123"},
            ) as r:
                self.assertEqual(r.status, 200)
            async with http.get(f"{self.base}/local/status?token=secret-token-123") as r:
                self.assertEqual(r.status, 200)

        # STUN sessions still drop Tailscale CGNAT; host-only sessions keep it for remote Tailscale peers.
        addrs = ["192.168.86.39", "100.109.0.45", "127.0.0.1"]
        self.assertEqual(streamer._filter_ice_addresses(addrs, include_cgnat=False), ["192.168.86.39"])
        self.assertEqual(
            streamer._filter_ice_addresses(addrs, include_cgnat=True),
            ["192.168.86.39", "100.109.0.45"],
        )

    async def test_same_tailscale_account_needs_no_token(self):
        self.server.token = "secret-token-123"
        orig_owner, orig_whois = local_api.tailnet_owner_login, local_api.tailnet_login_for
        local_api.tailnet_owner_login = lambda: "noah@presler.me"
        local_api.tailnet_login_for = lambda ip: {"100.95.75.108": "Noah@Presler.me", "100.70.1.2": "guest@example.com"}.get(ip)
        try:
            async with aiohttp.ClientSession() as http:
                # Through `tailscale serve`: loopback plus the identity header.
                async with http.get(f"{self.base}/local/status", headers={"Tailscale-User-Login": "noah@presler.me"}) as r:
                    self.assertEqual(r.status, 200)
                async with http.get(f"{self.base}/local/status", headers={"Tailscale-User-Login": "guest@example.com"}) as r:
                    self.assertEqual(r.status, 401)
                async with http.get(f"{self.base}/local/status") as r:
                    self.assertEqual(r.status, 401)

            def req(remote, headers=None):
                return SimpleNamespace(remote=remote, headers=headers or {}, query={})

            # Direct to the Tailscale address: `tailscale whois` names the account.
            self.assertTrue(await self.server._authorized(req("100.95.75.108")))
            self.assertFalse(await self.server._authorized(req("100.70.1.2")))
            self.assertFalse(await self.server._authorized(req("100.99.9.9")))
            # A LAN address never gets in on an identity header.
            self.assertFalse(await self.server._authorized(req("192.168.1.30", {"Tailscale-User-Login": "noah@presler.me"})))

            local_api.os.environ["NANIT_TRUST_TAILNET"] = "0"
            self.assertFalse(await self.server._authorized(req("100.95.75.108")))
        finally:
            local_api.os.environ.pop("NANIT_TRUST_TAILNET", None)
            local_api.tailnet_owner_login, local_api.tailnet_login_for = orig_owner, orig_whois

    async def test_temperature_unit_follows_miara_volume_unit(self):
        calls = []
        def request(method, path):
            calls.append(path)
            return {"units": {"volume": "oz"}}
        # Stop the server's own Miara read loop so it can't race these calls.
        task = self.server._miara_poll_task
        if task is not None:
            task.cancel()
            try:
                await task
            except BaseException:
                pass
            self.server._miara_poll_task = None
        self.server.client = SimpleNamespace(request=request)
        self.server._miara_read_supported = True
        orig = self.server.monitor.children
        try:
            self.server.monitor.children = {"baby-1": "child-1"}
            self.assertNotIn("units", self.server._status_payload())
            await self.server.refresh_miara_units_once()
            self.assertEqual(self.server._status_payload()["units"], {"temperature": "F"})
            self.assertEqual(calls, ["/status?child_id=child-1"])
            self.server.client = SimpleNamespace(request=lambda m, p: {"units": {"volume": "ml"}})
            await self.server.refresh_miara_units_once()
            self.assertEqual(self.server._status_payload()["units"], {"temperature": "C"})
        finally:
            self.server.monitor.children = orig

    def test_tailscale_address_ranges(self):
        self.assertTrue(local_api.is_tailscale_ip("100.64.0.1"))
        self.assertTrue(local_api.is_tailscale_ip("100.127.255.254"))
        self.assertFalse(local_api.is_tailscale_ip("100.128.0.1"))
        self.assertFalse(local_api.is_tailscale_ip("192.168.1.2"))
        self.assertTrue(local_api.is_tailscale_ip("fd7a:115c:a1e0::1"))

    async def test_default_pc_factory_empty_list_disables_default_stun(self):
        if not streamer.HAS_WEBRTC:
            self.skipTest("aiortc not installed")
        pc = streamer._default_pc_factory([])
        try:
            self.assertEqual(pc._RTCPeerConnection__configuration.iceServers, [])
        finally:
            await pc.close()

    async def test_pairing_link_and_host_name_in_status(self):
        link = local_api.build_pairing_link(
            primary_url="https://mac-mini.tailnet.ts.net:8443/",
            token="tok_123",
            fallbacks=["http://192.168.1.10:18492/", "https://mac-mini.tailnet.ts.net:8443"],
            name="Mac mini",
        )
        self.assertTrue(link.startswith("nanitmac://connect?"))
        self.assertIn("url=https%3A%2F%2Fmac-mini.tailnet.ts.net%3A8443", link)
        self.assertIn("token=tok_123", link)
        self.assertIn("fallbacks=http%3A%2F%2F192.168.1.10%3A18492", link)
        self.assertIn("name=Mac%20mini", link)

        snap = self.server._status_payload()
        self.assertTrue(bool(snap.get("host_name")))


if __name__ == "__main__":
    unittest.main()
