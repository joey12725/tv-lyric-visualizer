"""Room configuration: what each room follows, and who its silent player may join.

``config/rooms.json`` (git-ignored; see ``config/rooms.example.json``) lists the rooms (its keys,
plus ``name``, ``aliases`` and ``words``: see ``portal.hub_api.configure_rooms``) and may set any of
these per room. A missing value is filled in from Music Assistant's player list.

* ``players`` — Music Assistant player ids this room follows, first match wins.
* ``group_with`` — the player the room's silent player joins, or null.
* ``grouping`` — ``"auto"`` (join ``group_with``) or ``"off"``.
* ``display_offset_ms`` — added to every frame's show time for this room's TVs. Default 0.
* ``codec`` — ``"auto"`` (default), ``"hevc"`` or ``"h264"``. ``auto`` uses HEVC when the
  TV can decode it; the other two force that ladder when the client can decode it.
* ``max_height`` — never encode above this. Default 2160.
* ``max_bitrate_k`` — optional cap on every rung's bitrate, in kbit/s. Null means the ladder's own.
* ``fps`` — 30 (default) or 60. 60 is used only while every TV of the room reports a decoder and a
  panel mode that take it; a 60 fps rung counts double in the shared encoder budget.
* ``group_while_playing`` — join even while the leader is playing. Default true: measured
  2026-11-30 with two silent Sendspin players, a member joining a playing group caused no gap
  and no stream/clear on the leader, and had the full 12 s look-ahead within 2 s.

Detection, when a value is missing: a player belongs to a room when its display name contains one
of that room's ``words`` (default: the room's name, so "Living Room" matches "Living Room Speaker"). Sync groups come first, then the
others, in the order Music Assistant listed them. Unavailable players are skipped, and so are this
process's own "Visualizer …" players. ``group_with`` is the first of those whose ``can_group_with``
lists the preview player or any silent player this process registered (those are the universal
players that offer ``set_members``). ``grouping`` is ``"off"`` when none of them can.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .hub_api import ALL_ROOMS, PREVIEW_ROOM, ROOM_WORDS, ROOMS

log = logging.getLogger("portal.rooms")

CODECS = ("h264", "hevc", "auto")


def display_name(player: dict[str, Any]) -> str:
    return str(player.get("display_name") or player.get("name") or "")


def is_sync_group(player: dict[str, Any]) -> bool:
    pid = str(player.get("player_id") or "")
    if pid.startswith("syncgroup"):
        return True
    kind = str(player.get("type") or "").lower().replace("-", "_")
    if kind in {"group", "sync_group", "player_group"}:
        return True
    provider = str(player.get("provider") or "").lower()
    return "player_group" in provider or provider in {"group", "sync_group"}


def is_available(player: dict[str, Any]) -> bool:
    if player.get("available") is False or player.get("enabled") is False:
        return False
    return True


def is_our_visualizer(player: dict[str, Any], silent_ids: set[str]) -> bool:
    if str(player.get("player_id") or "") in silent_ids:
        return True
    return display_name(player).lower().startswith("visualizer ")


def can_group_with_silent(player: dict[str, Any], silent_ids: set[str]) -> bool:
    """True when this player's ``can_group_with`` lists one of our silent players."""
    if not silent_ids:
        return False
    raw = player.get("can_group_with") or []
    if isinstance(raw, dict):
        raw = list(raw.values())
    ids: list[str] = []
    for item in raw:
        if isinstance(item, str):
            ids.append(item)
        elif isinstance(item, dict):
            pid = item.get("player_id") or item.get("id")
            if pid:
                ids.append(str(pid))
    return any(sid in ids for sid in silent_ids)


def player_records(players: Any) -> list[dict[str, Any]]:
    if isinstance(players, dict):
        records = list(players.values())
    elif isinstance(players, (list, tuple)):
        records = list(players)
    else:
        records = []
    return [p for p in records if isinstance(p, dict) and p.get("player_id")]


def _matches(player: dict[str, Any], words: tuple[str, ...]) -> bool:
    name = display_name(player).lower()
    return any(word in name for word in words)


def detect_room(room: str, players: list[dict[str, Any]], silent_ids: set[str]) -> dict[str, Any]:
    """Players and group target detected for one room. Preview is not detected."""
    words = ROOM_WORDS.get(room)
    if not words:
        return {"players": [], "group_with": None, "grouping": "auto"}
    matched = [
        p for p in players
        if is_available(p) and not is_our_visualizer(p, silent_ids) and _matches(p, words)
    ]
    ordered = [p for p in matched if is_sync_group(p)] + [p for p in matched if not is_sync_group(p)]
    ids = [str(p["player_id"]) for p in ordered]
    group_with = None
    for player in ordered:
        if can_group_with_silent(player, silent_ids):
            group_with = str(player["player_id"])
            break
    return {
        "players": ids,
        "group_with": group_with,
        "grouping": "auto" if group_with else "off",
    }


