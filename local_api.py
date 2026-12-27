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
import secrets
import shutil
import socket
import subprocess
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from aiohttp import WSMsgType, web

DEFAULT_LOCAL_HOST = "127.0.0.1"
DEFAULT_LOCAL_PORT = 18492
BONJOUR_SERVICE_TYPE = "_nanit-bridge._tcp"


def local_host_display_name() -> str:
    """Friendly computer name for Bonjour and onboarding ('Mac mini', etc.)."""
    if shutil.which("scutil"):
        try:
            out = subprocess.check_output(["scutil", "--get", "ComputerName"], text=True, timeout=2).strip()
            if out:
                return out
        except Exception:
            pass
    return socket.gethostname().removesuffix(".local") or "Mac"


def build_pairing_link(
    *,
    primary_url: str,
    token: str | None = None,
    fallbacks: list[str] | None = None,
    name: str | None = None,
) -> str:
    """Build a one-click nanitmac://connect pairing URL for a remote Mac."""
    params: list[tuple[str, str]] = [("url", primary_url.rstrip("/"))]
    cleaned_fb = [u.rstrip("/") for u in (fallbacks or []) if u and u.rstrip("/") != primary_url.rstrip("/")]
    if cleaned_fb:
        params.append(("fallbacks", ",".join(cleaned_fb)))
    if token:
        params.append(("token", token))
    if name:
        params.append(("name", name))
    return "nanitmac://connect?" + urlencode(params, quote_via=quote)


def detect_tailscale_endpoints(port: int) -> tuple[str | None, str | None]:
    """Return `(serve_https_url, tailscale_http_url)` if Tailscale is active on this machine."""
    ts_bin = tailscale_binary()
    if not ts_bin:
        return None, None
    serve_url: str | None = None
    ts_ip_url: str | None = None
    try:
        raw = subprocess.check_output([ts_bin, "status", "--json"], text=True, timeout=3)
        data = json.loads(raw)
        ips = (data.get("Self") or {}).get("TailscaleIPs") or []
        ipv4 = next((ip for ip in ips if "." in ip), None)
        if ipv4:
            ts_ip_url = f"http://{ipv4}:{port}"
        dns_name = ((data.get("Self") or {}).get("DNSName") or "").rstrip(".")
        if dns_name:
            serve_raw = subprocess.check_output([ts_bin, "serve", "status"], text=True, timeout=3)
            for line in serve_raw.splitlines():
                line = line.strip()
                if line.startswith(f"https://{dns_name}"):
                    serve_url = line.split()[0].rstrip("/")
                    break
    except Exception:
        pass
    return serve_url, ts_ip_url


def tailscale_binary() -> str | None:
    """The Tailscale CLI. launchd's PATH leaves out Homebrew, so check the usual places too."""
    found = shutil.which("tailscale")
    if found:
        return found
    for candidate in (
        "/opt/homebrew/bin/tailscale",
        "/usr/local/bin/tailscale",
        "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
    ):
        if Path(candidate).exists():
            return candidate
    return None


_TAILNET_CACHE: dict[str, tuple[float, str | None]] = {}
_TAILNET_TTL = 600.0


def _cached(key: str, fetch: Callable[[], str | None]) -> str | None:
    import time
    now = time.monotonic()
    hit = _TAILNET_CACHE.get(key)
    if hit and now - hit[0] < _TAILNET_TTL:
        return hit[1]
    value = fetch()
    _TAILNET_CACHE[key] = (now, value)
    return value


def _tailscale_json(*args: str) -> dict | None:
    ts_bin = tailscale_binary()
    if not ts_bin:
        return None
    try:
        return json.loads(subprocess.check_output([ts_bin, *args], text=True, timeout=3, stderr=subprocess.DEVNULL))
    except Exception:
        return None


def tailnet_owner_login() -> str | None:
    """Login name (e.g. noah@presler.me) of the Tailscale account this bridge is signed in to."""
    def fetch() -> str | None:
        data = _tailscale_json("status", "--json") or {}
        uid = (data.get("Self") or {}).get("UserID")
        user = (data.get("User") or {}).get(str(uid)) or {}
        return user.get("LoginName")
    return _cached("owner", fetch)


