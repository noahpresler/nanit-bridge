"""Tests for Nanit STING (breathing monitor) protobufs, auto-start, and remote commands."""
from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timezone

import bridge
import nanit
import streamer


class _FakeClient:
    def __init__(self, *, reject_breathing: bool = False):
        self.calls: list[tuple[str, str, dict | None]] = []
        self.sessions_response: dict = {"sessions": [], "ice_servers": []}
        self.reject_breathing = reject_breathing

    def request(self, method: str, path: str, body=None, key=None):
        self.calls.append((method, path, body))
        if method == "GET" and path == "/monitors:sessions":
            return dict(self.sessions_response)
        if method == "POST" and path == "/monitors" and self.reject_breathing:
            if body and ("breathing_state" in body or "breathing" in (body.get("capabilities") or [])):
                raise RuntimeError("Unknown field breathing_state")
        return {"ok": True}


class _FakeNanit:
    def __init__(self):
        self._sting_cb = None
        self.start_calls: list[str] = []
        self.stop_calls: list[str] = []
        self.next_start_status: nanit.StingStatus | None = nanit.StingStatus(
            code=nanit.STING_STATE_MONITORING,
            bpm=31,
            point=(463, 628),
            started_at=datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc),
            updated_at=datetime(2026, 12, 14, 18, 1, tzinfo=timezone.utc),
        )
        self.current_status: nanit.StingStatus | None = nanit.StingStatus(code=nanit.STING_STATE_STOPPED)

    def set_motion_callback(self, cb):
        pass

    def set_sting_callback(self, cb):
        self._sting_cb = cb

    def night_vision(self, baby):
        return True

    async def get_sting_status(self, baby):
        return self.current_status

    async def start_sting(self, baby):
        self.start_calls.append(baby.uid)
        return self.next_start_status

    async def stop_sting(self, baby):
        self.stop_calls.append(baby.uid)
        return True


class TestStingWireProtocol(unittest.TestCase):
    def test_decode_live_push_and_response(self):
        # Exact captured PUT_STING_STATUS push with state=2, bpm=32, point=(463,628)
        push_hex = (
            "0801126a0898021020ba016208021001180120002a0608cf0310f404320608cf0310f404"
            "40c0dc80d9064a194e333031444d4e323534344436475f3137393732373130363450205800"
            "620b317a5531647662303534636886047098dc80d9068801009501dea6cc3f9d016ae63b40"
        )
        decoded = nanit.decode_sting_frame(bytes.fromhex(push_hex))
        self.assertIsNotNone(decoded)
        kind, rid, rtype, scode, st = decoded
        self.assertEqual(kind, "push")
        self.assertEqual(rtype, nanit.REQ_PUT_STING_STATUS)
        self.assertIsNone(scode)
        self.assertIsNotNone(st)
        self.assertTrue(st.active)
        self.assertEqual(st.state_name, "monitoring")
        self.assertEqual(st.bpm, 32)
        self.assertEqual(st.point, (463, 628))
        self.assertEqual(st.session_id, "N301DMN2544D6G_1797271064")
        self.assertIsNotNone(st.started_at)
        self.assertIsNotNone(st.updated_at)

    def test_decode_stopped_and_init_failed_responses(self):
        stopped_hex = "08021a0d08c901102418c801aa01020806"
        decoded = nanit.decode_sting_frame(bytes.fromhex(stopped_hex))
        self.assertIsNotNone(decoded)
        kind, rid, rtype, scode, st = decoded
        self.assertEqual((kind, rid, rtype, scode), ("response", 201, nanit.REQ_GET_STING_STATUS, 200))
        self.assertEqual(st.state_name, "off")

        failed_hex = "08021a2a08c901102418c801aa011f08093a1b53746f70706564206265636175736520696e6974206661696c6564"
        decoded2 = nanit.decode_sting_frame(bytes.fromhex(failed_hex))
        self.assertIsNotNone(decoded2)
        self.assertEqual(decoded2[4].state_name, "not_in_view")
        self.assertIn("init failed", decoded2[4].reason or "")

    def test_encode_start_stop_get_status(self):
        raw_start = nanit.encode_sting_start(90001, (440, 620))
        top = dict((f, v) for f, _, v in nanit._decode_wire(raw_start))
        self.assertEqual(top[1], 1)  # Message.REQUEST
        req = dict((f, v) for f, _, v in nanit._decode_wire(top[2]))
        self.assertEqual(req[1], 90001)
        self.assertEqual(req[2], nanit.REQ_PUT_STING_START)
        start_msg = dict((f, v) for f, _, v in nanit._decode_wire(req[22]))
        pt = dict((f, v) for f, _, v in nanit._decode_wire(start_msg[5]))
        self.assertEqual((pt[1], pt[2]), (440, 620))

        raw_stop = nanit.encode_sting_stop(90002)
        req_stop = dict((f, v) for f, _, v in nanit._decode_wire(dict((f, v) for f, _, v in nanit._decode_wire(raw_stop))[2]))
        self.assertEqual(req_stop[2], nanit.REQ_PUT_STING_STOP)


