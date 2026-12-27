"""`python bridge.py app-setup <step>`: the setup steps, one JSON line at a time, for the Mac app.

Each step prints JSON objects, one per line, flushed as they happen, and exits 0 on anything it
handled (a wrong password is `{"status": "error", "message": "..."}`, not a crash). Anything
secret comes in on stdin as one JSON object, never on the command line. The Nanit password is
only passed along to Nanit: it is never written to .env, the session or the log.

  nanit-sign-in   stdin {email, password}                  -> code_sent | signed_in | error
  nanit-code      stdin {email, password, mfa_token, code} -> signed_in | error
  miara-link      stdin {name}                              -> open, then approved | denied | expired | error
  start           no stdin                                  -> running | error
  status          no stdin                                  -> ok

Contract: https://github.com/noahpresler/nanit-bridge/issues/38
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

STEPS = ("nanit-sign-in", "nanit-code", "miara-link", "start", "status")
GENERIC = "Something went wrong on this Mac. Try again."
OFFLINE = "Couldn't reach Nanit. Check your internet connection and try again."


def emit(obj: dict, out=None) -> None:
    out = out or sys.stdout
    out.write(json.dumps(obj, ensure_ascii=False) + "\n")
    out.flush()


def error(message: str, out=None) -> int:
    emit({"status": "error", "message": message}, out)
    return 0


def read_input(stdin=None) -> dict:
    raw = (stdin or sys.stdin).read().strip()
    if not raw:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("stdin must be one JSON object")
    return data


def _text(data: dict, key: str) -> str:
    value = data.get(key)
    return value.strip() if isinstance(value, str) else ""


def babies_json(babies) -> list[dict]:
    out = []
    for b in babies:
        row = {"uid": b.uid, "name": b.name}
        camera_name = getattr(b, "camera_name", None)
        if camera_name:
            row["camera_name"] = camera_name
        out.append(row)
    return out


async def _nanit_step(data: dict, with_code: bool, out) -> int:
    import nanit

    email, password = _text(data, "email"), data.get("password") if isinstance(data.get("password"), str) else ""
    if not email or not password:
        return error("Enter the email and password you use for Nanit.", out)
    mfa_token = code = None
    if with_code:
        mfa_token, code = _text(data, "mfa_token"), _text(data, "code")
        if not mfa_token or not code:
            return error("Enter the code Nanit just sent you.", out)
    try:
        res = await nanit.sign_in(email, password, mfa_token, code)
    except nanit.NanitError as exc:
        return error(str(exc), out)
    except Exception:  # network trouble, a changed Nanit reply: never a stack trace for the app
        return error(OFFLINE, out)
    if res.get("mfa_token"):
        line = {"status": "code_sent", "mfa_token": res["mfa_token"]}
        if res.get("sent_to"):
            line["sent_to"] = res["sent_to"]
        emit(line, out)
        return 0
    babies = res.get("babies") or []
    if not babies:
        return error("Signed in, but this Nanit account has no babies.", out)
    emit({"status": "signed_in", "babies": babies_json(babies)}, out)
    return 0


def miara_link(data: dict, out, http=None, sleep=None, clock=None, env_file: Path | None = None) -> int:
    import bridge
    import link

    env_file = env_file or bridge.ENV_FILE
    name = _text(data, "name") or "Miara nap monitor"
    kw = {k: v for k, v in (("sleep", sleep), ("clock", clock)) if v is not None}
    client = bridge.Client(os.environ.get("MIARA_BASE", bridge.DEFAULT_BASE), "", http=http, **({"sleep": sleep} if sleep else {}))
    try:
        started = link.start(client, name, list(link.DEFAULT_SCOPES))
        emit({"status": "open", "url": started["url"], "code": started["code"],
              "expires_in": int(started.get("expires_in", 600))}, out)
        status = link.wait(client, started, **kw)
        if status == "approved":
            kids = [k for k in client.request("GET", "/children").get("children", []) if not k.get("history_only")]
    except bridge.BridgeError as exc:
        return error(str(exc), out)
    except Exception:
        return error("Couldn't reach Miara. Check your internet connection and try again.", out)
    if status != "approved":
        emit({"status": status}, out)
        return 0
    bridge.write_env_value("MIARA_TOKEN", started["token"], env_file)
    os.environ["MIARA_TOKEN"] = started["token"]
    if len(kids) == 1:
        bridge.write_env_value("MIARA_CHILD_ID", kids[0]["id"], env_file)
        os.environ["MIARA_CHILD_ID"] = kids[0]["id"]
    emit({"status": "approved", "children": [{"id": k["id"], "name": k.get("name", "")} for k in kids]}, out)
    return 0


def start(data: dict, out, env_file: Path | None = None) -> int:
    import bridge
    import guide
    import local_api

    env_file = env_file or bridge.ENV_FILE
    port = local_api.configured_local_port()
    if port <= 0:
        port = local_api.DEFAULT_LOCAL_PORT
        bridge.write_env_value("NANIT_LOCAL_PORT", str(port), env_file)
        os.environ["NANIT_LOCAL_PORT"] = str(port)
    if os.environ.get("NANIT_BONJOUR", "1") == "0":
        bridge.write_env_value("NANIT_BONJOUR", "1", env_file)
        os.environ["NANIT_BONJOUR"] = "1"
    bridge.default_auto_update(env_file)
    child_id = _text(data, "child_id")  # optional: which child, when the family has several
    if child_id:
        bridge.write_env_value("MIARA_CHILD_ID", child_id, env_file)
        os.environ["MIARA_CHILD_ID"] = child_id
    try:
        guide.start_in_background()
    except bridge.BridgeError as exc:
        return error(str(exc), out)
    except Exception:
        return error("Couldn't start the monitor at login on this Mac.", out)
    host = local_api.configured_local_host()
    host = "127.0.0.1" if host in ("0.0.0.0", "::", "localhost", "::1") else host
    emit({"status": "running", "local_url": f"http://{host}:{port}",
          "token": local_api.configured_local_token(), "miara": bool(os.environ.get("MIARA_TOKEN"))}, out)
    return 0


def status(out) -> int:
    import guide
    import nanit

    try:
        nanit.load_session()
        signed_in = True
    except nanit.NanitError:
        signed_in = False
    emit({"status": "ok", "nanit": signed_in, "miara": bool(os.environ.get("MIARA_TOKEN")),
          "running": bool(guide.running())}, out)
    return 0


def run(step: str, stdin=None, out=None, **kw) -> int:
    """Run one step. Always returns 0 once it has said something a parent can read."""
    out = out or sys.stdout
    try:
        data = read_input(stdin) if step in ("nanit-sign-in", "nanit-code", "miara-link", "start") else {}
    except (ValueError, json.JSONDecodeError):
        return error("The app sent something the bridge couldn't read. Update the app and try again.", out)
    try:
        if step in ("nanit-sign-in", "nanit-code"):
            return asyncio.run(_nanit_step(data, step == "nanit-code", out))
        if step == "miara-link":
            return miara_link(data, out, **kw)
        if step == "start":
            return start(data, out, **{k: v for k, v in kw.items() if k == "env_file"})
        if step == "status":
            return status(out)
    except KeyboardInterrupt:
        return 0
    except Exception:
        return error(GENERIC, out)
    return error(f"Unknown step. Use one of: {', '.join(STEPS)}.", out)
