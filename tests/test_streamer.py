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
        pc_factory=None,
        extra_kwargs: dict | None = None,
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
                pc_factory=pc_factory or make_pc,
                player_factory=player_factory or make_player,
                relay_factory=make_relay,
                sdp_factory=FakeSDP,
            )
        if frame_grabber is not None:
            kw["frame_grabber"] = frame_grabber
        if extra_kwargs:
            kw.update(extra_kwargs)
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
            self.assertEqual(streamer.ICE_GATHER_TIMEOUT, 0.75)
            self.assertEqual(streamer.IDLE_STOP_GRACE, 600.0)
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

    def test_transient_disconnect_recovers_within_grace_and_requests_keyframe(self):
        def handler(method, path, body, headers):
            if path == "/monitors:sessions":
                return Resp(200, {
                    "sessions": [{"id": "s1", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"}],
                    "ice_servers": ICE_SERVERS,
                })
            return Resp(200, {"ok": True})

        class FakeSender:
            def __init__(self, kind):
                self.kind = kind
                self.keyframes = 0

            def _send_keyframe(self):
                self.keyframes += 1

        class KeyframePC(FakePeerConnection):
            def __init__(self, ice_servers):
                super().__init__(ice_servers)
                self.video_sender = FakeSender("video")

            def getSenders(self):
                return [self.video_sender]

        pcs_local = []
        http = RouterHttp(handler)
        backend = FakeNanitBackend()
        ms, _, _, _, _, logs = self._make_streamer(
            backend,
            http,
            idle_stop_grace=0.0,
            pc_factory=lambda ice: (pcs_local.append(KeyframePC(ice)) or pcs_local[-1]),
            extra_kwargs={"pc_disconnect_grace": 0.12},
        )

        async def run():
            await ms.reconcile_sessions()
            pc = pcs_local[0]
            pc.connectionState = "connected"
            pc.iceConnectionState = "connected"
            pc.emit("connectionstatechange")
            self.assertEqual(pc.video_sender.keyframes, 1)
            self.assertTrue(any("Monitor WebRTC connected in" in line for line in logs))

            # Transient ICE disconnect (e.g. phone Wi-Fi blip / brief app switch) must not kill PC immediately.
            pc.iceConnectionState = "disconnected"
            pc.emit("iceconnectionstatechange")
            await asyncio.sleep(0.05)
            self.assertFalse(pc.closed)
            self.assertIn("s1", ms.active_session_ids)

            # Recovery before grace expires cancels teardown and requests a fresh keyframe.
            pc.iceConnectionState = "connected"
            pc.emit("iceconnectionstatechange")
            self.assertGreaterEqual(pc.video_sender.keyframes, 2)
            await asyncio.sleep(0.12)
            self.assertFalse(pc.closed)
            self.assertIn("s1", ms.active_session_ids)
            await ms.close_all()

        asyncio.run(run())

    def test_sustained_disconnect_closes_after_grace(self):
        def handler(method, path, body, headers):
            if path == "/monitors:sessions":
                return Resp(200, {
                    "sessions": [{"id": "s1", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"}],
                    "ice_servers": ICE_SERVERS,
                })
            return Resp(200, {"ok": True})

        http = RouterHttp(handler)
        backend = FakeNanitBackend()
        ms, _, pcs, _, _, logs = self._make_streamer(
            backend,
            http,
            idle_stop_grace=0.0,
            extra_kwargs={"pc_disconnect_grace": 0.08},
        )

        async def run():
            await ms.reconcile_sessions()
            pc = pcs[0]
            pc.connectionState = "disconnected"
            pc.iceConnectionState = "disconnected"
            pc.emit("connectionstatechange")
            await asyncio.sleep(0.03)
            self.assertFalse(pc.closed)
            await asyncio.sleep(0.09)
            self.assertTrue(pc.closed)
            self.assertFalse(ms.has_active_streams)
            self.assertTrue(any("disconnect grace expired" in line for line in logs))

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

    def test_watch_does_not_spin_when_sync_runs_past_next_sync_at(self):
        """Regression: if sync_once takes longer than next_interval, watch must keep polling /wait and yield."""
        wait_urls = []
        sync_runs = 0
        release_first_sync = asyncio.Event()
        second_sync_done = asyncio.Event()
        loop_ref: list[asyncio.AbstractEventLoop] = []

        def handler(method, path, body, headers):
            if path.startswith("/wait"):
                wait_urls.append(path)
                if len(wait_urls) == 1:
                    # First /wait returns with woken=False; watch stays in long-poll rather than spinning.
                    return Resp(200, {"woken": False})
                if len(wait_urls) == 2:
                    # Release the slow in-flight sync so it completes and runs the coalesced follow-up sync.
                    loop_ref[0].call_soon_threadsafe(release_first_sync.set)
                    return Resp(200, {"woken": True, "reason": "app_opened"})
                if second_sync_done.is_set():
                    raise KeyboardInterrupt()
                return Resp(200, {"woken": False})
            return Resp(200, {"results": [], "saved": 0, "received": 0})

        http = RouterHttp(handler)
        backend = FakeNanitBackend()
        ms, n, _, _, _, _ = self._make_streamer(backend, http)

        async def slow_sync_once(*args, **kwargs):
            nonlocal sync_runs
            sync_runs += 1
            if sync_runs == 1:
                await release_first_sync.wait()
            else:
                second_sync_done.set()
            return {}

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"

            async def run():
                loop_ref.append(asyncio.get_running_loop())
                with (
                    mock.patch.object(bridge, "sync_once", side_effect=slow_sync_once),
                    mock.patch.object(bridge, "next_interval", return_value=0),
                ):
                    with self.assertRaises(KeyboardInterrupt):
                        await asyncio.wait_for(
                            bridge.watch(n, make_client(http), {}, state_path, {BABY.uid: CHILD}, monitor=ms),
                            timeout=5.0,
                        )

            asyncio.run(run())

        self.assertGreaterEqual(len(wait_urls), 2)
        self.assertRegex(wait_urls[0], r"timeout=2[45]")
        self.assertRegex(wait_urls[1], r"timeout=2[45]")
        self.assertGreaterEqual(sync_runs, 2)
        self.assertTrue(second_sync_done.is_set())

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

    def test_detect_lan_ip_override_disable_and_udp_probe(self):
        with mock.patch.dict(os.environ, {"NANIT_LOCAL_RTMP": "0"}, clear=False):
            self.assertIsNone(streamer._detect_lan_ip())
        with mock.patch.dict(os.environ, {"VERCEL": "1", "NANIT_LOCAL_RTMP_IP": "10.0.0.5"}, clear=False):
            self.assertIsNone(streamer._detect_lan_ip())
        with mock.patch.dict(os.environ, {"NANIT_LOCAL_RTMP_IP": "192.168.1.99"}, clear=False):
            os.environ.pop("VERCEL", None)
            os.environ.pop("NANIT_LOCAL_RTMP", None)
            self.assertEqual(streamer._detect_lan_ip(), "192.168.1.99")

        class FakeSock:
            def __init__(self, ip: str):
                self.ip = ip
                self.connected = None
                self.closed = False

            def connect(self, addr):
                self.connected = addr

            def getsockname(self):
                return (self.ip, 12345)

            def close(self):
                self.closed = True

        fake_sock = FakeSock("192.168.4.22")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NANIT_LOCAL_RTMP", None)
            os.environ.pop("NANIT_LOCAL_RTMP_IP", None)
            os.environ.pop("VERCEL", None)
            with mock.patch.object(streamer.socket, "socket", return_value=fake_sock):
                self.assertEqual(streamer._detect_lan_ip(), "192.168.4.22")
        self.assertEqual(fake_sock.connected, ("8.8.8.8", 80))
        self.assertTrue(fake_sock.closed)

    def test_local_rtmp_fast_path_listens_first_keepalives_same_url_and_logs_timing(self):
        current_sessions = [
            {"id": "s-loc-1", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"},
        ]

        def handler(method, path, body, headers):
            if path == "/monitors:sessions":
                return Resp(200, {"sessions": list(current_sessions), "ice_servers": ICE_SERVERS})
            return Resp(200, {"ok": True})

        events: list[str] = []
        listener_started = asyncio.Event()
        stream_started = asyncio.Event()
        created_players: list[FakePlayer] = []

        async def async_local_player(url: str, *, format: str, options: dict):  # noqa: A002
            events.append(f"listen:{url}")
            listener_started.set()
            await asyncio.wait_for(stream_started.wait(), timeout=1.0)
            p = FakePlayer(url, format=format, options=options)
            created_players.append(p)
            return p

        class OrderCheckingBackend(FakeNanitBackend):
            async def start_stream(self, baby, *, rtmps_url=None, reconnect_on_failure=True):
                events.append(f"start:{rtmps_url}:reconn={reconnect_on_failure}")
                stream_started.set()
                return await super().start_stream(baby, rtmps_url=rtmps_url, reconnect_on_failure=reconnect_on_failure)

        http = RouterHttp(handler)
        backend = OrderCheckingBackend()
        ms, _, pcs, _, _, logs = self._make_streamer(
            backend,
            http,
            keepalive_interval=0.03,
            idle_stop_grace=5.0,
            player_factory=async_local_player,
            extra_kwargs={
                "local_rtmp": True,
                "local_ip_resolver": lambda: "192.168.1.50",
                "local_port_picker": lambda: 41935,
                "local_listen_delay": 0.01,
                "local_player_open_timeout": 1.0,
                "player_in_thread": False,
            },
        )

        async def run():
            await ms.reconcile_sessions()
            self.assertTrue(listener_started.is_set())
            # Listener started BEFORE camera start_stream!
            self.assertEqual(events[0], f"listen:rtmp://0.0.0.0:41935/live/{BABY.uid}")
            self.assertEqual(events[1], f"start:rtmp://192.168.1.50:41935/live/{BABY.uid}:reconn=True")
            self.assertEqual(len(created_players), 1)
            self.assertEqual(created_players[0].options["listen"], "1")
            self.assertEqual(created_players[0].options["timeout"], "1")
            self.assertTrue(any("(cold, local)" in line and "Monitor session answered in " in line for line in logs))
            # Ensure no token or secret leaked in timing log
            self.assertFalse(any("tok" in line for line in logs))

            # Keepalive re-sends the SAME local rtmp:// URL
            await asyncio.sleep(0.05)
            keepalives = [c for c in backend.start_calls if not c["reconnect_on_failure"]]
            self.assertGreaterEqual(len(keepalives), 1)
            self.assertEqual(keepalives[0]["rtmps_url"], f"rtmp://192.168.1.50:41935/live/{BABY.uid}")

            # Second viewer reuses warm local upstream and logs (warm, local)
            current_sessions.append(
                {"id": "s-loc-2", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"}
            )
            await ms.reconcile_sessions()
            self.assertTrue(any("(warm, local)" in line for line in logs))
            self.assertEqual(len(created_players), 1)

            await ms.close_all()
            self.assertEqual(len(backend.stop_calls), 1)
            self.assertEqual(backend.stop_calls[0]["rtmps_url"], f"rtmp://192.168.1.50:41935/live/{BABY.uid}")

        asyncio.run(run())

    def test_local_rtmp_timeout_falls_back_to_cloud_and_caches_cooldown(self):
        current_sessions = [
            {"id": "s-fb-1", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"},
        ]

        def handler(method, path, body, headers):
            if path == "/monitors:sessions":
                return Resp(200, {"sessions": list(current_sessions), "ice_servers": ICE_SERVERS})
            return Resp(200, {"ok": True})

        opened_urls: list[str] = []

        async def timeout_on_local_player(url: str, *, format: str, options: dict):  # noqa: A002
            opened_urls.append(url)
            if options.get("listen") == "1":
                await asyncio.sleep(5.0)  # camera blocked by firewall -> times out
            return FakePlayer(url, format=format, options=options)

        http = RouterHttp(handler)
        backend = FakeNanitBackend()
        ms, _, pcs, _, _, logs = self._make_streamer(
            backend,
            http,
            idle_stop_grace=0.0,
            player_factory=timeout_on_local_player,
            extra_kwargs={
                "local_rtmp": True,
                "local_ip_resolver": lambda: "192.168.1.50",
                "local_port_picker": lambda: 41936,
                "local_listen_delay": 0.0,
                "local_player_open_timeout": 0.06,
                "local_rtmp_cooldown": 600.0,
                "player_in_thread": False,
            },
        )

        async def run():
            # Session 1: tries local, times out, stops local push, seamlessly falls back to cloud!
            await ms.reconcile_sessions()
            self.assertEqual(len(http.calls_for("/monitors:answer")), 1)
            self.assertEqual(http.calls_for("/monitors:answer")[0]["body"]["state"], "answered")
            self.assertEqual(opened_urls, [f"rtmp://0.0.0.0:41936/live/{BABY.uid}", backend.stream_url])
            self.assertEqual(backend.start_calls[0]["rtmps_url"], f"rtmp://192.168.1.50:41936/live/{BABY.uid}")
            self.assertIsNone(backend.start_calls[1]["rtmps_url"])
            self.assertEqual(len(backend.stop_calls), 1)
            self.assertEqual(backend.stop_calls[0]["rtmps_url"], f"rtmp://192.168.1.50:41936/live/{BABY.uid}")
            self.assertTrue(any("(cold, cloud)" in line for line in logs))
            self.assertTrue(any("the camera never connected to 192.168.1.50:41936" in line for line in logs))

            # Tear down session 1
            current_sessions.clear()
            await ms.reconcile_sessions()
            self.assertFalse(ms.has_active_streams)

            # Session 2: cooldown is active -> skips local RTMP and goes straight to cloud!
            opened_urls.clear()
            backend.start_calls.clear()
            current_sessions[:] = [
                {"id": "s-fb-2", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"},
            ]
            await ms.reconcile_sessions()
            self.assertEqual(opened_urls, [backend.stream_url])
            self.assertEqual(len(backend.start_calls), 1)
            self.assertIsNone(backend.start_calls[0]["rtmps_url"])
            await ms.close_all()

        asyncio.run(run())

    def test_local_rtmp_camera_rejection_falls_back_to_cloud_immediately(self):
        def handler(method, path, body, headers):
            if path == "/monitors:sessions":
                return Resp(200, {
                    "sessions": [{"id": "s-rej", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"}],
                    "ice_servers": ICE_SERVERS,
                })
            return Resp(200, {"ok": True})

        class RejectLocalBackend(FakeNanitBackend):
            async def start_stream(self, baby, *, rtmps_url=None, reconnect_on_failure=True):
                self.start_calls.append({
                    "baby": baby.uid,
                    "rtmps_url": rtmps_url,
                    "reconnect_on_failure": reconnect_on_failure,
                })
                if rtmps_url and rtmps_url.startswith("rtmp://"):
                    return rtmps_url, 400
                return self.stream_url, 200

        abandoned_players: list[FakePlayer] = []

        def player_factory(url: str, *, format: str, options: dict):  # noqa: A002
            p = FakePlayer(url, format=format, options=options)
            if options.get("listen") == "1":
                abandoned_players.append(p)
            return p

        http = RouterHttp(handler)
        backend = RejectLocalBackend()
        ms, _, _, _, _, _ = self._make_streamer(
            backend,
            http,
            player_factory=player_factory,
            extra_kwargs={
                "local_rtmp": True,
                "local_ip_resolver": lambda: "192.168.1.50",
                "local_port_picker": lambda: 41937,
                "local_listen_delay": 0.0,
                "local_rtmp_cooldown": 600.0,
                "player_in_thread": False,
            },
        )

        async def run():
            await ms.reconcile_sessions()
            await asyncio.sleep(0)
            self.assertEqual(len(http.calls_for("/monitors:answer")), 1)
            self.assertEqual(http.calls_for("/monitors:answer")[0]["body"]["state"], "answered")
            self.assertEqual(len(abandoned_players), 1)
            self.assertTrue(abandoned_players[0].closed)
            self.assertGreater(ms._local_rtmp_failed_until, 0.0)
            await ms.close_all()

        asyncio.run(run())

    def test_app_opened_prewarms_upstream_and_monitor_watch_reuses_warm(self):
        sessions = [{"id": "s-warm-open", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"}]

        def handler(method, path, body, headers):
            if path == "/monitors:sessions":
                return Resp(200, {"sessions": list(sessions), "ice_servers": ICE_SERVERS})
            return Resp(200, {"ok": True})

        http = RouterHttp(handler)
        backend = FakeNanitBackend()
        ms, n, pcs, players, _, logs = self._make_streamer(backend, http, idle_stop_grace=5.0)

        async def run():
            need_sync = await bridge.handle_wake("app_opened", n, ms, T0)
            self.assertTrue(need_sync)
            await asyncio.sleep(0.03)
            # Upstream is already warm before monitor_watch even arrives!
            self.assertTrue(ms.has_active_streams)
            self.assertEqual(ms.active_session_ids, set())
            self.assertEqual(len(players), 1)
            self.assertEqual(len(backend.start_calls), 1)

            # Now user taps live monitor -> reuses warm upstream with zero cold start!
            need_sync = await bridge.handle_wake("monitor_watch", n, ms, T0 + timedelta(seconds=1))
            self.assertFalse(need_sync)
            self.assertEqual(len(players), 1)
            self.assertEqual(len(backend.start_calls), 1)
            self.assertEqual(len(http.calls_for("/monitors:answer")), 1)
            self.assertTrue(any("(warm, cloud)" in line for line in logs))
            await ms.close_all()

        asyncio.run(run())

    def test_sleeping_baby_keeps_upstream_warm_until_wake(self):
        current_sessions = [
            {"id": "s-sleep", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"},
        ]

        def handler(method, path, body, headers):
            if path == "/monitors:sessions":
                return Resp(200, {"sessions": list(current_sessions), "ice_servers": ICE_SERVERS})
            return Resp(200, {"ok": True})

        http = RouterHttp(handler)
        backend = FakeNanitBackend()
        ms, _, pcs, players, _, _ = self._make_streamer(
            backend, http, idle_stop_grace=0.05, keepalive_interval=0.03
        )

        async def run():
            ms.set_sleeping_babies({BABY.uid})
            await ms.reconcile_sessions()
            self.assertTrue(ms.has_active_streams)

            # Viewer leaves while baby is asleep -> PC closes, upstream stays warm past idle_stop_grace!
            current_sessions.clear()
            await ms.reconcile_sessions()
            self.assertTrue(pcs[0].closed)
            self.assertEqual(ms.active_session_ids, set())
            await asyncio.sleep(0.10)
            self.assertTrue(ms.has_active_streams)
            self.assertFalse(players[0].video.stopped)
            self.assertEqual(backend.stop_calls, [])

            # Baby wakes up -> normal idle_stop_grace teardown runs!
            ms.set_sleeping_babies(set())
            await asyncio.sleep(0.10)
            self.assertFalse(ms.has_active_streams)
            self.assertTrue(players[0].video.stopped)
            self.assertEqual(len(backend.stop_calls), 1)

        asyncio.run(run())

    def test_sync_once_tracks_sleeping_babies_prewarms_on_sleep_and_releases_on_wake(self):
        feed_events: list[dict] = [
            {"uid": "e1", "key": "FELL_ASLEEP", "time": (T0 - timedelta(minutes=10)).timestamp()},
        ]

        class SleepFeedBackend(FakeNanitBackend):
            def get(self, path: str, params: dict) -> dict:
                if path.endswith("/events"):
                    return {"events": list(feed_events)}
                return super().get(path, params)

        http = RouterHttp(lambda m, p, b, h: Resp(200, {"results": [], "saved": 0, "received": 0}))
        backend = SleepFeedBackend()
        state: dict = {}
        ms, n, _, players, _, _ = self._make_streamer(backend, http, idle_stop_grace=0.05)

        async def run():
            # Sync 1: baby is asleep -> set_sleeping_babies + prewarm_upstreams!
            await bridge.sync_once(n, make_client(http), state, {BABY.uid: CHILD}, T0, quiet=True, monitor=ms)
            await asyncio.sleep(0.03)
            self.assertEqual(ms.sleeping_babies, {BABY.uid})
            self.assertTrue(ms.has_active_streams)
            self.assertEqual(len(players), 1)

            # Still asleep after idle_stop_grace -> stays warm!
            await asyncio.sleep(0.08)
            self.assertTrue(ms.has_active_streams)
            self.assertEqual(backend.stop_calls, [])

            # Sync 2: baby wakes up -> sleeping_babies cleared -> tears down after idle_stop_grace!
            feed_events.append({"uid": "e2", "key": "WOKE_UP", "time": (T0 + timedelta(minutes=5)).timestamp()})
            await bridge.sync_once(
                n, make_client(http), state, {BABY.uid: CHILD}, T0 + timedelta(minutes=6), quiet=True, monitor=ms
            )
            self.assertEqual(ms.sleeping_babies, set())
            await asyncio.sleep(0.10)
            self.assertFalse(ms.has_active_streams)
            self.assertEqual(len(backend.stop_calls), 1)

        asyncio.run(run())

    def test_smart_ice_gathering_early_finish_and_grace_window(self):
        import time as _time

        class StagedIcePC(FakePeerConnection):
            def __init__(self, ice_servers, *, stages: list[tuple[float, str]]):
                super().__init__(ice_servers, gather_delay=0.0)
                self._stages = stages

            async def setLocalDescription(self, desc: FakeSDP) -> None:
                self.localDescription = FakeSDP(desc.sdp, "answer")
                self.iceGatheringState = "gathering"

                async def _drip():
                    for delay, cand_line in self._stages:
                        if delay > 0:
                            await asyncio.sleep(delay)
                        self.localDescription = FakeSDP(self.localDescription.sdp + cand_line, "answer")

                asyncio.create_task(_drip())

        def make_http():
            def handler(method, path, body, headers):
                if path == "/monitors:sessions":
                    return Resp(200, {
                        "sessions": [{"id": "s-ice", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"}],
                        "ice_servers": ICE_SERVERS,
                    })
                return Resp(200, {"ok": True})

            return RouterHttp(handler)

        # Case 1: host + srflx arrives quickly while state stays "gathering" -> finishes immediately (< 0.25s, not 0.75s)
        http1 = make_http()
        backend1 = FakeNanitBackend()
        stages_both = [
            (0.01, "a=candidate:1 1 udp 2122260223 192.168.1.50 5000 typ host\r\n"),
            (0.02, "a=candidate:2 1 udp 1686052607 203.0.113.5 5000 typ srflx\r\n"),
        ]
        ms1, _, _, _, _, _ = self._make_streamer(
            backend1,
            http1,
            pc_factory=lambda ice: StagedIcePC(ice, stages=stages_both),
            extra_kwargs={"ice_gather_timeout": 0.75, "ice_first_candidate_grace": 0.20},
        )

        async def run_case1():
            t0 = _time.monotonic()
            await ms1.reconcile_sessions()
            elapsed = _time.monotonic() - t0
            self.assertLess(elapsed, 0.25)
            sdp = http1.calls_for("/monitors:answer")[0]["body"]["answer_sdp"]
            self.assertIn("typ host", sdp)
            self.assertIn("typ srflx", sdp)
            await ms1.close_all()

        asyncio.run(run_case1())

        # Case 2: only host arrives (e.g. STUN blocked) -> finishes after ice_first_candidate_grace (~0.10s, not 0.75s)
        http2 = make_http()
        backend2 = FakeNanitBackend()
        stages_host_only = [
            (0.0, "a=candidate:1 1 udp 2122260223 192.168.1.50 5000 typ host\r\n"),
        ]
        ms2, _, _, _, _, _ = self._make_streamer(
            backend2,
            http2,
            pc_factory=lambda ice: StagedIcePC(ice, stages=stages_host_only),
            extra_kwargs={"ice_gather_timeout": 0.75, "ice_first_candidate_grace": 0.10},
        )

        async def run_case2():
            t0 = _time.monotonic()
            await ms2.reconcile_sessions()
            elapsed = _time.monotonic() - t0
            self.assertGreaterEqual(elapsed, 0.08)
            self.assertLess(elapsed, 0.35)
            sdp = http2.calls_for("/monitors:answer")[0]["body"]["answer_sdp"]
            self.assertIn("typ host", sdp)
            await ms2.close_all()

        asyncio.run(run_case2())

        # Case 3: no candidates ever arrive -> caps cleanly at ice_gather_timeout
        http3 = make_http()
        backend3 = FakeNanitBackend()
        ms3, _, _, _, _, _ = self._make_streamer(
            backend3,
            http3,
            pc_factory=lambda ice: StagedIcePC(ice, stages=[]),
            extra_kwargs={"ice_gather_timeout": 0.08, "ice_first_candidate_grace": 0.20},
        )

        async def run_case3():
            t0 = _time.monotonic()
            await ms3.reconcile_sessions()
            elapsed = _time.monotonic() - t0
            self.assertGreaterEqual(elapsed, 0.06)
            self.assertLess(elapsed, 0.30)
            await ms3.close_all()

        asyncio.run(run_case3())

    @unittest.skipUnless(streamer.HAS_WEBRTC, "aiortc not installed")
    def test_h264_encoder_forces_first_frame_idr_and_short_gop(self):
        import av
        from aiortc.codecs.h264 import H264Encoder

        self.assertEqual(streamer.H264_KEYINT, 10)
        self.assertEqual(streamer.H264_MIN_KEYINT, 5)

        enc = H264Encoder()
        idr_frames: list[int] = []
        for idx in range(20):
            frame = av.VideoFrame(320, 240, "yuv420p")
            # Vary pixel data slightly so frames are distinct
            plane = bytes([idx * 10 % 256]) * (320 * 240)
            frame.planes[0].update(plane)
            frame.pts = idx
            chunks = list(enc._encode_frame(frame, force_keyframe=False))
            if idx < 3:
                self.assertEqual(frame.pict_type, av.video.frame.PictureType.I)
            else:
                self.assertEqual(frame.pict_type, av.video.frame.PictureType.NONE)
            nal_types = {c[0] & 0x1F for c in chunks if c}
            if 5 in nal_types:  # H.264 IDR slice
                idr_frames.append(idx)

        self.assertEqual(enc.codec.gop_size, streamer.H264_KEYINT)
        self.assertEqual(enc.codec.options, {})  # all x264 options cleanly consumed
        # First 3 frames are forced IDR for rapid initial decode
        self.assertEqual(idr_frames[:3], [0, 1, 2])
        # Periodic GOP IDR arrives within <= H264_KEYINT (10) frames after the initial burst
        later_idrs = [i for i in idr_frames if i >= 3]
        self.assertTrue(later_idrs)
        self.assertLessEqual(later_idrs[0] - 2, streamer.H264_KEYINT)

        # reset() resets the initial IDR counter so the next 3 frames are forced IDR again
        enc.reset()
        post_reset_idrs: list[int] = []
        for idx in range(4):
            frame = av.VideoFrame(320, 240, "yuv420p")
            frame.planes[0].update(bytes([(idx + 7) * 13 % 256]) * (320 * 240))
            frame.pts = idx
            chunks = list(enc._encode_frame(frame, force_keyframe=False))
            if idx < 3:
                self.assertEqual(frame.pict_type, av.video.frame.PictureType.I)
            nal_types = {c[0] & 0x1F for c in chunks if c}
            if 5 in nal_types:
                post_reset_idrs.append(idx)
        self.assertEqual(post_reset_idrs, [0, 1, 2])

    def test_unthrottled_player_and_unbuffered_relay_subscription(self):
        # 1) _default_player_factory passes timeout=8 and disables _throttle_playback
        created_calls: list[tuple[str, dict]] = []

        class StubMediaPlayer:
            def __init__(self, url, *, format=None, options=None, timeout=None):  # noqa: A002
                self._throttle_playback = True
                created_calls.append((url, {"format": format, "options": options, "timeout": timeout}))

        with mock.patch.object(streamer, "MediaPlayer", StubMediaPlayer):
            stub = streamer._default_player_factory("rtmps://example/live", format="flv", options={"fflags": "nobuffer"})
        self.assertFalse(stub._throttle_playback)
        self.assertEqual(created_calls[0][1]["timeout"], 8)

        # 2) _open_upstream disables _throttle_playback on any player and subscribes with buffered=False
        sessions_payload = {
            "sessions": [{"id": "sess-unbuf", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"}],
            "ice_servers": ICE_SERVERS,
        }

        def handler(method, path, body, headers):
            if path == "/monitors:sessions":
                return Resp(200, sessions_payload)
            return Resp(200, {"ok": True})

        http = RouterHttp(handler)
        backend = FakeNanitBackend()
        throttled_players: list[FakePlayer] = []
        relay_calls: list[tuple[str, bool]] = []

        class ThrottledPlayer(FakePlayer):
            def __init__(self, url, *, format, options):  # noqa: A002
                super().__init__(url, format=format, options=options)
                self._throttle_playback = True

        class RecordingRelay:
            def subscribe(self, track, buffered=True):
                relay_calls.append((track.kind, buffered))
                return track

        def make_player(url, *, format, options):  # noqa: A002
            p = ThrottledPlayer(url, format=format, options=options)
            throttled_players.append(p)
            return p

        ms, _, _, _, _, _ = self._make_streamer(
            backend,
            http,
            player_factory=make_player,
            extra_kwargs={"relay_factory": RecordingRelay, "local_rtmp": False},
        )

        async def run():
            await ms.reconcile_sessions()
            self.assertEqual(len(throttled_players), 1)
            self.assertFalse(throttled_players[0]._throttle_playback)
            self.assertEqual(relay_calls, [("video", False), ("audio", False)])
            await ms.close_all()

        asyncio.run(run())

    def test_live_drain_updates_last_frame_and_reopens_stale_or_dead_upstream(self):
        sessions_list: list[dict] = []

        def handler(method, path, body, headers):
            if path == "/monitors:sessions":
                return Resp(200, {"sessions": list(sessions_list), "ice_servers": ICE_SERVERS})
            return Resp(200, {"ok": True})

        http = RouterHttp(handler)
        backend = FakeNanitBackend()

        class AsyncFakeTrack(FakeTrack):
            def __init__(self, kind: str, mode: str):
                super().__init__(kind)
                self.mode = mode
                self.queue: asyncio.Queue = asyncio.Queue()

            async def recv(self):
                item = await self.queue.get()
                if isinstance(item, BaseException):
                    raise item
                return item

        class AsyncFakePlayer(FakePlayer):
            def __init__(self, url, *, format, options, mode: str):  # noqa: A002
                super().__init__(url, format=format, options=options)
                self.video = AsyncFakeTrack("video", mode)

        class BufferedRecordingRelay:
            def __init__(self):
                self.calls: list[tuple[str, bool]] = []

            def subscribe(self, track, buffered=True):
                self.calls.append((track.kind, buffered))
                return track

        created_players: list[AsyncFakePlayer] = []
        created_relays: list[BufferedRecordingRelay] = []

        def make_player(url, *, format, options):  # noqa: A002
            p = AsyncFakePlayer(url, format=format, options=options, mode="live")
            created_players.append(p)
            return p

        def make_relay():
            r = BufferedRecordingRelay()
            created_relays.append(r)
            return r

        ms, _, _, _, _, _ = self._make_streamer(
            backend,
            http,
            player_factory=make_player,
            extra_kwargs={
                "relay_factory": make_relay,
                "local_rtmp": False,
                "upstream_stale_after": 0.05,
            },
        )

        async def run():
            # Prewarm opens upstream #1 and starts the live drain task
            warmed = await ms.prewarm_upstreams()
            self.assertEqual(warmed, 1)
            self.assertEqual(len(created_players), 1)
            up1 = ms._upstreams[BABY.uid]
            self.assertIsNotNone(up1.drain_task)

            # Deliver a frame -> drain task updates last_frame_at and upstream is fresh
            await created_players[0].video.queue.put(object())
            await asyncio.sleep(0.01)
            self.assertIsNotNone(up1.last_frame_at)
            self.assertFalse(ms._is_upstream_stale(up1))
            self.assertEqual(created_relays[0].calls, [("video", False)])

            # Let frames stall beyond upstream_stale_after -> detected as stale and reopened on session request
            await asyncio.sleep(0.07)
            self.assertTrue(ms._is_upstream_stale(up1))

            sessions_list[:] = [{"id": "sess-fresh", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"}]
            await ms.reconcile_sessions()
            self.assertEqual(len(created_players), 2)
            self.assertTrue(created_players[0].closed)
            up2 = ms._upstreams[BABY.uid]
            self.assertIsNot(up2, up1)

            # Close viewer session (keeps upstream #2 warm), then simulate upstream EOF -> self-tears down zombie
            await ms.close_session("sess-fresh")
            self.assertIn(BABY.uid, ms._upstreams)
            await created_players[1].video.queue.put(EOFError("rtmp eof"))
            await asyncio.sleep(0.03)
            self.assertNotIn(BABY.uid, ms._upstreams)
            self.assertTrue(created_players[1].closed)
            self.assertEqual(up2.last_frame_at, 0.0)

            # Prewarm opens a fresh upstream #3; verify prewarm also replaces a stalled upstream
            self.assertEqual(await ms.prewarm_upstreams(), 1)
            self.assertEqual(len(created_players), 3)
            await asyncio.sleep(0.07)
            self.assertTrue(ms._is_upstream_stale(ms._upstreams[BABY.uid]))
            self.assertEqual(await ms.prewarm_upstreams(), 1)
            self.assertEqual(len(created_players), 4)
            self.assertTrue(created_players[2].closed)

            await ms.close_all()

        asyncio.run(run())

    def test_stalled_feed_drops_attached_viewers_so_they_reconnect(self):
        sessions_list: list[dict] = [
            {"id": "sess-black", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"}
        ]

        def handler(method, path, body, headers):
            if path == "/monitors:sessions":
                return Resp(200, {"sessions": list(sessions_list), "ice_servers": ICE_SERVERS})
            return Resp(200, {"ok": True})

        http = RouterHttp(handler)
        backend = FakeNanitBackend()

        class QueueTrack(FakeTrack):
            def __init__(self, kind: str):
                super().__init__(kind)
                self.queue: asyncio.Queue = asyncio.Queue()

            async def recv(self):
                return await self.queue.get()

        class QueuePlayer(FakePlayer):
            def __init__(self, url, *, format, options):  # noqa: A002
                super().__init__(url, format=format, options=options)
                self.video = QueueTrack("video")

        players: list[QueuePlayer] = []

        def make_player(url, *, format, options):  # noqa: A002
            p = QueuePlayer(url, format=format, options=options)
            players.append(p)
            return p

        class PassRelay:
            def subscribe(self, track, buffered=True):
                return track

        ms, _, _, _, _, _ = self._make_streamer(
            backend,
            http,
            player_factory=make_player,
            extra_kwargs={"relay_factory": PassRelay, "local_rtmp": False, "upstream_stale_after": 0.05},
        )

        async def run():
            await ms.reconcile_sessions()
            upstream = ms._upstreams[BABY.uid]
            pc = upstream.sessions["sess-black"]
            await players[0].video.queue.put(object())
            await asyncio.sleep(0.02)
            self.assertIn(BABY.uid, ms._upstreams, "frames flowing: viewer stays")

            # Frames stop with a viewer attached: the viewer is closed and the dead feed torn down.
            await asyncio.sleep(0.12)
            self.assertTrue(pc.closed)
            self.assertNotIn(BABY.uid, ms._upstreams)
            self.assertNotIn("sess-black", ms.active_session_ids)
            self.assertTrue(players[0].closed)
            await ms.close_all()

        asyncio.run(run())

    def test_keyframe_requested_on_pc_connected_with_followup(self):
        sessions_payload = {
            "sessions": [{"id": "sess-kf", "child_id": CHILD, "state": "requested", "offer_sdp": "v=0\r\n"}],
            "ice_servers": ICE_SERVERS,
        }

        def handler(method, path, body, headers):
            if path == "/monitors:sessions":
                return Resp(200, sessions_payload)
            return Resp(200, {"ok": True})

        http = RouterHttp(handler)
        backend = FakeNanitBackend()

        class FakeSender:
            def __init__(self, kind: str):
                self.kind = kind
                self.keyframes = 0

            def _send_keyframe(self) -> None:
                self.keyframes += 1

        class SenderPC(FakePeerConnection):
            def __init__(self, ice_servers):
                super().__init__(ice_servers)
                self.video_sender = FakeSender("video")
                self.audio_sender = FakeSender("audio")

            def getSenders(self):
                return [self.video_sender, self.audio_sender]

        pcs: list[SenderPC] = []

        def make_pc(ice_servers):
            pc = SenderPC(ice_servers)
            pcs.append(pc)
            return pc

        ms, _, _, _, _, _ = self._make_streamer(
            backend,
            http,
            pc_factory=make_pc,
            extra_kwargs={"local_rtmp": False},
        )

        async def run():
            await ms.reconcile_sessions()
            self.assertEqual(len(pcs), 1)
            pc = pcs[0]
            self.assertEqual(pc.video_sender.keyframes, 0)

            # Transition to connected triggers immediate keyframe on video sender only
            pc.connectionState = "connected"
            pc.emit("connectionstatechange")
            self.assertEqual(pc.video_sender.keyframes, 1)
            self.assertEqual(pc.audio_sender.keyframes, 0)

            # Duplicate state change to ICE completed does not double-trigger immediate keyframe
            pc.iceConnectionState = "completed"
            pc.emit("iceconnectionstatechange")
            self.assertEqual(pc.video_sender.keyframes, 1)

            # Scheduled 250ms follow-up fires once while PC is still connected
            await asyncio.sleep(0.30)
            self.assertEqual(pc.video_sender.keyframes, 2)
            self.assertEqual(pc.audio_sender.keyframes, 0)

            await ms.close_all()

        asyncio.run(run())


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

            # Custom local rtmp:// URL passes directly to camera without cloud URL lookup
            local_url = "rtmp://192.168.1.50:45123/live/b1"
            fake_cam.start_status = 200
            url3, status3 = await n.start_stream(BABY, rtmps_url=local_url)
            self.assertEqual(url3, local_url)
            self.assertEqual(status3, 200)
            await n.stop_stream(BABY, rtmps_url=local_url)
            self.assertEqual(fake_cam.stopped_urls[-1], local_url)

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


class FastIceAddressFilterTests(unittest.TestCase):
    def test_drops_tailscale_cgnat_and_ula_when_lan_ipv4_present(self):
        addrs = [
            "fd57:1c3e:983:be0:877:aa2a:2624:a36d",
            "192.168.86.39",
            "100.109.0.45",
            "169.254.12.34",
            "fd7a:115c:a1e0::cb34:30",
            "fe80::1",
        ]
        self.assertEqual(streamer._filter_ice_addresses(addrs), ["192.168.86.39"])

    def test_keeps_original_when_no_usable_ipv4_exists(self):
        addrs = ["100.109.0.45", "fd7a:115c:a1e0::cb34:30"]
        self.assertEqual(streamer._filter_ice_addresses(addrs), addrs)


class CribPresenceTests(unittest.TestCase):
    def _ev(self, key: str, at: datetime) -> dict:
        return {"kind": "event", "key": key, "time": at.timestamp()}

    def test_crib_presence_derives_state_activity_and_removal_grace(self):
        now = T0
        # Open sleep -> in_crib with FELL_ASLEEP activity.
        feed = [self._ev("FELL_ASLEEP", now - timedelta(minutes=10))]
        state, act, rem = bridge.crib_presence(feed, asleep=True, settling_at=None, now=now)
        self.assertEqual(state, "in_crib")
        self.assertEqual(act, now - timedelta(minutes=10))
        self.assertIsNone(rem)

        # Put in bed within SETTLE_WINDOW -> in_crib.
        put_at = now - timedelta(minutes=5)
        state, act, rem = bridge.crib_presence(
            [self._ev("PUT_IN_BED", put_at)], asleep=False, settling_at=put_at, now=now
        )
        self.assertEqual(state, "in_crib")
        self.assertEqual(act, put_at)
        self.assertIsNone(rem)

        # Stale PUT_IN_BED beyond SETTLE_WINDOW -> empty.
        stale = now - bridge.SETTLE_WINDOW - timedelta(minutes=5)
        state, _, _ = bridge.crib_presence(
            [self._ev("PUT_IN_BED", stale)], asleep=False, settling_at=stale, now=now
        )
        self.assertEqual(state, "empty")

        # REMOVED clears prior activity and suppresses residual motion within 60s grace.
        removed = now - timedelta(minutes=2)
        feed_removed = [
            self._ev("PUT_IN_BED", now - timedelta(minutes=40)),
            self._ev("REMOVED", removed),
            self._ev("MOTION", removed + timedelta(seconds=30)),
        ]
        state, act, rem = bridge.crib_presence(feed_removed, asleep=False, settling_at=None, now=now)
        self.assertEqual(state, "empty")
        self.assertIsNone(act)
        self.assertEqual(rem, removed)

        # Fresh MOTION > 60s after REMOVED counts as new crib activity.
        fresh_motion = removed + timedelta(seconds=90)
        state, act, rem = bridge.crib_presence(
            feed_removed + [self._ev("MOTION", fresh_motion)], asleep=False, settling_at=None, now=now
        )
        self.assertEqual(state, "empty")
        self.assertEqual(act, fresh_motion)
        self.assertEqual(rem, removed)

    def test_sync_crib_presence_and_realtime_motion_push(self):
        http = RouterHttp(lambda m, p, b, h: Resp(200, {"monitor_id": "m1", "child_id": CHILD, "label": "Nursery", "status": "online"}))
        backend = FakeNanitBackend()
        n = nanit.Nanit(rest=backend)
        ms = streamer.MonitorStreamer(
            n, make_client(http), {BABY.uid: CHILD}, state={},
            pc_factory=FakePeerConnection,
            player_factory=lambda u, **kw: FakePlayer(u, **kw),
            relay_factory=FakeRelay,
            sdp_factory=FakeSDP,
        )
        ms.set_babies([BABY])
        ms.motion_push_debounce = 0.0

        async def run():
            # Initial sync registers monitor with empty crib.
            pushed = await ms.sync_crib_presence({BABY.uid: ("empty", None, T0 - timedelta(minutes=10))})
            self.assertEqual(pushed, 1)
            # Identical state does not send a redundant POST /monitors.
            pushed2 = await ms.sync_crib_presence({BABY.uid: ("empty", None, T0 - timedelta(minutes=10))})
            self.assertEqual(pushed2, 0)

            # Motion within 60s of removal is ignored.
            ms._on_camera_motion(BABY.uid, T0 - timedelta(minutes=10) + timedelta(seconds=20))
            await asyncio.sleep(0.05)
            self.assertEqual(len(http.calls_for("/monitors")), 1)

            # Real-time motion after grace pushes updated crib_activity_at immediately.
            motion_at = T0 - timedelta(minutes=1)
            ms._on_camera_motion(BABY.uid, motion_at)
            await asyncio.sleep(0.05)
            calls = http.calls_for("/monitors")
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[-1]["body"]["crib_state"], "empty")
            self.assertEqual(calls[-1]["body"]["crib_activity_at"], bridge.iso(motion_at))

            # Feed sync transitioning to in_crib pushes again.
            pushed3 = await ms.sync_crib_presence({BABY.uid: ("in_crib", T0, None)})
            self.assertEqual(pushed3, 1)
            calls = http.calls_for("/monitors")
            self.assertEqual(calls[-1]["body"]["crib_state"], "in_crib")

        asyncio.run(run())

    def test_falls_back_cleanly_when_older_server_rejects_crib_fields(self):
        seen: list[dict] = []

        def handler(method, path, body, headers):
            if path == "/monitors":
                seen.append(dict(body))
                if "crib_state" in body:
                    return Resp(400, {"error": {"code": "invalid", "message": "Unknown field crib_state."}})
                return Resp(200, {"monitor_id": "m1", "child_id": CHILD, "label": "Nursery", "status": "online"})
            return Resp(200, {})

        http = RouterHttp(handler)
        ms = streamer.MonitorStreamer(
            nanit.Nanit(rest=FakeNanitBackend()), make_client(http), {BABY.uid: CHILD}, state={},
            snapshot_only=True,
        )
        ms.set_babies([BABY])
        ms.set_crib_presence({BABY.uid: ("empty", None, None)})

        async def run():
            ok = await ms.register_all()
            self.assertTrue(ok)
            self.assertFalse(ms._crib_fields_supported)

        asyncio.run(run())
        self.assertEqual(len(seen), 2)
        self.assertIn("crib_state", seen[0])
        self.assertNotIn("crib_state", seen[1])

    def test_snapshot_captures_latest_frame_from_warm_local_upstream_and_drains_audio(self):
        http = RouterHttp(lambda m, p, b, h: Resp(200, {}))
        backend = FakeNanitBackend(snapshot_bytes=None)
        n = nanit.Nanit(rest=backend)

        video_frames_sent = 0
        audio_frames_sent = 0

        class DrainingTrack:
            def __init__(self, kind: str):
                self.kind = kind
                self.readyState = "live"
                self.stopped = False

            async def recv(self):
                nonlocal video_frames_sent, audio_frames_sent
                await asyncio.sleep(0.005)
                if self.kind == "video":
                    video_frames_sent += 1
                    return f"frame-{video_frames_sent}"
                audio_frames_sent += 1
                return f"audio-{audio_frames_sent}"

            def stop(self):
                self.stopped = True
                self.readyState = "ended"

        class DualTrackPlayer:
            def __init__(self, url: str, **kw):
                self.url = url
                self.video = DrainingTrack("video")
                self.audio = DrainingTrack("audio")
                self._throttle_playback = True

        encoded_inputs: list[object] = []

        def fake_encoder(frame):
            encoded_inputs.append(frame)
            return JPEG_BYTES

        grabber_calls: list[str] = []

        ms = streamer.MonitorStreamer(
            n, make_client(http), {BABY.uid: CHILD}, state={},
            pc_factory=FakePeerConnection,
            player_factory=lambda u, **kw: DualTrackPlayer(u, **kw),
            relay_factory=FakeRelay,
            sdp_factory=FakeSDP,
            frame_grabber=lambda u: (grabber_calls.append(u), JPEG_BYTES)[1],
            frame_encoder=fake_encoder,
            local_rtmp=True,
            local_ip_resolver=lambda: "192.168.1.50",
            local_port_picker=lambda: 19355,
            local_listen_delay=0.0,
            idle_stop_grace=60.0,
        )
        ms.set_babies([BABY])

        async def run():
            prewarmed = await ms.prewarm_upstreams()
            self.assertEqual(prewarmed, 1)
            upstream = ms._upstreams[BABY.uid]
            self.assertTrue(upstream.is_local)
            # Let both video and audio drain tasks pull frames.
            await asyncio.sleep(0.05)
            self.assertGreater(video_frames_sent, 0)
            self.assertGreater(audio_frames_sent, 0)
            self.assertIsNotNone(upstream.last_video_frame)

            ok = await ms.upload_snapshot(BABY, CHILD, force=True, now=T0)
            self.assertTrue(ok)
            self.assertEqual(grabber_calls, [])
            self.assertEqual(len(encoded_inputs), 1)
            snaps = http.calls_for("/monitors:snapshot")
            self.assertEqual(len(snaps), 1)
            self.assertEqual(snaps[0]["body"]["content_type"], "image/jpeg")

            await ms.close_all()
            self.assertIsNone(upstream.last_video_frame)
            self.assertIsNone(upstream.audio_drain_task)

        asyncio.run(run())

    def test_local_only_session_uses_empty_ice_and_host_only_sdp(self):
        raw_sdp = (
            "v=0\r\n"
            "m=video 9 UDP/TLS/RTP/SAVPF 96\r\n"
            "a=candidate:1 1 udp 2122260223 192.168.1.50 51000 typ host\r\n"
            "a=candidate:2 1 udp 1686052607 198.51.100.10 51001 typ srflx raddr 192.168.1.50 rport 51000\r\n"
            "a=candidate:3 1 udp 41885439 203.0.113.5 3478 typ relay raddr 198.51.100.10 rport 51001\r\n"
        )
        filtered = streamer._filter_host_candidates_only(raw_sdp)
        self.assertIn("typ host", filtered)
        self.assertNotIn("typ srflx", filtered)
        self.assertNotIn("typ relay", filtered)

        seen_ice: list[list[dict]] = []
        seen_offers: list[str] = []

        class HostRelayPC(FakePeerConnection):
            def __init__(self, ice_servers):
                super().__init__(ice_servers)
                seen_ice.append(list(ice_servers))

            async def setRemoteDescription(self, desc):
                seen_offers.append(desc.sdp)
                await super().setRemoteDescription(desc)

            async def createAnswer(self):
                return FakeSDP(raw_sdp, "answer")

        sessions_payload = {
            "sessions": [
                {
                    "id": "sess-local",
                    "child_id": CHILD,
                    "state": "requested",
                    "offer_sdp": raw_sdp,
                    "local_only": True,
                    "ice_servers": [],
                },
                {
                    "id": "sess-always",
                    "child_id": CHILD,
                    "state": "requested",
                    "offer_sdp": raw_sdp,
                    "local_only": False,
                    "ice_servers": [{"urls": ["turn:turn.example:3478"]}],
                },
            ],
            "ice_servers": [{"urls": ["turn:turn.example:3478"]}],
        }
        http = RouterHttp(lambda m, p, b, h: Resp(200, sessions_payload) if p.endswith("/monitors:sessions") else Resp(200, {}))
        backend = FakeNanitBackend()
        n = nanit.Nanit(rest=backend)
        ms = streamer.MonitorStreamer(
            n,
            make_client(http),
            {BABY.uid: CHILD},
            state={},
            pc_factory=HostRelayPC,
            player_factory=lambda u, **kw: FakePlayer(u, **kw),
            relay_factory=FakeRelay,
            sdp_factory=FakeSDP,
            idle_stop_grace=0.0,
        )
        ms.set_babies([BABY])

        async def run():
            await ms.reconcile_sessions()
            answers = {c["body"]["session_id"]: c["body"]["answer_sdp"] for c in http.calls_for("/monitors:answer")}
            self.assertIn("sess-local", answers)
            self.assertIn("sess-always", answers)
            self.assertEqual(seen_ice[0], [])
            self.assertEqual(seen_ice[1], [{"urls": ["turn:turn.example:3478"]}])
            self.assertNotIn("typ relay", seen_offers[0])
            self.assertNotIn("typ srflx", seen_offers[0])
            self.assertIn("typ host", seen_offers[0])
            self.assertNotIn("typ relay", answers["sess-local"])
            self.assertIn("typ host", answers["sess-local"])
            self.assertIn("typ relay", answers["sess-always"])
            await ms.close_all()

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
