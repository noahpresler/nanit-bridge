"""Offline unit tests for live monitor streaming, snapshots, wake handling, and graceful fallback."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bridge  # noqa: E402
import nanit  # noqa: E402
import streamer  # noqa: E402
from tests.test_bridge import CHILD, T0, Resp  # noqa: E402

BABY = nanit.Baby(uid="b1", name="Juniper", camera_uid="cam1")
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"fake-jpeg-data"
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"fake-png-data"
ICE_SERVERS = [{"urls": ["stun:stun.cloudflare.com:3478", "stun:stun.l.google.com:19302"]}]


class RouterHttp:
    """Fake HTTP layer that routes requests by `(method, path)` and records every call."""

    def __init__(self, handler=None):
        self.calls: list[dict] = []
        self.handler = handler or (lambda m, p, b, h: Resp(200, {}))

    def request(self, method, url, headers=None, data=None, timeout=None):
        path = url.split("/api/v1", 1)[-1]
        body = json.loads(data) if data else None
        self.calls.append({"method": method, "path": path, "headers": dict(headers or {}), "body": body})
        return self.handler(method, path, body, headers or {})

    def calls_for(self, path: str) -> list[dict]:
        return [c for c in self.calls if c["path"] == path]


def make_client(http: RouterHttp) -> bridge.Client:
    return bridge.Client("https://example.test/api/v1", "tok", http=http, sleep=lambda s: None)


class FakeTrack:
    def __init__(self, kind: str):
        self.kind = kind
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True


class FakePlayer:
    def __init__(self, url: str, *, format: str, options: dict):  # noqa: A002
        self.url = url
        self.format = format
        self.options = dict(options)
        self.video = FakeTrack("video")
        self.audio = FakeTrack("audio")
        self.closed = False

    def close(self) -> None:
        self.closed = True


class FakeRelay:
    def __init__(self):
        self.subscriptions: list[FakeTrack] = []

    def subscribe(self, track: FakeTrack) -> FakeTrack:
        self.subscriptions.append(track)
        return track


class FakeSDP:
    def __init__(self, sdp: str, type: str):  # noqa: A002
        self.sdp = sdp
        self.type = type


class FakePeerConnection:
    def __init__(self, ice_servers: list[dict], *, gather_delay: float = 0.0):
        self.ice_servers = ice_servers
        self.gather_delay = gather_delay
        self.tracks: list[FakeTrack] = []
        self.remote_description: FakeSDP | None = None
        self.localDescription: FakeSDP | None = None
        self.iceGatheringState = "new"
        self.connectionState = "new"
        self.iceConnectionState = "new"
        self.closed = False
        self._listeners: dict[str, list] = {}

    def on(self, event: str, callback=None):
        def register(fn):
            self._listeners.setdefault(event, []).append(fn)
            return fn
        return register(callback) if callback is not None else register

    def emit(self, event: str) -> None:
        for fn in list(self._listeners.get(event, [])):
            fn()

    def addTrack(self, track: FakeTrack) -> None:
        self.tracks.append(track)

    async def setRemoteDescription(self, desc: FakeSDP) -> None:
        self.remote_description = desc

    async def createAnswer(self) -> FakeSDP:
        return FakeSDP("v=0\r\nm=video 9 UDP/TLS/RTP/SAVPF 96\r\n", "answer")

    async def setLocalDescription(self, desc: FakeSDP) -> None:
        self.localDescription = desc
        if self.gather_delay <= 0:
            self.localDescription = FakeSDP(desc.sdp + "a=candidate:1 1 udp 1 1.2.3.4 5000 typ srflx\r\n", "answer")
            self.iceGatheringState = "complete"
            self.emit("icegatheringstatechange")
        else:
            self.iceGatheringState = "gathering"

            async def finish_gather():
                await asyncio.sleep(self.gather_delay)
                self.localDescription = FakeSDP(
                    desc.sdp + "a=candidate:1 1 udp 1 1.2.3.4 5000 typ srflx\r\n", "answer"
                )
                self.iceGatheringState = "complete"
                self.emit("icegatheringstatechange")

            asyncio.create_task(finish_gather())

    async def close(self) -> None:
        self.closed = True
        self.connectionState = "closed"
        self.iceConnectionState = "closed"


class FakeNanitBackend:
    """In-memory Nanit backend implementing REST + camera stream/snapshot/room hooks."""

    def __init__(
        self,
        *,
        babies: list[dict] | None = None,
        snapshot_bytes: bytes | None = JPEG_BYTES,
        stream_status: int | None = 200,
        stream_url: str | None = "rtmps://media-secured.nanit.com/nanit/b1.tok",
        room_reading: tuple[float | None, float | None] = (21.5, 48.0),
        night: bool | None = True,
    ):
        self._babies = babies if babies is not None else [{"uid": BABY.uid, "name": BABY.name, "camera_uid": BABY.camera_uid}]
        self.snapshot_bytes = snapshot_bytes
        self.stream_status = stream_status
        self.stream_url = stream_url
        self.room_reading = room_reading
        self.night = night

        self.start_calls: list[dict] = []
        self.stop_calls: list[dict] = []
        self.snapshot_calls: int = 0
        self.room_calls: int = 0

    def get(self, path: str, params: dict) -> dict:
        if path == "/babies":
            return {"babies": self._babies}
        if path.endswith("/events"):
            return {"events": []}
        if path.endswith("/calendar"):
            return {"calendar": []}
        return {}

    def room(self, baby: nanit.Baby) -> tuple[float | None, float | None]:
        self.room_calls += 1
        return self.room_reading

    def night_vision(self, baby: nanit.Baby) -> bool | None:
        return self.night

    async def snapshot(self, baby: nanit.Baby) -> bytes | None:
        self.snapshot_calls += 1
        return self.snapshot_bytes

    async def start_stream(self, baby: nanit.Baby, *, rtmps_url: str | None = None, reconnect_on_failure: bool = True):
        self.start_calls.append({
            "baby": baby.uid,
            "rtmps_url": rtmps_url,
            "reconnect_on_failure": reconnect_on_failure,
        })
        return (rtmps_url or self.stream_url), self.stream_status

    async def stop_stream(self, baby: nanit.Baby, rtmps_url: str | None = None) -> None:
        self.stop_calls.append({"baby": baby.uid, "rtmps_url": rtmps_url})


class StreamerTests(unittest.TestCase):
    def _make_streamer(
        self,
        backend: FakeNanitBackend,
        http: RouterHttp,
        *,
        snapshot_only: bool = False,
        gather_delay: float = 0.0,
        keepalive_interval: float = 60.0,
        readings_interval: float = 60.0,
        reconcile_interval: float = 10.0,
        idle_stop_grace: float = streamer.IDLE_STOP_GRACE,
        inject_webrtc: bool = True,
        frame_grabber=None,
        player_factory=None,
    ):
        pcs: list[FakePeerConnection] = []
        players: list[FakePlayer] = []
        relays: list[FakeRelay] = []
        logs: list[str] = []

        def make_pc(ice_servers):
            pc = FakePeerConnection(ice_servers, gather_delay=gather_delay)
            pcs.append(pc)
            return pc

        def make_player(url, *, format, options):  # noqa: A002
            p = FakePlayer(url, format=format, options=options)
            players.append(p)
            return p

        def make_relay():
            r = FakeRelay()
            relays.append(r)
            return r

        n = nanit.Nanit(rest=backend)
        kw = {}
        if inject_webrtc:
            kw.update(
                pc_factory=make_pc,
                player_factory=player_factory or make_player,
                relay_factory=make_relay,
                sdp_factory=FakeSDP,
            )
        if frame_grabber is not None:
            kw["frame_grabber"] = frame_grabber
        ms = streamer.MonitorStreamer(
            n,
            make_client(http),
            {BABY.uid: CHILD},
            state={},
            snapshot_only=snapshot_only,
            out=logs.append,
            keepalive_interval=keepalive_interval,
            readings_interval=readings_interval,
            reconcile_interval=reconcile_interval,
            idle_stop_grace=idle_stop_grace,
            **kw,
        )
        ms.set_babies([BABY])
        return ms, n, pcs, players, relays, logs

    def test_register_monitor_webrtc_and_snapshot_only_modes(self):
        http = RouterHttp()
        backend = FakeNanitBackend(night=True)
        ms, _, _, _, _, _ = self._make_streamer(backend, http)

        ok = asyncio.run(ms.register_all())
        self.assertTrue(ok)
        calls = http.calls_for("/monitors")
        self.assertEqual(len(calls), 1)
        self.assertIn("Idempotency-Key", calls[0]["headers"])
        self.assertEqual(
            calls[0]["body"],
            {
                "child_id": CHILD,
                "label": "Nursery",
                "capabilities": ["video", "audio", "snapshot"],
                "transport": "webrtc_signaled",
                "status": "online",
                "night_vision": True,
            },
        )

        # Snapshot-only mode (e.g. Vercel or NANIT_VIDEO=0 or missing aiortc)
        http2 = RouterHttp()
        ms2, _, _, _, _, _ = self._make_streamer(backend, http2, snapshot_only=True)
        asyncio.run(ms2.register_all())
        self.assertEqual(http2.calls_for("/monitors")[0]["body"]["capabilities"], ["snapshot"])
        self.assertEqual(http2.calls_for("/monitors")[0]["body"]["transport"], "snapshot_only")

        # NANIT_VIDEO=0 disables video even when WebRTC is available
        http3 = RouterHttp()
        with mock.patch.dict(os.environ, {"NANIT_VIDEO": "0"}):
            ms3, _, _, _, _, _ = self._make_streamer(backend, http3)
            self.assertFalse(ms3.video_capable)
            asyncio.run(ms3.register_all())
        self.assertEqual(http3.calls_for("/monitors")[0]["body"]["transport"], "snapshot_only")

        # Missing aiortc / Vercel mode degrades gracefully to snapshot_only
        http4 = RouterHttp()
        with mock.patch.object(streamer, "HAS_WEBRTC", False):
            ms4, _, _, _, _, _ = self._make_streamer(backend, http4, inject_webrtc=False)
            self.assertFalse(ms4.video_capable)
            asyncio.run(ms4.register_all())
        self.assertEqual(http4.calls_for("/monitors")[0]["body"]["capabilities"], ["snapshot"])
        self.assertEqual(http4.calls_for("/monitors")[0]["body"]["transport"], "snapshot_only")

    def test_snapshot_upload_and_throttling(self):
        http = RouterHttp()
        backend = FakeNanitBackend(snapshot_bytes=JPEG_BYTES)
        ms, _, _, _, _, _ = self._make_streamer(backend, http)

        # First upload succeeds
        self.assertEqual(asyncio.run(ms.upload_snapshots(force=False, now=T0)), 1)
        snaps = http.calls_for("/monitors:snapshot")
        self.assertEqual(len(snaps), 1)
        self.assertIn("Idempotency-Key", snaps[0]["headers"])
        self.assertEqual(snaps[0]["body"]["child_id"], CHILD)
        self.assertEqual(snaps[0]["body"]["content_type"], "image/jpeg")
        self.assertEqual(base64.b64decode(snaps[0]["body"]["data_base64"]), JPEG_BYTES)

        # Within 5 minutes when idle: throttled (skipped)
        self.assertEqual(asyncio.run(ms.upload_snapshots(force=False, now=T0 + timedelta(minutes=2))), 0)
        self.assertEqual(len(http.calls_for("/monitors:snapshot")), 1)

        # Force=True (e.g. monitor_snapshot / monitor_watch wake): uploads immediately even within 5 min
        backend.snapshot_bytes = PNG_BYTES
        self.assertEqual(asyncio.run(ms.upload_snapshots(force=True, now=T0 + timedelta(minutes=2))), 1)
        snaps = http.calls_for("/monitors:snapshot")
        self.assertEqual(len(snaps), 2)
        self.assertEqual(snaps[1]["body"]["content_type"], "image/png")

        # After 5 minutes: uploads again when not forced
        self.assertEqual(asyncio.run(ms.upload_snapshots(force=False, now=T0 + timedelta(minutes=8))), 1)
        self.assertEqual(len(http.calls_for("/monitors:snapshot")), 3)

    def test_webrtc_answer_and_non_trickle_ice_gathering(self):
        sessions_payload = {
            "sessions": [
                {
                    "id": "sess-1",
                    "monitor_id": "mon-1",
                    "child_id": CHILD,
                    "state": "requested",
                    "offer_sdp": "v=0\r\nm=video 9 UDP/TLS/RTP/SAVPF 96\r\n",
                }
            ],
            "ice_servers": ICE_SERVERS,
        }

        def handler(method, path, body, headers):
            if path == "/monitors:sessions":
                return Resp(200, sessions_payload)
            return Resp(200, {"ok": True})

        http = RouterHttp(handler)
        backend = FakeNanitBackend()
        ms, _, pcs, players, relays, _ = self._make_streamer(backend, http, gather_delay=0.02)

        async def run():
            await ms.reconcile_sessions()
            self.assertTrue(ms.has_active_streams)
            self.assertEqual(ms.active_session_ids, {"sess-1"})
            self.assertEqual(len(backend.start_calls), 1)
            self.assertEqual(len(players), 1)
            self.assertEqual(players[0].format, "flv")
            self.assertEqual(players[0].options["rtmp_live"], "live")
            self.assertEqual(players[0].options["fflags"], "nobuffer")
            self.assertEqual(players[0].options["flags"], "low_delay")
            self.assertEqual(players[0].options["probesize"], "131072")
            self.assertEqual(players[0].options["analyzeduration"], "200000")
            self.assertEqual(streamer.ICE_GATHER_TIMEOUT, 1.0)
            self.assertEqual(len(pcs), 1)
            self.assertEqual(pcs[0].ice_servers, ICE_SERVERS)
            self.assertEqual(len(pcs[0].tracks), 2)  # video + audio
            answers = http.calls_for("/monitors:answer")
            self.assertEqual(len(answers), 1)
            self.assertIn("Idempotency-Key", answers[0]["headers"])
            self.assertEqual(answers[0]["body"]["session_id"], "sess-1")
            self.assertEqual(answers[0]["body"]["state"], "answered")
            self.assertIn("a=candidate:", answers[0]["body"]["answer_sdp"])
            await ms.close_all()

        asyncio.run(run())

    @unittest.skipUnless(streamer.HAS_WEBRTC, "aiortc not installed")
    def test_high_quality_1080p_h264_tuning_and_codec_preference(self):
        from aiortc import RTCPeerConnection, MediaStreamTrack
        from aiortc.codecs import h264 as aiortc_h264, vpx as aiortc_vpx

        self.assertEqual(aiortc_h264.DEFAULT_BITRATE, streamer.H264_DEFAULT_BITRATE)
        self.assertEqual(aiortc_h264.MAX_BITRATE, streamer.H264_MAX_BITRATE)
        self.assertEqual(aiortc_vpx.DEFAULT_BITRATE, streamer.VP8_DEFAULT_BITRATE)
        self.assertTrue(getattr(aiortc_h264.H264Encoder, "_miara_1080p_patched", False))

        class _DummyVideo(MediaStreamTrack):
            kind = "video"
            async def recv(self):
                await asyncio.sleep(1)

        async def run():
            client = RTCPeerConnection()
            client.addTransceiver("video", direction="recvonly")
            offer = await client.createOffer()
            await client.setLocalDescription(offer)

            server = RTCPeerConnection()
            server.addTrack(_DummyVideo())
            streamer._prefer_h264_codecs(server)
            await server.setRemoteDescription(offer)
            answer = await server.createAnswer()

            # Verify H264 payload type appears first on the m=video line
            m_video = next(l for l in answer.sdp.splitlines() if l.startswith("m=video "))
            first_pt = m_video.split()[3]
            rtpmaps = {
                l.split(":")[1].split()[0]: l.split(":")[1].split()[1]
                for l in answer.sdp.splitlines()
                if l.startswith("a=rtpmap:")
            }
            self.assertTrue(rtpmaps[first_pt].upper().startswith("H264/"))
            await client.close()
            await server.close()

        asyncio.run(run())

    def test_stream_limit_403_plays_existing_cloud_stream_without_stopping_other_client(self):
        current_sessions = [
            {"id": "sess-shared", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"},
        ]

        def handler(method, path, body, headers):
            if path == "/monitors:sessions":
                return Resp(200, {"sessions": list(current_sessions), "ice_servers": ICE_SERVERS})
            return Resp(200, {"ok": True})

        http = RouterHttp(handler)
        backend = FakeNanitBackend(stream_status=nanit.STREAM_LIMIT_STATUS)
        ms, _, pcs, players, _, _ = self._make_streamer(backend, http, idle_stop_grace=0.0)

        async def run():
            await ms.reconcile_sessions()
            self.assertTrue(ms.has_active_streams)
            self.assertEqual(len(players), 1)
            self.assertEqual(len(pcs), 1)
            self.assertEqual(len(pcs[0].tracks), 2)
            answers = http.calls_for("/monitors:answer")
            self.assertEqual(len(answers), 1)
            self.assertEqual(answers[0]["body"]["state"], "answered")

            # Closing Miara's viewer tears down our local player without calling stop_stream
            # (so the other Nanit app keeps its stream).
            current_sessions[:] = []
            await ms.reconcile_sessions()
            self.assertFalse(ms.has_active_streams)
            self.assertTrue(players[0].closed)
            self.assertEqual(backend.stop_calls, [])

        asyncio.run(run())

    def test_stream_limit_403_answers_busy_when_cloud_stream_unplayable(self):
        def handler(method, path, body, headers):
            if path == "/monitors:sessions":
                return Resp(200, {
                    "sessions": [{"id": "sess-busy", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"}],
                    "ice_servers": ICE_SERVERS,
                })
            return Resp(200, {"ok": True})

        def failing_player(url, *, format, options):  # noqa: A002
            raise RuntimeError("RTMPS stream not live")

        http = RouterHttp(handler)
        backend = FakeNanitBackend(stream_status=nanit.STREAM_LIMIT_STATUS)
        ms, _, pcs, players, _, _ = self._make_streamer(
            backend, http, player_factory=failing_player
        )

        asyncio.run(ms.reconcile_sessions())
        self.assertFalse(ms.has_active_streams)
        self.assertEqual(players, [])
        self.assertEqual(pcs, [])
        self.assertEqual(backend.stop_calls, [])
        answers = http.calls_for("/monitors:answer")
        self.assertEqual(len(answers), 1)
        self.assertEqual(
            answers[0]["body"],
            {"session_id": "sess-busy", "state": "busy", "error_code": "stream_limit"},
        )

    def test_stream_limit_403_snapshot_fallback_grabs_frame_without_stopping_other_client(self):
        http = RouterHttp()
        backend = FakeNanitBackend(snapshot_bytes=None, stream_status=nanit.STREAM_LIMIT_STATUS)
        grabbed = []

        def fake_grabber(url: str) -> bytes | None:
            grabbed.append(url)
            return b"\xff\xd8\xff\xe0live-shared-jpeg"

        ms, _, _, _, _, _ = self._make_streamer(backend, http, frame_grabber=fake_grabber)
        ok = asyncio.run(ms.upload_snapshot(BABY, CHILD, force=True))
        self.assertTrue(ok)
        self.assertEqual(grabbed, [backend.stream_url])
        self.assertEqual(backend.stop_calls, [])

    def test_multi_viewer_fanout_and_clean_stop_when_last_viewer_leaves(self):
        current_sessions = [
            {"id": "s1", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"},
            {"id": "s2", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"},
        ]

        def handler(method, path, body, headers):
            if path == "/monitors:sessions":
                return Resp(200, {"sessions": list(current_sessions), "ice_servers": ICE_SERVERS})
            return Resp(200, {"ok": True})

        http = RouterHttp(handler)
        backend = FakeNanitBackend()
        ms, _, pcs, players, relays, _ = self._make_streamer(backend, http, idle_stop_grace=0.0)

        async def run():
            # Two parents request simultaneously: ONE upstream Nanit stream + ONE MediaPlayer + ONE MediaRelay
            await ms.reconcile_sessions()
            self.assertEqual(len(backend.start_calls), 1)
            self.assertEqual(len(players), 1)
            self.assertEqual(len(relays), 1)
            self.assertEqual(len(pcs), 2)
            self.assertEqual(ms.active_session_ids, {"s1", "s2"})
            self.assertEqual(len(relays[0].subscriptions), 4)  # 2 tracks x 2 viewers

            # Parent 1 leaves (server only reports s2 active): s1 closes, Nanit keeps streaming for s2
            current_sessions[:] = [{"id": "s2", "child_id": CHILD, "state": "answered", "offer_sdp": "v=0\r\n"}]
            await ms.reconcile_sessions()
            self.assertTrue(pcs[0].closed)
            self.assertFalse(pcs[1].closed)
            self.assertEqual(ms.active_session_ids, {"s2"})
            self.assertEqual(backend.stop_calls, [])
            self.assertFalse(players[0].video.stopped)

            # Parent 2 leaves (monitor_stop -> server reports no active sessions): Nanit stops immediately!
            current_sessions[:] = []
            await ms.reconcile_sessions()
            self.assertTrue(pcs[1].closed)
            self.assertFalse(ms.has_active_streams)
            self.assertTrue(players[0].video.stopped)
            self.assertTrue(players[0].audio.stopped)
            self.assertTrue(players[0].closed)
            self.assertEqual(len(backend.stop_calls), 1)
            self.assertEqual(backend.stop_calls[0]["rtmps_url"], backend.stream_url)

        asyncio.run(run())

    def test_peer_connection_disconnect_closes_session_and_stops_nanit(self):
        def handler(method, path, body, headers):
            if path == "/monitors:sessions":
                return Resp(200, {
                    "sessions": [{"id": "s1", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"}],
                    "ice_servers": ICE_SERVERS,
                })
            return Resp(200, {"ok": True})

        http = RouterHttp(handler)
        backend = FakeNanitBackend()
        ms, _, pcs, players, _, _ = self._make_streamer(backend, http, idle_stop_grace=0.0)

        async def run():
            await ms.reconcile_sessions()
            self.assertTrue(ms.has_active_streams)
            # Simulate WebRTC ICE connection failing
            pcs[0].iceConnectionState = "failed"
            pcs[0].emit("iceconnectionstatechange")
            await asyncio.sleep(0.02)
            self.assertTrue(pcs[0].closed)
            self.assertFalse(ms.has_active_streams)
            self.assertTrue(players[0].video.stopped)
            self.assertEqual(len(backend.stop_calls), 1)

        asyncio.run(run())

    def test_keepalive_and_periodic_room_readings_while_streaming(self):
        def handler(method, path, body, headers):
            if path == "/monitors:sessions":
                return Resp(200, {
                    "sessions": [{"id": "s1", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"}],
                    "ice_servers": ICE_SERVERS,
                })
            return Resp(200, {"ok": True})

        http = RouterHttp(handler)
        backend = FakeNanitBackend(room_reading=(22.3, 51.2))
        ms, _, _, _, _, _ = self._make_streamer(
            backend, http, keepalive_interval=0.02, readings_interval=0.02
        )

        async def run():
            await ms.reconcile_sessions()
            # Keepalive returning 403 STREAM_LIMIT_STATUS on an active push is benign
            backend.stream_status = nanit.STREAM_LIMIT_STATUS
            await asyncio.sleep(0.07)
            self.assertTrue(ms.has_active_streams)
            self.assertGreaterEqual(len(backend.start_calls), 2)
            self.assertFalse(backend.start_calls[1]["reconnect_on_failure"])
            obs_calls = http.calls_for("/observations:batch")
            self.assertGreaterEqual(len(obs_calls), 1)
            metrics = {r["metric"]: r["value"] for r in obs_calls[0]["body"]["readings"]}
            self.assertEqual(metrics, {"room_temp_c": 22.3, "humidity": 51})
            await ms.close_all()
            self.assertEqual(len(backend.stop_calls), 1)

        asyncio.run(run())

    def test_graceful_degradation_on_403_scope_and_404(self):
        for status, err_code, expected_reason in (
            (403, "scope", "scope"),
            (404, "not_found", "not_found"),
        ):
            def handler(method, path, body, headers, s=status, c=err_code):
                if path.startswith("/monitors"):
                    return Resp(s, {"error": {"code": c, "message": "Monitors not available"}})
                return Resp(200, {"results": [], "saved": 0, "received": 0})

            http = RouterHttp(handler)
            backend = FakeNanitBackend()
            ms, _, _, _, _, logs = self._make_streamer(backend, http)

            async def run():
                self.assertFalse(await ms.register_all())
                self.assertTrue(ms.disabled)
                self.assertEqual(ms.disabled_reason, expected_reason)
                # Subsequent calls short-circuit without spamming requests or logs
                self.assertEqual(await ms.upload_snapshots(force=True), 0)
                await ms.reconcile_sessions()

            asyncio.run(run())
            self.assertEqual(len(http.calls_for("/monitors")), 1)
            self.assertEqual(len(http.calls_for("/monitors:snapshot")), 0)
            self.assertEqual(len(http.calls_for("/monitors:sessions")), 0)
            self.assertEqual(len(logs), 1)
            self.assertIn("Sleep and room syncing continue normally", logs[0])

    def test_handle_wake_dispatches_monitor_reasons(self):
        sessions = [{"id": "s1", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"}]

        def handler(method, path, body, headers):
            if path == "/monitors:sessions":
                return Resp(200, {"sessions": list(sessions), "ice_servers": ICE_SERVERS})
            return Resp(200, {"ok": True})

        http = RouterHttp(handler)
        backend = FakeNanitBackend()
        ms, n, pcs, _, _, _ = self._make_streamer(backend, http, idle_stop_grace=0.0)

        async def run():
            # monitor_watch: answers session immediately, kicks room reading in background,
            # and does NOT upload snapshots (avoids RTMPS lock contention).
            need_sync = await bridge.handle_wake("monitor_watch", n, ms, T0)
            self.assertFalse(need_sync)
            self.assertTrue(ms.has_active_streams)
            self.assertEqual(len(http.calls_for("/monitors:answer")), 1)
            self.assertEqual(len(http.calls_for("/monitors:snapshot")), 0)
            await asyncio.sleep(0.02)
            self.assertEqual(len(http.calls_for("/observations:batch")), 1)

            # monitor_snapshot: uploads snapshot + room reading immediately
            need_sync = await bridge.handle_wake("monitor_snapshot", n, ms, T0 + timedelta(seconds=5))
            self.assertFalse(need_sync)
            self.assertEqual(len(http.calls_for("/monitors:snapshot")), 1)
            self.assertEqual(len(http.calls_for("/observations:batch")), 2)

            # monitor_stop: reconciles sessions & stops Nanit immediately (idle_stop_grace=0.0)
            sessions.clear()
            need_sync = await bridge.handle_wake("monitor_stop", n, ms, T0 + timedelta(seconds=10))
            self.assertFalse(need_sync)
            self.assertFalse(ms.has_active_streams)
            self.assertEqual(len(backend.stop_calls), 1)

            # app_opened: triggers immediate full sleep/room sync
            self.assertTrue(await bridge.handle_wake("app_opened", n, ms, T0 + timedelta(seconds=15)))

        asyncio.run(run())

    def test_sync_once_one_shot_registers_snapshot_only_and_survives_403_scope(self):
        def handler(method, path, body, headers):
            if path == "/monitors":
                return Resp(403, {"error": {"code": "scope", "message": "Missing write:monitors"}})
            if path == "/observations:batch":
                return Resp(200, {"saved": 2, "received": 2})
            return Resp(200, {"results": []})

        http = RouterHttp(handler)
        backend = FakeNanitBackend()
        n = nanit.Nanit(rest=backend)
        state: dict = {}

        summary = asyncio.run(
            bridge.sync_once(n, make_client(http), state, {BABY.uid: CHILD}, T0, quiet=True, sync_monitors=True)
        )
        self.assertEqual(summary["readings_saved"], 2)
        self.assertEqual(state["last_sync"], bridge.iso(T0))
        reg_calls = http.calls_for("/monitors")
        self.assertEqual(len(reg_calls), 1)
        self.assertEqual(reg_calls[0]["body"]["transport"], "snapshot_only")
        self.assertEqual(reg_calls[0]["body"]["capabilities"], ["snapshot"])
        # Because /monitors returned 403 scope, snapshot upload was skipped cleanly
        self.assertEqual(len(http.calls_for("/monitors:snapshot")), 0)

    def test_watch_shutdown_closes_peer_connections_and_stops_nanit_stream(self):
        sessions = [{"id": "s-shut", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"}]
        wait_calls = 0

        def handler(method, path, body, headers):
            nonlocal wait_calls
            if path == "/monitors:sessions":
                return Resp(200, {"sessions": list(sessions), "ice_servers": ICE_SERVERS})
            if path.startswith("/wait"):
                wait_calls += 1
                if wait_calls == 1:
                    return Resp(200, {"woken": True, "reason": "monitor_watch"})
                raise KeyboardInterrupt()
            return Resp(200, {"results": [], "saved": 0, "received": 0})

        http = RouterHttp(handler)
        backend = FakeNanitBackend()
        ms, n, pcs, players, _, _ = self._make_streamer(backend, http, reconcile_interval=0.05)

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"

            async def run():
                with self.assertRaises(KeyboardInterrupt):
                    await bridge.watch(n, make_client(http), {}, state_path, {BABY.uid: CHILD}, monitor=ms)

            asyncio.run(run())

        self.assertEqual(len(pcs), 1)
        self.assertTrue(pcs[0].closed)
        self.assertTrue(players[0].video.stopped)
        self.assertFalse(ms.has_active_streams)
        self.assertEqual(len(backend.stop_calls), 1)

    def test_reconcile_loop_cleans_up_stale_sessions_periodically(self):
        sessions = [{"id": "s-loop", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"}]

        def handler(method, path, body, headers):
            if path == "/monitors:sessions":
                return Resp(200, {"sessions": list(sessions), "ice_servers": ICE_SERVERS})
            return Resp(200, {"ok": True})

        http = RouterHttp(handler)
        backend = FakeNanitBackend()
        ms, _, pcs, _, _, _ = self._make_streamer(
            backend, http, reconcile_interval=0.02, idle_stop_grace=0.0
        )

        async def run():
            loop_task = asyncio.create_task(ms.reconcile_loop())
            try:
                await ms.reconcile_sessions()
                self.assertTrue(ms.has_active_streams)
                # Server drops the session (e.g. heartbeat timeout) with no monitor_stop wake
                sessions.clear()
                await asyncio.sleep(0.06)
                self.assertFalse(ms.has_active_streams)
                self.assertTrue(pcs[0].closed)
                self.assertEqual(len(backend.stop_calls), 1)
            finally:
                loop_task.cancel()
                try:
                    await loop_task
                except asyncio.CancelledError:
                    pass

        asyncio.run(run())

    def test_warm_upstream_reused_within_idle_grace(self):
        current_sessions = [
            {"id": "s1", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"},
        ]

        def handler(method, path, body, headers):
            if path == "/monitors:sessions":
                return Resp(200, {"sessions": list(current_sessions), "ice_servers": ICE_SERVERS})
            return Resp(200, {"ok": True})

        http = RouterHttp(handler)
        backend = FakeNanitBackend()
        ms, _, pcs, players, relays, _ = self._make_streamer(
            backend, http, idle_stop_grace=0.5, keepalive_interval=0.03
        )

        async def run():
            # Viewer 1 connects: cold start
            await ms.reconcile_sessions()
            cold_starts = [c for c in backend.start_calls if c["reconnect_on_failure"]]
            self.assertEqual(len(cold_starts), 1)
            self.assertEqual(len(players), 1)
            self.assertEqual(len(relays), 1)
            self.assertEqual(len(pcs), 1)

            # Viewer 1 leaves: PC closes immediately, upstream stays warm during idle grace
            current_sessions.clear()
            await ms.reconcile_sessions()
            self.assertTrue(pcs[0].closed)
            self.assertEqual(ms.active_session_ids, set())
            self.assertTrue(ms.has_active_streams)
            self.assertFalse(players[0].video.stopped)
            self.assertEqual(backend.stop_calls, [])

            # Keepalive keeps running during warm idle grace
            await asyncio.sleep(0.05)
            keepalives = [c for c in backend.start_calls if not c["reconnect_on_failure"]]
            self.assertGreaterEqual(len(keepalives), 1)
            self.assertTrue(ms.has_active_streams)

            # Viewer 2 connects within grace: reuses warm MediaPlayer + MediaRelay with NO new cold start!
            current_sessions[:] = [
                {"id": "s2", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"},
            ]
            await ms.reconcile_sessions()
            cold_starts = [c for c in backend.start_calls if c["reconnect_on_failure"]]
            self.assertEqual(len(cold_starts), 1)
            self.assertEqual(len(players), 1)
            self.assertEqual(len(relays), 1)
            self.assertEqual(len(pcs), 2)
            self.assertEqual(ms.active_session_ids, {"s2"})
            self.assertEqual(len(http.calls_for("/monitors:answer")), 2)
            self.assertEqual(backend.stop_calls, [])

            # Shutdown cancels grace and stops immediately
            await ms.close_all()
            self.assertFalse(ms.has_active_streams)
            self.assertTrue(players[0].video.stopped)
            self.assertEqual(len(backend.stop_calls), 1)

        asyncio.run(run())

    def test_idle_upstream_tears_down_automatically_after_grace_expires(self):
        current_sessions = [
            {"id": "s1", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"},
        ]

        def handler(method, path, body, headers):
            if path == "/monitors:sessions":
                return Resp(200, {"sessions": list(current_sessions), "ice_servers": ICE_SERVERS})
            return Resp(200, {"ok": True})

        http = RouterHttp(handler)
        backend = FakeNanitBackend()
        ms, _, pcs, players, _, _ = self._make_streamer(backend, http, idle_stop_grace=0.06)

        async def run():
            await ms.reconcile_sessions()
            self.assertTrue(ms.has_active_streams)

            # Last viewer leaves: PC closes now, upstream waits for grace
            current_sessions.clear()
            await ms.reconcile_sessions()
            self.assertTrue(pcs[0].closed)
            self.assertEqual(ms.active_session_ids, set())
            self.assertTrue(ms.has_active_streams)
            self.assertFalse(players[0].video.stopped)
            self.assertEqual(backend.stop_calls, [])

            # After idle_stop_grace elapses, player stops and nanit.stop_stream() is called
            await asyncio.sleep(0.12)
            self.assertFalse(ms.has_active_streams)
            self.assertTrue(players[0].video.stopped)
            self.assertTrue(players[0].audio.stopped)
            self.assertTrue(players[0].closed)
            self.assertEqual(len(backend.stop_calls), 1)
            self.assertEqual(backend.stop_calls[0]["rtmps_url"], backend.stream_url)

        asyncio.run(run())

    def test_monitor_watch_avoids_blocking_snapshot_capture_and_lock_contention(self):
        sessions = [{"id": "s-nocontend", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"}]

        def handler(method, path, body, headers):
            if path == "/monitors:sessions":
                return Resp(200, {"sessions": list(sessions), "ice_servers": ICE_SERVERS})
            return Resp(200, {"ok": True})

        grab_calls: list[str] = []

        def fake_grabber(url: str) -> bytes | None:
            grab_calls.append(url)
            return JPEG_BYTES

        http = RouterHttp(handler)
        # REST /snapshot returns None, forcing stream fallback if upload_snapshots were called
        backend = FakeNanitBackend(snapshot_bytes=None)
        ms, n, pcs, players, _, _ = self._make_streamer(
            backend, http, frame_grabber=fake_grabber
        )

        async def run():
            need_sync = await bridge.handle_wake("monitor_watch", n, ms, T0)
            self.assertFalse(need_sync)
            self.assertEqual(grab_calls, [])
            self.assertEqual(http.calls_for("/monitors:snapshot"), [])
            self.assertEqual(len(http.calls_for("/monitors:answer")), 1)
            self.assertEqual(len(backend.start_calls), 1)
            self.assertEqual(backend.stop_calls, [])

            # Even if an explicit snapshot runs while upstream is active, it reuses without stopping!
            ok = await ms.upload_snapshot(BABY, CHILD, force=True)
            self.assertTrue(ok)
            self.assertEqual(len(grab_calls), 1)
            self.assertEqual(backend.stop_calls, [])

            # If a session is in-flight for this baby, _capture_stream_snapshot skips cleanly
            ms._in_flight_sessions["s-inflight"] = BABY.uid
            try:
                self.assertIsNone(await ms._capture_stream_snapshot(BABY))
                self.assertEqual(len(grab_calls), 1)
            finally:
                ms._in_flight_sessions.pop("s-inflight", None)

            await ms.close_all()

        asyncio.run(run())

    def test_watch_does_not_block_wait_while_sync_once_is_running(self):
        sessions = [{"id": "s-fast", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"}]
        wait_calls = 0
        sync_started = asyncio.Event()
        release_sync = asyncio.Event()
        sync_runs = 0
        answered_while_sync_blocked = False

        def handler(method, path, body, headers):
            nonlocal wait_calls, answered_while_sync_blocked
            if path == "/monitors:sessions":
                return Resp(200, {"sessions": list(sessions), "ice_servers": ICE_SERVERS})
            if path == "/monitors:answer":
                if not release_sync.is_set():
                    answered_while_sync_blocked = True
                return Resp(200, {"ok": True})
            if path.startswith("/wait"):
                wait_calls += 1
                if wait_calls == 1:
                    return Resp(200, {"woken": True, "reason": "app_opened"})
                if wait_calls == 2:
                    return Resp(200, {"woken": True, "reason": "monitor_watch"})
                raise KeyboardInterrupt()
            return Resp(200, {"results": [], "saved": 0, "received": 0})

        http = RouterHttp(handler)
        backend = FakeNanitBackend()
        ms, n, pcs, players, _, _ = self._make_streamer(backend, http)

        real_sync_once = bridge.sync_once

        async def slow_sync_once(*args, **kwargs):
            nonlocal sync_runs
            sync_runs += 1
            sync_started.set()
            await release_sync.wait()
            return await real_sync_once(*args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"

            async def run():
                with mock.patch.object(bridge, "sync_once", side_effect=slow_sync_once):
                    with self.assertRaises(KeyboardInterrupt):
                        await bridge.watch(n, make_client(http), {}, state_path, {BABY.uid: CHILD}, monitor=ms)

            asyncio.run(run())

        # GET /wait handled app_opened + monitor_watch and answered s-fast BEFORE slow_sync_once ever finished!
        self.assertGreaterEqual(wait_calls, 3)
        self.assertEqual(sync_runs, 1)
        self.assertTrue(answered_while_sync_blocked)
        self.assertEqual(len(http.calls_for("/monitors:answer")), 1)
        self.assertEqual(len(pcs), 1)
        self.assertTrue(pcs[0].closed)
        self.assertFalse(ms.has_active_streams)
        self.assertEqual(len(backend.stop_calls), 1)

    def test_watch_coalesces_multiple_app_opened_wakes_into_single_followup_sync(self):
        wait_calls = 0
        sync_runs = 0
        first_sync_gate = asyncio.Event()
        second_sync_done = asyncio.Event()
        loop_ref: list[asyncio.AbstractEventLoop] = []

        def handler(method, path, body, headers):
            nonlocal wait_calls
            if path == "/monitors:sessions":
                return Resp(200, {"sessions": [], "ice_servers": ICE_SERVERS})
            if path.startswith("/wait"):
                wait_calls += 1
                if wait_calls in (1, 2):
                    return Resp(200, {"woken": True, "reason": "app_opened"})
                if wait_calls == 3:
                    # Release the first sync, then wait for the coalesced follow-up sync to finish
                    loop_ref[0].call_soon_threadsafe(first_sync_gate.set)
                    fut = asyncio.run_coroutine_threadsafe(
                        asyncio.wait_for(second_sync_done.wait(), timeout=2.0), loop_ref[0]
                    )
                    fut.result(timeout=2.5)
                    raise KeyboardInterrupt()
                raise KeyboardInterrupt()
            return Resp(200, {"results": [], "saved": 0, "received": 0})

        http = RouterHttp(handler)
        backend = FakeNanitBackend()
        ms, n, _, _, _, _ = self._make_streamer(backend, http)

        async def fake_sync_once(*args, **kwargs):
            nonlocal sync_runs
            sync_runs += 1
            if sync_runs == 1:
                await first_sync_gate.wait()
            elif sync_runs == 2:
                second_sync_done.set()
            return {"sent": 0}

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"

            async def run():
                loop_ref.append(asyncio.get_running_loop())
                with mock.patch.object(bridge, "sync_once", side_effect=fake_sync_once):
                    with self.assertRaises(KeyboardInterrupt):
                        await bridge.watch(n, make_client(http), {}, state_path, {BABY.uid: CHILD}, monitor=ms)

            asyncio.run(run())

        # Initial sync + 1 coalesced follow-up for the two app_opened wakes that arrived during sync #1
        self.assertEqual(sync_runs, 2)


class NanitCameraWrapperTests(unittest.TestCase):
    def test_camera_snapshot_stream_and_night_vision(self):
        class FakeSensors:
            temperature = 20.5
            humidity = 44.0
            night = True

        class FakeCam:
            def __init__(self):
                self.started = False
                self.stopped_urls: list[str | None] = []
                self.start_status = 200

            async def async_start(self):
                self.started = True

            async def async_stop(self):
                self.started = False

            async def async_get_sensor_data(self):
                return FakeSensors()

            async def async_get_snapshot(self):
                return JPEG_BYTES

            async def async_get_stream_rtmps_url(self):
                return "rtmps://media-secured.nanit.com/nanit/b1.tok"

            async def async_start_streaming(self, *, rtmps_url=None, reconnect_on_failure=True):
                return self.start_status

            async def async_stop_streaming(self, *, rtmps_url=None, reconnect_on_failure=True):
                self.stopped_urls.append(rtmps_url)
                return 200

        fake_cam = FakeCam()

        class FakeAioClient:
            def camera(self, uid, baby_uid, prefer_local=False, local_ip=None):
                return fake_cam

        n = nanit.Nanit()
        n._client = FakeAioClient()

        async def run():
            temp, hum = await n.room(BABY)
            self.assertEqual((temp, hum), (20.5, 44.0))
            self.assertTrue(n.night_vision(BABY))
            self.assertEqual(await n.snapshot(BABY), JPEG_BYTES)

            url, status = await n.start_stream(BABY)
            self.assertEqual(url, "rtmps://media-secured.nanit.com/nanit/b1.tok")
            self.assertEqual(status, 200)

            fake_cam.start_status = 403
            url2, status2 = await n.start_stream(BABY)
            self.assertEqual(status2, 403)
            self.assertIsNotNone(url2)

            await n.stop_stream(BABY, rtmps_url=url)
            self.assertEqual(fake_cam.stopped_urls, [url])

        asyncio.run(run())

    def test_warm_camera_reuses_single_websocket_for_start_stream(self):
        class FakeCam:
            def __init__(self):
                self.start_count = 0

            async def async_start(self):
                await asyncio.sleep(0.01)
                self.start_count += 1

            async def async_stop(self):
                pass

            async def async_get_stream_rtmps_url(self):
                return "rtmps://media-secured.nanit.com/nanit/b1.tok"

            async def async_start_streaming(self, *, rtmps_url=None, reconnect_on_failure=True):
                return 200

        fake_cam = FakeCam()
        created = 0

        class FakeAioClient:
            def camera(self, uid, baby_uid, prefer_local=False, local_ip=None):
                nonlocal created
                created += 1
                return fake_cam

        n = nanit.Nanit()
        n._client = FakeAioClient()

        async def run():
            # Concurrent warm_camera calls share the per-camera lock -> only 1 WS created & started
            r1, r2 = await asyncio.gather(n.warm_camera(BABY), n.warm_camera(BABY))
            self.assertTrue(r1)
            self.assertTrue(r2)
            self.assertEqual(created, 1)
            self.assertEqual(fake_cam.start_count, 1)

            # Subsequent start_stream reuses the already-warm camera WebSocket
            url, status = await n.start_stream(BABY)
            self.assertEqual(status, 200)
            self.assertIsNotNone(url)
            self.assertEqual(created, 1)
            self.assertEqual(fake_cam.start_count, 1)

        asyncio.run(run())

    def test_snapshot_falls_back_to_rtmps_frame_and_stops_stream(self):
        backend = FakeNanitBackend(snapshot_bytes=None)
        http = RouterHttp()
        grabbed: list[str] = []

        def fake_grabber(url: str) -> bytes | None:
            grabbed.append(url)
            return JPEG_BYTES

        n = nanit.Nanit(rest=backend)
        ms = streamer.MonitorStreamer(
            n,
            make_client(http),
            {BABY.uid: CHILD},
            state={},
            pc_factory=FakePeerConnection,
            player_factory=lambda u, **kw: FakePlayer(u, **kw),
            relay_factory=FakeRelay,
            sdp_factory=FakeSDP,
            frame_grabber=fake_grabber,
        )

        async def run():
            await ms.register_all()
            ok = await ms.upload_snapshot(BABY, CHILD, force=True)
            self.assertTrue(ok)

        asyncio.run(run())
        self.assertEqual(len(grabbed), 1)
        self.assertEqual(len(backend.start_calls), 1)
        self.assertEqual(len(backend.stop_calls), 1)
        snaps = http.calls_for("/monitors:snapshot")
        self.assertEqual(len(snaps), 1)


if __name__ == "__main__":
    unittest.main()
