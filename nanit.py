"""Nanit's own (unofficial) API: sign-in, sleep events and room readings.

Nanit has no public API. These are the calls its app makes, as mapped by the community
(https://github.com/wealthystudent/ha-nanit). They can change without notice.

Your Nanit session lives in one file on this machine (default ~/.config/nanit-bridge/session.json,
readable only by you). It holds a refresh token, which is full access to your Nanit account:
keep it out of git, backups you share, and screenshots. Your Nanit password is never stored.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import store

# aionanit warns on every camera retry; a camera that's off is reported once, as "no room readings".
logging.getLogger("aionanit").setLevel(logging.ERROR)

API = "https://api.nanit.com"
HEADERS = {"nanit-api-version": "1", "Accept": "application/json"}

# Feed event keys that say where the baby is. Anything else (MOTION, SOUND, VISIT…) is ignored.
SLEEP_KEYS = {"FELL_ASLEEP", "PUT_TO_SLEEP", "WOKE_UP", "REMOVED_ASLEEP", "PUT_IN_BED", "REMOVED", "LEAVING"}
STREAM_LIMIT_STATUS = 403


async def _maybe_await(value):
    if asyncio.iscoroutine(value) or isinstance(value, asyncio.Future):
        return await value
    return value


class NanitError(Exception):
    """Something to tell the person running the bridge."""


def session_path() -> Path:
    raw = os.environ.get("NANIT_SESSION")
    if raw:
        return Path(raw).expanduser()
    base = Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser()
    return base / "nanit-bridge" / "session.json"


SESSION_KEY = "session.json"


def _blobs(path: Path | None):
    """The Blob store, when running on Vercel and no file was asked for. None on a computer."""
    return store.active() if path is None and not os.environ.get("NANIT_SESSION") else None


def read_session_text(path: Path | None = None) -> str:
    """The saved session as text. Raises FileNotFoundError when there isn't one."""
    blobs = _blobs(path)
    if blobs is not None:
        raw = blobs.get(SESSION_KEY)
        if raw is None:
            raise FileNotFoundError(SESSION_KEY)
        return raw.decode()
    return (path or session_path()).read_text()


def load_session(path: Path | None = None) -> dict:
    where = path or session_path()
    try:
        data = json.loads(read_session_text(path))
    except FileNotFoundError:
        raise NanitError("Not signed in to Nanit. Run: ./install.sh") from None
    except ValueError:
        raise NanitError(f"{where} isn't readable. Run: ./install.sh") from None
    if not data.get("refresh_token"):
        raise NanitError("The Nanit session has no refresh token. Run: ./install.sh")
    return data


def save_session(data: dict, path: Path | None = None) -> None:
    """Write the session readable only by you, replacing the old one in one step."""
    blobs = _blobs(path)
    if blobs is not None:
        blobs.put(SESSION_KEY, json.dumps(data).encode())
        return
    path = path or session_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, stat.S_IRWXU)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
    tmp.replace(path)


@dataclass(frozen=True)
class Baby:
    uid: str
    name: str
    camera_uid: str


# -- STING (Nanit Breathing Motion Monitoring) wire protocol --------------------------------

REQ_PUT_STING_START = 30
REQ_PUT_STING_STOP = 31
REQ_PUT_STING_STATUS = 32
REQ_GET_STING_STATUS = 36

STING_STATE_STARTING = 1
STING_STATE_MONITORING = 2
STING_STATE_SEARCHING = 5
STING_STATE_STOPPED = 6
STING_STATE_IDLE = 7
STING_STATE_INIT_FAILED = 9

# 5-point crib sweep in Nanit's 1280x960 detector space (center first, then 4 crib quadrants).
STING_SWEEP_POINTS: tuple[tuple[int, int], ...] = (
    (640, 480),
    (440, 360),
    (840, 360),
    (440, 620),
    (840, 620),
)


@dataclass(frozen=True)
class StingStatus:
    """Decoded Nanit camera STING (breathing monitor) status."""
    code: int
    bpm: int | None = None
    point: tuple[int, int] | None = None
    session_id: str | None = None
    started_at: datetime | None = None
    updated_at: datetime | None = None
    reason: str | None = None

    @property
    def active(self) -> bool:
        return self.code == STING_STATE_MONITORING

    @property
    def searching(self) -> bool:
        return self.code in (STING_STATE_STARTING, STING_STATE_SEARCHING)

    @property
    def init_failed(self) -> bool:
        return self.code == STING_STATE_INIT_FAILED

    @property
    def state_name(self) -> str:
        if self.code == STING_STATE_MONITORING:
            return "monitoring"
        if self.code in (STING_STATE_STARTING, STING_STATE_SEARCHING):
            return "searching"
        if self.code == STING_STATE_INIT_FAILED:
            return "not_in_view"
        return "off"


