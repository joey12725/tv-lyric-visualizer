"""Contracts between the hub's parts: room sessions, the TV stream endpoint and the HA bridge.

The hub (portal/hub.py) owns one ``RoomSession`` per room. The TV stream endpoint
(portal/tv_stream.py) and the Home Assistant bridge (portal/ha_bridge.py) only see the small
interfaces below, so each can be built and tested against a fake.

Room ids come from ``config/rooms.json`` (see ``config/rooms.example.json`` and
:func:`configure_rooms`); without that file there is one room, ``living_room``. ``preview`` is the
browser preview's own room (it follows whatever plays).

Settings (the simple model, see vizengine/presets.py and docs/tv-protocol.md 3.6)::

    {"preset": "<preset id>" | "auto",
     "overlay": "auto" | "lyrics" | "icon" | "none",   # auto: lyrics while playing, icon when not
     "no_lyrics_icon": bool,          # auto: a song without lyrics shows the icon (else the visual)
     "colors": ["#rrggbb", ...],       # 0..4; empty = the preset's own colours
     "brightness": 0.0..1.0,
    "lyric_offset_ms": -2000..2000,
    "showing": bool,                  # HA's "Visualizer" switch: is it meant to be on screen
    "source": "auto" | "<player id>"} # which Music Assistant player this room follows
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol

PREVIEW_ROOM = "preview"
DEFAULT_ROOMS: dict[str, dict[str, Any]] = {"living_room": {"name": "Living Room"}}

# Filled by configure_rooms() (at import from config/rooms.json, and again by the hub). The objects
# are updated in place, so modules that imported them see the configured rooms.
ROOMS: dict[str, str] = {}                      # id -> display name
ROOM_ALIASES: dict[str, str] = {}               # other spelling -> id
ROOM_WORDS: dict[str, tuple[str, ...]] = {}     # id -> words that put a Music Assistant player in it
ALL_ROOMS: list[str] = []                       # ROOMS plus the preview

_ROOM_ID = re.compile(r"^[a-z0-9_]{1,40}$")


def _title(room: str) -> str:
    return room.replace("_", " ").title()


def configure_rooms(spec: dict[str, Any] | None) -> None:
    """Set the room list from a ``rooms`` block: ``{id: {"name", "aliases", "words", ...}}``.

    ``id`` is lowercase letters, digits and ``_``. ``name`` is the display name (default: the id in
    title case). ``aliases`` are other ids a URL or an event may use (``living-room`` is always
    accepted for ``living_room``). ``words`` are matched against Music Assistant player names to
    find the room's speakers (default: the name in lowercase). Other keys are the room settings
    ``portal/rooms.py`` reads. ``preview`` is always present and is not a TV room.
    """
    rooms: dict[str, str] = {}
    aliases: dict[str, str] = {}
    words: dict[str, tuple[str, ...]] = {}
    for raw_id, cfg in (spec or DEFAULT_ROOMS).items():
        room = str(raw_id).strip().lower()
        if room.startswith("_") or room == PREVIEW_ROOM or not _ROOM_ID.match(room):
            continue
        cfg = cfg if isinstance(cfg, dict) else {}
        name = str(cfg.get("name") or _title(room))
        rooms[room] = name
        for alias in [room.replace("_", "-"), room.replace("_", "")] + list(cfg.get("aliases") or []):
            alias = str(alias).strip().lower()
            if alias and alias != room:
                aliases.setdefault(alias, room)
        found = tuple(str(w).lower() for w in (cfg.get("words") or []) if str(w).strip())
        words[room] = found or (name.lower(),)
    if not rooms:
        return configure_rooms(DEFAULT_ROOMS)
    ROOMS.clear()
    ROOMS.update(rooms)
    ROOM_ALIASES.clear()
    ROOM_ALIASES.update(aliases)
    ROOM_WORDS.clear()
    ROOM_WORDS.update(words)
    ALL_ROOMS[:] = list(rooms) + [PREVIEW_ROOM]


def load_rooms_block(path: Path) -> dict[str, Any] | None:
    """The ``rooms`` block of a rooms file, or None when the file is missing or unreadable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    block = data.get("rooms") if isinstance(data, dict) else None
    if not isinstance(block, dict):
        return None
    tv = {k: v for k, v in block.items() if str(k) != PREVIEW_ROOM and not str(k).startswith("_")}
    return tv or None


