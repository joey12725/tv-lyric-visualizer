"""A small JSON API for assistants and scripts (a Hermes agent, Home Assistant's rest_command, curl).

    GET  /api/v1/rooms                      rooms, their settings and what is playing
    GET  /api/v1/presets                    the preset catalogue (ids, names, descriptions)
    POST /api/v1/rooms/{room}/settings      change settings: {"preset": "drift", "showing": true, ...}

Every call needs ``Authorization: Bearer <token>``, where the token is the content of
``api_token_file`` (default ``config/api_token``, git-ignored). Without that file the API answers
403 to everything: it is off until you create a token. Settings take the same keys and values as
the TV side menu and Home Assistant (``portal.hub_api.SETTING_KEYS``). When the Home Assistant
bridge is connected the change goes through Home Assistant like any other, so dashboards and TVs
follow it; ``"showing": true`` opens the room's TV the same way the HA switch does.

Nothing here returns lyric text, tokens or the Music Assistant address (``lyrics`` in
``now_playing`` is the timing tier: ``word``, ``line`` or ``none``).
"""

from __future__ import annotations

import hmac
import logging
from pathlib import Path
from typing import Any

from aiohttp import web

from vizengine.presets import PRESETS_BY_ID, public_catalogue

from .hub_api import PREVIEW_ROOM, ROOMS, SETTING_KEYS, canonical_room

log = logging.getLogger("portal.agent_api")

DEFAULT_TOKEN_FILE = "config/api_token"
_STATE_KEYS = ("status", "track", "playing", "preset_name", "audio_mode", "lyrics")


def _token(root: Path, cfg: dict[str, Any]) -> str | None:
    path = Path(cfg.get("api_token_file") or DEFAULT_TOKEN_FILE)
    if not path.is_absolute():
        path = root / path
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return token if len(token) >= 16 else None


def _authorized(request: web.Request) -> bool:
    expected = _token(request.app["agent_api_root"], request.app["hub"].cfg)
    if expected is None:
        return False
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return False
    return hmac.compare_digest(header[7:].strip().encode(), expected.encode())


def _deny() -> web.Response:
    return web.json_response(
        {"ok": False, "error": "unauthorized (create config/api_token and send it as a Bearer token)"},
        status=403)


def _room_summary(hub: Any, room: str) -> dict[str, Any]:
    blob = hub.room_blob(room)
    state = blob.get("state") or {}
    return {
        "id": room,
        "name": ROOMS.get(room, room),
        "running": bool(blob.get("running")),
        "viewers": int(blob.get("viewers") or 0),
        "settings": blob.get("settings") or {},
        "now_playing": {k: (({kk: vv for kk, vv in state[k].items() if kk != "image"} if isinstance(state[k], dict)
                             else state[k])) for k in _STATE_KEYS if k in state},
    }


async def list_rooms(request: web.Request) -> web.Response:
    if not _authorized(request):
        return _deny()
    hub = request.app["hub"]
    return web.json_response({"ok": True, "rooms": [_room_summary(hub, room) for room in ROOMS]})


async def list_presets(request: web.Request) -> web.Response:
    if not _authorized(request):
        return _deny()
    keep = ("id", "name", "description", "tags", "overlays")
    return web.json_response({"ok": True, "presets": [
        {k: p.get(k) for k in keep if k in p} for p in public_catalogue()]})


async def set_room(request: web.Request) -> web.Response:
    if not _authorized(request):
        return _deny()
    hub = request.app["hub"]
    room = canonical_room(request.match_info.get("room"))
    if room is None or room == PREVIEW_ROOM:
        return web.json_response({"ok": False, "error": "unknown room", "rooms": list(ROOMS)}, status=404)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "expected a JSON object"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"ok": False, "error": "expected a JSON object"}, status=400)
    values = {key: body[key] for key in SETTING_KEYS if key in body}
    unknown = sorted(set(body) - set(SETTING_KEYS))
    if not values:
        return web.json_response({"ok": False, "error": "no known setting", "keys": list(SETTING_KEYS)}, status=400)
    if unknown:
        return web.json_response({"ok": False, "error": f"unknown keys: {', '.join(unknown)}"}, status=400)
    if "preset" in values and values["preset"] != "auto" and values["preset"] not in PRESETS_BY_ID:
        return web.json_response({"ok": False, "error": "unknown preset"}, status=400)

    session = hub.sessions.get(room)
    if session is not None:
        # A running room: the same path as the TV's side menu (writes HA, opens or closes the TV).
        result = await session.set_values(values, origin="tv")
    else:
        # Not running: apply it the way a Home Assistant command is applied, and tell HA.
        bridge = hub.bridge
        if bridge is not None and getattr(bridge, "connected", False):
            try:
                await bridge.write(room, values)
            except Exception:
                log.exception("api: writing settings for %s", room)
        await hub.on_ha(room, {**values, "_origin": "ha"})
        result = {"ok": True}
    status = 200 if result.get("ok") else 400
    if result.get("ok"):
        result = {**result, "room": _room_summary(hub, room)}
    return web.json_response(result, status=status)


def add_routes(app: web.Application, root: Path) -> None:
    app["agent_api_root"] = root
    app.router.add_get("/api/v1/rooms", list_rooms)
    app.router.add_get("/api/v1/presets", list_presets)
    app.router.add_post("/api/v1/rooms/{room}/settings", set_room)