class TestBreathingStreamer(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_by_default_omits_capability_and_fields(self):
        baby = nanit.Baby(uid="b1", name="Nora", camera_uid="CAM1")
        fake_nanit = _FakeNanit()
        fake_client = _FakeClient()
        ms = streamer.MonitorStreamer(fake_nanit, fake_client, {"b1": "child-1"}, snapshot_only=True)
        ms.set_babies([baby])
        await ms.register_all()
        post_bodies = [b for m, p, b in fake_client.calls if m == "POST" and p == "/monitors"]
        self.assertEqual(len(post_bodies), 1)
        self.assertNotIn("breathing", post_bodies[0]["capabilities"])
        self.assertNotIn("breathing_state", post_bodies[0])

    async def test_enabled_advertises_capability_and_falls_back_on_old_server(self):
        baby = nanit.Baby(uid="b1", name="Nora", camera_uid="CAM1")
        fake_nanit = _FakeNanit()
        fake_client = _FakeClient(reject_breathing=True)
        ms = streamer.MonitorStreamer(
            fake_nanit, fake_client, {"b1": "child-1"},
            snapshot_only=True, breathing_enabled=True, breathing_auto_start=True,
        )
        ms.set_babies([baby])
        ok = await ms.register_all()
        self.assertTrue(ok)
        self.assertFalse(ms._breathing_fields_supported)

    async def test_crib_only_auto_start_and_not_in_view_reset_on_empty(self):
        baby = nanit.Baby(uid="b1", name="Nora", camera_uid="CAM1")
        fake_nanit = _FakeNanit()
        fake_nanit.next_start_status = nanit.StingStatus(code=nanit.STING_STATE_INIT_FAILED, reason="not in view")
        fake_client = _FakeClient()
        ms = streamer.MonitorStreamer(
            fake_nanit, fake_client, {"b1": "child-1"},
            snapshot_only=True, breathing_enabled=True, breathing_auto_start=True,
        )
        ms.set_babies([baby])
        await ms.register_all()
        now = datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc)
        # Transition to in_crib triggers auto-start
        await ms.sync_crib_presence({"b1": ("in_crib", now, None)})
        await asyncio.sleep(0.05)
        self.assertEqual(fake_nanit.start_calls, ["b1"])
        self.assertEqual(ms._breathing_state.get("b1"), "not_in_view")
        # Transition to empty clears not_in_view back to off
        await ms.sync_crib_presence({"b1": ("empty", now, now)})
        self.assertEqual(ms._breathing_state.get("b1"), "off")

    async def test_remote_breathing_commands_via_reconcile_and_wake(self):
        baby = nanit.Baby(uid="b1", name="Nora", camera_uid="CAM1")
        fake_nanit = _FakeNanit()
        fake_client = _FakeClient()
        fake_client.sessions_response = {
            "sessions": [],
            "ice_servers": [],
            "breathing_commands": [
                {"child_id": "child-1", "desired": "on", "requested_at": "2026-12-14T18:00:00Z"}
            ],
        }
        ms = streamer.MonitorStreamer(
            fake_nanit, fake_client, {"b1": "child-1"},
            snapshot_only=True, breathing_enabled=True,
        )
        ms.set_babies([baby])
        await ms.register_all()
        should_sync = await bridge.handle_wake("breathing_start", fake_nanit, ms, datetime.now(timezone.utc))
        self.assertFalse(should_sync)
        self.assertEqual(fake_nanit.start_calls, ["b1"])
        self.assertEqual(ms._breathing_state.get("b1"), "monitoring")
        self.assertEqual(ms._breathing_bpm.get("b1"), 31)

        # Duplicate command with same requested_at is ignored
        await ms.reconcile_sessions()
        self.assertEqual(len(fake_nanit.start_calls), 1)

        # Stop command
        fake_client.sessions_response["breathing_commands"] = [
            {"child_id": "child-1", "desired": "off", "requested_at": "2026-12-14T18:05:00Z"}
        ]
        await bridge.handle_wake("breathing_stop", fake_nanit, ms, datetime.now(timezone.utc))
        self.assertEqual(fake_nanit.stop_calls, ["b1"])
        self.assertEqual(ms._breathing_state.get("b1"), "off")

    async def test_live_bpm_push_throttles_breathing_rate_readings_to_once_per_minute(self):
        baby = nanit.Baby(uid="b1", name="Nora", camera_uid="CAM1")
        fake_nanit = _FakeNanit()
        fake_client = _FakeClient()
        ms = streamer.MonitorStreamer(
            fake_nanit, fake_client, {"b1": "child-1"},
            snapshot_only=True, breathing_enabled=True,
        )
        ms.set_babies([baby])
        await ms.register_all()
        t1 = datetime(2026, 12, 14, 18, 2, 10, tzinfo=timezone.utc)
        t2 = datetime(2026, 12, 14, 18, 2, 25, tzinfo=timezone.utc)
        t3 = datetime(2026, 12, 14, 18, 3, 5, tzinfo=timezone.utc)
        fake_nanit._sting_cb("b1", nanit.StingStatus(code=2, bpm=30, updated_at=t1))
        fake_nanit._sting_cb("b1", nanit.StingStatus(code=2, bpm=31, updated_at=t2))
        fake_nanit._sting_cb("b1", nanit.StingStatus(code=2, bpm=29, updated_at=t3))
        await asyncio.sleep(0.05)
        reading_calls = [b for m, p, b in fake_client.calls if m == "POST" and p == "/readings"]
        self.assertEqual(len(reading_calls), 2)
        self.assertEqual(reading_calls[0]["readings"][0]["metric"], "breathing_rate")
        self.assertEqual(reading_calls[0]["readings"][0]["value"], 30.0)
        self.assertEqual(reading_calls[1]["readings"][0]["value"], 29.0)

    async def test_intermediate_sweep_misses_do_not_prematurely_report_not_in_view(self):
        baby = nanit.Baby(uid="b1", name="Nora", camera_uid="CAM1")
        fake_nanit = _FakeNanit()
        fake_client = _FakeClient()

        async def sweeping_start(_baby):
            # Simulate point #1 missing (code=9) before point #2 locks on (code=2)
            fake_nanit._sting_cb("b1", nanit.StingStatus(code=nanit.STING_STATE_INIT_FAILED, reason="Stopped because init failed"))
            await asyncio.sleep(0.02)
            return nanit.StingStatus(code=nanit.STING_STATE_MONITORING, bpm=30, point=(440, 620))

        fake_nanit.start_sting = sweeping_start
        ms = streamer.MonitorStreamer(
            fake_nanit, fake_client, {"b1": "child-1"},
            snapshot_only=True, breathing_enabled=True,
        )
        ms.set_babies([baby])
        await ms.register_all()
        fake_client.calls.clear()

        result = await ms.start_breathing(baby)
        self.assertEqual(result, "monitoring")
        pushed_states = [
            b.get("breathing_state")
            for m, p, b in fake_client.calls
            if m == "POST" and p == "/monitors"
        ]
        self.assertNotIn("not_in_view", pushed_states)
        self.assertEqual(pushed_states[0], "searching")
        self.assertEqual(pushed_states[-1], "monitoring")

    async def test_passive_refresh_maps_stale_init_failed_to_off(self):
        baby = nanit.Baby(uid="b1", name="Nora", camera_uid="CAM1")
        fake_nanit = _FakeNanit()
        fake_nanit.current_status = nanit.StingStatus(code=nanit.STING_STATE_INIT_FAILED, reason="Stopped because init failed")
        fake_client = _FakeClient()
        ms = streamer.MonitorStreamer(
            fake_nanit, fake_client, {"b1": "child-1"},
            snapshot_only=True, breathing_enabled=True,
        )
        ms.set_babies([baby])
        await ms.register_all()
        await ms.refresh_breathing_status()
        self.assertEqual(ms._breathing_state.get("b1"), "off")


if __name__ == "__main__":
    unittest.main()
