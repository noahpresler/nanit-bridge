"""Live monitor streaming (WebRTC), snapshots, and real-time room readings for Miara.

Works cleanly on both:
- A computer running `bridge.py watch` with `aiortc` + `av` installed (`webrtc_signaled`), and
- Serverless / Vercel or `NANIT_VIDEO=0` environments without `aiortc`/`av` (`snapshot_only`).
"""
from __future__ import annotations

import asyncio
import base64
import fractions
import io
import ipaddress
import os
import socket
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import nanit

try:
    from aiortc import (
        RTCConfiguration,
        RTCIceServer,
        RTCPeerConnection,
        RTCRtpSender,
        RTCSessionDescription,
    )
    from aiortc.codecs import h264 as _aiortc_h264
    from aiortc.codecs import vpx as _aiortc_vpx
    from aiortc.contrib.media import MediaPlayer, MediaRelay
    from aioice import ice as _aioice_ice
    import av  # noqa: F401

    HAS_WEBRTC = True
except ImportError:
    RTCConfiguration = None
    RTCIceServer = None
    RTCPeerConnection = None
    RTCRtpSender = None
    RTCSessionDescription = None
    _aiortc_h264 = None
    _aiortc_vpx = None
    _aioice_ice = None
    MediaPlayer = None
    MediaRelay = None
    av = None
    HAS_WEBRTC = False


H264_DEFAULT_BITRATE = 4_000_000
H264_MIN_BITRATE = 1_500_000
H264_MAX_BITRATE = 8_000_000
H264_KEYINT = 10
H264_MIN_KEYINT = 5
VP8_DEFAULT_BITRATE = 3_000_000
VP8_MIN_BITRATE = 1_000_000
VP8_MAX_BITRATE = 6_000_000


def _configure_high_quality_video() -> None:
    """Tune aiortc's video encoders for crisp 1080p nursery video (especially when pinch-zoomed).

    aiortc defaults to VP8 @ 500 kbps (and H.264 level 3.1 @ 1 Mbps) with a 30 fps rate-control
    timebase — which crushes Nanit's 10 fps 1080p stream down to ~166 kbps of blurry macroblocks.
    Raising bitrates and using H.264 level 4.1 (`veryfast`, `zerolatency`) preserves full 1080p
    detail with hardware decoding on iOS & Android.
    """
    if not HAS_WEBRTC or _aiortc_h264 is None or _aiortc_vpx is None:
        return

    _aiortc_h264.DEFAULT_BITRATE = H264_DEFAULT_BITRATE
    _aiortc_h264.MIN_BITRATE = H264_MIN_BITRATE
    _aiortc_h264.MAX_BITRATE = H264_MAX_BITRATE

    _aiortc_vpx.DEFAULT_BITRATE = VP8_DEFAULT_BITRATE
    _aiortc_vpx.MIN_BITRATE = VP8_MIN_BITRATE
    _aiortc_vpx.MAX_BITRATE = VP8_MAX_BITRATE

    encoder_cls = getattr(_aiortc_h264, "H264Encoder", None)
    if encoder_cls is not None and not getattr(encoder_cls, "_miara_1080p_patched", False):
        max_fps = getattr(_aiortc_h264, "MAX_FRAME_RATE", 30)

        def _encode_frame_1080p(self: Any, frame: Any, force_keyframe: bool):
            if self.codec and (
                frame.width != self.codec.width
                or frame.height != self.codec.height
                or abs(self.target_bitrate - self.codec.bit_rate) / self.codec.bit_rate > 0.1
            ):
                self.reset()

            count = getattr(self, "_miara_frames_encoded", 0)
            if force_keyframe or count < 3:
                frame.pict_type = av.video.frame.PictureType.I
            else:
                frame.pict_type = av.video.frame.PictureType.NONE
            self._miara_frames_encoded = count + 1

            if self.codec is None:
                self.codec = av.CodecContext.create("libx264", "w")
                self.codec.width = frame.width
                self.codec.height = frame.height
                self.codec.bit_rate = self.target_bitrate
                self.codec.pix_fmt = "yuv420p"
                self.codec.framerate = fractions.Fraction(max_fps, 1)
                self.codec.time_base = fractions.Fraction(1, max_fps)
                self.codec.gop_size = H264_KEYINT
                self.codec.options = {
                    "level": "41",
                    "preset": "veryfast",
                    "tune": "zerolatency",
                    "x264-params": f"keyint={H264_KEYINT}:min-keyint={H264_MIN_KEYINT}",
                }
                self.codec.profile = "Baseline"

            data_to_send = b""
            for package in self.codec.encode(frame):
                data_to_send += bytes(package)

            if data_to_send:
                yield from self._split_bitstream(data_to_send)

        orig_reset = encoder_cls.reset

        def _reset_1080p(self: Any) -> None:
            orig_reset(self)
            self._miara_frames_encoded = 0

        encoder_cls._encode_frame = _encode_frame_1080p
        encoder_cls.reset = _reset_1080p
        encoder_cls._miara_1080p_patched = True


_configure_high_quality_video()

AIOICE_CANDIDATE_TIMEOUT = 1.2
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_IPV4_LINK_LOCAL_NET = ipaddress.ip_network("169.254.0.0/16")
_IPV6_ULA_NET = ipaddress.ip_network("fc00::/7")
_IPV6_LINK_LOCAL_NET = ipaddress.ip_network("fe80::/10")


def _filter_ice_addresses(addresses: list[str], *, include_cgnat: bool = False) -> list[str]:
    """Drop VPN/CGNAT (Tailscale 100.64/10) and ULA/link-local addresses when a normal LAN/WAN IPv4 exists.

    aioice runs STUN on every IPv4 host interface and waits up to `timeout` (default 5.0 s)
    for all of them to finish. A Tailscale CGNAT interface silently drops internet STUN packets,
    adding a fixed 5.0 s stall to every single WebRTC answer.
    When `include_cgnat=True` (host-only sessions with no STUN server), Tailscale CGNAT
    addresses are kept so remote Tailscale peers can connect directly over UDP.
    """
    if not addresses:
        return addresses
    preferred: list[str] = []
    has_usable_ipv4 = False
    for raw in addresses:
        try:
            addr = ipaddress.ip_address(raw.split("%", 1)[0])
        except ValueError:
            continue
        if addr.version == 4:
            if addr.is_loopback or addr in _IPV4_LINK_LOCAL_NET:
                continue
            if addr in _CGNAT_NET and not include_cgnat:
                continue
            has_usable_ipv4 = True
            preferred.append(raw)
        else:
            if addr.is_loopback or addr in _IPV6_ULA_NET or addr in _IPV6_LINK_LOCAL_NET:
                continue
            preferred.append(raw)
    return preferred if has_usable_ipv4 else addresses


def _configure_fast_ice() -> None:
    """Eliminate aioice's 5-second STUN hang on VPN/Tailscale interfaces and cap candidate gather timeout."""
    if not HAS_WEBRTC or _aioice_ice is None:
        return
    conn_cls = getattr(_aioice_ice, "Connection", None)
    if conn_cls is None or getattr(conn_cls, "_miara_fast_ice_patched", False):
        return
    orig_get_candidates = conn_cls.get_component_candidates

    async def _fast_get_component_candidates(
        self: Any, component: int, addresses: list[str], timeout: float = 5
    ):
        has_stun = bool(getattr(self, "stun_server", None))
        filtered = _filter_ice_addresses(list(addresses), include_cgnat=not has_stun)
        capped_timeout = min(float(timeout), AIOICE_CANDIDATE_TIMEOUT)
        return await orig_get_candidates(self, component, filtered, timeout=capped_timeout)

    conn_cls.get_component_candidates = _fast_get_component_candidates
    conn_cls._miara_fast_ice_patched = True


_configure_fast_ice()


def _prefer_h264_codecs(pc: Any) -> None:
    """Prefer H.264 before VP8 on video transceivers so phones use hardware 1080p decoding.

    Must be called after `pc.addTrack(video)` and before `pc.setRemoteDescription(offer)`.
    Keeps VP8 and RTX codecs as fallbacks.
    """
    if RTCRtpSender is None or not hasattr(pc, "getTransceivers"):
        return
    try:
        caps = RTCRtpSender.getCapabilities("video")
        codecs = list(getattr(caps, "codecs", None) or [])
        if not codecs:
            return
        h264_codecs = [c for c in codecs if getattr(c, "mimeType", "").lower() == "video/h264"]
        if not h264_codecs:
            return
        preferred = h264_codecs + [c for c in codecs if getattr(c, "mimeType", "").lower() != "video/h264"]
        for transceiver in pc.getTransceivers():
            if getattr(transceiver, "kind", None) == "video" and hasattr(transceiver, "setCodecPreferences"):
                transceiver.setCodecPreferences(preferred)
    except Exception:
        pass


def _request_pc_keyframes(pc: Any) -> None:
    """Request an immediate IDR keyframe on every video RTP sender of a peer connection."""
    get_senders = getattr(pc, "getSenders", None)
    if not callable(get_senders):
        return
    try:
        senders = get_senders() or []
    except Exception:
        return
    for sender in senders:
        kind = getattr(sender, "kind", None) or getattr(getattr(sender, "track", None), "kind", None)
        if kind != "video":
            continue
        send_kf = getattr(sender, "_send_keyframe", None)
        if callable(send_kf):
            try:
                send_kf()
            except Exception:
                pass


def _subscribe_unbuffered(relay: Any, track: Any) -> Any:
    """Subscribe to a MediaRelay track without frame buffering (with fallback for simple test fakes)."""
    try:
        return relay.subscribe(track, buffered=False)
    except TypeError:
        return relay.subscribe(track)


def _encode_frame_jpeg(frame: Any) -> bytes | None:
    """Encode a decoded `av.VideoFrame` into a crisp JPEG snapshot (capped at 1280px wide)."""
    if av is None or frame is None:
        return None
    try:
        w, h = frame.width or 1280, frame.height or 720
        if w > 1280:
            h = max(2, int(round(h * (1280 / w))) & ~1)
            w = 1280
        scaled = frame.reformat(width=w, height=h, format="yuvj420p")
        buf = io.BytesIO()
        out = av.open(buf, mode="w", format="image2pipe")
        stream = out.add_stream("mjpeg", rate=1)
        stream.width = w
        stream.height = h
        stream.pix_fmt = "yuvj420p"
        for pkt in stream.encode(scaled):
            out.mux(pkt)
        for pkt in stream.encode(None):
            out.mux(pkt)
        out.close()
        data = buf.getvalue()
        return data if data.startswith(b"\xff\xd8\xff") else None
    except Exception:
        return None


def _default_frame_grabber(rtmps_url: str) -> bytes | None:
    """Decode one keyframe from an RTMPS FLV stream and encode it as a crisp JPEG snapshot."""
    if av is None:
        return None
    container = av.open(rtmps_url, format="flv", options=PLAYER_OPTIONS, timeout=10)
    try:
        for frame in container.decode(video=0):
            return _encode_frame_jpeg(frame)
    except Exception:
        return None
    finally:
        try:
            container.close()
        except Exception:
            pass
    return None