def tailnet_login_for(ip: str) -> str | None:
    """Login name of the Tailscale account behind a peer address (`tailscale whois`)."""
    def fetch() -> str | None:
        data = _tailscale_json("whois", "--json", ip) or {}
        return (data.get("UserProfile") or {}).get("LoginName")
    return _cached("whois:" + ip, fetch)


def is_loopback(ip: str) -> bool:
    return ip in ("127.0.0.1", "::1") or ip.startswith("127.")


def is_tailscale_ip(ip: str) -> bool:
    """100.64.0.0/10 or Tailscale's fd7a:115c:a1e0::/48."""
    if ip.lower().startswith("fd7a:115c:a1e0:"):
        return True
    parts = ip.split(".")
    if len(parts) != 4 or not all(p.isdigit() for p in parts):
        return False
    a, b = int(parts[0]), int(parts[1])
    return a == 100 and 64 <= b <= 127


def detect_lan_url(port: int) -> str | None:
    """Return `http://<lan_ip>:<port>` for the primary local interface, if available."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("192.0.2.1", 80))
            ip = sock.getsockname()[0]
        finally:
            sock.close()
        if ip and not ip.startswith("127.") and not ip.startswith("100."):
            return f"http://{ip}:{port}"
    except Exception:
        pass
    return None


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


# The "update" block when nothing here can update the bridge (no controller).
NO_UPDATES = {"auto": False, "choice": "unset", "latest": None, "state": "unsupported", "message": None}


def bridge_version() -> str | None:
    try:
        from version import VERSION
        return VERSION
    except Exception:
        return None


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
        updates: Any = None,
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
        self.updates = updates  # updater.Controller, or None where this host doesn't update itself
        self.out = out or (lambda msg: None)

        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._websockets: set[web.WebSocketResponse] = set()
        self._miara_read_supported: bool = client is not None
        self._miara_open_sleeps: dict[str, str] = {}
        self._miara_poll_task: asyncio.Task | None = None
        # °F or °C to match the family's Miara units (oz → °F, ml → °C); None until known.
        self._temperature_unit: str | None = None
        self._units_checked_at: float = 0.0
        self._listener_attached = False
        self._bonjour_proc: subprocess.Popen | None = None
        self._host_display_name: str = local_host_display_name()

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
            "Access-Control-Allow-Headers": "Content-Type, Authorization",  # not X-Nanit-Notch: see _handle_update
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

    async def _authorized(self, request: web.Request) -> bool:
        """Token, or a Mac signed in to the same Tailscale account as this bridge."""
        if self._is_authorized(request):
            return True
        if os.environ.get("NANIT_TRUST_TAILNET", "1") == "0":
            return False
        owner = await asyncio.get_running_loop().run_in_executor(None, tailnet_owner_login)
        if not owner:
            return False
        remote = request.remote or ""
        if is_loopback(remote):
            # `tailscale serve` proxies over loopback and names the sender in this header.
            login = request.headers.get("Tailscale-User-Login", "").strip()
        elif is_tailscale_ip(remote):
            login = await asyncio.get_running_loop().run_in_executor(None, tailnet_login_for, remote)
        else:
            return False
        return bool(login) and login.lower() == owner.lower()

    def _unauthorized(self) -> web.Response:
        return web.json_response({"error": "unauthorized"}, status=401, headers=self._cors_headers())

    def _status_payload(self) -> dict[str, Any]:
        snap = self.monitor.local_status_snapshot(
            state=self.state,
            miara_open_sleeps=self._miara_open_sleeps,
            now=datetime.now(timezone.utc),
        )
        snap["host_name"] = self._host_display_name
        snap["version"] = bridge_version()
        snap["update"] = self.updates.status() if self.updates is not None else dict(NO_UPDATES)
        if self._temperature_unit:
            snap["units"] = {"temperature": self._temperature_unit}
        return snap

    async def refresh_miara_units_once(self) -> None:
        """Miara keeps the family's amount unit (units.volume on GET /status); °F goes with oz, °C with ml."""
        if not self._miara_read_supported or self.client is None:
            return
        child_ids = sorted({cid for cid in self.monitor.children.values() if cid})
        if not child_ids:
            return
        try:
            res = await asyncio.to_thread(self.client.request, "GET", f"/status?child_id={child_ids[0]}")
        except Exception:
            return
        volume = ((res or {}).get("units") or {}).get("volume")
        unit = {"oz": "F", "ml": "C"}.get(volume)
        if unit and unit != self._temperature_unit:
            self._temperature_unit = unit
            await self.broadcast_status()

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
                if time.monotonic() - self._units_checked_at > 1800:
                    self._units_checked_at = time.monotonic()
                    await self.refresh_miara_units_once()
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
        if not await self._authorized(request):
            return self._unauthorized()
        return web.json_response(self._status_payload(), headers=self._cors_headers())

    async def _handle_events_ws(self, request: web.Request) -> web.StreamResponse:
        if not await self._authorized(request):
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
        if not await self._authorized(request):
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
        if not await self._authorized(request):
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
        if not await self._authorized(request):
            return self._unauthorized()
        sid = request.match_info.get("session_id", "")
        if sid:
            await self.monitor.close_local_session(sid)
        return web.json_response({"ok": True}, headers=self._cors_headers())

    async def _handle_refresh(self, request: web.Request) -> web.Response:
        if not await self._authorized(request):
            return self._unauthorized()
        if callable(self.trigger_sync):
            self.trigger_sync()
        return web.json_response({"ok": True}, headers=self._cors_headers())

    async def _handle_update(self, request: web.Request) -> web.Response:
        """POST {"auto": bool?, "now": bool?}: save the choice, or queue an update (which still waits for
        the baby to be awake). Needs the X-Nanit-Notch header, which CORS doesn't allow from a web page."""
        if not await self._authorized(request):
            return self._unauthorized()
        if request.headers.get("X-Nanit-Notch") != "1":
            return web.json_response({"error": "forbidden"}, status=403, headers=self._cors_headers())
        bad = web.json_response({"error": "bad_request"}, status=400, headers=self._cors_headers())
        try:
            body = await request.json()
        except Exception:
            return bad
        if not isinstance(body, dict):
            return bad
        auto, now = body.get("auto"), body.get("now")
        if any(v is not None and not isinstance(v, bool) for v in (auto, now)):
            return bad
        if self.updates is None:
            return web.json_response({"error": "unsupported"}, status=409, headers=self._cors_headers())
        status = self.updates.configure(auto=auto, now=now)
        asyncio.create_task(self.broadcast_status())
        return web.json_response(status, headers=self._cors_headers())

    async def _handle_download(self, request: web.Request) -> web.StreamResponse:
        if not await self._authorized(request):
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
        app.router.add_post("/local/update", self._handle_update)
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
        self._start_bonjour()
        self.out(f"Local monitor API listening on http://{self.host}:{self.bound_port}")

    def _start_bonjour(self) -> None:
        """Advertise _nanit-bridge._tcp on home Wi-Fi when bound beyond loopback."""
        if self.host in ("127.0.0.1", "localhost", "::1"):
            return
        if os.environ.get("NANIT_BONJOUR", "1") == "0":
            return
        dns_sd = shutil.which("dns-sd")
        if not dns_sd or self.bound_port <= 0:
            return
        try:
            self._bonjour_proc = subprocess.Popen(
                [
                    dns_sd,
                    "-R",
                    self._host_display_name,
                    BONJOUR_SERVICE_TYPE,
                    "local",
                    str(self.bound_port),
                    "path=/local/status",
                    f"auth={'1' if self.token else '0'}",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            self._bonjour_proc = None

    def _stop_bonjour(self) -> None:
        proc = self._bonjour_proc
        self._bonjour_proc = None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    async def stop(self) -> None:
        self._stop_bonjour()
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
