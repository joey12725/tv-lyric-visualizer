"""The multi-room hub: one Music Assistant client, one session per room.

The preview room is the portal as it was: it follows whatever is playing, keeps the
"Visualizer Preview" silent player (identity in ``config/sendspin``) and runs all the time.
Every other room starts when a viewer arrives and stops a grace period after the last one
leaves. A room follows its Music source (auto, or one player). Auto prefers a room player
that is playing, then whatever is already followed, then anything playing in the house.
Its silent player joins that leader only while the leader is playing or paused.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
import sys
import time
from collections import deque
from pathlib import Path
from typing import Any

from vizengine.presets import PRESETS_BY_ID, normalize, public_catalogue

from . import hub_api
from .app import ROOT, Portal, read_token
from .audio_tap import AudioTap
from .engine import EngineManager
from .handover import SwitchingEngine
from .hub_api import (
    CHANGE_SETTINGS,
    CHANGE_STATE,
    LYRIC_OFFSET_RANGE,
    OVERLAY_NAMES,
    PREVIEW_ROOM,
    ROOMS,
    SETTING_KEYS,
    canonical_room,
)
from .align import AlignService
from .lyrics import LyricsFetcher
from .ma import MAClient
from .hub_api import configure_rooms, load_rooms_block
from .rooms import ALL_ROOMS, RoomConfig, load_room_file, resolve_rooms
from .stream_policy import (
    DEFAULT_BUDGET_MP, Health, Rung, at_fps, ceiling, common_ladder, decodable, decoder_options, describe, ladder_filter,
    mark_requested, needs_check, record_check, stream_line,
)
from .score import ScoreCache
from .transport import Transport, ease_anchor
from .smoothness import Smoothness
from .ma import track_from_queue
from .sendspin_player import NAME as PREVIEW_NAME, SendspinPlayer, find_ma_player, sendspin_url

log = logging.getLogger("portal.hub")

GROUP_RETRY_SECONDS = 10.0
GROUP_RETRY_MAX = 80.0
IDLE_UNGROUP_AFTER = 15.0
GROUP_HOLD_RESET = 30.0
RELEASE_GRACE = 20.0
OPEN_FAIL_S = 75.0
VISIBLE_GONE_S = 8.0
V4_FIRST_VISIBLE_S = 30.0   # a v4 TV that has not said `visible` yet counts as on screen this long
# Kept so older tests can still patch the name. Owner opens no longer retry the HA event.
OPEN_RETRY_AT = (4.0, 10.0, 20.0)
_UNSEEN = object()
_CODEC_HELP: str | None = None

COLOR_SWATCHES: list[list[str]] = [
    ["#ff6a00", "#ffd23f", "#3a86ff", "#8338ec"],
    ["#e63946", "#f4a261", "#e9c46a", "#2a9d8f"],
    ["#1d3557", "#457b9d", "#a8dadc", "#f1faee"],
    ["#264653", "#2a9d8f", "#e9c46a", "#e76f51"],
    ["#22223b", "#4a4e69", "#9a8c98", "#c9ada7"],
    ["#0b132b", "#1c2541", "#5bc0be", "#f2e9e4"],
]
_OVERLAY_MODE = {"lyrics": "lyrics", "icon": "icons", "icons": "icons", "none": "off", "off": "off",
                 "auto": "auto"}
_SECRET_KEYS = {"token", "password", "secret", "ma_token", "access_token", "mqtt_login"}


def render_help() -> str:
    """``python -m vizengine.render --help``, cached. Used to see whether ``--codec`` lists hevc."""
    global _CODEC_HELP
    if _CODEC_HELP is None:
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "vizengine.render", "--help"],
                capture_output=True, text=True, timeout=25, cwd=str(ROOT),
            )
            _CODEC_HELP = (proc.stdout or "") + "\n" + (proc.stderr or "")
        except (OSError, subprocess.TimeoutExpired) as err:
            log.info("could not read render --help: %s", err)
            _CODEC_HELP = ""
    return _CODEC_HELP


def codec_choices(help_text: str) -> list[str]:
    match = re.search(r"--codec\s+\{([^}]+)\}", help_text or "")
    if not match:
        return []
    return [part.strip() for part in match.group(1).split(",") if part.strip()]


def codec_from_help(room_codec: str, help_text: str) -> str | None:
    """The ``--codec`` value to pass, or None when this engine cannot take it.

    When ``--help`` lists ``hevc_nvenc``, HEVC uses that and H.264 uses ``h264_nvenc``.
    ``auto`` is resolved by the stream policy before this is called. The encoder may
    still fall back; the TV is told the codec from the init segment.
    """
    choices = codec_choices(help_text)
    if room_codec == "hevc":
        for cand in ("hevc_nvenc", "hevc"):
            if cand in choices:
                return cand
        return None
    if room_codec == "h264":
        if "hevc_nvenc" in choices and "h264_nvenc" in choices:
            return "h264_nvenc"
        for cand in ("h264_nvenc", "h264", "libx264"):
            if cand in choices:
                return cand
    return None


def _pixel_budget(cfg: dict[str, Any]) -> float:
    try:
        budget = float(cfg.get("tv_pixel_budget") or DEFAULT_BUDGET_MP)
    except (TypeError, ValueError):
        return DEFAULT_BUDGET_MP
    return budget if budget > 0 else DEFAULT_BUDGET_MP


def _rung_named(ladder: list[Rung], name: str) -> Rung | None:
    for item in ladder:
        if item.name == name:
            return item
    return None


def _neighbor_reason(state: Any, chosen: int, started: int, n: int) -> str:
    """Why an unpinned room landed on ``chosen`` once a pin had taken its pixels."""
    ladder = state.ladder
    if state.trouble_last == "hevc" and ladder and ladder[0].codec == "h264":
        return "HEVC decoder failed; using H.264"
    if state.cap > 0 and chosen == state.cap:
        if state.trouble_last == "tv":
            return "TV dropped frames"
        if state.trouble_last == "network" and state.left_k:
            return f"link could not carry {state.left_k / 1000:g} Mbit/s"
    if chosen > started or chosen > state.cap:
        return "engine fell behind" if n == 1 else f"{n} rooms share the GPU"
    if chosen == 0 and n == 1:
        return "one room: best for this TV"
    if chosen == 0:
        return f"{n} rooms: best that fits"
    return state.reason or ("engine fell behind" if n == 1 else f"{n} rooms share the GPU")


def _rung_move(current: Rung | None, target: Rung, ladder: list[Rung]) -> str:
    """``down`` is applied before ``up``. A codec change at the same size is a down."""
    if not isinstance(current, Rung):
        return "down"
    if (current.name, current.codec, current.width, current.height, current.bitrate_k) == (
            target.name, target.codec, target.width, target.height, target.bitrate_k):
        return "same"
    order = [item.name for item in ladder]
    if current.name in order and target.name in order:
        if order.index(target.name) > order.index(current.name):
            return "down"
        if order.index(target.name) < order.index(current.name):
            return "up"
        return "same"
    if target.pixels < current.pixels or target.codec != current.codec:
        return "down"
    if target.pixels > current.pixels:
        return "up"
    return "down"


def engine_accepts_settings(engine_info: dict[str, Any] | None) -> bool:
    info = engine_info or {}
    if info.get("settings") is True:
        return True
    return info.get("catalogue") not in (None, False)


def engine_messages(settings: dict[str, Any], engine_info: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Engine control lines for one settings dict.

    When the engine's hello/looks says it accepts ``{"type": "settings"}`` (a true ``settings``
    flag, or a ``catalogue``), send that one message. Otherwise map onto the messages the
    current engine already understands. Brightness has no old equivalent and is skipped.
    Lyric offset is always an ``offset`` message.
    """
    preset = settings.get("preset") or "auto"
    overlay = settings.get("overlay") or "auto"
    no_lyrics_icon = settings.get("no_lyrics_icon")
    no_lyrics_icon = True if no_lyrics_icon is None else bool(no_lyrics_icon)
    if overlay == "icons":
        overlay = "icon"
    if overlay == "off":
        overlay = "none"
    colors = [c for c in (settings.get("colors") or []) if isinstance(c, str)]
    try:
        brightness = float(settings.get("brightness", 0.5))
    except (TypeError, ValueError):
        brightness = 0.5
    if brightness != brightness:
        brightness = 0.5
    brightness = max(0.0, min(1.0, brightness))
    try:
        offset = float(settings.get("lyric_offset_ms") or 0)
    except (TypeError, ValueError):
        offset = 0.0
    lo, hi = LYRIC_OFFSET_RANGE
    offset = max(lo, min(hi, offset))
    if engine_accepts_settings(engine_info):
        messages: list[dict[str, Any]] = [{
            "type": "settings", "preset": preset, "overlay": overlay,
            "colors": colors, "brightness": brightness, "no_lyrics_icon": no_lyrics_icon,
        }]
    else:
        mode = _OVERLAY_MODE.get(overlay, "lyrics")
        messages = [
            {"type": "look", "id": preset},
            {"type": "overlay", "mode": mode},
            {"type": "lyrics", "enabled": overlay in ("lyrics", "auto")},
            {"type": "palette", "colors": colors or None, "amount": 0.6},
        ]
    messages.append({"type": "offset", "ms": offset})
    return messages


def engine_size(cfg: dict[str, Any], mapping: RoomConfig | None, caps: dict[str, Any] | None) -> tuple[int, int]:
    base_w = int(cfg.get("width") or 1920)
    base_h = int(cfg.get("height") or 1080)
    height = int(mapping.max_height) if mapping is not None else base_h
    if base_h:
        height = min(height, base_h)
    display = (caps or {}).get("display") if isinstance(caps, dict) else None
    if isinstance(display, dict):
        asked = display.get("height")
        if isinstance(asked, (int, float)) and asked > 0:
            height = min(height, int(asked))
    if height % 2:
        height -= 1
    height = max(2, height)
    width = int(round(base_w * (height / base_h))) if base_h else base_w
    if width % 2:
        width -= 1
    return max(2, width), height


def default_settings(cfg: dict[str, Any]) -> dict[str, Any]:
    preset = cfg.get("default_look") or "auto"
    if preset != "auto" and preset not in PRESETS_BY_ID:
        preset = "auto"
    return {
        "preset": preset,
        "overlay": "auto",
        "no_lyrics_icon": True,
        "colors": [],
        "brightness": 0.5,
        "lyric_offset_ms": 0.0,
        "showing": False,
        "source": "auto",
    }


def ha_entities(room: str) -> dict[str, Any]:
    prefix = f"visualizer_{room}"
    return {
        "preset": f"select.{prefix}_preset",
        "overlay": f"select.{prefix}_overlay",
        "no_lyrics_icon": f"switch.{prefix}_no_lyrics_icon",
        "colors": [f"light.{prefix}_color_{i}" for i in (1, 2, 3, 4)],
        "brightness": f"number.{prefix}_brightness",
        "lyric_offset_ms": f"number.{prefix}_lyric_offset",
        "showing": f"switch.{prefix}_showing",
        "source": f"select.{prefix}_source",
    }


def preview_group_path() -> Path:
    return ROOT / "cache" / "preview_group.json"


def read_preview_leader() -> str | None:
    try:
        data = json.loads(preview_group_path().read_text("utf-8"))
    except (OSError, ValueError):
        return None
    leader = data.get("leader") if isinstance(data, dict) else None
    return leader if isinstance(leader, str) and leader else None


def write_preview_leader(leader: str | None) -> None:
    path = preview_group_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"leader": leader}), "utf-8")
        tmp.replace(path)
    except OSError as err:
        log.warning("could not remember the preview group: %s", err)


def known_preset_ids(session: Any) -> set[str]:
    found = set(PRESETS_BY_ID)
    found.add("auto")
    for entry in list(getattr(session, "presets", ()) or ()) + list(getattr(session, "looks", ()) or ()):
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            found.add(entry["id"])
    return found


def _silent_player(player_id: str, name: str, silent_ids: set[str]) -> bool:
    if player_id in silent_ids:
        return True
    return str(name or "").lower().startswith("visualizer ")