SNAPSHOT_EVERY = timedelta(minutes=5)
RECONCILE_INTERVAL = 10.0
KEEPALIVE_INTERVAL = 25.0
STREAM_READINGS_INTERVAL = 60.0
ICE_GATHER_TIMEOUT = 0.75
ICE_FIRST_CANDIDATE_GRACE = 0.20
ICE_POLL_INTERVAL = 0.02
PLAYER_OPEN_TIMEOUT = 15.0
LOCAL_PLAYER_OPEN_TIMEOUT = 4.0
LOCAL_RTMP_LISTEN_DELAY = 0.08
LOCAL_RTMP_COOLDOWN = 600.0
IDLE_STOP_GRACE = 600.0
UPSTREAM_STALE_FRAME_SECONDS = 4.0
PC_DISCONNECT_GRACE = 5.0

PLAYER_OPTIONS: dict[str, str] = {
    "rtmp_live": "live",
    "fflags": "nobuffer",
    "flags": "low_delay",
    "probesize": "131072",
    "analyzeduration": "200000",
}

ACTIVE_SERVER_STATES = frozenset({"requested", "answered", "active", "connected", "connecting"})
TERMINAL_PC_STATES = frozenset({"failed", "closed"})


def video_enabled() -> bool:
    """Whether live WebRTC video streaming is available and enabled in this environment."""
    if os.environ.get("NANIT_VIDEO", "1") == "0":
        return False
    if os.environ.get("VERCEL"):
        return False
    return HAS_WEBRTC


def _detect_lan_ip() -> str | None:
    """Detect the host's LAN IPv4 address for direct camera -> bridge RTMP push.

    Respects `NANIT_LOCAL_RTMP_IP` override; returns `None` when disabled via
    `NANIT_LOCAL_RTMP=0` or `VERCEL`, or when no routable LAN address is available.
    """
    if os.environ.get("NANIT_LOCAL_RTMP", "1") == "0" or os.environ.get("VERCEL"):
        return None
    override = os.environ.get("NANIT_LOCAL_RTMP_IP", "").strip()
    if override:
        return override
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()
    if not ip or ip.startswith("127.") or ip == "0.0.0.0":
        return None
    return ip