configure_rooms(load_rooms_block(Path(os.environ.get(
    "TVLV_ROOMS_FILE", Path(__file__).resolve().parent.parent / "config" / "rooms.json"))))

SETTING_KEYS = ("preset", "overlay", "no_lyrics_icon", "colors", "brightness", "lyric_offset_ms", "showing",
                "source")
OVERLAY_NAMES = {"auto": "Lyrics, bouncing icon when idle", "lyrics": "Lyrics", "icon": "Bouncing icon", "none": "None"}
LYRIC_OFFSET_RANGE = (-2000, 2000)

# Change kinds passed to listeners.
CHANGE_SETTINGS = "settings"   # a setting value changed (from HA, a TV or the browser)
CHANGE_OPTIONS = "options"     # the preset catalogue changed
CHANGE_STATE = "state"         # status / track / audio mode / preset name changed
CHANGE_CONFIG = "config"       # the stream changed: new engine epoch, codec or size


def canonical_room(room: str | None) -> str | None:
    """The canonical id for a room name from a URL or an event, or None if unknown."""
    if not room:
        return None
    r = room.strip().lower()
    r = ROOM_ALIASES.get(r, r)
    if r in ROOMS or r == PREVIEW_ROOM:
        return r
    return None


class VideoSource(Protocol):
    """What portal.engine.EngineManager offers to a viewer (read-only use)."""

    init: bytes | None              # fMP4 init segment (ftyp+moov), None until the engine started
    codec: str | None               # e.g. "avc1.640028", "hvc1..."
    width: int
    height: int
    fps: int
    epoch: int                      # +1 on every engine start
    sync: dict[str, float] | None   # {"media_time", "show_wall"}: show_wall = sync.show_wall + (t - sync.media_time)

    def attach(self) -> Any: ...    # a VideoClient: .queue yields str (JSON: init/reset), bytes (init, then moof+mdat fragments), None (cut loose)
    def detach(self, client: Any) -> None: ...


class RoomView(Protocol):
    """One room's session as the TV endpoint and the HA bridge see it."""

    room: str
    display_offset_ms: float        # added to every frame's show time for this room's TVs

    @property
    def video(self) -> VideoSource: ...

    def settings(self) -> dict[str, Any]: ...          # complete settings dict (keys: SETTING_KEYS)
    def options(self) -> dict[str, Any]: ...           # docs/tv-protocol.md 3.6 "options" minus "type"
    def state(self) -> dict[str, Any]: ...             # docs/tv-protocol.md 3.8 "state" minus "type"
    def subscribe(self, listener: Callable[[str], None]) -> Callable[[], None]: ...   # returns unsubscribe
    async def set_values(self, values: dict[str, Any], origin: str) -> dict[str, Any]: ...
    # -> {"ok": True} | {"ok": True, "local_only": True} | {"ok": False, "error": "..."}
    def note_client_stats(self, client_id: str, stats: dict[str, Any]) -> None: ...


class RoomProvider(Protocol):
    """The hub, as the TV endpoint sees it."""

    def known_room(self, room: str) -> bool: ...
    async def acquire(self, room: str, viewer: str, caps: dict[str, Any] | None) -> RoomView: ...
    # starts the room's session if needed; caps = the TV's hello (display, decoders) or None for a browser
    async def release(self, room: str, viewer: str) -> None: ...
    # the session stops a grace period after its last viewer leaves


class SettingsSink(Protocol):
    """The HA bridge, as the hub sees it: where a setting change made outside HA is written."""

    connected: bool

    async def write(self, room: str, values: dict[str, Any]) -> bool: ...
    # publish the new values to HA (retained state). True when HA (the broker) has them.


SettingsListener = Callable[[str, dict[str, Any]], Awaitable[None] | None]
# The bridge calls this with (room, changed values) when HA changes a setting.