def _most_recent(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The player that started most recently when every row has an elapsed time, else MA order."""
    if rows and all(row.get("elapsed") is not None for row in rows):
        return min(rows, key=lambda row: (float(row["elapsed"]), int(row.get("order") or 0)))
    return min(rows, key=lambda row: int(row.get("order") or 0))


def choose_listening(players: list[dict[str, Any]] | None, *, room_ids: list[str],
                     silent_ids: set[str] | None, current_id: str | None,
                     source: str) -> dict[str, Any]:
    """Who a room follows. See docs/tv-protocol.md 3.6 and 3.8.

    ``players`` rows use ``id``, ``name``, ``state``, ``synced_to``, ``elapsed`` and ``order``.
    """
    silent = set(silent_ids or ())
    by_id: dict[str, dict[str, Any]] = {}
    ordered: list[dict[str, Any]] = []
    for index, raw in enumerate(players or []):
        if not isinstance(raw, dict):
            continue
        pid = str(raw.get("id") or raw.get("player_id") or "")
        if not pid or pid in by_id:
            continue
        state = str(raw.get("state") or raw.get("playback_state") or "idle")
        if state not in ("playing", "paused", "idle"):
            state = "idle"
        synced = raw.get("synced_to") or raw.get("active_group") or ""
        synced = "" if synced in ("", pid) else str(synced)
        elapsed = raw.get("elapsed")
        try:
            elapsed_f = float(elapsed) if elapsed is not None else None
        except (TypeError, ValueError):
            elapsed_f = None
        row = {
            "id": pid,
            "name": str(raw.get("name") or raw.get("display_name") or pid),
            "state": state,
            "synced_to": synced,
            "elapsed": elapsed_f,
            "order": int(raw.get("order", index)),
        }
        by_id[pid] = row
        ordered.append(row)

    def is_silent(row: dict[str, Any]) -> bool:
        return _silent_player(row["id"], row["name"], silent)

    def pack(row: dict[str, Any] | None, why: str) -> dict[str, Any]:
        if row is None:
            return {"player_id": None, "name": None, "why": "none", "playing": False}
        return {
            "player_id": row["id"], "name": row["name"], "why": why,
            "playing": row["state"] == "playing",
        }

    src = source if isinstance(source, str) and source else "auto"
    if src != "auto":
        row = by_id.get(src)
        if row is None:
            return {"player_id": src, "name": src, "why": "chosen", "playing": False}
        return pack(row, "chosen")

    room_rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for pid in room_ids or []:
        row = by_id.get(str(pid))
        if row is not None and row["id"] not in seen and not is_silent(row):
            room_rows.append(row)
            seen.add(row["id"])
    playing = [row for row in room_rows if row["state"] == "playing"]
    if playing:
        return pack(_most_recent(playing), "room")

    current = by_id.get(str(current_id)) if current_id else None
    if current is not None and not is_silent(current) and current["state"] in ("playing", "paused"):
        why = "room" if current["id"] in {row["id"] for row in room_rows} else "house"
        return pack(current, why)

    candidates: list[dict[str, Any]] = []
    seen_leaders: set[str] = set()

    def add_leader(row: dict[str, Any]) -> None:
        if is_silent(row) or row["id"] in seen_leaders:
            return
        seen_leaders.add(row["id"])
        candidates.append(row)

    for row in sorted(ordered, key=lambda item: item["order"]):
        if is_silent(row):
            leader = by_id.get(row["synced_to"]) if row["synced_to"] else None
            if leader is not None and (row["state"] == "playing" or leader["state"] == "playing"):
                add_leader(leader)
            continue
        if row["state"] != "playing":
            continue
        leader = by_id.get(row["synced_to"]) if row["synced_to"] else row
        add_leader(leader or row)
    if candidates:
        return pack(_most_recent(candidates), "house")

    paused = [row for row in room_rows if row["state"] == "paused"]
    if paused:
        return pack(paused[0], "room")
    if room_rows:
        return pack(room_rows[0], "room")
    if room_ids:
        pid = str(room_ids[0])
        return {"player_id": pid, "name": pid, "why": "room", "playing": False}
    return pack(None, "none")


def source_options(players: list[dict[str, Any]] | None, *, room_ids: list[str],
                   silent_ids: set[str] | None) -> list[dict[str, Any]]:
    """``options.sources``: Auto, this room's players, then the rest of the house.

    Duplicate display names get the last four characters of the player id.
    """
    silent = set(silent_ids or ())
    usable: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw in enumerate(players or []):
        if not isinstance(raw, dict):
            continue
        pid = str(raw.get("id") or raw.get("player_id") or "")
        name = str(raw.get("name") or raw.get("display_name") or pid)
        if not pid or pid in seen or _silent_player(pid, name, silent):
            continue
        seen.add(pid)
        state = str(raw.get("state") or "idle")
        usable.append({"id": pid, "name": name, "state": state, "order": int(raw.get("order", index))})
    counts: dict[str, int] = {}
    for row in usable:
        counts[row["name"]] = counts.get(row["name"], 0) + 1
    used: set[str] = set()
    for row in usable:
        label = row["name"]
        if counts[label] > 1:
            label = f"{label} ({row['id'][-4:]})"
        if label in used:
            label = f"{label} {row['id'][-6:]}"
        used.add(label)
        row["label"] = label
    by_id = {row["id"]: row for row in usable}
    ordered: list[dict[str, Any]] = []
    taken: set[str] = set()
    room_set = {str(pid) for pid in room_ids or []}
    for pid in room_ids or []:
        row = by_id.get(str(pid))
        if row is not None and row["id"] not in taken:
            ordered.append(row)
            taken.add(row["id"])
    for row in usable:
        if row["id"] not in taken:
            ordered.append(row)
            taken.add(row["id"])
    options = [{"id": "auto", "name": "Auto", "room": False, "playing": False}]
    for row in ordered:
        options.append({
            "id": row["id"], "name": row["label"],
            "room": row["id"] in room_set, "playing": row["state"] == "playing",
        })
    return options


def validate_values(values: Any, current: dict[str, Any], known: set[str],
                    sources: set[str] | None = None) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(values, dict):
        return None, "values must be an object"
    if "preset" in values:
        preset = values["preset"]
        if not isinstance(preset, str) or preset not in known:
            return None, "unknown preset"
    if "overlay" in values and values["overlay"] not in ("auto", "lyrics", "icon", "icons", "none", "off"):
        return None, "unknown overlay"
    if "no_lyrics_icon" in values and not isinstance(values["no_lyrics_icon"], bool):
        return None, "no_lyrics_icon must be true or false"
    if "brightness" in values:
        try:
            brightness = float(values["brightness"])
        except (TypeError, ValueError):
            return None, "bad brightness"
        if brightness != brightness:
            return None, "bad brightness"
    if "lyric_offset_ms" in values:
        try:
            offset = float(values["lyric_offset_ms"])
        except (TypeError, ValueError):
            return None, "bad lyric offset"
        if offset != offset:
            return None, "bad lyric offset"
    base = {
        "preset": current.get("preset") or "auto",
        "overlay": current.get("overlay") or "auto",
        "colors": list(current.get("colors") or []),
        "brightness": current.get("brightness", 0.5),
        "no_lyrics_icon": bool(current.get("no_lyrics_icon", True)),
    }
    merged = normalize(values, base)
    if isinstance(values.get("preset"), str) and values["preset"] in known:
        merged["preset"] = values["preset"]
    out = dict(current)
    out.update(merged)
    lo, hi = LYRIC_OFFSET_RANGE
    if "lyric_offset_ms" in values:
        out["lyric_offset_ms"] = max(lo, min(hi, float(values["lyric_offset_ms"])))
    else:
        try:
            out["lyric_offset_ms"] = max(lo, min(hi, float(current.get("lyric_offset_ms") or 0)))
        except (TypeError, ValueError):
            out["lyric_offset_ms"] = 0.0
    if "showing" in values:
        out["showing"] = bool(values["showing"])
    else:
        out["showing"] = bool(current.get("showing", False))
    if "source" in values:
        source = values["source"]
        if not isinstance(source, str) or not source.strip():
            return None, "unknown source"
        source = source.strip()
        allowed = sources if sources is not None else None
        if allowed is not None and source not in allowed:
            return None, "unknown source"
        out["source"] = source
    else:
        out["source"] = str(current.get("source") or "auto")
    return out, None


async def maybe_await(value: Any) -> Any:
    if asyncio.iscoroutine(value):
        return await value
    return value


def scrub(obj: Any, secrets: set[str]) -> Any:
    if isinstance(obj, dict):
        return {
            str(key): scrub(val, secrets)
            for key, val in obj.items()
            if str(key).lower() not in _SECRET_KEYS
        }
    if isinstance(obj, list):
        return [scrub(item, secrets) for item in obj]
    if isinstance(obj, str):
        for secret in secrets:
            if secret and secret in obj:
                return ""
        return obj
    return obj


HA_TOKEN_FILE = "config/ha_token"   # a Home Assistant long-lived access token (git-ignored)


def lan_address() -> str:
    """This machine's address on the LAN, as the TVs should use it (no traffic is sent)."""
    import socket
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))   # TEST-NET-1: picks the default route, sends nothing
        return probe.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        probe.close()


class RoomEngine(EngineManager):
    """EngineManager that passes ``--codec`` only when this render build accepts it.

    One rendition is passed as ``--renditions WxH@KBPS`` so the encoder's VBR cap
    is the rung's, not the size-based default. The fake engine accepts the same flag.
    """

    def __init__(self, *args: Any, codec_allowed: str | None = None, **kwargs: Any) -> None:
        super().__init__(*args, codec=codec_allowed, **kwargs)
        self.codec_allowed = codec_allowed

    def _command(self, extra_fds: list[int] | None = None) -> list[str]:
        saved = self.codec_name
        if self.kind != "real":
            self.codec_name = None
        try:
            cmd = super()._command(extra_fds)
        finally:
            self.codec_name = saved
        if len(self.rendition_specs) == 1 and "--renditions" not in cmd:
            spec = self.rendition_specs[0]
            cmd += ["--renditions", f"{spec.width}x{spec.height}@{spec.bitrate_k}"]
        return cmd