def _pick_free_tcp_port() -> int:
    """Return `NANIT_LOCAL_RTMP_PORT` if configured, else an available ephemeral TCP port on 0.0.0.0."""
    raw = os.environ.get("NANIT_LOCAL_RTMP_PORT", "").strip()
    if raw:
        try:
            port = int(raw)
            if 1 <= port <= 65535:
                return port
        except ValueError:
            pass
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("0.0.0.0", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def _sdp_candidate_types(sdp: str | None) -> set[str]:
    """Return ICE candidate types ('host', 'srflx', 'relay', ...) present in an SDP string."""
    if not sdp:
        return set()
    types: set[str] = set()
    for line in sdp.splitlines():
        if line.startswith("a=candidate:"):
            parts = line.split()
            for idx, tok in enumerate(parts):
                if tok == "typ" and idx + 1 < len(parts):
                    types.add(parts[idx + 1].lower())
                    break
    return types


def detect_image_content_type(data: bytes) -> str:
    """Return the MIME type for a still image snapshot based on magic bytes."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"GIF8"):
        return "image/gif"
    return "image/jpeg"


def is_monitors_unavailable(exc: Exception) -> tuple[bool, str]:
    """Detect whether a Miara error means /monitors isn't supported or lacks write:monitors scope."""
    msg = str(exc).lower()
    if any(tok in msg for tok in ("scope", "403", "write:monitors", "forbidden")):
        return True, "scope"
    if any(tok in msg for tok in ("not_found", "404")):
        return True, "not_found"
    return False, ""


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _iso_minute(now: datetime) -> str:
    return now.astimezone(timezone.utc).replace(second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ended_in_miara(state: dict, source_event_id: str | None) -> bool:
    """Someone ended this sleep in Miara (the bridge keeps their end; same rule as bridge.ended_in_miara)."""
    kept = (state.get("kept") or {}).get(source_event_id) if source_event_id else None
    return bool(kept) and "ended_at" in (kept.get("fields") or [])


def _iso(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stop_player(player: Any) -> None:
    """Stop MediaPlayer tracks and close underlying container safely."""
    if player is None:
        return
    for attr in ("video", "audio"):
        track = getattr(player, attr, None)
        if track is not None and hasattr(track, "stop"):
            try:
                track.stop()
            except Exception:
                pass
    close = getattr(player, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _filter_host_candidates_only(sdp: str) -> str:
    """Keep only `typ host` ICE candidate lines in an SDP payload (for local-only sessions)."""
    if not sdp:
        return sdp
    sep = "\r\n" if "\r\n" in sdp else "\n"
    out: list[str] = []
    for line in sdp.split(sep):
        if line.startswith("a=candidate:"):
            tokens = line.split()
            try:
                typ_idx = tokens.index("typ")
                is_host = typ_idx + 1 < len(tokens) and tokens[typ_idx + 1].lower() == "host"
            except ValueError:
                is_host = False
            if not is_host:
                continue
        out.append(line)
    return sep.join(out)


def _default_pc_factory(ice_servers: list[dict] | None) -> Any:
    if ice_servers is None:
        return RTCPeerConnection(configuration=RTCConfiguration())
    servers = []
    for entry in ice_servers:
        urls = entry.get("urls")
        if not urls:
            continue
        kw: dict[str, Any] = {"urls": urls}
        if entry.get("username"):
            kw["username"] = entry["username"]
        if entry.get("credential"):
            kw["credential"] = entry["credential"]
        servers.append(RTCIceServer(**kw))
    # Pass explicit [] when ice_servers is empty so aiortc disables default STUN
    # and keeps host-only LAN + Tailscale CGNAT candidates without STUN stalls.
    return RTCPeerConnection(configuration=RTCConfiguration(iceServers=servers))


def _default_player_factory(url: str, *, format: str, options: dict[str, str]) -> Any:  # noqa: A002
    player = MediaPlayer(url, format=format, options=options, timeout=8)
    player._throttle_playback = False
    return player


def _default_relay_factory() -> Any:
    return MediaRelay()


def _default_sdp_factory(sdp: str, type: str) -> Any:  # noqa: A002
    return RTCSessionDescription(sdp=sdp, type=type)


@dataclass
class _Upstream:
    baby: nanit.Baby
    child_id: str
    rtmps_url: str
    player: Any
    relay: Any
    sessions: dict[str, Any] = field(default_factory=dict)
    keepalive_task: asyncio.Task | None = None
    readings_task: asyncio.Task | None = None
    idle_since: float | None = None
    stop_task: asyncio.Task | None = None
    owns_push: bool = True
    is_local: bool = False
    opened_at: float = field(default_factory=time.monotonic)
    last_frame_at: float | None = None
    last_video_frame: Any = None
    drain_task: asyncio.Task | None = None
    drain_proxy: Any = None
    audio_drain_task: asyncio.Task | None = None
    audio_drain_proxy: Any = None


class MonitorStreamer:
    """Manages Miara monitor registration, snapshots, and per-baby WebRTC fan-out."""

    def __init__(
        self,
        nanit_client: nanit.Nanit,
        client: Any,
        children: dict[str, str],
        *,
        state: dict | None = None,
        snapshot_only: bool = False,
        out: Callable[[str], None] | None = None,
        pc_factory: Callable[[list[dict]], Any] | None = None,
        player_factory: Callable[..., Any] | None = None,
        relay_factory: Callable[[], Any] | None = None,
        sdp_factory: Callable[[str, str], Any] | None = None,
        ice_gather_timeout: float = ICE_GATHER_TIMEOUT,
        ice_first_candidate_grace: float = ICE_FIRST_CANDIDATE_GRACE,
        reconcile_interval: float = RECONCILE_INTERVAL,
        keepalive_interval: float = KEEPALIVE_INTERVAL,
        readings_interval: float = STREAM_READINGS_INTERVAL,
        idle_stop_grace: float = IDLE_STOP_GRACE,
        upstream_stale_after: float = UPSTREAM_STALE_FRAME_SECONDS,
        pc_disconnect_grace: float = PC_DISCONNECT_GRACE,
        snapshot_every: timedelta = SNAPSHOT_EVERY,
        player_in_thread: bool | None = None,
        frame_grabber: Callable[[str], bytes | None] | None = None,
        frame_encoder: Callable[[Any], bytes | None] | None = None,
        local_rtmp: bool | None = None,
        local_ip_resolver: Callable[[], str | None] | None = None,
        local_port_picker: Callable[[], int] | None = None,
        local_listen_delay: float = LOCAL_RTMP_LISTEN_DELAY,
        local_player_open_timeout: float = LOCAL_PLAYER_OPEN_TIMEOUT,
        local_rtmp_cooldown: float = LOCAL_RTMP_COOLDOWN,
        breathing_enabled: bool | None = None,
        breathing_auto_start: bool | None = None,
    ):
        self.nanit = nanit_client
        self.client = client
        self.children = dict(children or {})
        self.state = state if state is not None else {}
        self.snapshot_only = snapshot_only
        self.out = out or (lambda msg: print(msg, file=sys.stderr))

        self._has_custom_webrtc = (
            pc_factory is not None and player_factory is not None and relay_factory is not None
        )
        self._pc_factory = pc_factory or _default_pc_factory
        self._player_factory = player_factory or _default_player_factory
        self._relay_factory = relay_factory or _default_relay_factory
        self._sdp_factory = sdp_factory or _default_sdp_factory
        self._player_in_thread = (player_factory is None) if player_in_thread is None else player_in_thread
        self._frame_grabber = frame_grabber or _default_frame_grabber
        self._frame_encoder = frame_encoder or _encode_frame_jpeg

        self.ice_gather_timeout = ice_gather_timeout
        self.ice_first_candidate_grace = max(0.0, float(ice_first_candidate_grace))
        self.reconcile_interval = reconcile_interval
        self.keepalive_interval = keepalive_interval
        self.readings_interval = readings_interval
        self.idle_stop_grace = max(0.0, float(idle_stop_grace))
        self.upstream_stale_after = max(0.0, float(upstream_stale_after))
        self.pc_disconnect_grace = max(0.0, float(pc_disconnect_grace))
        self.snapshot_every = snapshot_every

        self._local_rtmp_override = local_rtmp
        self._local_ip_resolver = local_ip_resolver or _detect_lan_ip
        self._local_port_picker = local_port_picker or _pick_free_tcp_port
        self.local_listen_delay = max(0.0, float(local_listen_delay))
        self.local_player_open_timeout = max(0.05, float(local_player_open_timeout))
        self.local_rtmp_cooldown = max(0.0, float(local_rtmp_cooldown))
        self._local_rtmp_failed_until: float = 0.0

        self.disabled = False
        self.disabled_reason: str | None = None
        self._hint_logged = False
        self._registered = False

        self._babies: dict[str, nanit.Baby] = {}
        self._babies_by_child: dict[str, nanit.Baby] = {}
        self._sleeping_babies: set[str] = set()
        self._last_snapshot_at: dict[str, datetime] = {}
        self._last_night_vision: dict[str, bool | None] = {}
        self._crib_state: dict[str, str | None] = {}
        self._crib_activity_at: dict[str, datetime | None] = {}
        self._crib_removed_at: dict[str, datetime | None] = {}
        self._last_sent_crib: dict[str, tuple[str | None, str | None]] = {}
        self._crib_fields_supported: bool = True
        self._last_motion_push_mono: dict[str, float] = {}
        self._motion_push_debounce: float = 30.0
        self.motion_push_debounce: float = 30.0
        self.removal_motion_grace: timedelta = timedelta(seconds=60)

        self._breathing_enabled_override = breathing_enabled
        self._breathing_auto_start_override = breathing_auto_start
        self._breathing_fields_supported: bool = True
        self._breathing_state: dict[str, str] = {}
        self._breathing_bpm: dict[str, int | None] = {}
        self._breathing_started_at: dict[str, datetime | None] = {}
        self._breathing_updated_at: dict[str, datetime | None] = {}
        self._last_breathing_push_mono: dict[str, float] = {}
        self._last_breathing_reading_bucket: dict[str, int] = {}
        self._breathing_locks: dict[str, asyncio.Lock] = {}
        self._breathing_sweeping: set[str] = set()
        self._handled_breathing_cmds: dict[str, tuple[str, str]] = {}
        self.breathing_push_debounce: float = 15.0

        self._upstreams: dict[str, _Upstream] = {}
        self._session_to_baby: dict[str, str] = {}
        self._local_session_ids: set[str] = set()
        self._in_flight_sessions: dict[str, str] = {}
        self._handled_sessions: set[str] = set()
        self._baby_locks: dict[str, asyncio.Lock] = {}
        self._streaming_event = asyncio.Event()
        self._local_listeners: list[Callable[[dict[str, Any]], None]] = []
        self._last_motion_at: dict[str, datetime] = {}
        self._last_sound_at: dict[str, datetime] = {}
        self._last_room_values: dict[str, tuple[float | None, float | None]] = {}

        set_motion_cb = getattr(self.nanit, "set_motion_callback", None)
        if callable(set_motion_cb):
            set_motion_cb(self._on_camera_motion)
        set_sound_cb = getattr(self.nanit, "set_sound_callback", None)
        if callable(set_sound_cb):
            set_sound_cb(self._on_camera_sound)
        set_sting_cb = getattr(self.nanit, "set_sting_callback", None)
        if callable(set_sting_cb):
            set_sting_cb(self._on_camera_sting)

    @property
    def breathing_enabled(self) -> bool:
        if self._breathing_enabled_override is not None:
            return bool(self._breathing_enabled_override)
        return os.environ.get("NANIT_BREATHING", "0") == "1"

    @property
    def breathing_auto_start(self) -> bool:
        if not self.breathing_enabled:
            return False
        if self._breathing_auto_start_override is not None:
            return bool(self._breathing_auto_start_override)
        return os.environ.get("NANIT_BREATHING_AUTO_START", "0") == "1"

    @property
    def video_capable(self) -> bool:
        if self.snapshot_only:
            return False
        if os.environ.get("NANIT_VIDEO", "1") == "0":
            return False
        if os.environ.get("VERCEL"):
            return False
        return self._has_custom_webrtc or HAS_WEBRTC

    @property
    def has_active_streams(self) -> bool:
        return bool(self._upstreams)

    @property
    def active_session_ids(self) -> set[str]:
        return set(self._session_to_baby.keys())

    @property
    def sleeping_babies(self) -> set[str]:
        return set(self._sleeping_babies)

    @property
    def local_rtmp_enabled(self) -> bool:
        if os.environ.get("NANIT_LOCAL_RTMP", "1") == "0" or os.environ.get("VERCEL"):
            return False
        if self._local_rtmp_override is not None:
            return bool(self._local_rtmp_override)
        return not self._has_custom_webrtc

    def _can_try_local_rtmp(self) -> bool:
        if not self.local_rtmp_enabled:
            return False
        return time.monotonic() >= self._local_rtmp_failed_until

    def set_sleeping_babies(self, baby_uids: set[str]) -> None:
        """Track which babies currently have an open sleep so warm upstreams stay alive while asleep."""
        new_sleeping = {uid for uid in (baby_uids or ()) if uid}
        woke_up = self._sleeping_babies - new_sleeping
        self._sleeping_babies = new_sleeping

        for baby_uid in new_sleeping:
            upstream = self._upstreams.get(baby_uid)
            if upstream is not None and upstream.stop_task is not None and not upstream.stop_task.done():
                upstream.stop_task.cancel()
                upstream.stop_task = None

        for baby_uid in woke_up:
            upstream = self._upstreams.get(baby_uid)
            if upstream is not None and not upstream.sessions and not self._has_in_flight_for(baby_uid):
                upstream.idle_since = time.monotonic()
                if upstream.stop_task is None or upstream.stop_task.done():
                    try:
                        loop = asyncio.get_running_loop()
                    except RuntimeError:
                        loop = None
                    if loop is not None:
                        upstream.stop_task = loop.create_task(
                            self._delayed_stop_upstream(baby_uid, upstream)
                        )

    def _has_in_flight_for(self, baby_uid: str) -> bool:
        return baby_uid in self._in_flight_sessions.values()

    def _lock_for(self, baby_uid: str) -> asyncio.Lock:
        lock = self._baby_locks.get(baby_uid)
        if lock is None:
            lock = asyncio.Lock()
            self._baby_locks[baby_uid] = lock
        return lock

    def _mapped_pairs(self) -> list[tuple[nanit.Baby, str]]:
        pairs: list[tuple[nanit.Baby, str]] = []
        for baby in self._babies.values():
            child_id = self.children.get(baby.uid) or self.children.get("*")
            if child_id:
                pairs.append((baby, child_id))
        return pairs

    def set_babies(self, babies: list[nanit.Baby]) -> None:
        self._babies = {b.uid: b for b in babies if b.uid}
        self._babies_by_child = {}
        for baby, child_id in self._mapped_pairs():
            self._babies_by_child[child_id] = baby

    async def warm_cameras(self) -> int:
        """Pre-connect camera control WebSockets for mapped babies so first live stream connects fast."""
        if not self.video_capable:
            return 0
        pairs = self._mapped_pairs()
        if not pairs:
            return 0
        results = await asyncio.gather(
            *(self.nanit.warm_camera(baby) for baby, _ in pairs),
            return_exceptions=True,
        )
        return sum(1 for r in results if r is True)

    def _handle_monitor_error(self, exc: Exception, action: str) -> bool:
        """Handle Miara /monitors* errors. Returns True if monitors were permanently disabled for this run."""
        unavailable, reason = is_monitors_unavailable(exc)
        if unavailable:
            self.disabled = True
            self.disabled_reason = reason
            if not self._hint_logged:
                self._hint_logged = True
                if reason == "scope":
                    self.out(
                        "Live monitor disabled: Miara token doesn't have write:monitors scope. "
                        "Run ./install.sh to reconnect for live video & snapshots. "
                        "Sleep and room syncing continue normally."
                    )
                else:
                    self.out(
                        "Live monitor disabled: this Miara server doesn't support /monitors yet. "
                        "Sleep and room syncing continue normally."
                    )
            return True
        self.out(f"Monitor {action} failed: {exc}")
        return False

    def _monitor_label(self, baby: nanit.Baby, total: int) -> str:
        override = os.environ.get("NANIT_MONITOR_LABEL", "").strip()
        if override:
            return override
        if total > 1 and baby.name:
            return baby.name.strip()
        return "Nursery"

    # -- registration, crib presence & snapshots ---------------------------------------------

    def _is_unknown_crib_field_error(self, exc: Exception) -> bool:
        msg = str(exc).lower()
        return "unknown field" in msg and ("crib_state" in msg or "crib_activity_at" in msg)

    def _is_unknown_breathing_field_error(self, exc: Exception) -> bool:
        msg = str(exc).lower()
        return (
            ("unknown field" in msg and "breathing_" in msg)
            or ("capabilities" in msg and "breathing" in msg)
        )

    def _breathing_lock(self, baby_uid: str) -> asyncio.Lock:
        lock = self._breathing_locks.get(baby_uid)
        if lock is None:
            lock = asyncio.Lock()
            self._breathing_locks[baby_uid] = lock
        return lock

    def _on_camera_sting(self, baby_uid: str, st: nanit.StingStatus) -> None:
        """Handle real-time camera STING (breathing monitor) status pushes."""
        if not baby_uid or not self.breathing_enabled:
            return
        if baby_uid in self._breathing_sweeping and not st.active:
            return
        prev_state = self._breathing_state.get(baby_uid)
        new_state = st.state_name
        # Preserve explicit `not_in_view` while sweep finishes unless we locked on or explicitly stopped.
        self._breathing_state[baby_uid] = new_state
        self._breathing_bpm[baby_uid] = st.bpm if st.active else None
        if st.started_at is not None and st.active:
            self._breathing_started_at[baby_uid] = st.started_at
        elif new_state in ("off", "not_in_view"):
            self._breathing_started_at[baby_uid] = None
        self._breathing_updated_at[baby_uid] = st.updated_at or datetime.now(timezone.utc)

        if self.disabled or not self._registered or not self._breathing_fields_supported:
            return

        now_mono = time.monotonic()
        last_push = self._last_breathing_push_mono.get(baby_uid)
        state_changed = new_state != prev_state
        should_push_monitor = state_changed or last_push is None or (now_mono - last_push >= self.breathing_push_debounce)
        if should_push_monitor:
            self._last_breathing_push_mono[baby_uid] = now_mono
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                loop.create_task(self._push_monitor_presence(baby_uid))

        if st.active and st.bpm is not None and st.bpm > 0:
            at = st.updated_at or datetime.now(timezone.utc)
            bucket = int(at.timestamp()) // 60
            if self._last_breathing_reading_bucket.get(baby_uid) != bucket:
                self._last_breathing_reading_bucket[baby_uid] = bucket
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    loop = None
                if loop is not None:
                    loop.create_task(self._push_breathing_reading(baby_uid, st.bpm, at))

    async def _push_breathing_reading(self, baby_uid: str, bpm: int, at: datetime) -> None:
        if self.client is None:  # monitor-only: nothing to send to
            return
        child_id = self.children.get(baby_uid) or self.children.get("*")
        if not child_id:
            return
        bucket = int(at.timestamp()) // 60
        row = {
            "source_event_id": f"nanit:{baby_uid}:breathing:{bucket}",
            "child_id": child_id,
            "metric": "breathing_rate",
            "recorded_at": _iso(at),
            "value": float(bpm),
            "unit": "breaths/min",
        }
        try:
            key = f"nanit-breathing-{child_id}-{bucket}"
            await asyncio.to_thread(self.client.request, "POST", "/readings", {"readings": [row]}, key)
        except Exception:
            pass

    async def start_breathing(self, baby: nanit.Baby, *, auto: bool = False) -> str:
        """Start Nanit's breathing monitor for `baby` and push status updates to Miara."""
        if not self.breathing_enabled:
            return "off"
        async with self._breathing_lock(baby.uid):
            if self._breathing_state.get(baby.uid) == "monitoring":
                return "monitoring"
            self._breathing_sweeping.add(baby.uid)
            try:
                self._breathing_state[baby.uid] = "searching"
                self._breathing_bpm[baby.uid] = None
                self._breathing_updated_at[baby.uid] = datetime.now(timezone.utc)
                await self._push_monitor_presence(baby.uid)
                st = await self.nanit.start_sting(baby)
            finally:
                self._breathing_sweeping.discard(baby.uid)
            now = datetime.now(timezone.utc)
            if st is not None and st.active:
                self._breathing_state[baby.uid] = "monitoring"
                self._breathing_bpm[baby.uid] = st.bpm
                self._breathing_started_at[baby.uid] = st.started_at or now
                self._breathing_updated_at[baby.uid] = st.updated_at or now
                self.out(f"Breathing monitor locked on (point={st.point}, bpm={st.bpm}).")
                await self._push_monitor_presence(baby.uid)
                return "monitoring"
            # Not in view (or init failed): camera already exited cleanly with zero false alarms.
            self._breathing_state[baby.uid] = "not_in_view"
            self._breathing_bpm[baby.uid] = None
            self._breathing_started_at[baby.uid] = None
            self._breathing_updated_at[baby.uid] = now
            self.out("Breathing Wear not in view after crib sweep.")
            await self._push_monitor_presence(baby.uid)
            return "not_in_view"

    async def stop_breathing(self, baby: nanit.Baby) -> bool:
        """Stop Nanit's breathing monitor for `baby` and report `off` to Miara."""
        if not self.breathing_enabled:
            return False
        async with self._breathing_lock(baby.uid):
            ok = await self.nanit.stop_sting(baby)
            self._breathing_state[baby.uid] = "off"
            self._breathing_bpm[baby.uid] = None
            self._breathing_started_at[baby.uid] = None
            self._breathing_updated_at[baby.uid] = datetime.now(timezone.utc)
            await self._push_monitor_presence(baby.uid)
            return ok

    async def refresh_breathing_status(self) -> None:
        """Poll `GET_STING_STATUS` for mapped babies when breathing is enabled."""
        if not self.breathing_enabled or self.disabled:
            return
        for baby, _child_id in self._mapped_pairs():
            try:
                st = await self.nanit.get_sting_status(baby)
            except Exception:
                st = None
            if st is not None:
                if st.init_failed and self._breathing_state.get(baby.uid) != "not_in_view":
                    st = nanit.StingStatus(code=nanit.STING_STATE_STOPPED)
                self._on_camera_sting(baby.uid, st)

    def _apply_crib_presence_local(
        self,
        baby_uid: str,
        crib_state: str | None,
        feed_activity_at: datetime | None,
        removed_at: datetime | None,
    ) -> None:
        """Merge feed-derived crib presence with any newer real-time WebSocket motion timestamp."""
        self._crib_state[baby_uid] = crib_state
        self._crib_removed_at[baby_uid] = removed_at
        best = feed_activity_at
        prev_ws = self._crib_activity_at.get(baby_uid)
        if prev_ws is not None:
            if removed_at is None or prev_ws > removed_at + self.removal_motion_grace:
                if best is None or prev_ws > best:
                    best = prev_ws
        self._crib_activity_at[baby_uid] = best

    def set_crib_presence(
        self,
        presence_by_baby: dict[str, tuple[str | None, datetime | None, datetime | None]],
    ) -> None:
        """Update in-memory crib presence before `register_all()`."""
        for baby_uid, (crib_state, activity_at, removed_at) in presence_by_baby.items():
            self._apply_crib_presence_local(baby_uid, crib_state, activity_at, removed_at)

    def add_local_listener(self, listener: Callable[[dict[str, Any]], None]) -> None:
        if listener not in self._local_listeners:
            self._local_listeners.append(listener)

    def remove_local_listener(self, listener: Callable[[dict[str, Any]], None]) -> None:
        if listener in self._local_listeners:
            self._local_listeners.remove(listener)

    def emit_local_event(self, payload: dict[str, Any]) -> None:
        for listener in list(self._local_listeners):
            try:
                listener(payload)
            except Exception:
                pass

    def record_room_reading(self, baby_uid: str, celsius: float | None, humidity: float | None) -> None:
        if celsius is None and humidity is None:
            return
        prev_c, prev_h = self._last_room_values.get(baby_uid, (None, None))
        self._last_room_values[baby_uid] = (
            round(float(celsius), 1) if celsius is not None else prev_c,
            round(float(humidity)) if humidity is not None else prev_h,
        )

    def _on_camera_sound(self, baby_uid: str, at: datetime) -> None:
        """Handle real-time camera sound_alert from the open WebSocket and notify local viewers."""
        if not baby_uid:
            return
        self._last_sound_at[baby_uid] = at
        self.emit_local_event({"type": "sound", "baby_uid": baby_uid, "at": _iso(at)})

    def _on_camera_motion(self, baby_uid: str, at: datetime) -> None:
        """Handle real-time camera motion_alert from the open WebSocket and push debounced updates."""
        if not baby_uid:
            return
        self._last_motion_at[baby_uid] = at
        self.emit_local_event({"type": "motion", "baby_uid": baby_uid, "at": _iso(at)})
        removed_at = self._crib_removed_at.get(baby_uid)
        if removed_at is not None and at <= removed_at + self.removal_motion_grace:
            return
        prev = self._crib_activity_at.get(baby_uid)
        if prev is None or at > prev:
            self._crib_activity_at[baby_uid] = at
        if self.disabled or not self._registered or not self._crib_fields_supported:
            return
        now_mono = time.monotonic()
        last_push = self._last_motion_push_mono.get(baby_uid)
        if last_push is not None and now_mono - last_push < self.motion_push_debounce:
            return
        self._last_motion_push_mono[baby_uid] = now_mono
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(self._push_monitor_presence(baby_uid))

    async def _push_monitor_presence(self, baby_uid: str) -> None:
        baby = self._babies.get(baby_uid)
        if baby is None:
            return
        child_id = self.children.get(baby.uid) or self.children.get("*")
        if not child_id:
            return
        pairs = self._mapped_pairs()
        await self._upsert_monitor(baby, child_id, total=len(pairs))

    async def sync_crib_presence(
        self,
        presence_by_baby: dict[str, tuple[str | None, datetime | None, datetime | None]],
        *,
        status: str = "online",
    ) -> int:
        """Update crib presence from a feed sync and push `POST /monitors` only for babies that changed."""
        prev_crib = dict(self._crib_state)
        self.set_crib_presence(presence_by_baby)
        if self.breathing_enabled:
            for baby_uid, (new_state, _act, _rem) in presence_by_baby.items():
                old_state = prev_crib.get(baby_uid)
                if new_state == "empty" and self._breathing_state.get(baby_uid) == "not_in_view":
                    self._breathing_state[baby_uid] = "off"
                    self._breathing_updated_at[baby_uid] = datetime.now(timezone.utc)
                elif (
                    self.breathing_auto_start
                    and new_state == "in_crib"
                    and old_state != "in_crib"
                    and self._breathing_state.get(baby_uid) not in ("monitoring", "searching")
                ):
                    baby = self._babies.get(baby_uid)
                    if baby is not None:
                        try:
                            asyncio.get_running_loop().create_task(self.start_breathing(baby, auto=True))
                        except RuntimeError:
                            pass
        if self.disabled:
            return 0
        pairs = self._mapped_pairs()
        if not pairs:
            return 0
        if not self._registered:
            return len(pairs) if await self.register_all(status=status) else 0
        if not self._crib_fields_supported:
            return 0
        pushed = 0
        for baby, child_id in pairs:
            if self.disabled:
                break
            cur_state = self._crib_state.get(baby.uid)
            cur_act = self._crib_activity_at.get(baby.uid)
            cur_act_iso = _iso(cur_act) if cur_act is not None else None
            if self._last_sent_crib.get(baby.uid) == (cur_state, cur_act_iso):
                continue
            if await self._upsert_monitor(baby, child_id, total=len(pairs), status=status):
                pushed += 1
        return pushed

    async def _upsert_monitor(
        self,
        baby: nanit.Baby,
        child_id: str,
        *,
        total: int,
        status: str = "online",
    ) -> bool:
        if self.client is None:
            return False
        use_video = self.video_capable
        capabilities = ["video", "audio", "snapshot"] if use_video else ["snapshot"]
        if self.breathing_enabled and self._breathing_fields_supported:
            capabilities.append("breathing")
        transport = "webrtc_signaled" if use_video else "snapshot_only"
        body: dict[str, Any] = {
            "child_id": child_id,
            "label": self._monitor_label(baby, total),
            "capabilities": capabilities,
            "transport": transport,
            "status": status,
        }
        nv = self.nanit.night_vision(baby)
        if nv is not None:
            body["night_vision"] = nv
            self._last_night_vision[baby.uid] = nv
        crib_state = self._crib_state.get(baby.uid)
        crib_act = self._crib_activity_at.get(baby.uid)
        crib_act_iso = _iso(crib_act) if crib_act is not None else None
        if self._crib_fields_supported and (crib_state is not None or crib_act_iso is not None):
            body["crib_state"] = crib_state
            body["crib_activity_at"] = crib_act_iso
        if self.breathing_enabled and self._breathing_fields_supported:
            body["breathing_state"] = self._breathing_state.get(baby.uid, "off")
            body["breathing_bpm"] = self._breathing_bpm.get(baby.uid)
            b_start = self._breathing_started_at.get(baby.uid)
            body["breathing_started_at"] = _iso(b_start) if b_start is not None else None
            b_upd = self._breathing_updated_at.get(baby.uid)
            body["breathing_updated_at"] = _iso(b_upd) if b_upd is not None else None
            body["breathing_auto_start"] = self.breathing_auto_start
        key = f"nanit-monitor-{child_id}-{uuid.uuid4().hex[:12]}"
        try:
            await asyncio.to_thread(self.client.request, "POST", "/monitors", body, key)
            if self._crib_fields_supported:
                self._last_sent_crib[baby.uid] = (crib_state, crib_act_iso)
            return True
        except Exception as exc:
            if self._breathing_fields_supported and self._is_unknown_breathing_field_error(exc):
                self._breathing_fields_supported = False
                body["capabilities"] = [c for c in body["capabilities"] if c != "breathing"]
                for k in ("breathing_state", "breathing_bpm", "breathing_started_at", "breathing_updated_at", "breathing_auto_start"):
                    body.pop(k, None)
                fallback_key = f"nanit-monitor-{child_id}-{uuid.uuid4().hex[:12]}"
                try:
                    await asyncio.to_thread(self.client.request, "POST", "/monitors", body, fallback_key)
                    return True
                except Exception as exc2:
                    self._handle_monitor_error(exc2, "registration")
                    return False
            if self._crib_fields_supported and self._is_unknown_crib_field_error(exc):
                # Older Miara server that doesn't know crib_state / crib_activity_at yet: fall back cleanly.
                self._crib_fields_supported = False
                body.pop("crib_state", None)
                body.pop("crib_activity_at", None)
                fallback_key = f"nanit-monitor-{child_id}-{uuid.uuid4().hex[:12]}"
                try:
                    await asyncio.to_thread(self.client.request, "POST", "/monitors", body, fallback_key)
                    return True
                except Exception as exc2:
                    self._handle_monitor_error(exc2, "registration")
                    return False
            self._handle_monitor_error(exc, "registration")
            return False

    async def register_all(self, *, status: str = "online") -> bool:
        """Register each mapped baby's monitor with Miara (`POST /monitors`)."""
        if self.disabled:
            return False
        pairs = self._mapped_pairs()
        if not pairs:
            return False
        ok = False
        for baby, child_id in pairs:
            if self.disabled:
                return False
            if await self._upsert_monitor(baby, child_id, total=len(pairs), status=status):
                ok = True
        if ok:
            self._registered = True
        return ok

    async def upload_snapshot(
        self,
        baby: nanit.Baby,
        child_id: str,
        *,
        force: bool = False,
        now: datetime | None = None,
    ) -> bool:
        """Fetch a still snapshot from Nanit and upload via `POST /monitors:snapshot`."""
        if self.disabled or self.client is None:
            return False
        now = now or datetime.now(timezone.utc)
        last = self._last_snapshot_at.get(baby.uid) or _parse_iso(self.state.get("snapshot_at", {}).get(baby.uid))
        if not force and last is not None and now - last < self.snapshot_every:
            return False
        data = await self.nanit.snapshot(baby)
        if not data and self.video_capable:
            data = await self._capture_stream_snapshot(baby)
        if not data:
            return False
        body = {
            "child_id": child_id,
            "content_type": detect_image_content_type(data),
            "data_base64": base64.b64encode(data).decode("ascii"),
        }
        key = f"nanit-snapshot-{child_id}-{uuid.uuid4().hex[:12]}"
        try:
            await asyncio.to_thread(self.client.request, "POST", "/monitors:snapshot", body, key)
        except Exception as exc:
            self._handle_monitor_error(exc, "snapshot upload")
            return False
        self._last_snapshot_at[baby.uid] = now
        self.state.setdefault("snapshot_at", {})[baby.uid] = _iso(now)
        return True

    async def _encode_upstream_frame(self, upstream: _Upstream) -> bytes | None:
        """Encode the latest decoded video frame from an active upstream without opening a second stream."""
        frame = upstream.last_video_frame
        if frame is None:
            return None
        try:
            return await asyncio.to_thread(self._frame_encoder, frame)
        except Exception:
            return None

    async def _capture_stream_snapshot(self, baby: nanit.Baby) -> bytes | None:
        """Fallback when Nanit's REST /snapshot returns nothing: encode a live upstream frame or grab from RTMPS.

        Never contends with or stops an active or in-flight viewer stream.
        """
        if not baby.camera_uid:
            return None
        if self._has_in_flight_for(baby.uid):
            return None
        existing = self._upstreams.get(baby.uid)
        if existing is not None:
            encoded = await self._encode_upstream_frame(existing)
            if encoded:
                return encoded
            if existing.is_local:
                return None
            try:
                return await asyncio.to_thread(self._frame_grabber, existing.rtmps_url)
            except Exception:
                return None
        lock = self._lock_for(baby.uid)
        if lock.locked():
            return None
        async with lock:
            if self._has_in_flight_for(baby.uid):
                return None
            existing = self._upstreams.get(baby.uid)
            if existing is not None:
                encoded = await self._encode_upstream_frame(existing)
                if encoded:
                    return encoded
                if existing.is_local:
                    return None
                try:
                    return await asyncio.to_thread(self._frame_grabber, existing.rtmps_url)
                except Exception:
                    return None
            try:
                rtmps_url, status = await self.nanit.start_stream(baby)
            except Exception:
                return None
            if not rtmps_url or (status is not None and status not in (200, nanit.STREAM_LIMIT_STATUS)):
                return None
            owns_push = status != nanit.STREAM_LIMIT_STATUS
            try:
                return await asyncio.to_thread(self._frame_grabber, rtmps_url)
            except Exception:
                return None
            finally:
                if owns_push and baby.uid not in self._upstreams and not self._has_in_flight_for(baby.uid):
                    try:
                        await self.nanit.stop_stream(baby, rtmps_url=rtmps_url)
                    except Exception:
                        pass

    async def upload_snapshots(self, *, force: bool = False, now: datetime | None = None) -> int:
        """Upload snapshots for all mapped babies. Returns how many were uploaded."""
        if self.disabled:
            return 0
        now = now or datetime.now(timezone.utc)
        uploaded = 0
        for baby, child_id in self._mapped_pairs():
            if self.disabled:
                break
            if await self.upload_snapshot(baby, child_id, force=force, now=now):
                uploaded += 1
        return uploaded

    async def push_room_reading(
        self,
        baby: nanit.Baby,
        child_id: str,
        *,
        now: datetime | None = None,
    ) -> bool:
        """Read current temperature/humidity from Nanit and push to `/observations:batch`."""
        now = now or datetime.now(timezone.utc)
        celsius, humidity = await self.nanit.room(baby)
        self.record_room_reading(baby.uid, celsius, humidity)
        if self.client is None:
            return False
        readings: list[dict[str, Any]] = []
        minute = _iso_minute(now)
        if celsius is not None:
            readings.append({
                "metric": "room_temp_c",
                "child_id": child_id,
                "started_at": minute,
                "value": round(float(celsius), 1),
            })
        if humidity is not None:
            readings.append({
                "metric": "humidity",
                "child_id": child_id,
                "started_at": minute,
                "value": round(float(humidity)),
            })
        if not readings:
            return False
        key = f"nanit-room-{child_id}-{uuid.uuid4().hex[:12]}"
        try:
            await asyncio.to_thread(
                self.client.request, "POST", "/observations:batch", {"readings": readings}, key
            )
            self.state.setdefault("room_at", {})[baby.uid] = _iso(now)
        except Exception as exc:
            self.out(f"Monitor room reading failed: {exc}")
            return False

        # If night vision state changed since last registration, update monitor metadata.
        nv = self.nanit.night_vision(baby)
        if not self.disabled and nv is not None and nv != self._last_night_vision.get(baby.uid):
            self._last_night_vision[baby.uid] = nv
            await self.register_all()
        return True

    async def push_room_readings(self, *, now: datetime | None = None) -> int:
        """Push fresh room readings for all mapped babies."""
        now = now or datetime.now(timezone.utc)
        pushed = 0
        for baby, child_id in self._mapped_pairs():
            if await self.push_room_reading(baby, child_id, now=now):
                pushed += 1
        return pushed

    # -- WebRTC session lifecycle ------------------------------------------------------------

    async def _post_answer(
        self,
        session_id: str,
        state: str,
        *,
        answer_sdp: str | None = None,
        error_code: str | None = None,
    ) -> bool:
        if self.client is None:
            return False
        body: dict[str, Any] = {"session_id": session_id, "state": state}
        if answer_sdp is not None:
            body["answer_sdp"] = answer_sdp
        if error_code is not None:
            body["error_code"] = error_code
        key = f"nanit-answer-{session_id}-{state}"
        try:
            await asyncio.to_thread(self.client.request, "POST", "/monitors:answer", body, key)
            return True
        except Exception as exc:
            self._handle_monitor_error(exc, "answer")
            return False

    async def _wait_for_ice_gathering(self, pc: Any, done: asyncio.Event) -> None:
        if getattr(pc, "iceGatheringState", "complete") == "complete" or done.is_set():
            return

        def _candidate_types() -> set[str]:
            local_desc = getattr(pc, "localDescription", None)
            return _sdp_candidate_types(getattr(local_desc, "sdp", None))

        types = _candidate_types()
        if "host" in types and ("srflx" in types or "relay" in types):
            return

        deadline = time.monotonic() + self.ice_gather_timeout
        host_seen_at: float | None = time.monotonic() if "host" in types else None

        while True:
            if getattr(pc, "iceGatheringState", "complete") == "complete" or done.is_set():
                return
            types = _candidate_types()
            if "host" in types and ("srflx" in types or "relay" in types):
                return
            now = time.monotonic()
            if "host" in types:
                if host_seen_at is None:
                    host_seen_at = now
                effective_deadline = min(deadline, host_seen_at + self.ice_first_candidate_grace)
            else:
                effective_deadline = deadline
            remaining = effective_deadline - now
            if remaining <= 0:
                return
            try:
                await asyncio.wait_for(done.wait(), timeout=min(remaining, ICE_POLL_INTERVAL))
                return
            except asyncio.TimeoutError:
                continue

    async def _invoke_player(self, url: str, options: dict[str, str]) -> Any:
        if self._player_in_thread:
            return await asyncio.to_thread(self._player_factory, url, format="flv", options=options)
        res = self._player_factory(url, format="flv", options=options)
        if asyncio.iscoroutine(res):
            return await res
        return res

    async def _open_player(self, rtmps_url: str) -> Any:
        return await asyncio.wait_for(
            self._invoke_player(rtmps_url, dict(PLAYER_OPTIONS)),
            timeout=PLAYER_OPEN_TIMEOUT,
        )

    def _note_local_rtmp_failure(self, why: str) -> None:
        """One line per failed attempt (at most one per cooldown), so a bridge stuck on the cloud says why."""
        minutes = self.local_rtmp_cooldown / 60
        self.out(f"Direct camera feed over home Wi-Fi didn't work: {why}. Using Nanit's cloud; next try in {minutes:g} min.")

    async def _try_open_local_rtmp(self, baby: nanit.Baby) -> tuple[str, Any] | None:
        """Try direct LAN RTMP push from camera to a local listener; return `(push_url, player)` or None."""
        if not self._can_try_local_rtmp():
            return None
        lan_ip = self._local_ip_resolver()
        if not lan_ip:
            return None
        try:
            port = self._local_port_picker()
        except OSError:
            self._local_rtmp_failed_until = time.monotonic() + self.local_rtmp_cooldown
            return None

        listen_url = f"rtmp://0.0.0.0:{port}/live/{baby.uid}"
        push_url = f"rtmp://{lan_ip}:{port}/live/{baby.uid}"
        timeout_opt = str(max(1, int(round(self.local_player_open_timeout))))
        local_options = {**PLAYER_OPTIONS, "listen": "1", "timeout": timeout_opt}

        def _cleanup_abandoned(task: asyncio.Task) -> None:
            if task.cancelled():
                return
            try:
                player = task.result()
            except Exception:
                return
            _stop_player(player)

        player_task = asyncio.create_task(self._invoke_player(listen_url, local_options))
        # Give FFmpeg listener a moment to bind TCP socket before telling the camera to push.
        await asyncio.sleep(self.local_listen_delay)

        if player_task.done():
            try:
                player_task.result()
            except Exception as exc:
                self._note_local_rtmp_failure(f"the listener on {lan_ip}:{port} didn't start ({exc})")
                self._local_rtmp_failed_until = time.monotonic() + self.local_rtmp_cooldown
                return None

        start_error: Exception | None = None
        try:
            url, status = await self.nanit.start_stream(baby, rtmps_url=push_url)
        except Exception as exc:
            url, status, start_error = None, None, exc

        if not url or (status is not None and status != 200):
            why = start_error or getattr(self.nanit, "last_stream_error", None)
            self._note_local_rtmp_failure(
                f"Nanit didn't start it (status {status}{f', {why}' if why else ''})"
            )
            player_task.add_done_callback(_cleanup_abandoned)
            if not player_task.done():
                player_task.cancel()
            self._local_rtmp_failed_until = time.monotonic() + self.local_rtmp_cooldown
            return None

        try:
            player = await asyncio.wait_for(player_task, timeout=self.local_player_open_timeout)
            if getattr(player, "video", None) is None and getattr(player, "audio", None) is None:
                _stop_player(player)
                raise RuntimeError("Local Nanit stream has no media tracks")
            return push_url, player
        except Exception as exc:
            self._note_local_rtmp_failure(
                f"the camera never connected to {lan_ip}:{port} within "
                f"{self.local_player_open_timeout:g}s ({type(exc).__name__})"
            )
            player_task.add_done_callback(_cleanup_abandoned)
            if not player_task.done():
                player_task.cancel()
            self._local_rtmp_failed_until = time.monotonic() + self.local_rtmp_cooldown
            try:
                await self.nanit.stop_stream(baby, rtmps_url=push_url)
            except Exception:
                pass
            return None

    async def _open_upstream(
        self, baby: nanit.Baby, child_id: str
    ) -> tuple[_Upstream | None, str | None, str | None]:
        """Open an upstream (local LAN RTMP with automatic cloud fallback). Caller holds baby lock."""
        rtmps_url: str | None = None
        player: Any = None
        owns_push = True
        is_local = False

        local_result = await self._try_open_local_rtmp(baby)
        if local_result is not None:
            rtmps_url, player = local_result
            owns_push = True
            is_local = True
        else:
            rtmps_url, status = await self.nanit.start_stream(baby)
            is_stream_limit = status == nanit.STREAM_LIMIT_STATUS
            if is_stream_limit and not rtmps_url:
                return None, "busy", "stream_limit"
            if not is_stream_limit and (not rtmps_url or (status is not None and status != 200)):
                if status in (404, 503):
                    return None, "offline", "camera_off"
                if not rtmps_url:
                    return None, "offline", "offline"
                return None, "failed", "failed"

            owns_push = not is_stream_limit
            try:
                player = await self._open_player(rtmps_url)
                if getattr(player, "video", None) is None and getattr(player, "audio", None) is None:
                    _stop_player(player)
                    raise RuntimeError("Nanit stream has no media tracks")
            except Exception as exc:
                self.out(f"Monitor couldn't open Nanit stream: {exc}")
                if owns_push:
                    await self.nanit.stop_stream(baby, rtmps_url=rtmps_url)
                if is_stream_limit:
                    return None, "busy", "stream_limit"
                return None, "failed", "failed"

        if hasattr(player, "_throttle_playback"):
            player._throttle_playback = False

        relay = self._relay_factory()
        upstream = _Upstream(
            baby=baby,
            child_id=child_id,
            rtmps_url=rtmps_url,
            player=player,
            relay=relay,
            owns_push=owns_push,
            is_local=is_local,
        )
        self._upstreams[baby.uid] = upstream
        self._streaming_event.set()
        upstream.keepalive_task = asyncio.create_task(self._keepalive_loop(baby.uid))
        upstream.readings_task = asyncio.create_task(self._readings_loop(baby.uid))
        video_track = getattr(player, "video", None)
        if video_track is not None and callable(getattr(video_track, "recv", None)):
            upstream.drain_task = asyncio.create_task(self._drain_upstream(baby.uid, upstream))
        audio_track = getattr(player, "audio", None)
        if audio_track is not None and callable(getattr(audio_track, "recv", None)):
            upstream.audio_drain_task = asyncio.create_task(self._drain_audio_upstream(upstream))
        return upstream, None, None

    def _is_upstream_stale(self, upstream: _Upstream) -> bool:
        """Return True if an active frame-drain upstream has died or stopped delivering frames."""
        if upstream.drain_task is None:
            return False
        if upstream.drain_task.done():
            return True
        now = time.monotonic()
        if upstream.last_frame_at is not None:
            return (now - upstream.last_frame_at) > self.upstream_stale_after
        return (now - upstream.opened_at) > self.upstream_stale_after

    async def _drain_upstream(self, baby_uid: str, upstream: _Upstream) -> None:
        """Continuously drain decoded video frames so FLV buffers stay fresh and dead upstreams self-heal."""
        video_track = getattr(upstream.player, "video", None)
        if video_track is None or not callable(getattr(video_track, "recv", None)):
            return
        proxy = _subscribe_unbuffered(upstream.relay, video_track)
        upstream.drain_proxy = proxy
        failed = False
        # With viewers attached, a feed that stops sending frames is as dead as one that ended:
        # their peer connections stay open on a black picture, so give up after the stale window.
        stall_after = self.upstream_stale_after if self.upstream_stale_after > 0 else None
        try:
            while True:
                try:
                    frame = await asyncio.wait_for(proxy.recv(), timeout=stall_after)
                except asyncio.TimeoutError:
                    if upstream.sessions:
                        raise
                    continue
                upstream.last_video_frame = frame
                upstream.last_frame_at = time.monotonic()
        except asyncio.CancelledError:
            return
        except Exception:
            upstream.last_frame_at = 0.0
            failed = True
        finally:
            stop = getattr(proxy, "stop", None)
            if callable(stop):
                try:
                    stop()
                except Exception:
                    pass
            if upstream.drain_proxy is proxy:
                upstream.drain_proxy = None

        if not failed:
            return
        async with self._lock_for(baby_uid):
            current = self._upstreams.get(baby_uid)
            if current is not upstream:
                return
            if current.sessions:
                self.out("Monitor feed from the camera stopped; dropping viewers so they reconnect.")
                await self._drop_sessions(upstream)
            await self._teardown_upstream(baby_uid, upstream)

    async def _drop_sessions(self, upstream: _Upstream) -> None:
        """Close every viewer on a dead upstream. Their clients see the peer close and open a new session."""
        for sid, pc in list(upstream.sessions.items()):
            upstream.sessions.pop(sid, None)
            self._session_to_baby.pop(sid, None)
            self._local_session_ids.discard(sid)
            try:
                await pc.close()
            except Exception:
                pass

    async def _drain_audio_upstream(self, upstream: _Upstream) -> None:
        """Drain decoded audio frames while an upstream is warm so `PlayerStreamTrack._queue` never grows unbounded."""
        audio_track = getattr(upstream.player, "audio", None)
        if audio_track is None or not callable(getattr(audio_track, "recv", None)):
            return
        proxy = _subscribe_unbuffered(upstream.relay, audio_track)
        upstream.audio_drain_proxy = proxy
        try:
            while True:
                await proxy.recv()
        except (asyncio.CancelledError, Exception):
            return
        finally:
            stop = getattr(proxy, "stop", None)
            if callable(stop):
                try:
                    stop()
                except Exception:
                    pass
            if upstream.audio_drain_proxy is proxy:
                upstream.audio_drain_proxy = None

    async def prewarm_upstreams(self, baby_uids: set[str] | None = None) -> int:
        """Ensure an upstream is open and warm for target babies without blocking callers or fighting active streams."""
        if not self.video_capable or self.disabled:
            return 0
        pairs = self._mapped_pairs()
        if baby_uids is not None:
            pairs = [(b, cid) for b, cid in pairs if b.uid in baby_uids]
        if not pairs:
            return 0

        async def _prewarm_one(baby: nanit.Baby, child_id: str) -> bool:
            if not baby.camera_uid or self._has_in_flight_for(baby.uid):
                return False
            lock = self._lock_for(baby.uid)
            if lock.locked():
                return False
            async with lock:
                if self._has_in_flight_for(baby.uid):
                    return False
                existing = self._upstreams.get(baby.uid)
                if existing is not None:
                    video_track = getattr(existing.player, "video", None)
                    if (
                        (video_track is not None and getattr(video_track, "readyState", "live") == "ended")
                        or self._is_upstream_stale(existing)
                    ):
                        await self._teardown_upstream(baby.uid, existing)
                    else:
                        if not existing.sessions and baby.uid not in self._sleeping_babies and self.idle_stop_grace > 0:
                            if existing.stop_task is not None and not existing.stop_task.done():
                                existing.stop_task.cancel()
                            existing.idle_since = time.monotonic()
                            existing.stop_task = asyncio.create_task(
                                self._delayed_stop_upstream(baby.uid, existing)
                            )
                        return True
                upstream, _, _ = await self._open_upstream(baby, child_id)
                if upstream is None:
                    return False
                upstream.idle_since = time.monotonic()
                if not upstream.sessions and baby.uid not in self._sleeping_babies and self.idle_stop_grace > 0:
                    upstream.stop_task = asyncio.create_task(
                        self._delayed_stop_upstream(baby.uid, upstream)
                    )
                return True

        results = await asyncio.gather(
            *(_prewarm_one(baby, child_id) for baby, child_id in pairs),
            return_exceptions=True,
        )
        return sum(1 for r in results if r is True)

    async def _keepalive_loop(self, baby_uid: str) -> None:
        try:
            while True:
                await asyncio.sleep(self.keepalive_interval)
                upstream = self._upstreams.get(baby_uid)
                if upstream is None:
                    return
                try:
                    # Best-effort keepalive: reconnect_on_failure=False avoids resetting the WS,
                    # and 403 STREAM_LIMIT_STATUS on an already-active push is expected & benign.
                    # Runs through idle_stop_grace too so Nanit keeps the warm RTMPS push alive.
                    # If another client originally owned the push and later left, a 200 here
                    # means we now own the push and should stop it on teardown.
                    _, status = await self.nanit.start_stream(
                        upstream.baby,
                        rtmps_url=upstream.rtmps_url,
                        reconnect_on_failure=False,
                    )
                    if status in (None, 200):
                        upstream.owns_push = True
                except Exception:
                    pass
        except asyncio.CancelledError:
            return

    async def _readings_loop(self, baby_uid: str) -> None:
        try:
            while True:
                await asyncio.sleep(self.readings_interval)
                upstream = self._upstreams.get(baby_uid)
                if upstream is None:
                    return
                if not upstream.sessions:
                    continue
                try:
                    await self.push_room_reading(upstream.baby, upstream.child_id)
                except Exception:
                    pass
        except asyncio.CancelledError:
            return

    async def _handle_requested_session(self, session: dict, ice_servers: list[dict]) -> None:
        sid = session.get("id")
        child_id = session.get("child_id")
        offer_sdp = session.get("offer_sdp")
        if not sid or not child_id or not offer_sdp:
            return
        if sid in self._session_to_baby or sid in self._in_flight_sessions or sid in self._handled_sessions:
            return
        baby = self._babies_by_child.get(child_id)
        if baby is None:
            return
        if not self.video_capable:
            self._handled_sessions.add(sid)
            await self._post_answer(sid, "offline", error_code="offline")
            return

        started_at = time.monotonic()
        self._in_flight_sessions[sid] = baby.uid
        try:
            async with self._lock_for(baby.uid):
                if sid in self._session_to_baby or sid in self._handled_sessions:
                    return

                upstream = self._upstreams.get(baby.uid)
                if upstream is not None:
                    upstream.idle_since = None
                    if upstream.stop_task is not None and not upstream.stop_task.done():
                        upstream.stop_task.cancel()
                        try:
                            await upstream.stop_task
                        except (asyncio.CancelledError, Exception):
                            pass
                    upstream.stop_task = None
                    video_track = getattr(upstream.player, "video", None)
                    if (
                        (video_track is not None and getattr(video_track, "readyState", "live") == "ended")
                        or self._is_upstream_stale(upstream)
                    ):
                        await self._teardown_upstream(baby.uid, upstream)
                        upstream = None

                was_warm = upstream is not None
                if upstream is None:
                    upstream, err_state, err_code = await self._open_upstream(baby, child_id)
                    if upstream is None:
                        self._handled_sessions.add(sid)
                        await self._post_answer(sid, err_state or "failed", error_code=err_code or "failed")
                        return

                local_only = bool(session.get("local_only"))
                per_session_ice = session.get("ice_servers")
                if local_only:
                    session_ice: list[dict] = []
                elif isinstance(per_session_ice, list):
                    session_ice = per_session_ice
                else:
                    session_ice = ice_servers

                pc = self._pc_factory(session_ice)
                upstream.sessions[sid] = pc
                self._session_to_baby[sid] = baby.uid

                ice_done = asyncio.Event()

                def _on_ice_gathering() -> None:
                    if getattr(pc, "iceGatheringState", None) == "complete":
                        ice_done.set()

                keyframe_triggered = False
                terminal_logged = False
                connected_logged = False
                disconnect_timer: asyncio.TimerHandle | None = None

                def _cancel_disconnect_timer() -> None:
                    nonlocal disconnect_timer
                    if disconnect_timer is not None:
                        disconnect_timer.cancel()
                        disconnect_timer = None

                def _on_disconnect_timeout() -> None:
                    nonlocal disconnect_timer
                    disconnect_timer = None
                    if sid not in self._session_to_baby:
                        return
                    conn_now = getattr(pc, "connectionState", None)
                    ice_now = getattr(pc, "iceConnectionState", None)
                    if conn_now == "connected" or ice_now in ("connected", "completed"):
                        return
                    self.out(f"Monitor WebRTC disconnect grace expired (conn={conn_now}, ice={ice_now})")
                    asyncio.ensure_future(self.close_session(sid))

                def _on_state_change() -> None:
                    nonlocal keyframe_triggered, terminal_logged, connected_logged, disconnect_timer
                    conn = getattr(pc, "connectionState", None)
                    ice = getattr(pc, "iceConnectionState", None)
                    if conn in TERMINAL_PC_STATES or ice in TERMINAL_PC_STATES:
                        _cancel_disconnect_timer()
                        if not terminal_logged and (conn == "failed" or ice == "failed"):
                            terminal_logged = True
                            self.out(f"Monitor WebRTC failed (conn={conn}, ice={ice})")
                        asyncio.ensure_future(self.close_session(sid))
                        return
                    if conn == "disconnected" or ice == "disconnected":
                        if self.pc_disconnect_grace <= 0:
                            asyncio.ensure_future(self.close_session(sid))
                            return
                        if disconnect_timer is None:
                            try:
                                disconnect_timer = asyncio.get_running_loop().call_later(
                                    self.pc_disconnect_grace, _on_disconnect_timeout
                                )
                            except RuntimeError:
                                asyncio.ensure_future(self.close_session(sid))
                        return
                    if conn == "connected" or ice in ("connected", "completed"):
                        recovered = disconnect_timer is not None
                        _cancel_disconnect_timer()
                        if not connected_logged:
                            connected_logged = True
                            self.out(f"Monitor WebRTC connected in {time.monotonic() - started_at:.2f}s")
                        if not keyframe_triggered or recovered:
                            keyframe_triggered = True
                            _request_pc_keyframes(pc)

                            def _followup_keyframe() -> None:
                                if getattr(pc, "connectionState", None) not in TERMINAL_PC_STATES:
                                    _request_pc_keyframes(pc)

                            try:
                                asyncio.get_running_loop().call_later(0.25, _followup_keyframe)
                            except RuntimeError:
                                pass

                if hasattr(pc, "on"):
                    pc.on("icegatheringstatechange", _on_ice_gathering)
                    pc.on("connectionstatechange", _on_state_change)
                    pc.on("iceconnectionstatechange", _on_state_change)

                try:
                    video_track = getattr(upstream.player, "video", None)
                    audio_track = getattr(upstream.player, "audio", None)
                    if video_track is not None:
                        pc.addTrack(_subscribe_unbuffered(upstream.relay, video_track))
                        _prefer_h264_codecs(pc)
                    if audio_track is not None:
                        pc.addTrack(_subscribe_unbuffered(upstream.relay, audio_track))

                    effective_offer_sdp = _filter_host_candidates_only(offer_sdp) if local_only else offer_sdp
                    offer = self._sdp_factory(effective_offer_sdp, "offer")
                    await pc.setRemoteDescription(offer)
                    answer = await pc.createAnswer()
                    await pc.setLocalDescription(answer)
                    await self._wait_for_ice_gathering(pc, ice_done)

                    local_desc = getattr(pc, "localDescription", None) or answer
                    answer_sdp = getattr(local_desc, "sdp", None)
                    if not answer_sdp:
                        raise RuntimeError("Missing local SDP answer")
                    if local_only:
                        answer_sdp = _filter_host_candidates_only(answer_sdp)

                    self._handled_sessions.add(sid)
                    posted = await self._post_answer(sid, "answered", answer_sdp=answer_sdp)
                    if not posted:
                        raise RuntimeError("Failed to post answer")
                    elapsed = time.monotonic() - started_at
                    warm_label = "warm" if was_warm else "cold"
                    transport_label = "local" if upstream.is_local else "cloud"
                    self.out(f"Monitor session answered in {elapsed:.2f}s ({warm_label}, {transport_label})")
                except Exception as exc:
                    self.out(f"Monitor WebRTC setup failed for session {sid}: {exc}")
                    # Release lock before calling close_session (which acquires it)
                    failed_cleanup = True
                else:
                    failed_cleanup = False

            if failed_cleanup:
                await self.close_session(sid)
                if sid not in self._handled_sessions:
                    self._handled_sessions.add(sid)
                    await self._post_answer(sid, "failed", error_code="failed")
        finally:
            self._in_flight_sessions.pop(sid, None)

    async def _delayed_stop_upstream(self, baby_uid: str, upstream: _Upstream) -> None:
        """Keep upstream warm for `idle_stop_grace` seconds after the last viewer leaves."""
        try:
            if self.idle_stop_grace > 0:
                await asyncio.sleep(self.idle_stop_grace)
            async with self._lock_for(baby_uid):
                current = self._upstreams.get(baby_uid)
                if current is not upstream or current.sessions or baby_uid in self._sleeping_babies:
                    return
                await self._teardown_upstream(baby_uid, upstream)
        except asyncio.CancelledError:
            return

    async def _teardown_upstream(self, baby_uid: str, upstream: _Upstream) -> None:
        """Stop background tasks, close MediaPlayer, and tell Nanit to stop streaming."""
        self._upstreams.pop(baby_uid, None)
        if not self._upstreams:
            self._streaming_event.clear()

        current_task = asyncio.current_task()
        for task in (
            upstream.stop_task,
            upstream.keepalive_task,
            upstream.readings_task,
            upstream.drain_task,
            upstream.audio_drain_task,
        ):
            if task is not None and task is not current_task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
        upstream.stop_task = None
        upstream.keepalive_task = None
        upstream.readings_task = None
        upstream.drain_task = None
        upstream.audio_drain_task = None
        upstream.last_video_frame = None

        for proxy in (upstream.drain_proxy, upstream.audio_drain_proxy):
            if proxy is not None:
                stop = getattr(proxy, "stop", None)
                if callable(stop):
                    try:
                        stop()
                    except Exception:
                        pass
        upstream.drain_proxy = None
        upstream.audio_drain_proxy = None

        _stop_player(upstream.player)
        if upstream.owns_push:
            try:
                await self.nanit.stop_stream(upstream.baby, rtmps_url=upstream.rtmps_url)
            except Exception:
                pass

    async def close_session(self, session_id: str) -> None:
        """Close one viewer peer connection; keep upstream warm for `idle_stop_grace`s after the last viewer leaves."""
        baby_uid = self._session_to_baby.pop(session_id, None)
        if baby_uid is None:
            return
        async with self._lock_for(baby_uid):
            upstream = self._upstreams.get(baby_uid)
            if upstream is None:
                return
            pc = upstream.sessions.pop(session_id, None)
            if pc is not None:
                try:
                    await pc.close()
                except Exception:
                    pass
            if not upstream.sessions:
                if baby_uid in self._sleeping_babies:
                    upstream.idle_since = time.monotonic()
                elif self.idle_stop_grace <= 0:
                    await self._teardown_upstream(baby_uid, upstream)
                else:
                    upstream.idle_since = time.monotonic()
                    if upstream.stop_task is None or upstream.stop_task.done():
                        upstream.stop_task = asyncio.create_task(
                            self._delayed_stop_upstream(baby_uid, upstream)
                        )

    async def reconcile_sessions(self) -> None:
        """Fetch active sessions from Miara, drop ended ones, and answer new requested ones."""
        if self.disabled or self.client is None:
            return
        try:
            res = await asyncio.to_thread(self.client.request, "GET", "/monitors:sessions")
        except Exception as exc:
            self._handle_monitor_error(exc, "sessions check")
            return

        sessions = res.get("sessions") or []
        ice_servers = res.get("ice_servers") or []

        all_server_ids = {s.get("id") for s in sessions if s.get("id")}
        active_server_ids = {
            s.get("id")
            for s in sessions
            if s.get("id") and s.get("state") in ACTIVE_SERVER_STATES
        }

        # Close any server-managed session that the server no longer considers active.
        # Local loopback sessions (e.g. NanitMac) are managed independently.
        stale = [
            sid
            for sid in list(self._session_to_baby.keys())
            if sid not in active_server_ids and sid not in self._local_session_ids
        ]
        for sid in stale:
            await self.close_session(sid)

        # Keep handled set bounded to IDs still reported by server.
        self._handled_sessions &= all_server_ids

        # Start/answer any newly requested sessions concurrently so a slow session never blocks another.
        requested = [
            session
            for session in sessions
            if session.get("state") == "requested" and session.get("offer_sdp")
        ]
        if requested:
            await asyncio.gather(
                *(self._handle_requested_session(session, ice_servers) for session in requested),
                return_exceptions=True,
            )

        # Handle remote breathing monitor start/stop requests when opted in.
        breathing_cmds = res.get("breathing_commands") or []
        if self.breathing_enabled and breathing_cmds:
            tasks = []
            for cmd in breathing_cmds:
                child_id = str(cmd.get("child_id") or "").lower()
                desired = str(cmd.get("desired") or "").lower()
                requested_at = str(cmd.get("requested_at") or "")
                if not child_id or desired not in ("on", "off"):
                    continue
                sig = (desired, requested_at)
                if self._handled_breathing_cmds.get(child_id) == sig:
                    continue
                baby = self._babies_by_child.get(child_id)
                if baby is None:
                    continue
                self._handled_breathing_cmds[child_id] = sig
                if desired == "on":
                    tasks.append(self.start_breathing(baby, auto=False))
                else:
                    tasks.append(self.stop_breathing(baby))
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    async def reconcile_loop(self) -> None:
        """Periodically reconcile active sessions every `reconcile_interval`s while streaming."""
        try:
            while True:
                await self._streaming_event.wait()
                await asyncio.sleep(self.reconcile_interval)
                if not self.active_session_ids:
                    continue
                await self.reconcile_sessions()
        except asyncio.CancelledError:
            return

    async def open_local_session(self, baby_uid: str, offer_sdp: str) -> dict[str, Any]:
        """Attach a loopback-only WebRTC viewer directly to the shared Nanit upstream."""
        baby = self._babies.get(baby_uid)
        if baby is None:
            raise ValueError(f"Unknown baby_uid: {baby_uid}")
        if not self.video_capable:
            raise RuntimeError("Video streaming is unavailable on this bridge")
        child_id = self.children.get(baby.uid) or self.children.get("*") or baby.uid
        sid = f"local-{uuid.uuid4().hex[:12]}"
        started_at = time.monotonic()

        async with self._lock_for(baby.uid):
            upstream = self._upstreams.get(baby.uid)
            if upstream is not None:
                upstream.idle_since = None
                if upstream.stop_task is not None and not upstream.stop_task.done():
                    upstream.stop_task.cancel()
                    try:
                        await upstream.stop_task
                    except (asyncio.CancelledError, Exception):
                        pass
                upstream.stop_task = None
                video_track = getattr(upstream.player, "video", None)
                if (
                    (video_track is not None and getattr(video_track, "readyState", "live") == "ended")
                    or self._is_upstream_stale(upstream)
                ):
                    await self._teardown_upstream(baby.uid, upstream)
                    upstream = None

            was_warm = upstream is not None
            if upstream is None:
                upstream, err_state, err_code = await self._open_upstream(baby, child_id)
                if upstream is None:
                    raise RuntimeError(f"Unable to open upstream ({err_code or err_state or 'failed'})")

            pc = self._pc_factory([])
            upstream.sessions[sid] = pc
            self._session_to_baby[sid] = baby.uid
            self._local_session_ids.add(sid)

            ice_done = asyncio.Event()

            def _on_ice_gathering() -> None:
                if getattr(pc, "iceGatheringState", None) == "complete":
                    ice_done.set()

            keyframe_triggered = False
            connected_logged = False

            def _on_state_change() -> None:
                nonlocal keyframe_triggered, connected_logged
                conn = getattr(pc, "connectionState", None)
                ice = getattr(pc, "iceConnectionState", None)
                if conn in TERMINAL_PC_STATES or ice in TERMINAL_PC_STATES:
                    asyncio.ensure_future(self.close_local_session(sid))
                    return
                if (conn == "connected" or ice in ("connected", "completed")):
                    if not connected_logged:
                        connected_logged = True
                        self.out(f"Local monitor WebRTC connected in {time.monotonic() - started_at:.2f}s")
                    if not keyframe_triggered:
                        keyframe_triggered = True
                        _request_pc_keyframes(pc)

            if hasattr(pc, "on"):
                pc.on("icegatheringstatechange", _on_ice_gathering)
                pc.on("connectionstatechange", _on_state_change)
                pc.on("iceconnectionstatechange", _on_state_change)

            try:
                video_track = getattr(upstream.player, "video", None)
                audio_track = getattr(upstream.player, "audio", None)
                if video_track is not None:
                    pc.addTrack(_subscribe_unbuffered(upstream.relay, video_track))
                    _prefer_h264_codecs(pc)
                if audio_track is not None:
                    pc.addTrack(_subscribe_unbuffered(upstream.relay, audio_track))

                offer = self._sdp_factory(_filter_host_candidates_only(offer_sdp), "offer")
                await pc.setRemoteDescription(offer)
                answer = await pc.createAnswer()
                await pc.setLocalDescription(answer)
                await self._wait_for_ice_gathering(pc, ice_done)

                local_desc = getattr(pc, "localDescription", None) or answer
                answer_sdp = getattr(local_desc, "sdp", None)
                if not answer_sdp:
                    raise RuntimeError("Missing local SDP answer")
                answer_sdp = _filter_host_candidates_only(answer_sdp)
                elapsed = time.monotonic() - started_at
                self.out(
                    f"Local monitor session answered in {elapsed:.2f}s "
                    f"({'warm' if was_warm else 'cold'}, {'local' if upstream.is_local else 'cloud'})"
                )
                return {
                    "session_id": sid,
                    "answer_sdp": answer_sdp,
                    "warm": was_warm,
                    "transport": "local" if upstream.is_local else "cloud",
                }
            except Exception:
                self._local_session_ids.discard(sid)
                self._session_to_baby.pop(sid, None)
                upstream.sessions.pop(sid, None)
                try:
                    await pc.close()
                except Exception:
                    pass
                raise

    async def close_local_session(self, session_id: str) -> None:
        """Close a loopback viewer session without disturbing remote Miara sessions."""
        self._local_session_ids.discard(session_id)
        await self.close_session(session_id)

    def local_status_snapshot(
        self,
        *,
        state: dict | None = None,
        miara_open_sleeps: dict[str, str] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Build a JSON-serializable live status payload for local desktop viewers."""
        st = state if state is not None else self.state
        miara_open = miara_open_sleeps or {}
        now = now or datetime.now(timezone.utc)
        open_map = st.get("open") or {}
        settling_map = st.get("settling") or {}

        babies_out: list[dict[str, Any]] = []
        pairs = self._mapped_pairs()
        if not pairs and self._babies:
            pairs = [(b, self.children.get(b.uid) or self.children.get("*") or "") for b in self._babies.values()]

        for baby, child_id in pairs:
            open_entry = open_map.get(baby.uid)
            miara_started = miara_open.get(child_id) if child_id else None
            nanit_started = open_entry.get("start") if isinstance(open_entry, dict) else None
            if nanit_started and _ended_in_miara(st, open_entry.get("key")):
                nanit_started = None  # someone ended it in Miara; Nanit can keep it open for a long while
            sleep_started = miara_started or nanit_started
            asleep = bool(sleep_started) or (baby.uid in self._sleeping_babies)
            settling = bool(settling_map.get(baby.uid)) and not asleep
            crib_state = self._crib_state.get(baby.uid)
            nap_active = asleep or settling or (crib_state == "in_crib")

            nanit_room_fn = getattr(self.nanit, "last_room", None)
            n_temp, n_hum = nanit_room_fn(baby.uid) if callable(nanit_room_fn) else (None, None)
            s_temp, s_hum = self._last_room_values.get(baby.uid, (None, None))
            temp_c = s_temp if s_temp is not None else n_temp
            humidity = s_hum if s_hum is not None else n_hum

            motion_fn = getattr(self.nanit, "motion_active", None)
            sound_fn = getattr(self.nanit, "sound_active", None)
            sleep_mode_fn = getattr(self.nanit, "camera_sleep_mode", None)

            crib_act = self._crib_activity_at.get(baby.uid)
            last_motion = self._last_motion_at.get(baby.uid)
            last_sound = self._last_sound_at.get(baby.uid)
            upstream = self._upstreams.get(baby.uid)

            babies_out.append({
                "baby_uid": baby.uid,
                "child_id": child_id or None,
                "name": baby.name or "Baby",
                "asleep": asleep,
                "settling": settling,
                "nap_active": nap_active,
                "sleep_started_at": sleep_started,
                "sleep_source": "miara" if miara_started else ("nanit" if nanit_started else None),
                "crib_state": crib_state,
                "crib_activity_at": _iso(crib_act) if crib_act is not None else None,
                "motion_active": bool(motion_fn(baby.uid)) if callable(motion_fn) else False,
                "last_motion_at": _iso(last_motion) if last_motion is not None else None,
                "sound_active": bool(sound_fn(baby.uid)) if callable(sound_fn) else False,
                "last_sound_at": _iso(last_sound) if last_sound is not None else None,
                "room_temp_c": round(float(temp_c), 1) if temp_c is not None else None,
                "humidity": round(float(humidity)) if humidity is not None else None,
                "night_vision": self.nanit.night_vision(baby),
                "camera_sleep_mode": sleep_mode_fn(baby) if callable(sleep_mode_fn) else None,
                "breathing_state": self._breathing_state.get(baby.uid, "off") if self.breathing_enabled else "off",
                "breathing_bpm": self._breathing_bpm.get(baby.uid) if self.breathing_enabled else None,
                "video_capable": self.video_capable,
                "stream_warm": upstream is not None,
            })

        return {
            "ok": True,
            "server_time": _iso(now),
            "last_sync": st.get("last_sync"),
            "babies": babies_out,
        }

    async def close_all(self) -> None:
        """Cleanly close all viewer peer connections and stop all active Nanit streams immediately."""
        self._local_session_ids.clear()
        for baby_uid in list(self._upstreams.keys()):
            async with self._lock_for(baby_uid):
                upstream = self._upstreams.get(baby_uid)
                if upstream is None:
                    continue
                for sid, pc in list(upstream.sessions.items()):
                    self._session_to_baby.pop(sid, None)
                    try:
                        await pc.close()
                    except Exception:
                        pass
                upstream.sessions.clear()
                await self._teardown_upstream(baby_uid, upstream)
        self._session_to_baby.clear()