def _encode_varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _decode_varint(buf: bytes, pos: int) -> tuple[int, int]:
    res, shift = 0, 0
    n = len(buf)
    while pos < n:
        b = buf[pos]
        pos += 1
        res |= (b & 0x7F) << shift
        if not (b & 0x80):
            return res, pos
        shift += 7
        if shift > 70:
            raise ValueError("varint overflow")
    raise ValueError("truncated varint")


def _decode_wire(buf: bytes) -> list[tuple[int, int, Any]]:
    """Decode one level of raw protobuf wire fields as `(field_num, wire_type, raw_value)`."""
    pos, n = 0, len(buf)
    out: list[tuple[int, int, Any]] = []
    while pos < n:
        tag, pos = _decode_varint(buf, pos)
        fnum, wtype = tag >> 3, tag & 7
        if wtype == 0:
            val, pos = _decode_varint(buf, pos)
            out.append((fnum, 0, val))
        elif wtype == 1:
            if pos + 8 > n:
                raise ValueError("truncated fixed64")
            out.append((fnum, 1, buf[pos:pos + 8]))
            pos += 8
        elif wtype == 2:
            ln, pos = _decode_varint(buf, pos)
            if pos + ln > n:
                raise ValueError("truncated length-delimited")
            out.append((fnum, 2, buf[pos:pos + ln]))
            pos += ln
        elif wtype == 5:
            if pos + 4 > n:
                raise ValueError("truncated fixed32")
            out.append((fnum, 5, buf[pos:pos + 4]))
            pos += 4
        else:
            raise ValueError(f"unsupported wire type {wtype}")
    return out


def _field_bytes(fnum: int, data: bytes) -> bytes:
    return _encode_varint((fnum << 3) | 2) + _encode_varint(len(data)) + data


def _encode_point(x: int, y: int) -> bytes:
    return b"\x08" + _encode_varint(int(x)) + b"\x10" + _encode_varint(int(y))


def _encode_ws_request(request_id: int, request_type: int, extra: bytes = b"") -> bytes:
    req = b"\x08" + _encode_varint(request_id) + b"\x10" + _encode_varint(request_type) + extra
    return b"\x08\x01" + _field_bytes(2, req)


def encode_get_sting_status(request_id: int) -> bytes:
    return _encode_ws_request(request_id, REQ_GET_STING_STATUS)


def encode_sting_stop(request_id: int) -> bytes:
    return _encode_ws_request(request_id, REQ_PUT_STING_STOP)


def encode_sting_start(request_id: int, point: tuple[int, int] | None = None) -> bytes:
    inner = _field_bytes(5, _encode_point(point[0], point[1])) if point is not None else b""
    return _encode_ws_request(request_id, REQ_PUT_STING_START, _field_bytes(22, inner))


def parse_sting_status_bytes(payload: bytes) -> StingStatus | None:
    """Parse a raw `StingStatus` submessage (Response.field 21 or Request.field 23)."""
    try:
        fields = _decode_wire(payload)
    except ValueError:
        return None
    code: int | None = None
    bpm: int | None = None
    point: tuple[int, int] | None = None
    session_id: str | None = None
    started_at: datetime | None = None
    updated_at: datetime | None = None
    reason: str | None = None
    for fnum, wtype, val in fields:
        if fnum == 1 and wtype == 0:
            code = int(val)
        elif fnum == 5 and wtype == 2:
            try:
                pfields = dict((pf, pv) for pf, pw, pv in _decode_wire(val) if pw == 0)
                if 1 in pfields and 2 in pfields:
                    point = (int(pfields[1]), int(pfields[2]))
            except ValueError:
                pass
        elif fnum == 7 and wtype == 2:
            try:
                reason = val.decode("utf-8", errors="replace")
            except Exception:
                pass
        elif fnum == 8 and wtype == 0 and val > 1_000_000_000:
            updated_at = datetime.fromtimestamp(int(val), tz=timezone.utc)
        elif fnum == 9 and wtype == 2:
            try:
                s = val.decode("utf-8", errors="replace")
                if s:
                    session_id = s
            except Exception:
                pass
        elif fnum == 10 and wtype == 0 and 0 < int(val) <= 150:
            bpm = int(val)
        elif fnum == 14 and wtype == 0 and val > 1_000_000_000:
            started_at = datetime.fromtimestamp(int(val), tz=timezone.utc)
    if code is None:
        return None
    return StingStatus(
        code=code,
        bpm=bpm,
        point=point,
        session_id=session_id,
        started_at=started_at,
        updated_at=updated_at,
        reason=reason,
    )