class RoomSession(Portal):
    """One room's engine, transport and settings. The preview session is also the page's portal."""

    def __init__(self, cfg: dict[str, Any], engine_mode: str, *, room: str, hub: Hub, mapping: RoomConfig) -> None:
        super().__init__(cfg, engine_mode)
        self.room = room
        self.hub = hub
        self.mapping = mapping
        self.display_offset_ms = float(mapping.display_offset_ms)
        self._viewers: set[str] = set()
        self._listeners: set[Any] = set()
        self.client_stats: dict[str, Any] = {}
        self.smoothness = Smoothness()          # rolling minute of visible-stutter counts (stutter lead)
        self._smooth_text: str | None = None
        self._check_kinds: dict[str, str] = {}
        self._waiting_since: dict[str, float] = {}
        self._showing = False
        self._source = "auto"
        self._source_options: list[dict[str, Any]] = [
            {"id": "auto", "name": "Auto", "room": False, "playing": False},
        ]
        self._listening = {"player_id": None, "name": None, "why": "none", "playing": False}
        self._visible: dict[str, bool] = {}
        self._seen_tv = False
        self._status_override: str | None = None
        self._status_reason: str | None = None
        self.open_report: dict[str, Any] | None = None
        self._closing = False
        self._stop_started = False
        self.active = False
        self._life = 0
        self._group_ok = False
        self.grouped_leader: str | None = None
        self._group_handle: asyncio.TimerHandle | None = None
        self._group_backoff = GROUP_RETRY_SECONDS
        self._idle_since: float | None = None
        self._watched_queue: str | None = None
        self._observed_leader: Any = _UNSEEN
        self._saved_leader = read_preview_leader() if room == PREVIEW_ROOM else None
        self.persist_preview_group = hub is not None and room == PREVIEW_ROOM
        self.engine_info: dict[str, Any] = {}
        self._tv_playing: dict[str, Any] | None = None   # now_playing from the room's TV (v2)
        self._on_tv_track = False
        self._clock: Transport | None = None      # position rule for the followed queue
        self._clock_key: tuple | None = None
        self._edge_seen = 0.0
        self._viewer_caps: dict[str, dict[str, Any]] = {}
        self._parked_caps: dict[str, dict[str, Any]] = {}
        self._started_at = 0.0
        self._shown_reason = ""
        self._stream_history: deque[dict[str, Any]] = deque(maxlen=10)
        if hub is not None:
            self.token = hub.token
            self.lyrics = hub.lyrics
            self.scores = hub.scores
            self.aligner = hub.aligner
            self.control["source"] = "live" if self.token else "demo"
        self._replace_engine(engine_mode)
        saved = hub.saved_settings.get(room) if hub is not None else None
        if saved:
            self.install_settings(dict(saved), to_engine=False)

    def _replace_engine(self, engine_mode: str) -> None:
        if self.room != PREVIEW_ROOM:
            rung = self.eligible_ladder()[0]
            self.engine = SwitchingEngine(
                lambda chosen, mode=engine_mode: self._make_engine(mode, chosen),
                rung, on_failed=self._handover_failed, on_switched=self._handover_switched,
            )
            self._shown_reason = "one room: best for this TV"
            return
        width, height = engine_size(self.cfg, self.mapping, None)
        same = (width, height) == (int(self.cfg.get("width") or width), int(self.cfg.get("height") or height))
        codec = None
        if engine_mode == "real":
            codec = codec_from_help(self.mapping.codec, render_help())
        self.engine = RoomEngine(
            mode=engine_mode, width=width, height=height, fps=int(self.cfg["fps"]),
            look=self.control["look"], demo=not self.token,
            on_status=self._engine_status, on_start=self._engine_started, on_change=self.state_changed,
            # the preview page gets the adaptive ladder; a TV room is one rung, swapped by handover
            renditions=(self.cfg.get("renditions") if same else None),
            codec_allowed=codec,
        )

    def _make_engine(self, engine_mode: str, rung: Rung) -> RoomEngine:
        codec = codec_from_help(rung.codec, render_help()) if engine_mode == "real" else None
        return RoomEngine(
            mode=engine_mode, width=rung.width, height=rung.height,
            fps=int(getattr(rung, "fps", 0) or self.cfg["fps"]),
            look=self.control["look"], demo=not self.token,
            on_status=self._engine_status, on_start=self._engine_started, on_change=self.state_changed,
            renditions=f"{rung.width}x{rung.height}@{rung.bitrate_k}",
            codec_allowed=codec,
        )

    def _rules_store(self) -> Any:
        hub = self.hub
        if hub is None:
            return None
        return getattr(hub, "device_rules", None)

    def _device(self, viewer: str, caps: dict[str, Any]) -> dict[str, Any]:
        """model, sdk and the decoder name the TV reported. The rules file is keyed on these."""
        client = caps.get("client") if isinstance(caps.get("client"), dict) else {}
        stats = self.client_stats.get(viewer)
        stats = stats if isinstance(stats, dict) else {}
        decoder = stats.get("decoder") or ""
        return {
            "model": client.get("model"),
            "sdk": client.get("sdk"),
            "decoder": decoder if isinstance(decoder, str) else "",
        }

    def _offered(self, viewer: str, caps: dict[str, Any]) -> list[Rung]:
        """This viewer's ladder after decoder-check bans. No last-resort rung."""
        overrides = self.cfg.get("tv_rungs") if isinstance(self.cfg.get("tv_rungs"), dict) else None
        failed = self.hub.stream.hevc_failed if self.hub is not None else set()
        raw = ceiling(caps, self.mapping, hevc_failed=viewer in failed, tv_rungs=overrides)
        return ladder_filter(self._device(viewer, caps), raw, store=self._rules_store())

    def eligible_ladder(self) -> list[Rung]:
        """The rungs every TV that sent caps can take. Viewers without caps are ignored.

        A rung that failed the decoder check is left out. If that removes every
        rung, the lowest H.264 rung stays so the screen is not black.
        """
        overrides = self.cfg.get("tv_rungs") if isinstance(self.cfg.get("tv_rungs"), dict) else None
        viewers = self._viewer_caps or self._parked_caps
        ladders: list[list[Rung]] = []
        for viewer, caps in viewers.items():
            filtered = self._offered(viewer, caps if isinstance(caps, dict) else {})
            if not filtered:
                rescue = ceiling(
                    caps, self.mapping, hevc_failed=True, tv_rungs=overrides,
                )
                filtered = [rescue[-1]] if rescue else []
            if filtered:
                ladders.append(filtered)
        if not ladders:
            return at_fps(ceiling(None, self.mapping, tv_rungs=overrides), self._room_fps())
        return at_fps(common_ladder(ladders), self._room_fps())

    def _room_fps(self) -> int:
        """60 when the room asks for it (rooms.json ``fps``) and every TV that sent caps has a
        decoder and a panel mode that take 60 fps; otherwise 30 (stutter lead)."""
        want = int(getattr(self.mapping, "fps", 30) or 30)
        if want < 60:
            return 30
        for caps in (self._viewer_caps or self._parked_caps).values():
            if not isinstance(caps, dict):
                continue
            decs = [d for d in caps.get("decoders") or [] if isinstance(d, dict)]
            fps_ok = [d.get("max_fps") is None or float(d.get("max_fps") or 0) >= 59 for d in decs]
            if decs and not any(fps_ok):
                return 30
            disp = caps.get("display") if isinstance(caps.get("display"), dict) else {}
            rates = [float(m[2]) for m in disp.get("modes") or [] if isinstance(m, (list, tuple)) and len(m) >= 3]
            if disp.get("refresh_hz"):
                rates.append(float(disp["refresh_hz"]))
            if rates and max(rates) < 59:
                return 30
        return 60

    def decodable_ladder(self) -> list[Rung]:
        """Rungs every TV that sent caps can decode at all (forced test pins only)."""
        overrides = self.cfg.get("tv_rungs") if isinstance(self.cfg.get("tv_rungs"), dict) else None
        lists = [decodable(caps, tv_rungs=overrides) for caps in self._viewer_caps.values()]
        if not lists:
            return decodable(None, tv_rungs=overrides)
        names = set.intersection(*({r.name for r in rungs} for rungs in lists))
        return [r for r in lists[0] if r.name in names]

    def note_caps(self, viewer: str, caps: dict[str, Any]) -> None:
        self._viewer_caps[str(viewer)] = caps
        self._parked_caps = {}
        try:
            protocol = int(caps.get("protocol") or 1)
        except (TypeError, ValueError):
            protocol = 1
        # v4 says when it is on screen. Older clients count as visible for the whole connection.
        self.note_visible(viewer, protocol < 4, "connected" if protocol < 4 else "waiting")
        if protocol >= 4:
            # A v4 TV connects only while its visualizer is up; it says `visible` once its first
            # frame is on screen (a 2160p start can take seconds). Until then it counts as on
            # screen, so a hub restart does not switch off (and close) a TV that is showing.
            self._waiting_since[str(viewer)] = time.monotonic()
        if self.hub is not None:
            # a TV that just connected drops its first frames while it primes: let it settle
            self.hub.stream.note_switch(self.room, time.monotonic())

    def drop_caps(self, viewer: str) -> None:
        self._waiting_since.pop(str(viewer), None)
        self.note_visible(str(viewer), False, "gone")
        self._visible.pop(str(viewer), None)
        caps = self._viewer_caps.pop(str(viewer), None)
        if caps is not None and not self._viewer_caps:
            # The last TV left (it may be back in a moment: the room runs on for RELEASE_GRACE).
            # Keep its ladder, so the room does not switch to a stream for no TV in particular.
            self._parked_caps = {str(viewer): caps}

    def delivery_sample(self) -> dict[str, Any]:
        """One second of engine, hub-queue and TV stats for the stream policy."""
        stats = self.stats if isinstance(self.stats, dict) else {}
        clients = []
        for client in list(getattr(self.engine, "clients", ())):
            if not getattr(client, "tv_viewer", None):
                continue
            try:
                draining = bool(client.socket_not_draining())
            except Exception:
                draining = False
            clients.append({
                "dropped_frames": getattr(client, "dropped_frames", None),
                "media_queued": getattr(client, "media_queued", None),
                "not_draining": draining,
            })
        tvs = [(str(viewer), row) for viewer, row in self.client_stats.items() if isinstance(row, dict)]
        sample = {
            "fps": stats.get("fps"),
            "reanchors": stats.get("reanchors"),
            "late_ms_max": stats.get("late_ms_max"),
            "clients": clients,
            "tvs": tvs,
        }
        self.smoothness.feed(sample)
        text = self.smoothness.text()
        if text is not None and text != self._smooth_text:
            self._smooth_text = text
            self._publish_bridge()
        return sample

    def prime_rung(self) -> None:
        """Choose the rung before the process starts, so the first picture is already the right size."""
        if self.hub is None or self.room == PREVIEW_ROOM:
            return
        self._started_at = self._started_at or time.monotonic()
        plan = self.hub._plan(time.monotonic(), pending=self.room)
        chosen = plan.get(self.room)
        reason = plan.reasons.get(self.room) or "one room: best for this TV"
        pin = self.hub.pinned.get(self.room)
        if pin:
            pinned = _rung_named(self.eligible_ladder(), pin)
            if pinned is not None:
                chosen = pinned
                reason = "pinned for testing"
        if chosen is None:
            return
        self._shown_reason = reason
        self.engine.retarget(chosen, reason)

    def _handover_failed(self) -> None:
        if self.hub is not None:
            self.hub.stream.note_failed_climb(self.room, time.monotonic())

    def _handover_switched(self, info: dict[str, Any]) -> None:
        self._shown_reason = str(info.get("reason") or self._shown_reason)
        self._stream_history.append({
            "at": info.get("at"), "from": info.get("from"), "to": info.get("to"),
            "reason": info.get("reason"),
        })
        if self.hub is not None:
            self.hub.stream.note_switch(self.room, time.monotonic())

    def _delivery_now(self) -> dict[str, Any]:
        """What the encoder makes and what the TV sockets take, right now (for measuring)."""
        engine = self.engine
        bitrate = getattr(engine, "bitrate", 0.0) or 0.0
        margin = getattr(engine, "margin", None)
        tvs = []
        for client in list(getattr(engine, "clients", ())):
            if not getattr(client, "tv_viewer", None):
                continue
            tvs.append({
                "viewer": str(client.tv_viewer)[:8],
                "throughput_mbps": round(float(getattr(client, "throughput", 0.0) or 0.0) / 1e6, 2),
                "queue_s": round(float(getattr(client, "media_queued", 0.0) or 0.0), 3),
                "hub_drops": int(getattr(client, "dropped_frames", 0) or 0),
            })
        return {
            "encoded_mbps": round(float(bitrate) / 1e6, 2),
            "lead_ms": round(margin * 1000) if isinstance(margin, (int, float)) else None,
            "engine_fps": (self.stats or {}).get("fps") if isinstance(self.stats, dict) else None,
            "reanchors": (self.stats or {}).get("reanchors") if isinstance(self.stats, dict) else None,
            "tvs": tvs,
        }

    def decoder_options(self, viewer: str, codec: str, height: int) -> dict[str, Any] | None:
        """Per-device decoder knobs (protocol 3.2 ``config.decoder``) for this viewer's stream."""
        caps = self._viewer_caps.get(str(viewer)) or self._parked_caps.get(str(viewer)) or {}
        if not isinstance(caps, dict):
            return None
        options, why = decoder_options(self._device(str(viewer), caps), str(codec), int(height))
        if options:
            log.info("room %s: decoder options %s for %s (%s)", self.room, options,
                     (caps.get("client") or {}).get("model") if isinstance(caps.get("client"), dict) else "?", why)
        return options or None

    def _decoder_sentence(self, rung: Rung) -> str | None:
        """What the decoder check found for the first TV that sent caps."""
        viewers = self._viewer_caps or self._parked_caps
        for viewer, caps in viewers.items():
            if not isinstance(caps, dict):
                continue
            try:
                return describe(self._device(viewer, caps), rung, store=self._rules_store())
            except Exception:
                log.info("decoder check sentence failed", exc_info=True)
                return None
        return None

    def stream_text(self) -> str | None:
        rung = getattr(self.engine, "rung", None)
        if not isinstance(rung, Rung):
            return None
        line = stream_line(rung, self._shown_reason or "one room: best for this TV",
                           int(getattr(rung, "fps", 0) or self.cfg.get("fps") or 30))
        sentence = self._decoder_sentence(rung)
        # "not checked" is the steady state before the first answer. Home Assistant
        # republishes the status sensor only when this string changes.
        if sentence and "not checked" not in sentence and sentence not in line:
            return f"{line} — {sentence}"
        return line

    def stream_blob(self) -> dict[str, Any] | None:
        rung = getattr(self.engine, "rung", None)
        if not isinstance(rung, Rung) or self.room == PREVIEW_ROOM:
            return None
        health = {"cap": 0, "up_after": 60, "trouble_last": None}
        if self.hub is not None:
            health = self.hub.stream.room_state(self.room)
        switches = 0
        try:
            switches = int(self.engine.describe().get("switches") or 0)
        except Exception:
            switches = 0
        return {
            "rung": rung.name,
            "codec": rung.codec,
            "width": rung.width,
            "height": rung.height,
            "bitrate_k": rung.bitrate_k,
            "fps": int(getattr(rung, "fps", 0) or self.cfg.get("fps") or 30),
            "reason": self._shown_reason,
            "ladder": [item.name for item in self.eligible_ladder()],
            "health": health,
            "switches": switches,
            "history": list(self._stream_history),
            "delivery": self._delivery_now(),
            "smoothness": self.smoothness.blob(),
            "pinned": self.hub.pinned.get(self.room) if self.hub is not None else None,
            "decoder_check": self._decoder_sentence(rung),
        }

    # -- RoomView -----------------------------------------------------------
    @property
    def video(self) -> EngineManager:
        return self.engine

    def settings(self) -> dict[str, Any]:
        stored = self.control.get("settings") or {}
        try:
            offset = float(self.control.get("offset_ms") or 0)
        except (TypeError, ValueError):
            offset = 0.0
        lo, hi = LYRIC_OFFSET_RANGE
        return {
            "preset": stored.get("preset") or self.control.get("look") or "auto",
            "overlay": stored.get("overlay") or "auto",
            "no_lyrics_icon": bool(stored.get("no_lyrics_icon", True)),
            "colors": list(stored.get("colors") or []),
            "brightness": float(0.5 if stored.get("brightness") is None else stored.get("brightness")),
            "lyric_offset_ms": max(lo, min(hi, offset)),
            "showing": bool(self._showing),
            "source": self._source or "auto",
        }

    def options(self) -> dict[str, Any]:
        return {
            "presets": public_catalogue(),
            "overlays": [{"id": key, "name": name} for key, name in OVERLAY_NAMES.items()],
            "colors": {"count": 4, "swatches": [list(row) for row in COLOR_SWATCHES]},
            "brightness": {"min": 0.0, "max": 1.0, "step": 0.05},
            "lyric_offset_ms": {"min": LYRIC_OFFSET_RANGE[0], "max": LYRIC_OFFSET_RANGE[1], "step": 50},
            "sources": [dict(item) for item in self._source_options],
        }

    def audio_mode(self) -> str:
        if self.effective_source() != "live":
            return "demo"
        if self._on_tv_track:
            return "metadata"
        if self.use_preview_audio or self._synced_to_followed():
            return "real"
        return "metadata"

    def _known_sources(self) -> set[str]:
        found = {"auto", self._source or "auto"}
        for item in self._source_options:
            if isinstance(item, dict) and item.get("id"):
                found.add(str(item["id"]))
        return found

    def _any_visible(self) -> bool:
        # A hello can mark a TV visible before acquire adds it to ``_viewers``.
        if any(self._visible.get(viewer) for viewer in self._viewers):
            return True
        now = time.monotonic()
        if any(now - since < V4_FIRST_VISIBLE_S for since in self._waiting_since.values()):
            return True
        return any(bool(show) for viewer, show in self._visible.items() if viewer not in self._viewers)

    def note_visible(self, viewer: str, visible: bool, reason: str = "") -> None:
        """A TV said whether its visualizer is on screen. v1–v3 are visible while connected."""
        viewer = str(viewer)
        show = bool(visible)
        if reason != "waiting":
            self._waiting_since.pop(viewer, None)
        self._visible[viewer] = show
        if show:
            self._seen_tv = True
            self._status_override = None
            self._status_reason = None
            # Screensaver, the launcher button, or an ADB start: the picture is up
            # and the switch was off. State only. The opener does not run.
            if not self._showing:
                self._adopt_showing()
        if self.hub is None:
            return
        if self._any_visible():
            self.hub.note_room_visible(self.room)
        elif not show:
            self.hub.note_room_hidden(self.room)

    def _adopt_showing(self) -> None:
        """Publish the showing switch ON. Does not fire the launcher or open the TV."""
        if self._showing or self.hub is None:
            return
        self._showing = True
        self.hub.saved_settings[self.room] = self.settings()
        self._notify(CHANGE_SETTINGS)
        self.hub.publish_switch(self.room, True)

    def _renders_through_texture(self, viewer: str) -> bool:
        stats = self.client_stats.get(str(viewer))
        opts = stats.get("decoder_opts") if isinstance(stats, dict) else None
        return isinstance(opts, dict) and opts.get("view") == "texture"

    def note_decode_check(self, viewer: str, message: dict[str, Any], verdict: dict[str, Any]) -> None:
        """Store one decoder-check verdict. A conclusive failure steps the room down at once."""
        rung = getattr(self.engine, "rung", None)
        if not isinstance(rung, Rung):
            return
        viewer = str(viewer)
        if not self._renders_through_texture(viewer):
            log.info("room %s: decoder check from a surface detour ignored (%s)", self.room,
                     (verdict or {}).get("reason") if isinstance(verdict, dict) else None)
            return
        caps = self._viewer_caps.get(viewer) or self._parked_caps.get(viewer) or {}
        if not isinstance(caps, dict):
            caps = {}
        device = self._device(viewer, caps)
        named = message.get("decoder") if isinstance(message, dict) else None
        if isinstance(named, str) and named.strip():
            device = dict(device, decoder=named.strip())
            stats = dict(self.client_stats.get(viewer) or {})
            stats["decoder"] = named.strip()
            self.client_stats[viewer] = stats
        kind = self._check_kinds.pop(viewer, None)
        record_check(device, rung, verdict if isinstance(verdict, dict) else {}, time.time(),
                     store=self._rules_store(), kind=kind)
        failed = isinstance(verdict, dict) and bool(verdict.get("conclusive")) and not verdict.get("ok")
        if failed and self.hub is not None and rung.codec == "hevc":
            if not any(item.codec == "hevc" for item in self._offered(viewer, caps)):
                # Every HEVC rung failed. ceiling() then offers H.264.
                self.hub.stream.hevc_failed.add(viewer)
        if failed and hasattr(self.engine, "retarget"):
            ladder = self.eligible_ladder()
            nxt = ladder[0] if ladder else None
            if nxt is not None and nxt.name != rung.name:
                self.engine.retarget(
                    nxt, describe(device, rung, nxt, store=self._rules_store()), step_up=False,
                )
                if self.hub is not None:
                    self.hub.stream.note_switch(self.room, time.monotonic())
        self.state_changed()

    def _listening_now(self) -> dict[str, Any]:
        if self._on_tv_track and self.track:
            name = self.track.get("artist") or self.track.get("title") or "TV"
            return {"player_id": None, "name": name, "why": "tv", "playing": bool(self.playing)}
        return dict(self._listening)

    def _synced_to_followed(self) -> bool:
        leader = self._followed_leader()
        if not leader or not self.preview_id or self.ma is None:
            return False
        me = self.ma.players.get(self.preview_id) or {}
        return me.get("synced_to") == leader or me.get("active_group") == leader

    def _status_word(self) -> str:
        if self.audio_mode() == "demo":
            return "playing" if self.engine.running or self.active else "starting"
        if self.track is None:
            return "starting" if self.active and not self.engine.running else "idle"
        return "playing" if self.playing else "paused"

    def _preset_name(self) -> str:
        preset = self.settings()["preset"]
        for entry in public_catalogue():
            if entry.get("id") == preset:
                return str(entry.get("name") or preset)
        for entry in self.presets:
            if isinstance(entry, dict) and entry.get("id") == preset:
                return str(entry.get("name") or preset)
        return str(preset)

    def state(self) -> dict[str, Any]:
        now = time.time()
        if self.playing and self.anchor is not None:
            position = now - self.anchor
        else:
            position = self.paused_position
        track = None
        if self.track and self.effective_source() == "live":
            track = {
                "title": self.track.get("title"),
                "artist": self.track.get("artist"),
                "album": self.track.get("album"),
                "duration": self.track.get("duration"),
                "image": self.track.get("image_url"),
            }
        score = self.score or {}
        tier = score.get("tier") if self.effective_source() == "live" else self.stats.get("tier")
        return {
            "room": self.room,
            "status": self._status_word(),
            "track": track,
            "position": round(float(position or 0), 3),
            "playing": bool(self.playing) if self.effective_source() == "live" else True,
            "audio_mode": self.audio_mode(),
            "source": "demo" if self.audio_mode() == "demo" else ("tv" if self._on_tv_track else "music_assistant"),
            "preset_name": self._preset_name(),
            "lyrics": tier or "none",
            "viewers": len(self._viewers),
            "listening": self._listening_now(),
            "ha": ha_entities(self.room),
        }

    def subscribe(self, listener: Any) -> Any:
        self._listeners.add(listener)

        def unsubscribe() -> None:
            self._listeners.discard(listener)

        return unsubscribe

    def _notify(self, kind: str) -> None:
        for fn in list(self._listeners):
            try:
                fn(kind)
            except Exception:
                log.exception("room listener failed")

    def note_client_stats(self, client_id: str, stats: dict[str, Any]) -> None:
        self.client_stats[str(client_id)] = dict(stats)
        self.state_changed()

    def _engine_facts(self) -> dict[str, Any]:
        info = dict(self.engine_info)
        if self._engine_echoes_settings:
            info["settings"] = True
        return info

    def install_settings(self, merged: dict[str, Any], *, to_engine: bool = True) -> None:
        stored = self.control.setdefault("settings", {})
        stored["preset"] = merged["preset"]
        stored["overlay"] = merged["overlay"]
        stored["no_lyrics_icon"] = bool(merged.get("no_lyrics_icon", True))
        stored["colors"] = list(merged.get("colors") or [])
        stored["brightness"] = merged.get("brightness", 0.5)
        self.control["look"] = merged["preset"]
        self.engine.look = merged["preset"]
        mode = _OVERLAY_MODE.get(merged["overlay"], "lyrics")
        self.control["overlay"]["mode"] = mode
        self.control["lyrics"] = merged["overlay"] in ("lyrics", "auto")
        self.control["offset_ms"] = float(merged.get("lyric_offset_ms") or 0)
        amount = self.control["palette"].get("amount", 0.6)
        colors = list(stored["colors"])
        if colors:
            self.control["palette"] = {"name": "custom", "colors": colors, "amount": amount}
        else:
            self.control["palette"] = {"name": "auto", "colors": None, "amount": amount}
        self._showing = bool(merged.get("showing", False))
        previous_source = self._source
        self._source = str(merged.get("source") or "auto")
        if self.hub is not None:
            self.hub.saved_settings[self.room] = self.settings()
        if to_engine:
            for msg in engine_messages(self.settings(), self._engine_facts()):
                self.engine.send(msg)
            self.broadcast({
                "type": "settings", "preset": stored["preset"], "overlay": stored["overlay"],
                "no_lyrics_icon": stored["no_lyrics_icon"],
                "colors": list(stored["colors"]), "brightness": stored["brightness"],
                "look": self.control["look"],
            })
        self._notify(CHANGE_SETTINGS)
        if self._source != previous_source and self.active and self.ma is not None:
            self._ma_changed("source", None)

    async def set_values(self, values: dict[str, Any], origin: str) -> dict[str, Any]:
        was_showing = bool(self._showing)
        merged, err = validate_values(
            values, self.settings(), known_preset_ids(self), self._known_sources(),
        )
        if err or merged is None:
            return {"ok": False, "error": err or "bad settings"}
        bridge = self.hub.bridge if self.hub is not None else None
        local_only = True
        if bridge is not None and getattr(bridge, "connected", False):
            payload = {key: merged[key] for key in SETTING_KEYS if key in values}
            try:
                wrote = await maybe_await(bridge.write(self.room, payload))
            except Exception:
                log.exception("writing settings for %s", self.room)
                wrote = False
            local_only = not bool(wrote)
        self.install_settings(merged, to_engine=True)
        self.state_changed()
        if origin == "tv" and "showing" in values and self.hub is not None:
            if self._showing and not was_showing:
                await self.hub._start_owner_open(self.room)
            elif was_showing and not self._showing:
                await self.hub._start_owner_close(self.room)
        if local_only:
            return {"ok": True, "local_only": True}
        return {"ok": True}

    def _publish_bridge(self) -> None:
        hub = self.hub
        if hub is None or hub.bridge is None:
            return
        st = self.state()
        payload = {
            "status": st["status"],
            "track": st["track"],
            "preset": self.settings()["preset"],
            "preset_name": st["preset_name"],
            "audio_mode": st["audio_mode"],
            "showing": self._showing,
            # Auto's pick for this song and why (portal/autopick.py); None when pinned or idle
            "auto": self.autopick.describe(self.track) if self.settings()["preset"] == "auto" else None,
        }
        if self._status_override:
            payload["status"] = self._status_override
        if self._status_reason:
            payload["reason"] = self._status_reason
        elif self._status_override is None:
            payload["reason"] = ""
        # The rung and the reason only. Live fps and bitrates would republish every second.
        line = self.stream_text()
        if line:
            payload["stream"] = line
        if self._smooth_text:
            payload["smoothness"] = self._smooth_text      # banded: changes only with the verdict
        try:
            result = hub.bridge.publish_status(self.room, payload)
        except Exception:
            log.exception("publishing status for %s", self.room)
            return
        if asyncio.iscoroutine(result):
            asyncio.create_task(self._quiet(result))

    async def _quiet(self, coro: Any) -> None:
        try:
            await coro
        except Exception:
            log.exception("bridge call failed")

    # -- lifecycle ----------------------------------------------------------
    def wants_sendspin(self) -> bool:
        if not self.cfg.get("sendspin", True):
            return False
        if self.room == PREVIEW_ROOM:
            return True
        return self.mapping.grouping == "auto"

    def sendspin_home(self) -> tuple[Path, str]:
        if self.room == PREVIEW_ROOM:
            return ROOT / "config" / "sendspin", PREVIEW_NAME
        return ROOT / "config" / "sendspin" / self.room, f"Visualizer {ROOMS[self.room]}"

    async def start_room(self) -> None:
        if self.active:
            return
        self._stop_started = False
        self._closing = False
        if self.engine._stop:
            self._replace_engine(self.engine.requested)
        if self.room != PREVIEW_ROOM:
            self.prime_rung()
        self.active = True
        if self.hub is not None and self.room != PREVIEW_ROOM:
            self.hub.stream.note_switch(self.room, time.monotonic())
        if self.hub is not None:
            self.ma = self.hub.ma
            self.token = self.hub.token
        self._tasks.append(asyncio.create_task(self.engine.run()))
        self._tasks.append(asyncio.create_task(self._transport_ticker()))
        if self.token and self.tap is None:
            self.tap = AudioTap(
                self.cfg["ma_url"], self.token, self._tap_anchor, self._audio_out(self.engine.send),
                on_status=self.state_changed, on_beats=self._tap_beats, on_palette=self._tap_palette,
            )
            self._tasks.append(asyncio.create_task(self.tap.run()))
        # A room's silent player is registered only once we are about to group it, so an idle
        # TV does not add and remove a Music Assistant player. The preview is always on.
        if self.room == PREVIEW_ROOM and self.wants_sendspin() and self.sendspin is None:
            state_dir, name = self.sendspin_home()
            self.sendspin = SendspinPlayer(
                sendspin_url(self.cfg["ma_url"], self.cfg.get("sendspin_url")),
                state_dir, self._preview_anchor, self._audio_out(self.engine.send),
                on_change=self._preview_changed, name=name, on_beats=self._tap_beats,
            )
            self._tasks.append(asyncio.create_task(self.sendspin.run()))
        self.install_settings(self.settings(), to_engine=False)

    def _ensure_sendspin(self) -> None:
        """Register this room's silent player the first time we actually group it."""
        if self.sendspin is not None or not self.wants_sendspin() or self._closing:
            return
        state_dir, name = self.sendspin_home()
        self.sendspin = SendspinPlayer(
            sendspin_url(self.cfg["ma_url"], self.cfg.get("sendspin_url")),
            state_dir, self._preview_anchor, self._audio_out(self.engine.send),
            on_change=self._preview_changed, name=name, on_beats=self._tap_beats,
        )
        self._tasks.append(asyncio.create_task(self.sendspin.run()))

    async def shutdown_silent(self) -> None:
        """Leave the group, then close the silent player. Nothing may regroup after this starts."""
        self._closing = True
        self.persist_preview_group = False
        self._cancel_group_retry()
        silent = self.preview_id
        ma = self.ma
        if silent and ma is not None and silent in getattr(ma, "silent_players", ()) and hasattr(ma, "ungroup_silent"):
            try:
                await ma.ungroup_silent(silent)
            except Exception as err:
                log.warning("ungroup %s (%s): %s", self.room, silent, err)
            self._group_ok = False
            self.grouped_leader = None
        player = self.sendspin
        self.sendspin = None
        if player is not None:
            await player.close()

    def publish_off(self) -> None:
        """Tell HA this room is not running (its sensors would otherwise stay unknown)."""
        hub = self.hub
        if hub is None or hub.bridge is None or self.room == PREVIEW_ROOM:
            return
        try:
            result = hub.bridge.publish_status(self.room, {
                "status": "off", "track": None, "preset_name": self._preset_name(),
                "audio_mode": "metadata" if self.mapping.grouping != "auto" else "real",
                "viewers": 0, "showing": self._showing, "stream": "off"})
            if asyncio.iscoroutine(result):
                asyncio.create_task(self._quiet(result))
        except Exception:
            log.exception("publishing off status for %s", self.room)

    async def stop_room(self) -> None:
        if self._stop_started:
            return
        self._stop_started = True
        self._closing = True
        await self.shutdown_silent()
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()
        if self._score_task:
            self._score_task.cancel()
            self._score_task = None
        self._end_alignment()
        self.engine.stopping()
        await self.engine.stop()
        self.tap = None
        self.active = False
        if self.hub is not None and self.room != PREVIEW_ROOM:
            self.hub.stream.drop(self.room)
        self.publish_off()

    # -- song position (portal/transport.py) --------------------------------
    def _transport_for(self, queue_id: str | None) -> Transport:
        follow = "exact" if self.use_preview_audio else "ease"
        key = (queue_id, follow)
        if self._clock is None or self._clock_key != key:
            self._clock = Transport(follow)
            self._clock_key = key
        return self._clock

    def _preview_changed(self) -> None:
        sp = self.sendspin
        if (sp is not None and self.use_preview_audio and self._clock is not None
                and getattr(sp, "stream_edge", None) and sp.stream_edge_at != self._edge_seen):
            self._edge_seen = sp.stream_edge_at
            view = self._clock.note_stream(sp.stream_edge_at, sp.stream_edge, sp.group_state)
            if view.notify and self.track is not None:
                self._apply_view(view)
        super()._preview_changed()

    def _apply_queue(self, queue: dict[str, Any] | None, seek_event: bool = False) -> None:
        """MA's queue report through the transport rule: no jump after a seek, and a paused
        Sendspin queue (reported idle with its item kept) stays paused with its lyrics."""
        assert self.ma is not None
        track = track_from_queue(queue)
        if queue is None or track is None:
            self._clock = None
            if not self._apply_tv_track():
                super()._apply_queue(None)
            return
        if queue.get("state") not in ("playing", "paused") and (self.track is None or self.track["id"] != track["id"]):
            # MA reports a paused Sendspin queue as idle with its item kept, so idle counts as a
            # pause only for a track this session saw playing; an idle queue found as it is
            # (a leftover item from hours ago) is stopped.
            self._clock = None
            if not self._apply_tv_track():
                super()._apply_queue(None)
            return
        self._on_tv_track = False
        clock = self._transport_for(queue.get("queue_id"))
        _playing, position, at, _speed = self.ma.position(queue)
        view = clock.note_queue(time.time(), state=queue.get("state"), elapsed=position, at=at,
                                item_id=(queue.get("current_item") or {}).get("queue_item_id") or track["id"])
        if not view.showing:
            if not self._apply_tv_track():
                super()._apply_queue(None)
            return
        if self.track is None or self.track["id"] != track["id"]:
            self.track = track
            self.album_palette = None
            self._beats = None
            self._apply_view(view, force=True)
            log.info("%s track changed", self.room)
            self._set_score(None, "searching", None)
            self.engine.send({"type": "score", "track_id": track["id"], "score": None})
            if self._score_task:
                self._score_task.cancel()
            self._score_task = asyncio.create_task(self._build_score(track))
            return
        self.track.update({k: v for k, v in track.items() if v is not None})
        self._apply_view(view)

    # -- music an app on the TV itself plays (protocol v2 now_playing) -------
    def note_now_playing(self, viewer: str, info: dict[str, Any]) -> None:
        """The TV reports its own media session (the Spotify TV app). Used only while Music
        Assistant has nothing playing for this room: metadata-only mode with lyrics."""
        title = str(info.get("title") or "").strip()
        if not title or info.get("playing") is None:
            self._tv_playing = None
        else:
            self._tv_playing = dict(info, received=time.time())
        if self.ma is not None and self.ma.status == "connected":
            self._ma_changed("tv", None)
        else:
            self._apply_tv_track()
            self.state_changed()

    def _apply_tv_track(self) -> bool:
        np = self._tv_playing
        if np is None or time.time() - np.get("received", 0) > 30 or (
                not np.get("playing") and time.time() - np.get("received", 0) > 600):
            if self._on_tv_track:
                self._on_tv_track = False
                super()._apply_queue(None)
            return False
        artist = str(np.get("artist") or "").strip()
        title = str(np.get("title") or "").strip()
        duration = (float(np["duration_ms"]) / 1000) if isinstance(np.get("duration_ms"), (int, float)) and np["duration_ms"] > 0 else None
        track_id = "tv:" + "|".join((str(np.get("app") or ""), artist, title))
        position = float(np.get("position_ms") or 0) / 1000
        at = float(np.get("at") or time.time())
        playing = bool(np.get("playing"))
        if self.track is None or self.track.get("id") != track_id:
            self.track = {"id": track_id, "title": title, "artist": artist, "first_artist": artist.split(",")[0].strip(),
                          "album": np.get("album"), "duration": duration, "media_type": "track",
                          "image_url": None, "source": "tv"}
            self.album_palette = None
            self._beats = None
            self.playing = playing
            self.anchor = at - position
            self.paused_position = position
            self.position_at = at
            log.info("%s follows the TV's own player (%s)", self.room, np.get("app") or "app")
            self._set_score(None, "searching", None)
            self.send_transport()
            self.engine.send({"type": "score", "track_id": track_id, "score": None})
            if self._score_task:
                self._score_task.cancel()
            self._score_task = asyncio.create_task(self._build_score(self.track))
        else:
            new_anchor = at - position
            moved = playing != self.playing or (playing and (self.anchor is None or abs(new_anchor - self.anchor) > 0.05)) \
                or (not playing and abs(position - self.paused_position) > 0.05)
            self.playing = playing
            self.position_at = at
            if playing:
                self.anchor, _ = ease_anchor(self.anchor, new_anchor, follow="ease") if self.anchor is not None else (new_anchor, True)
            else:
                self.paused_position = position
                self.anchor = new_anchor
            if moved:
                self.send_transport()
        self._on_tv_track = True
        return True

    def _apply_view(self, view: Any, force: bool = False) -> None:
        was_playing = self.playing
        self.position_at = view.at
        self.playing = bool(view.playing)
        send = force or was_playing != self.playing
        if self.playing and view.anchor is not None:
            if force or view.snap or self.anchor is None or not was_playing:
                send = send or self.anchor is None or abs(view.anchor - self.anchor) > 0.002
                self.anchor = view.anchor
            else:
                diff = view.anchor - self.anchor
                self.position_jitter = 0.9 * self.position_jitter + 0.1 * abs(diff)
                self.anchor, moved = ease_anchor(self.anchor, view.anchor,
                                                 follow="exact" if self.use_preview_audio else "ease")
                send = send or moved
        else:
            if abs(view.position - self.paused_position) > 0.05:
                send = True
            self.paused_position = view.position
            self.anchor = view.at - view.position
        if send:
            self.send_transport()

    # -- who to follow, and grouping ----------------------------------------
    def _player_facts(self) -> list[dict[str, Any]]:
        ma = self.ma
        if ma is None:
            return []
        facts = []
        for order, (pid, player) in enumerate((getattr(ma, "players", {}) or {}).items()):
            if not isinstance(player, dict):
                continue
            if player.get("available") is False or player.get("enabled") is False:
                continue
            queue = ma.queue_for_player(pid) if hasattr(ma, "queue_for_player") else None
            state = (queue or {}).get("state") or player.get("playback_state") or player.get("state") or "idle"
            elapsed = None
            if isinstance(queue, dict) and state == "playing" and queue.get("elapsed_time") is not None:
                try:
                    elapsed = float(queue["elapsed_time"])
                except (TypeError, ValueError):
                    elapsed = None
            facts.append({
                "id": str(pid),
                "name": player.get("display_name") or player.get("name") or pid,
                "state": state,
                "synced_to": player.get("synced_to") or "",
                "elapsed": elapsed,
                "order": order,
            })
        return facts

    def _choose_configured(self, players: list[dict[str, Any]]) -> str | None:
        """Auto / chosen source. ``players`` is the MA picker list; facts come from the raw players."""
        del players
        listening = choose_listening(
            self._player_facts(),
            room_ids=list(self.mapping.players),
            silent_ids=set(getattr(self.ma, "silent_players", ()) or ()),
            current_id=self.player_id,
            source=self._source or "auto",
        )
        was_here = self._here()
        self._listening = listening
        if self._here() != was_here:
            self.engine.send({"type": "here", "here": self._here()})
        return listening.get("player_id")

    def _here(self) -> bool:
        """The music shown is this room's own (its speaker, a chosen player or the TV's app),
        not another room's that Auto follows. The "auto" overlay shows the icon when it is not."""
        if not hasattr(self, "_listening") or not hasattr(self, "_on_tv_track"):
            return True                 # still being built
        return self._listening_now().get("why") != "house"

    def send_transport(self) -> None:
        super().send_transport()
        if self.room != PREVIEW_ROOM:
            self.engine.send({"type": "here", "here": self._here()})

    def _ma_changed(self, kind: str, object_id: str | None) -> None:
        """Same follow-up as the portal, but each room watches its own queue and may group."""
        ma = self.ma
        if ma is None:
            return
        if ma.status != "connected":
            self.state_changed()
            return
        players = ma.player_list()
        pick = self.control["player_pick"]
        picked = pick if pick and any(p["id"] == pick for p in players) else None
        self.preview_id = find_ma_player(ma.players, self.sendspin.client_id) if self.sendspin else None
        if self.room != PREVIEW_ROOM:
            chosen = self._choose_configured(players)
        elif picked is not None:
            chosen = picked
        else:
            playing = [p for p in players if p["state"] == "playing"]
            if self.preview_id and any(p["id"] == self.preview_id for p in playing):
                chosen = self.preview_id
            elif playing and (self.player_id is None or not any(p["id"] == self.player_id for p in playing)):
                chosen = playing[0]["id"]
            elif self.player_id and any(p["id"] == self.player_id for p in players):
                chosen = self.player_id
            elif players:
                chosen = players[0]["id"]
            else:
                chosen = None
        if chosen != self.player_id:
            self.player_id = chosen
            log.info("%s following player %s", self.room, chosen)
        queue = ma.queue_for_player(chosen) if chosen else None
        self._watched_queue = queue.get("queue_id") if queue else None
        if hasattr(ma, "set_watch"):
            ma.set_watch(self.room, self._watched_queue)
        else:
            ma.watch_queue = self._watched_queue
        preview_queue = ma.queue_for_player(self.preview_id) if self.preview_id else None
        self.use_preview_audio = bool(
            queue and preview_queue and queue.get("queue_id") == preview_queue.get("queue_id"))
        if self.tap:
            self.tap.set_player(queue.get("queue_id") if queue and not self.use_preview_audio else None)
        self._apply_queue(queue, seek_event=(kind == "queue_time"))
        if self.sendspin:
            self.sendspin.poke()
        if self.preview_id:
            ma.silent_players.add(self.preview_id)
        self._note_membership()
        self._check_group()
        if self.active and not self._closing:
            try:
                asyncio.get_running_loop().create_task(self.maybe_group())
            except RuntimeError:
                pass
        self.state_changed()

    async def _refresh_queue(self) -> None:
        ma = self.ma
        if ma is None or ma.status != "connected" or not self._watched_queue:
            return
        try:
            queue = await ma.command("player_queues/get", queue_id=self._watched_queue)
        except Exception:
            return
        if queue and queue.get("queue_id"):
            ma.queues[queue["queue_id"]] = queue
            self._ma_changed("queue", queue["queue_id"])

    def _engine_status(self, msg: dict[str, Any]) -> None:
        if msg.get("type") in ("hello", "looks") and (msg.get("settings") is True or "catalogue" in msg):
            self.engine_info["settings"] = True
            self._engine_echoes_settings = True
        if "catalogue" in msg:
            self.engine_info["catalogue"] = msg.get("catalogue")
        super()._engine_status(msg)

    def state_changed(self) -> None:
        self._notify(CHANGE_STATE)
        super().state_changed()

    def _flush_state(self) -> None:
        super()._flush_state()
        self._publish_bridge()

    def _after_ma_change(self) -> None:
        if self.preview_id and self.ma is not None:
            self.ma.silent_players.add(self.preview_id)
        self._note_membership()
        if not self.active or self._closing:
            return
        try:
            asyncio.get_running_loop().create_task(self.maybe_group())
        except RuntimeError:
            return

    def _followed_leader(self) -> str | None:
        pid = self.player_id
        if not pid or self.ma is None:
            if self.room == PREVIEW_ROOM:
                return self._saved_leader
            return self.mapping.group_with
        player = self.ma.players.get(pid) or {}
        synced = player.get("synced_to") or player.get("active_group") or ""
        if synced and synced not in ("", pid):
            return str(synced)
        return str(pid)

    def _leader_accepts_us(self, leader_id: str) -> bool:
        if self.ma is None:
            return False
        from .rooms import can_group_with_silent
        ours = set(getattr(self.ma, "silent_players", ()) or ())
        if self.preview_id:
            ours.add(self.preview_id)
        if not ours:
            return False
        return can_group_with_silent(self.ma.players.get(leader_id) or {}, ours)

    def _group_target(self) -> str | None:
        if self._closing:
            return None
        if self.room == PREVIEW_ROOM:
            # The preview joins only the group the owner put it in (remembered in
            # cache/preview_group.json). Joining whatever it follows would move it out of that
            # group, and _note_membership would then forget the owner's choice.
            if self._saved_leader and self._leader_accepts_us(self._saved_leader):
                return self._saved_leader
            return None
        if self.mapping.grouping != "auto":
            return None
        leader = self._followed_leader()
        if leader and self._leader_accepts_us(leader):
            return leader
        if self.room == PREVIEW_ROOM and self._saved_leader and self._leader_accepts_us(self._saved_leader):
            return self._saved_leader
        return None

    def _leader_state(self, leader_id: str) -> str:
        ma = self.ma
        if ma is None or not hasattr(ma, "queue_for_player"):
            return "idle"
        queue = ma.queue_for_player(leader_id)
        state = (queue or {}).get("state") or (ma.players.get(leader_id) or {}).get("playback_state") or "idle"
        return state if state in ("playing", "paused") else "idle"

    def _leader_playing(self, leader_id: str) -> bool:
        return self._leader_state(leader_id) == "playing"

    def _note_membership(self) -> None:
        if not self.persist_preview_group or self.room != PREVIEW_ROOM or not self.preview_id or self.ma is None:
            return
        player = self.ma.players.get(self.preview_id) or {}
        leader = player.get("synced_to") or player.get("active_group")
        if leader in ("", self.preview_id):
            leader = None
        if self._observed_leader is _UNSEEN:
            self._observed_leader = leader
            if leader:
                self._saved_leader = leader
                write_preview_leader(leader)
            return
        if leader != self._observed_leader:
            self._observed_leader = leader
            self._saved_leader = leader
            write_preview_leader(leader)

    def _cancel_group_retry(self) -> None:
        if self._group_handle is not None:
            self._group_handle.cancel()
            self._group_handle = None

    def _schedule_group_retry(self) -> None:
        if self._closing or not self.active or self._group_handle is not None:
            return
        delay = self._group_backoff
        self._group_backoff = min(self._group_backoff * 2, GROUP_RETRY_MAX)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._group_handle = loop.call_later(delay, self._fire_group_retry)

    def _fire_group_retry(self) -> None:
        self._group_handle = None
        if self._closing or not self.active:
            return
        asyncio.create_task(self.maybe_group())

    def _check_group(self) -> None:
        """Notice when MA drops our silent player, and back off instead of regrouping immediately.

        An idle leader (Bedroom Speaker on 2026-11-30) drops the member within a few seconds.
        A playing leader keeps it. Regrouping on every drop is the loop.
        """
        if self._closing or not self._group_ok or not self.active or self.ma is None or not self.preview_id:
            return
        if time.monotonic() - getattr(self, "_grouped_at", 0.0) < 5.0:
            return      # MA's player update after the command may not show the group yet
        leader = self.grouped_leader
        player = self.ma.players.get(self.preview_id) or {}
        held = bool(leader and player and (
            player.get("synced_to") == leader or player.get("active_group") == leader))
        if held:
            if time.monotonic() - getattr(self, "_grouped_at", 0.0) >= GROUP_HOLD_RESET:
                self._group_backoff = GROUP_RETRY_SECONDS
            return
        if not leader:
            return
        log.info("room %s: silent player left the group of %s; backing off", self.room, leader)
        self._group_ok = False
        self.grouped_leader = None
        self._schedule_group_retry()

    async def maybe_group(self) -> None:
        """Group with the followed leader when it is playing or paused. Never after shutdown."""
        if self._closing or not self.active or self.hub is None or getattr(self, "_grouping", False):
            return
        self._grouping = True
        try:
            await self._maybe_group()
        finally:
            self._grouping = False

    async def _leave_group(self, silent: str) -> None:
        ma = self.ma
        if ma is None or not silent or not hasattr(ma, "ungroup_silent"):
            return
        if silent not in getattr(ma, "silent_players", ()):
            return
        try:
            await ma.ungroup_silent(silent)
        except Exception as err:
            log.warning("ungroup %s (%s): %s", self.room, silent, err)
        self._group_ok = False
        self.grouped_leader = None

    async def _maybe_group(self) -> None:
        if self._closing or not self.active:
            return
        ma = self.ma
        if ma is None or not hasattr(ma, "group_silent"):
            return
        self._ensure_sendspin()
        player = self.sendspin
        if player is not None:
            silent = find_ma_player(getattr(ma, "players", {}) or {}, getattr(player, "client_id", None))
            if silent:
                self.preview_id = silent
                ma.silent_players.add(silent)
        leader = self._group_target()
        state = self._leader_state(leader) if leader else "idle"
        if not leader or state == "idle":
            if self._group_ok and self.preview_id:
                if self._idle_since is None:
                    self._idle_since = time.monotonic()
                elif time.monotonic() - self._idle_since >= IDLE_UNGROUP_AFTER:
                    silent = self.preview_id
                    log.info("room %s: leader %s idle; leaving the group", self.room, self.grouped_leader)
                    await self._leave_group(silent)
                    self._idle_since = None
                else:
                    self._schedule_group_retry()
            return
        self._idle_since = None
        if self._group_ok and self.grouped_leader == leader:
            return
        if self._group_ok and self.grouped_leader and self.grouped_leader != leader:
            await self._leave_group(self.preview_id or "")
            if self._closing:
                return
        if not self.preview_id or self._closing:
            return
        captured = self.preview_id
        try:
            await ma.group_silent(captured, leader)
        except PermissionError:
            log.warning("room %s: refused to group %s", self.room, captured)
            return
        except Exception as err:
            log.warning("room %s: group with %s failed: %s", self.room, leader, err)
            if not self._closing:
                self._schedule_group_retry()
            return
        if self._closing or not self.active:
            log.info("room %s: grouped during shutdown; leaving %s", self.room, leader)
            await self._leave_group(captured)
            return
        self._group_ok = True
        self._grouped_at = time.monotonic()
        self.grouped_leader = leader
        self._cancel_group_retry()
        log.info("room %s: silent player %s grouped with %s", self.room, captured, leader)


