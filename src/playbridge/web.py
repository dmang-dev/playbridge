"""The local web dashboard: status, speaker picker, volume, settings and live log."""

from __future__ import annotations

import ipaddress
import logging
from importlib import resources

from aiohttp import web

from playbridge import __version__
from playbridge.bridge import Bridge

log = logging.getLogger("playbridge.web")

BRIDGE = web.AppKey("bridge", Bridge)


def _host_allowed(request: web.Request) -> bool:
    """Refuse DNS-rebinding requests: the Host header must be an IP literal or localhost."""
    host = (request.host or "").rsplit(":", 1)[0].strip("[]").lower()
    if host in ("localhost", "") or host.endswith(".localhost"):
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


@web.middleware
async def guard(request: web.Request, handler):
    if not _host_allowed(request):
        return web.json_response({"error": "unexpected Host header"}, status=403)
    if request.method not in ("GET", "HEAD") and request.headers.get("X-Playbridge") != "1":
        # Browsers cannot add a custom header cross-site without a CORS preflight, which this
        # server never approves, so other web pages can't drive the dashboard.
        return web.json_response({"error": "missing X-Playbridge header"}, status=403)
    response = await handler(request)
    response.headers.setdefault("Cache-Control", "no-store")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    return response


async def index(request: web.Request) -> web.Response:
    html = (resources.files("playbridge") / "static" / "index.html").read_text(encoding="utf-8")
    return web.Response(text=html.replace("{{VERSION}}", __version__), content_type="text/html")


async def status(request: web.Request) -> web.Response:
    data = request.app[BRIDGE].status()
    data["version"] = __version__
    return web.json_response(data)


async def logs(request: web.Request) -> web.Response:
    ring = request.app[BRIDGE].ring
    try:
        since = int(request.query.get("since", "0"))
    except ValueError:
        since = 0
    return web.json_response({"records": ring.since(since) if ring else []})


async def speakers(request: web.Request) -> web.Response:
    from playbridge.forwarder import scan_speakers

    try:
        found = await scan_speakers(timeout=5)
    except Exception as err:
        return web.json_response({"error": f"scan failed: {err}"}, status=500)
    own = request.app[BRIDGE].cfg.name.strip().lower()
    found = [s for s in found if s["name"].strip().lower() != own]  # not ourselves
    return web.json_response({"speakers": found})


async def _json(request: web.Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text="expected JSON") from None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="expected a JSON object")
    return body


async def settings(request: web.Request) -> web.Response:
    bridge = request.app[BRIDGE]
    try:
        cfg = await bridge.update_settings(await _json(request))
    except ValueError as err:
        return web.json_response({"error": str(err)}, status=400)
    return web.json_response({"config": cfg.to_dict()})


async def volume(request: web.Request) -> web.Response:
    body = await _json(request)
    try:
        await request.app[BRIDGE].set_volume(int(body["volume"]))
    except (KeyError, TypeError, ValueError):
        return web.json_response({"error": "volume must be 0-100"}, status=400)
    return web.json_response({"ok": True})


async def audio_start(request: web.Request) -> web.Response:
    await request.app[BRIDGE].start_audio()
    return web.json_response({"ok": True})


async def audio_stop(request: web.Request) -> web.Response:
    await request.app[BRIDGE].stop_audio()
    return web.json_response({"ok": True})


async def emulator_reset(request: web.Request) -> web.Response:
    bridge = request.app[BRIDGE]
    if not bridge.emulator:
        return web.json_response({"error": "the emulator is not running"}, status=409)
    bridge.emulator.reset()
    return web.json_response({"ok": True})


async def doctor(request: web.Request) -> web.Response:
    import asyncio

    from playbridge.doctor import run_checks

    bridge = request.app[BRIDGE]
    checks = await asyncio.to_thread(run_checks, bridge.cfg, bridge.home, bridge)
    return web.json_response({"checks": checks})


def make_app(bridge: Bridge) -> web.Application:
    app = web.Application(middlewares=[guard], client_max_size=64 * 1024)
    app[BRIDGE] = bridge
    app.add_routes([
        web.get("/", index),
        web.get("/api/status", status),
        web.get("/api/logs", logs),
        web.get("/api/speakers", speakers),
        web.get("/api/doctor", doctor),
        web.post("/api/settings", settings),
        web.post("/api/volume", volume),
        web.post("/api/audio/start", audio_start),
        web.post("/api/audio/stop", audio_stop),
        web.post("/api/emulator/reset", emulator_reset),
    ])
    return app