def decode_sting_frame(raw: bytes) -> tuple[str, int, int, int | None, StingStatus | None] | None:
    """Inspect a raw camera WebSocket Message frame for STING pushes or responses.

    Returns `(kind, request_id, request_type, status_code, sting_status)` where
    `kind` is `'push'` or `'response'`, or `None` for non-STING frames.
    """
    try:
        top = _decode_wire(raw)
    except ValueError:
        return None
    msg_type: int | None = None
    req_bytes: bytes | None = None
    resp_bytes: bytes | None = None
    for fnum, wtype, val in top:
        if fnum == 1 and wtype == 0:
            msg_type = int(val)
        elif fnum == 2 and wtype == 2:
            req_bytes = val
        elif fnum == 3 and wtype == 2:
            resp_bytes = val
    if msg_type == 1 and req_bytes is not None:
        try:
            rfields = _decode_wire(req_bytes)
        except ValueError:
            return None
        rid, rtype, st_bytes = 0, 0, None
        for fnum, wtype, val in rfields:
            if fnum == 1 and wtype == 0:
                rid = int(val)
            elif fnum == 2 and wtype == 0:
                rtype = int(val)
            elif fnum == 23 and wtype == 2:
                st_bytes = val
        if rtype != REQ_PUT_STING_STATUS or st_bytes is None:
            return None
        return ("push", rid, rtype, None, parse_sting_status_bytes(st_bytes))
    if msg_type == 2 and resp_bytes is not None:
        try:
            rfields = _decode_wire(resp_bytes)
        except ValueError:
            return None
        rid, rtype, scode, st_bytes = 0, 0, None, None
        for fnum, wtype, val in rfields:
            if fnum == 1 and wtype == 0:
                rid = int(val)
            elif fnum == 2 and wtype == 0:
                rtype = int(val)
            elif fnum == 3 and wtype == 0:
                scode = int(val)
            elif fnum == 21 and wtype == 2:
                st_bytes = val
        if rtype not in (REQ_PUT_STING_START, REQ_PUT_STING_STOP, REQ_GET_STING_STATUS):
            return None
        st = parse_sting_status_bytes(st_bytes) if st_bytes is not None else None
        return ("response", rid, rtype, scode, st)
    return None