class Hub:
    """Shared services and the room sessions. Implements ``RoomProvider``."""

    def __init__(self, cfg: dict[str, Any], engine_mode: str) -> None:
        self.cfg = cfg
        self.engine_mode = engine_mode
        self.token = read_token(cfg)
        self.lyrics = LyricsFetcher(ROOT / "cache" / "lyrics", enabled=bool(cfg.get("lrclib", True)))
        self.scores = ScoreCache(ROOT / "cache" / "scores")
        self.aligner = AlignService(ROOT, cfg)    # one alignment worker for every room
        self.ma: MAClient | None = None
        self.bridge: Any = None
        self.release_grace = RELEASE_GRACE
        rooms_path = cfg.get("rooms_file")
        self._rooms_path = Path(rooms_path) if rooms_path else ROOT / "config" / "rooms.json"
        if not self._rooms_path.is_absolute():
            self._rooms_path = ROOT / self._rooms_path
        self.file_rooms = load_room_file(self._rooms_path)
        if rooms_path and self._rooms_path.is_file():
            configure_rooms(load_rooms_block(self._rooms_path))
        self.mappings = resolve_rooms(self.file_rooms, [], set())
        self.saved_settings = {room: default_settings(cfg) for room in ALL_ROOMS}
        self.stream = Health(budget_mp=_pixel_budget(cfg))
        self.pinned: dict[str, str] = {}
        self.pinned_forced: set[str] = set()
        self.device_rules: Any = None   # tests pass a private store; None is the process file
        self._open_retries: dict[str, asyncio.Task] = {}
        self.opener: Any = None
        self._opener_built = False
        self._open_tasks: dict[str, asyncio.Task] = {}
        self._open_reports: dict[str, dict[str, Any]] = {}
        self._fail_handles: dict[str, asyncio.TimerHandle] = {}
        self._gone_handles: dict[str, asyncio.TimerHandle] = {}
        self._restore_handles: dict[str, asyncio.TimerHandle] = {}
        self._empty_since: dict[str, float] = {}
        self.sessions: dict[str, RoomSession] = {}
        self.preview = self._new_session(PREVIEW_ROOM)
        self.sessions[PREVIEW_ROOM] = self.preview
        self._release_tasks: dict[str, asyncio.Task] = {}
        self._tasks: list[asyncio.Task] = []

    def _new_session(self, room: str) -> RoomSession:
        return RoomSession(
            self.cfg, self.engine_mode, room=room, hub=self, mapping=self.mappings[room],
        )

    def known_room(self, room: str) -> bool:
        return canonical_room(room) is not None

    def refresh_mappings(self) -> None:
        silent: set[str] = set()
        if self.ma is not None:
            silent.update(self.ma.silent_players)
        self.mappings = resolve_rooms(self.file_rooms, list((self.ma.players if self.ma else {}).values()), silent)
        for room, session in self.sessions.items():
            before = session.mapping.grouping if session.mapping else None
            session.mapping = self.mappings[room]
            session.display_offset_ms = float(self.mappings[room].display_offset_ms)
            if before != session.mapping.grouping and not session.active:
                session.publish_off()   # the audio mode it will use is known now

    def _fan_ma(self, kind: str, object_id: str | None) -> None:
        self.refresh_mappings()
        self._push_sources()
        for session in list(self.sessions.values()):
            if session.ma is None:
                session.ma = self.ma
            if session.active or session.room == PREVIEW_ROOM:
                session._ma_changed(kind, object_id)

    def _start_ma(self) -> None:
        if self.ma is not None or not self.token:
            return
        self.ma = MAClient(self.cfg["ma_url"], self.token, self._fan_ma)
        for session in self.sessions.values():
            session.ma = self.ma
            session.token = self.token
        self._tasks.append(asyncio.create_task(self.ma.run()))

    async def _wait_for_token(self) -> None:
        while not self.token:
            await asyncio.sleep(10)
            self.token = read_token(self.cfg)
        log.info("Music Assistant token found; connecting")
        self._start_ma()
        for session in self.sessions.values():
            session.token = self.token
            session.control["source"] = "live"
        self.preview.state_changed()

    def _bridge(self) -> Any:
        # Opt-in: only the installed service (config/local.json "ha": true) may be the house's
        # bridge. Test instances on other ports would otherwise share its MQTT client id and
        # throw it off the broker every second.
        if self.cfg.get("ha") is not True:
            return None
        login = Path(self.cfg.get("mqtt_login_file") or "config/mqtt_login")
        if not login.is_absolute():
            login = ROOT / login
        if not login.is_file():
            log.info("HA bridge off (no mqtt login file)")
            return None
        try:
            from .ha_bridge import HABridge
        except ImportError:
            log.info("HA bridge off (portal.ha_bridge is not available)")
            return None
        host = self.cfg.get("mqtt_host") or self.cfg.get("ha_host") or "homeassistant.local"
        port = int(self.cfg.get("mqtt_port") or self.cfg.get("ha_port") or 1883)
        # a Home Assistant long-lived access token (plain text, or JSON with "token")
        token_file = Path(self.cfg.get("ha_token_file") or HA_TOKEN_FILE)
        if not token_file.is_absolute():
            token_file = ROOT / token_file
        hub_url = self.cfg.get("hub_url") or f"http://{lan_address()}:{int(self.cfg.get('port') or 8787)}"
        cache = ROOT / "cache" / "ha_settings.json"
        return HABridge(
            str(host), int(port), str(login), str(hub_url), self.on_ha, str(cache), str(token_file),
            on_all=self.on_all, open_event=str(self.cfg.get("ha_open_event") or "tv_visualizer_command"),
        )

    async def on_ha(self, room: str, values: dict[str, Any]) -> None:
        canonical = canonical_room(room)
        if canonical is None or not isinstance(values, dict):
            return
        origin = values.get("_origin")
        clean = {key: values[key] for key in SETTING_KEYS if key in values}
        current = dict(self.saved_settings.get(canonical) or default_settings(self.cfg))
        session = self.sessions.get(canonical)
        if session is not None:
            current = session.settings()
        merged, err = validate_values(
            clean, current, known_preset_ids(session) if session else set(PRESETS_BY_ID) | {"auto"},
        )
        if err or merged is None:
            log.info("ignoring HA settings for %s: %s", canonical, err)
        else:
            self.saved_settings[canonical] = merged
            if session is not None:
                session.install_settings(merged, to_engine=session.active)
                session.state_changed()
        if "showing" in values and origin == "ha":
            if values["showing"]:
                await self._start_owner_open(canonical)
            else:
                await self._start_owner_close(canonical)
            if session is not None and not values["showing"]:
                session._notify(CHANGE_SETTINGS)
        elif origin == "restore":
            if values.get("showing"):
                self._arm_restore_settle(canonical)
            return

    async def start(self, app: Any = None) -> None:
        self.bridge = self._bridge()
        if self.bridge is not None:
            try:
                await maybe_await(self.bridge.start())
                catalogue = public_catalogue()
                if hasattr(self.bridge, "set_catalogue"):
                    await maybe_await(self.bridge.set_catalogue(catalogue))
                for room in list(ALL_ROOMS):
                    stored = {}
                    if hasattr(self.bridge, "settings"):
                        stored = await maybe_await(self.bridge.settings(room)) or {}
                    if isinstance(stored, dict) and stored:
                        await self.on_ha(room, {**stored, "_origin": "restore"})
            except Exception:
                log.exception("HA bridge failed to start; continuing without it")
                self.bridge = None
        self._build_opener()
        for room in ROOMS:
            if room not in self.sessions:
                self.sessions[room] = self._new_session(room)
            self.sessions[room].publish_off()
        if self.token:
            self._start_ma()
        else:
            log.warning("no Music Assistant token; rooms stay on the demo until one appears")
            self._tasks.append(asyncio.create_task(self._wait_for_token()))
        await self.preview.start_room()
        self._tasks.append(asyncio.create_task(self._policy_loop()))

    async def shutting_down(self, app: Any = None) -> None:
        for session in list(self.sessions.values()):
            session.engine.stopping()
            for ws in list(session.ws_clients):
                try:
                    await ws.close(code=1001, message=b"portal stopping")
                except (ConnectionError, RuntimeError):
                    pass

    async def stop(self, app: Any = None) -> None:
        for room in list(self._open_retries):
            self._cancel_open_retry(room)
        for task in list(self._open_tasks.values()):
            task.cancel()
        self._open_tasks.clear()
        for store in (self._fail_handles, self._gone_handles, self._restore_handles):
            for handle in list(store.values()):
                handle.cancel()
            store.clear()
        for task in list(self._release_tasks.values()):
            task.cancel()
        self._release_tasks.clear()
        for session in list(self.sessions.values()):
            session.persist_preview_group = False
        for session in list(self.sessions.values()):
            try:
                await session.stop_room()
            except Exception:
                log.exception("stopping %s", session.room)
        for task in self._tasks:
            task.cancel()
        self._tasks.clear()
        if self.ma is not None:
            await self.ma.stop()
        if self.bridge is not None:
            try:
                await maybe_await(self.bridge.stop())
            except Exception:
                log.exception("stopping the HA bridge")
        await self.lyrics.close()
        await self.aligner.close()

    async def acquire(self, room: str, viewer: str, caps: dict[str, Any] | None) -> RoomSession:
        canonical = canonical_room(room)
        if canonical is None:
            raise KeyError(room)
        pending = self._release_tasks.pop(canonical, None)
        if pending is not None:
            pending.cancel()
        session = self.sessions.get(canonical)
        if session is None:
            session = self._new_session(canonical)
            self.sessions[canonical] = session
            if self.ma is not None:
                session.ma = self.ma
        if isinstance(caps, dict):
            session.note_caps(viewer, caps)
            self._cancel_open_retry(canonical)
        try:
            if not session.active:
                await session.start_room()
            session._viewers.add(viewer)
            session._life += 1
            self._empty_since.pop(canonical, None)
            session.state_changed()
            return session
        except BaseException:
            if viewer not in session._viewers:
                session.drop_caps(str(viewer))
            if session.active and not session._viewers:
                self._empty_since[canonical] = time.monotonic()
                self._schedule_release(canonical, session)
            raise

    async def release(self, room: str, viewer: str) -> None:
        canonical = canonical_room(room)
        if canonical is None:
            return
        session = self.sessions.get(canonical)
        if session is None:
            return
        session.drop_caps(viewer)
        session.client_stats.pop(str(viewer), None)   # a gone TV's counters would never move again
        session._viewers.discard(viewer)
        session.state_changed()
        if canonical == PREVIEW_ROOM or session._viewers:
            self._empty_since.pop(canonical, None)
            return
        self._empty_since.setdefault(canonical, time.monotonic())
        self._schedule_release(canonical, session)

    def _schedule_release(self, room: str, session: RoomSession) -> None:
        pending = self._release_tasks.pop(room, None)
        if pending is not None and not pending.done():
            pending.cancel()
        life = session._life

        async def later() -> None:
            try:
                await asyncio.sleep(self.release_grace)
            except asyncio.CancelledError:
                return
            current = self.sessions.get(room)
            if current is None or current._life != life or current._viewers or current._stop_started:
                return
            await current.stop_room()

        self._release_tasks[room] = asyncio.create_task(later())

    async def _reap_idle(self) -> None:
        """Stop a room that has had no viewer for the grace period, even if its timer was lost."""
        now = time.monotonic()
        for room, session in list(self.sessions.items()):
            if room == PREVIEW_ROOM or not session.active or session._stop_started:
                self._empty_since.pop(room, None)
                continue
            if session._viewers:
                self._empty_since.pop(room, None)
                continue
            since = self._empty_since.setdefault(room, now)
            if now - since < self.release_grace:
                continue
            task = self._release_tasks.pop(room, None)
            if task is not None and not task.done():
                task.cancel()
            await session.stop_room()
            self._empty_since.pop(room, None)

    def _player_rows(self) -> list[dict[str, Any]]:
        if self.ma is None:
            return []
        sample = next(iter(self.sessions.values()), None)
        if sample is not None:
            return sample._player_facts()
        return []

    def _push_sources(self) -> None:
        if self.ma is None:
            return
        facts = self._player_rows()
        silent = set(getattr(self.ma, "silent_players", ()) or ())
        for room in ROOMS:
            mapping = self.mappings.get(room)
            options = source_options(facts, room_ids=list(mapping.players) if mapping else [], silent_ids=silent)
            session = self.sessions.get(room)
            if session is not None and session._source_options != options:
                session._source_options = options
                session._notify(hub_api.CHANGE_OPTIONS)
            bridge = self.bridge
            if bridge is not None and hasattr(bridge, "set_sources"):
                try:
                    bridge.set_sources(room, [{"id": item["id"], "name": item["name"]} for item in options])
                except Exception:
                    log.exception("publishing sources for %s", room)

    def _build_opener(self) -> None:
        if self._opener_built or self.opener is not None:
            self._opener_built = True
            return
        self._opener_built = True
        if self.cfg.get("ha") is not True:
            return
        block = self.cfg.get("tv_open")
        if block is False:
            return
        if not isinstance(block, dict):
            block = {}
        from .tv_open import TvOpener
        devices = Path(block.get("devices") or "config/tvs.json")
        if not devices.is_absolute():
            devices = ROOT / devices
        hub_url = self.cfg.get("hub_url") or f"http://{lan_address()}:{int(self.cfg.get('port') or 8787)}"
        ha_host = self.cfg.get("ha_host") or self.cfg.get("mqtt_host") or "homeassistant.local"
        token_file = Path(self.cfg.get("ha_token_file") or HA_TOKEN_FILE)
        if not token_file.is_absolute():
            token_file = ROOT / token_file
        self.opener = TvOpener(
            devices_path=str(devices), hub_url=str(hub_url),
            adb=bool(block.get("adb", True)), ir_wake=bool(block.get("ir_wake", True)),
            cache_path=ROOT / "cache" / "tv_hosts.json", wake=self._wake_tv,
            ha_url=str(self.cfg.get("ha_url") or f"http://{ha_host}:8123"),
            token_file=str(token_file), scan_lan=bool(block.get("scan_lan", False)),
        )

    async def _wake_tv(self, wake: dict[str, Any]) -> bool:
        bridge = self.bridge
        if bridge is None or not hasattr(bridge, "call_service"):
            return False
        service = wake.get("service") if isinstance(wake, dict) else None
        data = wake.get("data") if isinstance(wake, dict) else None
        try:
            return bool(await maybe_await(bridge.call_service(service, data or {})))
        except Exception:
            log.warning("IR wake failed")
            return False

    def _showing_on(self, room: str) -> bool:
        session = self.sessions.get(room)
        if session is not None:
            return bool(session.settings().get("showing"))
        return bool((self.saved_settings.get(room) or {}).get("showing"))

    def _arm(self, store: dict[str, asyncio.TimerHandle], room: str, delay: float, fn: Any) -> None:
        self._disarm(store, room)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        def fire() -> None:
            store.pop(room, None)
            asyncio.create_task(fn(room))

        store[room] = loop.call_later(delay, fire)

    def _disarm(self, store: dict[str, asyncio.TimerHandle], room: str) -> None:
        handle = store.pop(room, None)
        if handle is not None:
            handle.cancel()

    def note_room_visible(self, room: str) -> None:
        self._disarm(self._fail_handles, room)
        self._disarm(self._gone_handles, room)
        self._disarm(self._restore_handles, room)

    def note_room_hidden(self, room: str) -> None:
        session = self.sessions.get(room)
        if session is None or session._any_visible() or not session._seen_tv:
            return
        if not self._showing_on(room):
            return
        self._arm(self._gone_handles, room, VISIBLE_GONE_S, self._switch_off)

    def _arm_restore_settle(self, room: str) -> None:
        self._arm(self._restore_handles, room, VISIBLE_GONE_S, self._switch_off)

    async def _switch_off(self, room: str) -> None:
        session = self.sessions.get(room)
        if session is not None and session._any_visible():
            return
        if not self._showing_on(room):
            return
        await self._force_off(room, None, None)

    async def _open_failed(self, room: str) -> None:
        session = self.sessions.get(room)
        if session is not None and session._any_visible():
            return
        if not self._showing_on(room):
            return
        await self._force_off(room, "open_failed", self._fail_reason(self._open_reports.get(room)))

    def _fail_reason(self, report: dict[str, Any] | None) -> str:
        reason = (report or {}).get("reason")
        if reason == "unreachable":
            return "unreachable"
        if reason == "launcher_not_running":
            return "launcher not running"
        if reason == "asleep":
            return "asleep"
        steps = (report or {}).get("steps") or []
        if "ping_ok_no_adb" in steps:
            return "unreachable"
        if "am_start_failed" in steps or "am_start_denied" in steps:
            return "launcher not running"
        return "asleep"

    async def _force_off(self, room: str, status: str | None, reason: str | None) -> None:
        current = dict(self.saved_settings.get(room) or default_settings(self.cfg))
        session = self.sessions.get(room)
        if session is not None:
            current = session.settings()
        current["showing"] = False
        self.saved_settings[room] = current
        if session is not None:
            session.install_settings(current, to_engine=session.active)
            if status:
                session._status_override = status
                session._status_reason = reason
                session._publish_bridge()
            else:
                session._status_override = None
                session._status_reason = None
                session.publish_off()
        bridge = self.bridge
        if bridge is None:
            return
        if session is None and hasattr(bridge, "publish_status"):
            try:
                bridge.publish_status(room, {
                    "status": status or "off", "reason": reason or "", "showing": False, "viewers": 0,
                })
            except Exception:
                log.exception("publishing off for %s", room)
        if getattr(bridge, "connected", False) and hasattr(bridge, "write"):
            try:
                await maybe_await(bridge.write(room, {"showing": False}))
            except Exception:
                log.exception("clearing the switch for %s", room)

    async def _fire_launcher(self, room: str, action: str) -> None:
        bridge = self.bridge
        if bridge is None or not hasattr(bridge, "fire_launcher"):
            return
        try:
            await maybe_await(bridge.fire_launcher(room, action))
        except Exception:
            log.exception("launcher %s for %s", action, room)

    async def _start_owner_open(self, room: str) -> None:
        self._disarm(self._restore_handles, room)
        self._cancel_open_retry(room)
        self._arm(self._fail_handles, room, OPEN_FAIL_S, self._open_failed)
        self._open_reports[room] = {"ok": None, "reason": "opening", "steps": [], "at": time.time()}
        session = self.sessions.get(room)
        if session is not None:
            session.open_report = self._open_reports[room]
        fired = asyncio.Event()

        async def fire() -> None:
            await self._fire_launcher(room, "open")
            fired.set()

        previous = self._open_tasks.pop(room, None)
        if previous is not None and not previous.done():
            previous.cancel()
        self._open_tasks[room] = asyncio.create_task(self._run_open(room, fire))
        try:
            await asyncio.wait_for(fired.wait(), 5)
        except asyncio.TimeoutError:
            log.warning("launcher open for %s did not finish", room)

    async def _run_open(self, room: str, fire: Any) -> None:
        try:
            self._build_opener()
            if self.opener is None:
                await fire()
                report = {"ok": True, "reason": "event_only", "steps": ["event"], "at": time.time()}
            else:
                opened = await self.opener.open_room(room, fire)
                report = opened.as_dict()
            self._open_reports[room] = report
            session = self.sessions.get(room)
            if session is not None:
                session.open_report = report
                session.state_changed()
        except asyncio.CancelledError:
            return
        except Exception:
            log.exception("opener failed for %s", room)
            self._open_reports[room] = {"ok": False, "reason": "unreachable", "steps": [], "at": time.time()}

    async def _start_owner_close(self, room: str) -> None:
        self._disarm(self._fail_handles, room)
        self._disarm(self._gone_handles, room)
        self._disarm(self._restore_handles, room)
        self._cancel_open_retry(room)
        task = self._open_tasks.pop(room, None)
        if task is not None and not task.done():
            task.cancel()
        await self._fire_launcher(room, "close")

    async def on_all(self, action: str) -> None:
        """HA's open-all / close-all buttons. Same path as the owner turning each switch."""
        showing = action == "open"
        for room in ROOMS:
            bridge = self.bridge
            if bridge is not None and hasattr(bridge, "write"):
                try:
                    await maybe_await(bridge.write(room, {"showing": showing}))
                except Exception:
                    log.exception("all-rooms switch %s", room)
            await self.on_ha(room, {"showing": showing, "_origin": "ha"})

    def _plan(self, now: float, pending: str | None = None):
        """Allocate every active TV room, plus a room that is about to start."""
        keep: list[str] = []
        for room, session in self.sessions.items():
            if room == PREVIEW_ROOM:
                continue
            if not session.active and room != pending:
                self.stream.drop(room)
                continue
            self.stream.ensure(room, session.eligible_ladder(), session._started_at or now)
            keep.append(room)
        for room in list(self.stream.rooms):
            if room not in keep:
                self.stream.drop(room)
        return self.stream.decide(now)

    async def _policy_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(1.0)
                try:
                    self._policy_tick()
                    await self._reap_idle()
                except Exception:
                    log.exception("stream policy")
        except asyncio.CancelledError:
            return

    def ladder_for(self, room: str) -> list[Rung]:
        """The rungs a pin is allowed to name. A live session uses its viewers' ladder."""
        session = self.sessions.get(room)
        if session is not None and room != PREVIEW_ROOM:
            return session.eligible_ladder()
        mapping = self.mappings.get(room)
        overrides = self.cfg.get("tv_rungs") if isinstance(self.cfg.get("tv_rungs"), dict) else None
        return ceiling(None, mapping, tv_rungs=overrides)

    def set_rung_pin(self, room: Any, rung: str | None, force: bool = False) -> dict[str, Any]:
        """Pin a room to one ladder rung, or clear the pin when ``rung`` is None.

        The pin is memory only. It has to name a rung on the room's eligible ladder, or with
        ``force`` any rung the room's TVs can decode (to measure a TV at a rung the policy
        would not choose, e.g. H.264 on an HEVC TV, or 2160p on a 1080p panel).
        """
        canonical = canonical_room(room if isinstance(room, str) else None)
        if canonical is None or canonical == PREVIEW_ROOM:
            return {"ok": False, "error": "unknown_room"}
        session = self.sessions.get(canonical)
        if force and session is not None:
            ladder = [item.name for item in session.decodable_ladder()]
        else:
            ladder = [item.name for item in self.ladder_for(canonical)]
        if rung is None:
            self.pinned.pop(canonical, None)
            self.pinned_forced.discard(canonical)
            return {"ok": True, "room": canonical, "pinned": None, "ladder": ladder}
        if not isinstance(rung, str) or rung not in ladder:
            return {"ok": False, "error": "unknown_rung", "room": canonical, "ladder": ladder}
        if force:
            self.pinned_forced.add(canonical)
        else:
            self.pinned_forced.discard(canonical)
        self.pinned[canonical] = rung
        return {"ok": True, "room": canonical, "pinned": rung, "ladder": ladder}

    def _pinned_plan(self, plan: Any, active: list[RoomSession], now: float,
                     prior: dict[str, tuple[Any, Any]]) -> None:
        """Force each pin through, and repack the other rooms around those pixels.

        Health has already recorded the second. A pin does not move because of it.
        The pinned pixels still count, so another room may have to step down, and
        nothing else about the pin does.
        """
        pinned: dict[str, Rung] = {}
        for session in active:
            name = self.pinned.get(session.room)
            if not name:
                continue
            ladder = (session.decodable_ladder() if session.room in self.pinned_forced
                      else session.eligible_ladder())
            rung = _rung_named(ladder, name)
            if rung is not None:
                pinned[session.room] = rung
        if not pinned:
            return
        budget_px = float(self.stream.budget_mp) * 1_000_000
        pinned_px = sum(rung.pixels for rung in pinned.values())
        offers = []
        for session in active:
            if session.room in pinned:
                continue
            state = self.stream.rooms.get(session.room)
            if state is not None and state.ladder:
                offers.append(state)
        index: dict[str, int] = {}
        start: dict[str, int] = {}
        for state in offers:
            last = max(0, len(state.ladder) - 1)
            chosen = min(last, max(0, int(state.cap)))
            index[state.room] = chosen
            start[state.room] = chosen
        guard = 0
        while guard < 64:
            guard += 1
            total = pinned_px + sum(state.ladder[index[state.room]].pixels for state in offers)
            if total <= budget_px:
                break
            movable = [state for state in offers if index[state.room] < len(state.ladder) - 1]
            if not movable:
                break
            victim = max(movable, key=lambda state: (
                state.ladder[index[state.room]].pixels, state.started_at,
            ))
            index[victim.room] += 1
        n = len(offers) + len(pinned)
        for room, rung in pinned.items():
            plan[room] = rung
            plan.reasons[room] = "pinned for testing"
        for state in offers:
            chosen = index[state.room]
            plan[state.room] = state.ladder[chosen]
            plan.reasons[state.room] = _neighbor_reason(state, chosen, start[state.room], n)
        allocated = 0
        for session in active:
            state = self.stream.rooms.get(session.room)
            rung = plan.get(session.room)
            if state is None or not isinstance(rung, Rung):
                continue
            idx = 0
            for i, item in enumerate(state.ladder):
                if item.name == rung.name:
                    idx = i
                    break
            prev_applied, prev_climbed = prior.get(session.room, (None, None))
            if prev_applied is not None and idx < prev_applied:
                state.climbed_at = now
            elif prev_applied is not None and idx > prev_applied:
                state.climbed_at = None
            else:
                state.climbed_at = prev_climbed
            state.applied = idx
            state.reason = plan.reasons.get(session.room, state.reason)
            allocated += rung.pixels
        self.stream._allocated_px = allocated

    def _policy_tick(self, now: float | None = None) -> None:
        """Feed health, share the GPU, and hand over at most one room. Step-downs first."""
        now = time.monotonic() if now is None else now
        active: list[RoomSession] = []
        for room, session in list(self.sessions.items()):
            if room == PREVIEW_ROOM or not session.active:
                self.stream.drop(room)
                continue
            if self.stream.ensure(room, session.eligible_ladder(), session._started_at or now):
                self.stream.note_switch(room, now)
            self.stream.feed(room, now, session.delivery_sample())
            active.append(session)
        if not active:
            return
        self.stream.finish(now)
        if any(getattr(session.engine, "handover", None) for session in active):
            return
        prior = {
            room: (state.applied, state.climbed_at)
            for room, state in self.stream.rooms.items()
        }
        plan = self.stream.decide(now)
        self._pinned_plan(plan, active, now, prior)
        downs: list[tuple[RoomSession, Rung, str]] = []
        ups: list[tuple[RoomSession, Rung, str]] = []
        for session in active:
            chosen = plan.get(session.room)
            if chosen is None or not hasattr(session.engine, "retarget"):
                continue
            current = getattr(session.engine, "rung", None)
            move = _rung_move(current if isinstance(current, Rung) else None, chosen, session.eligible_ladder())
            reason = plan.reasons.get(session.room) or ""
            if move == "same":
                if reason and reason != session._shown_reason:
                    session._shown_reason = reason
                    session.state_changed()
                continue
            (downs if move == "down" else ups).append((session, chosen, reason))
        if downs:
            downs.sort(key=lambda item: (
                item[0].engine.rung.pixels if isinstance(getattr(item[0].engine, "rung", None), Rung) else 0,
                item[0]._started_at,
            ), reverse=True)
        move_to = downs[0] if downs else (ups[0] if ups else None)
        if move_to is None:
            self._ask_decode_checks(active)
            return
        session, rung, reason = move_to
        session.engine.retarget(rung, reason, step_up=not downs)
        self.stream.note_switch(session.room, now)

    def publish_switch(self, room: str, showing: bool) -> None:
        """Retained switch state. This does not open or close a TV."""
        bridge = self.bridge
        if bridge is None or not hasattr(bridge, "write"):
            return
        try:
            result = bridge.write(room, {"showing": bool(showing)})
        except Exception:
            log.exception("publishing the switch for %s", room)
            return
        if asyncio.iscoroutine(result):
            asyncio.create_task(self._quiet_switch(result))

    async def _quiet_switch(self, coro: Any) -> None:
        try:
            await coro
        except Exception:
            log.exception("switch publish failed")

    def _ask_decode_checks(self, active: list[RoomSession]) -> None:
        """Ask each visible protocol-4 TV when the rules file wants a sample."""
        try:
            from .tv_stream import live_sessions
        except Exception:
            log.info("decode check requests unavailable", exc_info=True)
            return
        wall = time.time()
        for session in active:
            rung = getattr(session.engine, "rung", None)
            if not isinstance(rung, Rung):
                continue
            playing = session._status_word() == "playing"
            for viewer, caps in list(session._viewer_caps.items()):
                if not session._visible.get(viewer) or not isinstance(caps, dict):
                    continue
                try:
                    protocol = int(caps.get("protocol") or 1)
                except (TypeError, ValueError):
                    protocol = 1
                if protocol < 4:
                    continue
                if not session._renders_through_texture(viewer):
                    # Reading a SurfaceView picture back needs a setOutputSurface detour, which
                    # returned blank frames on a Fire TV Stick 4K and garbage on an onn 4K box:
                    # its verdicts are not evidence. Only TVs on the texture path are checked.
                    continue
                device = session._device(viewer, caps)
                try:
                    spec = needs_check(
                        device, rung, wall, playing=playing, store=session._rules_store(),
                    )
                except Exception:
                    log.info("decode check lookup failed", exc_info=True)
                    continue
                if not spec:
                    continue
                mark_requested(device, rung, wall, store=session._rules_store())
                kind = spec.get("kind")
                if isinstance(kind, str):
                    session._check_kinds[viewer] = kind
                for sock in live_sessions(session.room):
                    if getattr(sock, "viewer", None) != viewer:
                        continue
                    if int(getattr(sock, "protocol", 1) or 1) < 4:
                        continue
                    asyncio.create_task(sock.request_decode_check(spec))

    def _cancel_open_retry(self, room: str) -> None:
        task = self._open_retries.pop(room, None)
        if task is not None and not task.done():
            task.cancel()

    def _schedule_open_retry(self, room: str) -> None:
        """HA turned the picture on. Say so again until a TV actually connects."""
        self._cancel_open_retry(room)
        try:
            self._open_retries[room] = asyncio.create_task(self._retry_open(room))
        except RuntimeError:
            return

    async def _retry_open(self, room: str) -> None:
        started = time.monotonic()
        try:
            for delay in OPEN_RETRY_AT:
                remaining = float(delay) - (time.monotonic() - started)
                if remaining > 0:
                    await asyncio.sleep(remaining)
                if self._open_retry_done(room):
                    return
                log.info("no TV hello for %s; sending visualizer open again at +%.0fs", room, delay)
                bridge = self.bridge
                if bridge is not None and hasattr(bridge, "fire_launcher"):
                    try:
                        await maybe_await(bridge.fire_launcher(room, "open"))
                    except Exception:
                        log.exception("launcher open retry for %s", room)
        except asyncio.CancelledError:
            return

    def _open_retry_done(self, room: str) -> bool:
        session = self.sessions.get(room)
        if session is not None and session._viewer_caps:
            return True
        if session is not None:
            return not bool(session.settings().get("showing"))
        return not bool((self.saved_settings.get(room) or {}).get("showing"))

    def room_blob(self, room: str) -> dict[str, Any]:
        session = self.sessions.get(room)
        mapping = self.mappings[room].public() if room in self.mappings else {}
        if session is None:
            pin = self.pinned.get(room)
            return {
                "running": False, "viewers": 0,
                "settings": dict(self.saved_settings.get(room) or default_settings(self.cfg)),
                "state": None, "mapping": mapping, "client_stats": {},
                "stream": {"pinned": pin} if pin else None,
            }
        return {
            "running": bool(session.active),
            "viewers": len(session._viewers),
            "settings": session.settings(),
            "state": session.state(),
            "mapping": mapping,
            "client_stats": dict(session.client_stats),
            "stream": session.stream_blob(),
            "open": session.open_report or self._open_reports.get(room),
            "auto": session.autopick.describe(session.track),     # Auto's pick and reason (autopick.py)
        }

    def api_state(self) -> dict[str, Any]:
        snap = self.preview.snapshot()
        snap["rooms"] = {room: self.room_blob(room) for room in ALL_ROOMS}
        connected = bool(self.bridge is not None and getattr(self.bridge, "connected", False))
        snap["ha"] = {"connected": connected}
        snap["audio_mode"] = self.preview.audio_mode()
        secrets = {self.token} if self.token else set()
        return scrub(snap, secrets)
