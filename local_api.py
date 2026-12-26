"""Loopback-only HTTP + WebSocket API for local desktop viewers (e.g. NanitMac).

Binds strictly to 127.0.0.1 so only processes on this machine can inspect live nap
status, receive real-time motion/sound alerts, grab snapshots, or attach a local
WebRTC peer connection to nanit-bridge's shared Nanit upstream stream.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

DEFAULT_LOCAL_HOST = "127.0.0.1"
DEFAULT_LOCAL_PORT = 18492


def configured_local_host() -> str:
    return os.environ.get("NANIT_LOCAL_HOST", DEFAULT_LOCAL_HOST).strip() or DEFAULT_LOCAL_HOST


def configured_local_port() -> int:
    raw = os.environ.get("NANIT_LOCAL_PORT", str(DEFAULT_LOCAL_PORT)).strip()
    if not raw:
        return DEFAULT_LOCAL_PORT
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_LOCAL_PORT


def configured_local_token() -> str | None:
    raw = os.environ.get("NANIT_LOCAL_TOKEN", "").strip()
    return raw or None


def configured_app_zip_path() -> Path | None:
    raw = os.environ.get("NANIT_APP_ZIP", "").strip()
    if not raw:
        return None
    return Path(raw).expanduser()


class LocalMonitorServer:
    """Serves loopback status, events WebSocket, snapshots, and local WebRTC signaling."""

    def __init__(
        self,
        monitor: Any,
        state: dict,
        *,
        client: Any = None,
        trigger_sync: Callable[[], None] | None = None,
        host: str = DEFAULT_LOCAL_HOST,
        port: int = DEFAULT_LOCAL_PORT,
        token: str | None = None,
        app_zip_path: Path | None = None,
        out: Callable[[str], None] | None = None,
    ):
        self.monitor = monitor
        self.state = state
        self.client = client
        self.trigger_sync = trigger_sync
        self.host = host
        self.port = port
        self.token = token
        self.app_zip_path = app_zip_path
        self.out = out or (lambda msg: None)

        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._websockets: set[web.WebSocketResponse] = set()
        self._miara_read_supported: bool = client is not None
        self._miara_open_sleeps: dict[str, str] = {}
        self._miara_poll_task: asyncio.Task | None = None
        self._listener_attached = False

    @property
    def bound_port(self) -> int:
        if self._site is not None and getattr(self._site, "_server", None) is not None:
            sockets = getattr(self._site._server, "sockets", None) or []
            if sockets:
                return int(sockets[0].getsockname()[1])
        return self.port

    def _cors_headers(self) -> dict[str, str]:
        return {
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type, Authorization",
            "Cache-Control": "no-store",
        }

    def _is_authorized(self, request: web.Request) -> bool:
        if not self.token:
            return True
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            candidate = auth[7:].strip()
            if hmac.compare_digest(candidate, self.token):
                return True
        query_tok = request.query.get("token", "")
        if query_tok and hmac.compare_digest(query_tok, self.token):
            return True
        return False

    def _unauthorized(self) -> web.Response:
        return web.json_response({"error": "unauthorized"}, status=401, headers=self._cors_headers())

    def _status_payload(self) -> dict[str, Any]:
        return self.monitor.local_status_snapshot(
            state=self.state,
            miara_open_sleeps=self._miara_open_sleeps,
            now=datetime.now(timezone.utc),
        )

    def _on_monitor_event(self, payload: dict[str, Any]) -> None:
        if not self._websockets:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(self.broadcast(payload))

    async def broadcast(self, payload: dict[str, Any]) -> None:
        if not self._websockets:
            return
        text = json.dumps(payload, separators=(",", ":"))
        dead: list[web.WebSocketResponse] = []
        for ws in list(self._websockets):
            try:
                await ws.send_str(text)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._websockets.discard(ws)

    async def broadcast_status(self) -> None:
        await self.broadcast({"type": "status", **self._status_payload()})

    async def poll_miara_open_sleeps_once(self) -> bool:
        """Check Miara GET /events?kind=sleep if this token has read scope; disable quietly on 403."""
        if not self._miara_read_supported or self.client is None:
            return False
        child_ids = sorted({cid for cid in self.monitor.children.values() if cid})
        if not child_ids:
            return False
        updated: dict[str, str] = {}
        for cid in child_ids:
            try:
                res = await asyncio.to_thread(
                    self.client.request, "GET", f"/events?child_id={cid}&kind=sleep&limit=3"
                )
            except Exception as exc:
                msg = str(exc).lower()
                if "scope" in msg or "no read access" in msg or "403" in msg or "unauthorized" in msg:
                    self._miara_read_supported = False
                    return False
                continue
            for entry in res.get("entries") or []:
                if entry.get("kind") == "sleep" and entry.get("started_at") and not entry.get("ended_at"):
                    updated[cid] = str(entry["started_at"])
                    break
        changed = updated != self._miara_open_sleeps
        self._miara_open_sleeps = updated
        if changed:
            await self.broadcast_status()
        return changed

    async def _miara_poll_loop(self) -> None:
        try:
            while self._miara_read_supported:
                await self.poll_miara_open_sleeps_once()
                if not self._miara_read_supported:
                    return
                await asyncio.sleep(30)
        except asyncio.CancelledError:
            return

    # -- HTTP handlers -----------------------------------------------------------------------

    async def _handle_options(self, request: web.Request) -> web.Response:
        return web.Response(status=204, headers=self._cors_headers())

    async def _handle_status(self, request: web.Request) -> web.Response:
        if not self._is_authorized(request):
            return self._unauthorized()
        return web.json_response(self._status_payload(), headers=self._cors_headers())

    async def _handle_events_ws(self, request: web.Request) -> web.StreamResponse:
        if not self._is_authorized(request):
            return self._unauthorized()
        ws = web.WebSocketResponse(heartbeat=25.0)
        await ws.prepare(request)
        self._websockets.add(ws)
        try:
            await ws.send_str(json.dumps({"type": "status", **self._status_payload()}, separators=(",", ":")))
            async for msg in ws:
                if msg.type == WSMsgType.TEXT and msg.data.strip() == "ping":
                    await ws.send_str('{"type":"pong"}')
                elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                    break
        finally:
            self._websockets.discard(ws)
        return ws

    async def _handle_snapshot(self, request: web.Request) -> web.Response:
        if not self._is_authorized(request):
            return self._unauthorized()
        baby_uid = request.match_info.get("baby_uid", "")
        baby = self.monitor._babies.get(baby_uid)
        if baby is None:
            return web.json_response({"error": "unknown_baby"}, status=404, headers=self._cors_headers())
        data = await self.monitor._capture_stream_snapshot(baby)
        if not data:
            data = await self.monitor.nanit.snapshot(baby)
        if not data:
            return web.json_response({"error": "snapshot_unavailable"}, status=503, headers=self._cors_headers())
        return web.Response(body=data, content_type="image/jpeg", headers=self._cors_headers())

    async def _handle_webrtc_offer(self, request: web.Request) -> web.Response:
        if not self._is_authorized(request):
            return self._unauthorized()
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400, headers=self._cors_headers())
        baby_uid = str(body.get("baby_uid") or "").strip()
        offer_sdp = str(body.get("offer_sdp") or "").strip()
        if not baby_uid and self.monitor._babies:
            baby_uid = next(iter(self.monitor._babies.keys()))
        if not baby_uid or not offer_sdp:
            return web.json_response(
                {"error": "baby_uid and offer_sdp are required"},
                status=400,
                headers=self._cors_headers(),
            )
        try:
            result = await self.monitor.open_local_session(baby_uid, offer_sdp)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=404, headers=self._cors_headers())
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=503, headers=self._cors_headers())
        return web.json_response(result, headers=self._cors_headers())

    async def _handle_webrtc_close(self, request: web.Request) -> web.Response:
        if not self._is_authorized(request):
            return self._unauthorized()
        sid = request.match_info.get("session_id", "")
        if sid:
            await self.monitor.close_local_session(sid)
        return web.json_response({"ok": True}, headers=self._cors_headers())

    async def _handle_refresh(self, request: web.Request) -> web.Response:
        if not self._is_authorized(request):
            return self._unauthorized()
        if callable(self.trigger_sync):
            self.trigger_sync()
        return web.json_response({"ok": True}, headers=self._cors_headers())

    async def _handle_download(self, request: web.Request) -> web.StreamResponse:
        if not self._is_authorized(request):
            return self._unauthorized()
        path = self.app_zip_path
        if path is None or not path.is_file():
            return web.json_response({"error": "not_found"}, status=404, headers=self._cors_headers())
        return web.FileResponse(
            path,
            headers={
                **self._cors_headers(),
                "Content-Disposition": f'attachment; filename="{path.name}"',
            },
        )

    def build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_route("OPTIONS", "/{tail:.*}", self._handle_options)
        app.router.add_get("/local/status", self._handle_status)
        app.router.add_get("/local/events", self._handle_events_ws)
        app.router.add_get("/local/snapshot/{baby_uid}", self._handle_snapshot)
        app.router.add_post("/local/webrtc/offer", self._handle_webrtc_offer)
        app.router.add_delete("/local/webrtc/{session_id}", self._handle_webrtc_close)
        app.router.add_post("/local/refresh", self._handle_refresh)
        app.router.add_get("/local/download", self._handle_download)
        return app

    async def start(self) -> None:
        if self.port == 0 and self.host == DEFAULT_LOCAL_HOST:
            pass  # port=0 lets OS assign an ephemeral port in tests
        app = self.build_app()
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.host, self.port)
        await self._site.start()
        if not self._listener_attached and hasattr(self.monitor, "add_local_listener"):
            self.monitor.add_local_listener(self._on_monitor_event)
            self._listener_attached = True
        if self._miara_read_supported:
            self._miara_poll_task = asyncio.create_task(self._miara_poll_loop())
        self.out(f"Local monitor API listening on http://{self.host}:{self.bound_port}")

    async def stop(self) -> None:
        if self._listener_attached and hasattr(self.monitor, "remove_local_listener"):
            self.monitor.remove_local_listener(self._on_monitor_event)
            self._listener_attached = False
        if self._miara_poll_task is not None and not self._miara_poll_task.done():
            self._miara_poll_task.cancel()
            try:
                await self._miara_poll_task
            except (asyncio.CancelledError, Exception):
                pass
        self._miara_poll_task = None
        for ws in list(self._websockets):
            try:
                await ws.close()
            except Exception:
                pass
        self._websockets.clear()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None