class Nanit:
    """One signed-in Nanit account. Async; owns an aiohttp session and aionanit's client.

    `rest` can be swapped for a fake in tests: an object with `get(path, params) -> dict`.
    """

    def __init__(self, session_file: Path | None = None, rest=None):
        self.last_stream_error: str | None = None
        self.session_file = session_file  # None: the default place (a file, or Blob on Vercel)
        self._rest_override = rest
        self._http = None
        self._client = None
        self._cameras: dict[str, Any] = {}
        self._camera_locks: dict[str, asyncio.Lock] = {}
        self._camera_unsubs: dict[str, Callable[[], None]] = {}
        self._night_vision: dict[str, bool] = {}
        self._motion_alert_active: dict[str, bool] = {}
        self._sound_alert_active: dict[str, bool] = {}
        self._last_room: dict[str, tuple[float | None, float | None]] = {}
        self._on_motion: Callable[[str, datetime], None] | None = None
        self._on_sound: Callable[[str, datetime], None] | None = None
        self._on_sting: Callable[[str, StingStatus], None] | None = None
        self._sting_status: dict[str, StingStatus] = {}
        self._sting_last_point: dict[str, tuple[int, int]] = {}
        self._sting_req_id: int = 90000
        self._sting_pending: dict[int, asyncio.Future[tuple[int | None, StingStatus | None]]] = {}
        self._sting_waiters: dict[str, list[asyncio.Queue[StingStatus]]] = {}
        self._sting_sweeping: set[str] = set()
        self._sting_wrapped_cams: set[str] = set()

    def set_motion_callback(self, callback: Callable[[str, datetime], None] | None) -> None:
        """Register a callback invoked on real-time camera motion_alert transitions (`(baby_uid, utc_time)`)."""
        self._on_motion = callback

    def set_sound_callback(self, callback: Callable[[str, datetime], None] | None) -> None:
        """Register a callback invoked on real-time camera sound_alert transitions (`(baby_uid, utc_time)`)."""
        self._on_sound = callback

    def motion_active(self, baby_uid: str) -> bool:
        return bool(self._motion_alert_active.get(baby_uid, False))

    def sound_active(self, baby_uid: str) -> bool:
        return bool(self._sound_alert_active.get(baby_uid, False))

    def last_room(self, baby_uid: str) -> tuple[float | None, float | None]:
        return self._last_room.get(baby_uid, (None, None))

    def camera_sleep_mode(self, baby: Baby) -> bool | None:
        """Whether the camera is currently in sleep mode, or None if unknown."""
        if self._rest_override is not None:
            fn = getattr(self._rest_override, "camera_sleep_mode", None)
            return fn(baby) if callable(fn) else None
        cam = self._cameras.get(baby.camera_uid)
        if cam is None:
            return None
        settings = getattr(getattr(cam, "state", None), "settings", None)
        val = getattr(settings, "sleep_mode", None)
        return val if isinstance(val, bool) else None

    def set_sting_callback(self, callback: Callable[[str, StingStatus], None] | None) -> None:
        """Register a callback invoked on real-time breathing monitor (STING) status pushes."""
        self._on_sting = callback

    # -- lifecycle ---------------------------------------------------------------------------

    async def __aenter__(self) -> "Nanit":
        if self._rest_override is not None:
            return self
        import aiohttp
        from aionanit import NanitClient

        saved = load_session(self.session_file)
        self._http = aiohttp.ClientSession()
        self._client = NanitClient(self._http)
        self._client.restore_tokens(saved.get("access_token", ""), saved["refresh_token"])
        # Nanit rotates the refresh token on every refresh. Save each new one, or the next
        # run signs in with a dead token.
        self._client.token_manager.on_tokens_refreshed(self._tokens_refreshed)
        return self

    async def __aexit__(self, *exc) -> None:
        for unsub in self._camera_unsubs.values():
            try:
                unsub()
            except Exception:
                pass
        self._camera_unsubs.clear()
        for cam in self._cameras.values():
            try:
                await cam.async_stop()
            except Exception:
                pass
        if self._http is not None:
            await self._http.close()

    def _tokens_refreshed(self, access_token: str, refresh_token: str) -> None:
        data = {"access_token": access_token, "refresh_token": refresh_token}
        try:
            old = json.loads(read_session_text(self.session_file))
            data = {**old, **data}
        except (FileNotFoundError, ValueError):
            pass
        save_session(data, self.session_file)

    # -- REST --------------------------------------------------------------------------------

    async def get(self, path: str, params: dict | None = None) -> dict:
        if self._rest_override is not None:
            return self._rest_override.get(path, params or {})
        from aionanit import NanitAuthError

        tm = self._client.token_manager
        for attempt in range(2):
            token = await tm.async_get_access_token()
            async with self._http.get(API + path, params=params, timeout=30,
                                      headers={**HEADERS, "Authorization": token}) as resp:
                if resp.status == 401 and attempt == 0:
                    await tm.async_force_refresh(token)
                    continue
                if resp.status == 401:
                    raise NanitError("Nanit signed this bridge out. Run: ./install.sh")
                if resp.status == 429:
                    raise NanitError("Nanit is rate limiting this bridge. It will try again later.")
                if resp.status >= 400:
                    body = (await resp.text())[:200]
                    raise NanitError(f"Nanit answered {resp.status} for {path}: {body}")
                return await resp.json()
        raise NanitError("Nanit sign-in failed")  # unreachable

    async def babies(self) -> list[Baby]:
        body = await self.get("/babies")
        out = []
        for b in body.get("babies", []):
            out.append(Baby(uid=b["uid"], name=b.get("name") or "", camera_uid=b.get("camera_uid") or ""))
        return out

    async def feed(self, baby_uid: str, start: int, end: int) -> list[dict]:
        """The camera's newest events (FELL_ASLEEP, WOKE_UP, VISIT…) between start and end.

        Nanit's /events takes a count, not a range, so the range is applied here.
        """
        body = await self.get(f"/babies/{baby_uid}/events", {"limit": 200})
        return [e for e in body.get("events") or []
                if e.get("time") is not None and start <= float(e["time"]) <= end]

    async def calendar(self, baby_uid: str, start: int, end: int) -> list[dict]:
        """Finished sleeps (auto_sleep, sleep) and anything logged in the Nanit app."""
        body = await self.get(f"/babies/{baby_uid}/calendar", {"start": int(start), "end": int(end)})
        return body.get("calendar") or []

    # -- camera ------------------------------------------------------------------------------

    def _camera_lock(self, camera_uid: str) -> asyncio.Lock:
        lock = self._camera_locks.get(camera_uid)
        if lock is None:
            lock = asyncio.Lock()
            self._camera_locks[camera_uid] = lock
        return lock

    async def _camera(self, baby: Baby):
        """Return a started aionanit camera client for `baby`, reusing any open connection."""
        if not baby.camera_uid or self._client is None:
            return None
        cam = self._cameras.get(baby.camera_uid)
        if cam is not None:
            return cam
        async with self._camera_lock(baby.camera_uid):
            cam = self._cameras.get(baby.camera_uid)
            if cam is None:
                local_ip = os.environ.get("NANIT_CAMERA_IP") or None
                cam = self._client.camera(baby.camera_uid, baby.uid, prefer_local=bool(local_ip), local_ip=local_ip)
                await asyncio.wait_for(cam.async_start(), 30)
                self._cameras[baby.camera_uid] = cam
                self._subscribe_camera_motion(baby, cam)
                self._attach_sting_hook(baby, cam)
            return cam

    def _attach_sting_hook(self, baby: Baby, cam: Any) -> None:
        """Tap raw incoming camera WebSocket bytes to observe STING pushes and responses."""
        if baby.camera_uid in self._sting_wrapped_cams:
            return
        transport = getattr(cam, "_transport", None)
        orig = getattr(transport, "_on_message", None)
        if transport is None or not callable(orig):
            return

        def _wrapped(data: bytes) -> None:
            try:
                decoded = decode_sting_frame(data)
            except Exception:
                decoded = None
            if decoded is not None:
                kind, rid, _rtype, scode, st = decoded
                if kind == "response":
                    fut = self._sting_pending.pop(rid, None)
                    if fut is not None and not fut.done():
                        fut.set_result((scode, st))
                elif st is not None:
                    self._record_sting_status(baby.uid, st)
            orig(data)

        transport._on_message = _wrapped
        self._sting_wrapped_cams.add(baby.camera_uid)

    def _record_sting_status(self, baby_uid: str, st: StingStatus) -> None:
        self._sting_status[baby_uid] = st
        if st.active and st.point is not None:
            self._sting_last_point[baby_uid] = st.point
        for q in list(self._sting_waiters.get(baby_uid) or ()):
            try:
                q.put_nowait(st)
            except Exception:
                pass
        if self._on_sting is not None:
            if baby_uid in self._sting_sweeping and not st.active:
                return
            try:
                self._on_sting(baby_uid, st)
            except Exception:
                pass

    async def _send_sting_request(
        self,
        baby: Baby,
        build_frame: Callable[[int], bytes],
        *,
        timeout: float = 10.0,
    ) -> tuple[int | None, StingStatus | None]:
        cam = await self._camera(baby)
        if cam is None:
            return None, None
        transport = getattr(cam, "_transport", None)
        if transport is None or not getattr(transport, "connected", False):
            return None, None
        self._sting_req_id += 1
        rid = self._sting_req_id
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[tuple[int | None, StingStatus | None]] = loop.create_future()
        self._sting_pending[rid] = fut
        try:
            await transport.async_send(build_frame(rid))
            return await asyncio.wait_for(fut, timeout=timeout)
        except Exception:
            return None, None
        finally:
            self._sting_pending.pop(rid, None)

    async def get_sting_status(self, baby: Baby) -> StingStatus | None:
        """Query the camera's current breathing monitor status (`GET_STING_STATUS`)."""
        if self._rest_override is not None:
            fn = getattr(self._rest_override, "get_sting_status", None)
            return await _maybe_await(fn(baby)) if callable(fn) else None
        if not baby.camera_uid or self._client is None:
            return None
        scode, st = await self._send_sting_request(baby, encode_get_sting_status, timeout=10.0)
        if scode == 200 and st is not None:
            return st
        return self._sting_status.get(baby.uid)

    async def stop_sting(self, baby: Baby) -> bool:
        """Stop Nanit's breathing monitor (`PUT_STING_STOP`)."""
        if self._rest_override is not None:
            fn = getattr(self._rest_override, "stop_sting", None)
            return bool(await _maybe_await(fn(baby))) if callable(fn) else False
        if not baby.camera_uid or self._client is None:
            return False
        scode, _ = await self._send_sting_request(baby, encode_sting_stop, timeout=10.0)
        return scode == 200

    async def start_sting(
        self,
        baby: Baby,
        *,
        points: list[tuple[int, int]] | None = None,
        per_point_timeout: float = 7.0,
    ) -> StingStatus | None:
        """Start Nanit's breathing monitor (`PUT_STING_START`), sweeping the crib if needed.

        Tries the last locked band position first (if known), then falls back to `STING_SWEEP_POINTS`.
        Returns the locked `StingStatus` (`active=True`), or the final `not_in_view` (`init_failed`)
        status if no Breathing Wear pattern was found in view.
        """
        if self._rest_override is not None:
            fn = getattr(self._rest_override, "start_sting", None)
            return await _maybe_await(fn(baby)) if callable(fn) else None
        if not baby.camera_uid or self._client is None:
            return None

        self._sting_sweeping.add(baby.uid)
        q: asyncio.Queue[StingStatus] = asyncio.Queue()
        self._sting_waiters.setdefault(baby.uid, []).append(q)
        last_status: StingStatus | None = None
        try:
            # If already monitoring, return the live status immediately.
            cur = await self.get_sting_status(baby)
            if cur is not None and cur.active:
                return cur

            if points is not None:
                candidates = list(points)
            else:
                candidates = []
                cached = self._sting_last_point.get(baby.uid)
                if cached is not None:
                    candidates.append(cached)
                for pt in STING_SWEEP_POINTS:
                    if pt not in candidates:
                        candidates.append(pt)

            for pt in candidates:
                while not q.empty():
                    try:
                        q.get_nowait()
                    except Exception:
                        break
                scode, _ = await self._send_sting_request(
                    baby, lambda rid, p=pt: encode_sting_start(rid, p), timeout=8.0
                )
                if scode != 200:
                    continue
                loop = asyncio.get_running_loop()
                deadline = loop.time() + per_point_timeout
                while True:
                    rem = deadline - loop.time()
                    if rem <= 0:
                        break
                    try:
                        st = await asyncio.wait_for(q.get(), timeout=rem)
                    except asyncio.TimeoutError:
                        break
                    last_status = st
                    if st.active:
                        return st
                    if st.init_failed or st.code == STING_STATE_STOPPED:
                        break
            return last_status or StingStatus(code=STING_STATE_INIT_FAILED, reason="Breathing Wear not in view")
        finally:
            self._sting_sweeping.discard(baby.uid)
            waiters = self._sting_waiters.get(baby.uid)
            if waiters and q in waiters:
                waiters.remove(q)

    def _subscribe_camera_motion(self, baby: Baby, cam: Any) -> None:
        """Listen on the open camera WebSocket for real-time motion_alert transitions."""
        subscribe = getattr(cam, "subscribe", None)
        if not callable(subscribe) or baby.camera_uid in self._camera_unsubs:
            return
        try:
            from aionanit import CameraEventKind
        except Exception:
            CameraEventKind = None

        def _handle_event(event: Any) -> None:
            if CameraEventKind is not None and getattr(event, "kind", None) != CameraEventKind.SENSOR_UPDATE:
                return
            sensors = getattr(getattr(cam, "state", None), "sensors", None)
            if sensors is None:
                return
            night = getattr(sensors, "night", getattr(sensors, "is_night", None))
            if isinstance(night, bool):
                self._night_vision[baby.uid] = night
            temp = getattr(sensors, "temperature", None)
            hum = getattr(sensors, "humidity", None)
            if temp is not None or hum is not None:
                prev_t, prev_h = self._last_room.get(baby.uid, (None, None))
                self._last_room[baby.uid] = (
                    float(temp) if temp is not None else prev_t,
                    float(hum) if hum is not None else prev_h,
                )
            motion = bool(getattr(sensors, "motion_alert", False))
            was_active = self._motion_alert_active.get(baby.uid, False)
            self._motion_alert_active[baby.uid] = motion
            if motion and not was_active and self._on_motion is not None:
                try:
                    self._on_motion(baby.uid, datetime.now(timezone.utc))
                except Exception:
                    pass
            sound = bool(getattr(sensors, "sound_alert", False))
            was_sound = self._sound_alert_active.get(baby.uid, False)
            self._sound_alert_active[baby.uid] = sound
            if sound and not was_sound and self._on_sound is not None:
                try:
                    self._on_sound(baby.uid, datetime.now(timezone.utc))
                except Exception:
                    pass

        try:
            unsub = subscribe(_handle_event)
            if callable(unsub):
                self._camera_unsubs[baby.camera_uid] = unsub
        except Exception:
            pass

    async def warm_camera(self, baby: Baby) -> bool:
        """Pre-connect the camera's control WebSocket so live streaming starts without handshake delay."""
        if self._rest_override is not None:
            fn = getattr(self._rest_override, "warm_camera", None)
            if callable(fn):
                return bool(await _maybe_await(fn(baby)))
            return False
        if not baby.camera_uid or self._client is None:
            return False
        try:
            return (await self._camera(baby)) is not None
        except Exception:
            return False

    async def room(self, baby: Baby) -> tuple[float | None, float | None]:
        """(°C, % humidity) from the camera, or (None, None) when it's asleep or unreachable.

        The first call opens a connection to the camera (through Nanit's cloud, or on your
        network when NANIT_CAMERA_IP is set) and keeps it open for later calls.
        """
        if self._rest_override is not None:
            return await _maybe_await(getattr(self._rest_override, "room", lambda b: (None, None))(baby))
        if not baby.camera_uid:
            return None, None
        try:
            cam = await self._camera(baby)
            if cam is None:
                return None, None
            sensors = await asyncio.wait_for(cam.async_get_sensor_data(), 20)
        except Exception:
            return None, None
        night = getattr(sensors, "night", getattr(sensors, "is_night", None))
        if isinstance(night, bool):
            self._night_vision[baby.uid] = night
        if sensors.temperature is not None or sensors.humidity is not None:
            self._last_room[baby.uid] = (sensors.temperature, sensors.humidity)
        return sensors.temperature, sensors.humidity

    def night_vision(self, baby: Baby) -> bool | None:
        """Whether night vision / dark mode was reported by the camera, or None if unknown."""
        if self._rest_override is not None:
            fn = getattr(self._rest_override, "night_vision", None)
            return fn(baby) if callable(fn) else None
        if baby.uid in self._night_vision:
            return self._night_vision[baby.uid]
        cam = self._cameras.get(baby.camera_uid)
        if cam is not None:
            sensors = getattr(getattr(cam, "state", None), "sensors", None)
            night = getattr(sensors, "night", getattr(sensors, "is_night", None))
            if isinstance(night, bool):
                return night
        return None

    async def snapshot(self, baby: Baby) -> bytes | None:
        """Fetch a still image snapshot (usually JPEG) from Nanit, or None if unavailable."""
        if self._rest_override is not None:
            fn = getattr(self._rest_override, "snapshot", None)
            return await _maybe_await(fn(baby)) if callable(fn) else None
        if self._client is None or not baby.uid:
            return None
        try:
            cam = self._cameras.get(baby.camera_uid) if baby.camera_uid else None
            if cam is None:
                cam = self._client.camera(baby.camera_uid or baby.uid, baby.uid)
            return await asyncio.wait_for(cam.async_get_snapshot(), 20)
        except Exception:
            return None

    async def start_stream(
        self,
        baby: Baby,
        *,
        rtmps_url: str | None = None,
        reconnect_on_failure: bool = True,
    ) -> tuple[str | None, int | None]:
        """Request the camera to start pushing its RTMPS stream.

        Returns `(rtmps_url, status_code)`. A 403 (`STREAM_LIMIT_STATUS`) is returned
        cleanly without raising so the caller can report `busy` (`stream_limit`).
        """
        if self._rest_override is not None:
            fn = getattr(self._rest_override, "start_stream", None)
            if not callable(fn):
                return None, None
            try:
                return await _maybe_await(fn(baby, rtmps_url=rtmps_url, reconnect_on_failure=reconnect_on_failure))
            except TypeError:
                return await _maybe_await(fn(baby))
        if not baby.camera_uid or self._client is None:
            return None, None
        try:
            cam = await self._camera(baby)
            if cam is None:
                return None, None
            url = rtmps_url or await asyncio.wait_for(cam.async_get_stream_rtmps_url(), 15)
            status = await asyncio.wait_for(
                cam.async_start_streaming(rtmps_url=url, reconnect_on_failure=reconnect_on_failure),
                20,
            )
            self.last_stream_error = None
            return url, status
        except Exception as exc:
            # Kept so callers can say why a stream didn't start (logs only; never sent anywhere).
            self.last_stream_error = f"{type(exc).__name__}: {exc}"[:200]
            return None, None

    async def stop_stream(self, baby: Baby, rtmps_url: str | None = None) -> None:
        """Ask the camera to stop pushing its RTMPS stream."""
        if self._rest_override is not None:
            fn = getattr(self._rest_override, "stop_stream", None)
            if callable(fn):
                try:
                    await _maybe_await(fn(baby, rtmps_url=rtmps_url))
                except TypeError:
                    await _maybe_await(fn(baby))
            return
        cam = self._cameras.get(baby.camera_uid)
        if cam is None:
            return
        try:
            await asyncio.wait_for(
                cam.async_stop_streaming(rtmps_url=rtmps_url, reconnect_on_failure=False),
                15,
            )
        except Exception:
            pass