@dataclass
class RoomConfig:
    room: str
    name: str
    players: list[str]
    group_with: str | None
    grouping: str
    display_offset_ms: float
    codec: str
    max_height: int
    group_while_playing: bool
    max_bitrate_k: int | None = None
    fps: int = 30          # 30, or 60 for a room whose TV and the encoder budget hold it

    def public(self) -> dict[str, Any]:
        return {
            "players": list(self.players),
            "group_with": self.group_with,
            "grouping": self.grouping,
            "display_offset_ms": self.display_offset_ms,
            "codec": self.codec,
            "max_height": self.max_height,
            "max_bitrate_k": self.max_bitrate_k,
            "fps": self.fps,
            "group_while_playing": self.group_while_playing,
        }


def _codec(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in CODECS else "auto"


def _height(value: Any) -> int:
    try:
        height = int(value)
    except (TypeError, ValueError):
        return 2160
    return max(144, min(2160, height))


def _bitrate(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        rate = int(value)
    except (TypeError, ValueError):
        return None
    return rate if rate > 0 else None


def _offset(value: Any) -> float:
    try:
        ms = float(value)
    except (TypeError, ValueError):
        return 0.0
    if ms != ms:  # NaN
        return 0.0
    return max(-10000.0, min(10000.0, ms))


def _provided(cfg: dict[str, Any], key: str) -> bool:
    return key in cfg and cfg[key] is not None


def _as_ids(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item) for item in value if isinstance(item, str) and item]


def load_room_file(path: Path | None) -> dict[str, dict[str, Any]]:
    """Per-room dicts from a JSON file. Missing file or bad JSON is an empty config."""
    if path is None or not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError) as err:
        log.warning("could not read %s: %s", path, err)
        return {}
    if not isinstance(raw, dict):
        return {}
    block = raw.get("rooms") if isinstance(raw.get("rooms"), dict) else raw
    if not isinstance(block, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for key, value in block.items():
        if str(key).startswith("_") or not isinstance(value, dict):
            continue
        out[str(key)] = {k: v for k, v in value.items() if not str(k).startswith("_")}
    return out


def resolve_rooms(file_rooms: dict[str, dict[str, Any]] | None,
                  players: Any, silent_ids: set[str] | None = None) -> dict[str, RoomConfig]:
    """One ``RoomConfig`` per room, file values winning over detection."""
    file_rooms = file_rooms or {}
    records = player_records(players)
    silent = set(silent_ids or ())
    resolved: dict[str, RoomConfig] = {}
    for room in list(ALL_ROOMS):
        cfg = file_rooms.get(room) or {}
        detected = detect_room(room, records, silent)
        if room == PREVIEW_ROOM:
            # The preview follows whatever is playing; it does not take a detected player list.
            player_ids = _as_ids(cfg.get("players")) if _provided(cfg, "players") else []
            group_with = str(cfg["group_with"]) if _provided(cfg, "group_with") else None
            grouping = cfg["grouping"] if _provided(cfg, "grouping") and cfg["grouping"] in ("auto", "off") else "auto"
        else:
            player_ids = _as_ids(cfg["players"]) if _provided(cfg, "players") else list(detected["players"])
            if _provided(cfg, "group_with"):
                group_with = str(cfg["group_with"]) if cfg["group_with"] else None
            else:
                group_with = detected["group_with"]
                if player_ids and group_with not in player_ids:
                    # A configured player list narrows the detected group target to that list.
                    group_with = next((pid for pid in player_ids if pid == detected["group_with"]), None)
                    if group_with is None:
                        by_id = {str(p.get("player_id")): p for p in records}
                        for pid in player_ids:
                            player = by_id.get(pid)
                            if player and can_group_with_silent(player, silent):
                                group_with = pid
                                break
            if _provided(cfg, "grouping") and cfg["grouping"] in ("auto", "off"):
                grouping = str(cfg["grouping"])
            else:
                grouping = "auto" if group_with else "off"
        name = ROOMS.get(room, "Preview")
        resolved[room] = RoomConfig(
            room=room,
            name=name,
            players=player_ids,
            group_with=group_with,
            grouping=str(grouping),
            display_offset_ms=_offset(cfg.get("display_offset_ms", 0)),
            codec=_codec(cfg.get("codec", "auto")),
            max_height=_height(cfg.get("max_height", 2160)),
            group_while_playing=bool(cfg.get("group_while_playing", True)),
            max_bitrate_k=_bitrate(cfg.get("max_bitrate_k")),
            fps=60 if str(cfg.get("fps", 30)).strip() in ("60", "60.0") else 30,
        )
    return resolved