# -- setup ---------------------------------------------------------------------------------

async def setup(email: str, password: str, ask_code) -> list[Baby]:
    """Sign in (with the emailed or texted code) and save the session. Returns the babies."""
    import aiohttp
    from aionanit import NanitAuthError, NanitClient, NanitMfaRequiredError

    async with aiohttp.ClientSession() as http:
        client = NanitClient(http)
        try:
            tokens = await client.async_login(email, password)
        except NanitMfaRequiredError as mfa:
            code = ask_code()
            try:
                tokens = await client.async_verify_mfa(email, password, mfa.mfa_token, code.strip())
            except NanitAuthError:
                raise NanitError("Nanit didn't accept that code. Codes expire quickly: run ./install.sh again and use the newest one.") from None
        except NanitAuthError as exc:
            raise NanitError(f"Nanit didn't accept that email and password ({exc}).") from None
        save_session({"access_token": tokens["access_token"], "refresh_token": tokens["refresh_token"]})
        n = Nanit()
        n._http, n._client = http, client
        client.token_manager.on_tokens_refreshed(n._tokens_refreshed)
        return await n.babies()


async def sign_in(email: str, password: str, mfa_token: str | None = None, code: str | None = None) -> dict:
    """Sign in one step at a time, for a web page that can't wait for a typed code.

    First call (email, password): {"mfa_token": ...} when Nanit sent a code, else {"babies": [...]}.
    Second call, with that mfa_token and the code: {"babies": [...]}. The session is saved on success.
    The password is only passed along to Nanit; it is never kept.
    """
    import aiohttp
    from aionanit import NanitAuthError, NanitClient, NanitMfaRequiredError

    async with aiohttp.ClientSession() as http:
        client = NanitClient(http)
        try:
            if mfa_token:
                try:
                    tokens = await client.async_verify_mfa(email, password, mfa_token, (code or "").strip())
                except NanitAuthError:
                    raise NanitError("Nanit didn't accept that code. Codes expire quickly: sign in again and use the newest one.") from None
            else:
                tokens = await client.async_login(email, password)
        except NanitMfaRequiredError as mfa:
            return {"mfa_token": mfa.mfa_token}
        except NanitAuthError as exc:
            raise NanitError(f"Nanit didn't accept that email and password ({exc}).") from None
        save_session({"access_token": tokens["access_token"], "refresh_token": tokens["refresh_token"]})
        n = Nanit()
        n._http, n._client = http, client
        client.token_manager.on_tokens_refreshed(n._tokens_refreshed)
        return {"babies": await n.babies()}


def forget_session(path: Path | None = None) -> None:
    blobs = _blobs(path)
    if blobs is not None:
        blobs.delete(SESSION_KEY)
    else:
        (path or session_path()).unlink(missing_ok=True)
