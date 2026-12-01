"""Home Assistant bridge: one small MQTT device per TV, HA as the authority.

The Pi that runs Home Assistant has 1 GB of RAM and records every state change,
so this bridge stays small on purpose. Each room gets the visualizer switch, a
preset, an overlay, four colour slots, brightness, lyric offset, and a handful
of sensors that move only when something actually changed (and at most every
10 s). There is no
``suggested_area``: an area action such as "turn off the bedroom lights" must
not touch these.

Retained state topics are the store. On connect we subscribe and wait (up to
``restore_timeout``, or until every retained setting has arrived) before
publishing discovery or availability. Anything the broker does not have falls
back to ``cache_path``, then to the defaults. The cache is only a fallback;
a value HA has retained always wins.

The listener receives ``_origin`` ``"restore"`` for that startup snapshot (a
restored ``showing`` is not a request to open the TV) and ``"ha"`` for a real
command. ``write`` publishes the same retained states for a change that came
from the TV or the browser and does not call the listener.

Nothing in here opens a TV by itself. ``fire_launcher`` is a separate call the
hub makes when a real HA command turns a room on or off.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Callable

import aiohttp
from paho.mqtt.enums import CallbackAPIVersion, MQTTErrorCode

from portal.hub_api import OVERLAY_NAMES, ROOMS
from vizengine import presets

log = logging.getLogger("portal.ha_bridge")

USER_AGENT = "tv-visualizer/0.1"
HA_STATUS_TOPIC = "homeassistant/status"
ONLINE = "online"
OFFLINE = "offline"

# Topics and unique ids use these keys. Entity object ids match docs/tv-protocol.md 3.8
# (lyric offset's entity id drops the ``_ms``).
_ENTITIES: tuple[tuple[str, str, str, str], ...] = (
    ("showing", "switch", "showing", "Visualizer"),
    ("preset", "select", "preset", "Preset"),
    ("overlay", "select", "overlay", "Overlay"),
    ("no_lyrics_icon", "switch", "no_lyrics_icon", "Icon for songs without lyrics"),
    ("source", "select", "source", "Music source"),
    ("color_1", "light", "color_1", "Colour 1"),
    ("color_2", "light", "color_2", "Colour 2"),
    ("color_3", "light", "color_3", "Colour 3"),
    ("color_4", "light", "color_4", "Colour 4"),
    ("brightness", "number", "brightness", "Brightness"),
    ("lyric_offset_ms", "number", "lyric_offset", "Lyric offset"),
    ("status", "sensor", "status", "Status"),
    ("track", "sensor", "track", "Now playing"),
    ("current_preset", "sensor", "current_preset", "Current preset"),
    ("audio_mode", "sensor", "audio_mode", "Audio mode"),
)
_BY_KEY = {key: (component, object_id, name) for key, component, object_id, name in _ENTITIES}
COLOR_KEYS = ("color_1", "color_2", "color_3", "color_4")
WRITABLE = (
    "showing", "preset", "overlay", "no_lyrics_icon", "source", *COLOR_KEYS, "brightness", "lyric_offset_ms",
)
AUTO_SOURCE = "Auto"
SENSOR_KEYS = ("status", "track", "current_preset", "audio_mode")

# A known-good four-colour palette (the same swatch the TV menu offers) so a
# slot that has never been set still switches on to a real colour.
DEFAULT_RGB = (
    (255, 106, 0),
    (255, 210, 63),
    (58, 134, 255),
    (131, 56, 236),
)

AUDIO_NAMES = {
    "real": "Real audio",
    "metadata": "Track metadata",
    "demo": "Demo",
}

_STATUS_VALUE = "{{ value_json.state }}"
_STATUS_ATTRS = (
    "{{ {'audio_mode': value_json.audio_mode, 'source': value_json.source, "
    "'viewers': value_json.viewers, 'stream': value_json.stream, 'tv': value_json.tv, "
    "'reason': value_json.reason} | tojson }}"
)
_AUDIO_ATTRS = "{{ {'mode': value_json.mode} | tojson }}"
_HUB_ATTRS = "{{ {'url': value_json.url} | tojson }}"

_QUEUED_RC = (int(MQTTErrorCode.MQTT_ERR_SUCCESS), int(MQTTErrorCode.MQTT_ERR_NO_CONN))
_ROOM_ID = re.compile(r"[a-z0-9_]+")
_SUFFIX = re.compile(r"_[A-Za-z0-9_]+")
_TOKEN_DEFAULT = "config/ha_token"
OPEN_EVENT = "tv_visualizer_command"   # HA event fired to open or close a room's TV app


def _dumps(payload: dict) -> str:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def _snap(value: float, step: int, lo: int, hi: int) -> int:
    """Nearest step inside lo..hi. Halves round away from zero's side via +0.5."""
    value = min(float(hi), max(float(lo), value))
    n = int((value - lo) / step + 0.5)
    return min(hi, max(lo, lo + n * step))


def _byte(value: Any) -> int:
    n = int(round(float(value)))
    return max(0, min(255, n))


def _with_brightness(r: int, g: int, b: int, brightness: int) -> str:
    """``#rrggbb`` of the raw channels scaled by ``brightness / 255``."""
    scale = brightness / 255.0

    def channel(v: int) -> int:
        return max(0, min(255, int(v * scale + 0.5)))

    return f"#{channel(r):02x}{channel(g):02x}{channel(b):02x}"


def _hex_channels(color: str) -> tuple[int, int, int] | None:
    norm = presets.norm_color(color)
    if not norm:
        return None
    return int(norm[1:3], 16), int(norm[3:5], 16), int(norm[5:7], 16)


def _parse_color_list(value: Any) -> list[str] | None:
    if isinstance(value, str):
        value = [part for part in value.split(",") if part.strip()]
    if not isinstance(value, (list, tuple)):
        return None
    out: list[str] = []
    for item in value:
        if isinstance(item, str):
            norm = presets.norm_color(item)
            if norm:
                out.append(norm)
        if len(out) >= presets.MAX_COLORS:
            break
    return out


def _canon(settings: dict) -> tuple:
    return (
        settings.get("preset"),
        settings.get("overlay"),
        bool(settings.get("no_lyrics_icon", True)),
        tuple(settings.get("colors") or ()),
        round(float(settings.get("brightness", 0)) * 100),
        int(settings.get("lyric_offset_ms", 0)),
        bool(settings.get("showing")),
        settings.get("source") or "auto",
    )


def _reason_failed(reason_code: Any) -> bool:
    try:
        return int(reason_code) != 0
    except (TypeError, ValueError):
        return bool(getattr(reason_code, "is_failure", True))


def _read_login(path: str) -> tuple[str, str] | None:
    """Two lines, username then password. The values never appear in a log or an error."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) < 2 or not lines[0] or not lines[1]:
        return None
    return lines[0], lines[1]


def _read_token(path: str) -> str | None:
    """A Home Assistant long-lived access token from ``path``: the whole file as plain text, or JSON
    with ``token`` (or ``homeAssistant.token``). Never log the value or a parse error (a JSON error
    quotes the file)."""
    try:
        text = Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    token: Any = text
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return None
        token = data.get("token") if isinstance(data, dict) else None
        if token is None and isinstance(data, dict) and isinstance(data.get("homeAssistant"), dict):
            token = data["homeAssistant"].get("token")
    if not isinstance(token, str) or not token.strip() or any(ch in token.strip() for ch in "\r\n "):
        return None
    return token.strip()


def _default_light(index: int) -> dict[str, Any]:
    r, g, b = DEFAULT_RGB[index]
    return {"on": False, "r": r, "g": g, "b": b, "brightness": 255}


def _light_message(light: dict) -> dict[str, Any]:
    return {
        "state": "ON" if light["on"] else "OFF",
        "brightness": int(light["brightness"]),
        "color_mode": "rgb",
        "color": {"r": int(light["r"]), "g": int(light["g"]), "b": int(light["b"])},
    }


class HABridge:
    """MQTT discovery + retained settings for the TV visualizer rooms.

    ``client_factory`` (no arguments) lets tests inject a paho-like client.
    Callbacks from that client are handed to the asyncio loop with
    ``loop.call_soon_threadsafe``; the paho network loop stays in paho's thread.
    """

    def __init__(self, host: str, port: int, login_file: str, hub_url: str,
                 on_change: Callable[..., Any], cache_path: str,
                 token_file: str = _TOKEN_DEFAULT, client_factory: Callable[[], Any] | None = None,
                 *, rooms: dict[str, str] | None = None, id_suffix: str = "",
                 name_prefix: str = "", ha_url: str | None = None,
                 restore_timeout: float = 2.0, connect_timeout: float = 8.0,
                 publish_timeout: float = 3.0, sensor_min_interval: float = 10.0,
                 on_all: Callable[..., Any] | None = None, open_event: str = OPEN_EVENT) -> None:
        if any(ch in host for ch in "\r\n"):
            raise ValueError("bad broker host")
        self._host = host
        self._port = int(port)
        self._login_file = login_file
        self._hub_url = hub_url.rstrip("/")
        self._on_change = on_change
        self._cache_path = Path(cache_path)
        self._token_file = token_file
        if not re.fullmatch(r"[a-z0-9_]{1,64}", open_event or ""):
            raise ValueError("open_event must be a lowercase HA event type")
        self._open_event = open_event
        self._client_factory = client_factory
        self._rooms = self._check_rooms(rooms if rooms is not None else dict(ROOMS))
        if id_suffix and not _SUFFIX.fullmatch(id_suffix):
            raise ValueError("id_suffix must be empty or _identifier")
        self._id_suffix = id_suffix
        self._name_prefix = name_prefix
        self._ha_url = (ha_url or f"http://{host}:8123").rstrip("/")
        self._restore_timeout = restore_timeout
        self._connect_timeout = connect_timeout
        self._publish_timeout = publish_timeout
        self._sensor_min_interval = sensor_min_interval
        self._on_all = on_all

        self._root = "tv_visualizer" + id_suffix
        self._hub_node = "tv_visualizer_hub" + id_suffix
        self._availability_topic = f"{self._root}/hub/availability"
        self._hub_state_topic = f"{self._root}/hub/hub_url/state"

        self.connected = False
        self._client: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._running = False
        self._stopping = False
        self._wiped = False
        self._outage_logged = False
        self._gen = 0
        self._discovery_published = False
        self._announced = False
        self._snapshot: dict[str, tuple] = {}
        self._accept_retained = False
        self._seen: set[tuple[str, str]] = set()
        self._all_seen: asyncio.Event | None = None
        self._connack: asyncio.Event | None = None
        self._initial_ready: asyncio.Event | None = None
        self._waiters: dict[int, asyncio.Future] = {}
        self._early: dict[int, bool] = {}
        self._tasks: set[asyncio.Task] = set()
        self._sensor_sent: dict[tuple[str, str], str] = {}
        self._sensor_sent_at: dict[tuple[str, str], float] = {}
        self._sensor_desired: dict[tuple[str, str], str] = {}
        self._sensor_timers: dict[tuple[str, str], asyncio.TimerHandle] = {}
        self._sensor_model: dict[str, dict[str, Any]] = {}
        self._status_queue: list[tuple[str, dict]] = []
        self._sent_payload: dict[str, str] = {}
        self._source_names: dict[str, list[str]] = {}
        self._source_name_to_id: dict[str, dict[str, str]] = {}
        self._source_id_to_name: dict[str, dict[str, str]] = {}
        self._set_catalogue(presets.public_catalogue())
        self._state = {room: self._fresh(room) for room in self._rooms}

    def __repr__(self) -> str:
        return f"HABridge(host={self._host!r}, port={self._port}, connected={self.connected})"

    # --- identity ----------------------------------------------------------

    @staticmethod
    def _check_rooms(rooms: dict[str, str]) -> dict[str, str]:
        if not rooms:
            raise ValueError("at least one room")
        clean: dict[str, str] = {}
        for room, display in rooms.items():
            if not isinstance(room, str) or not _ROOM_ID.fullmatch(room):
                raise ValueError("bad room id")
            if not isinstance(display, str) or not display.strip() or any(ch in display for ch in "\r\n#"):
                raise ValueError("bad room name")
            clean[room] = display.strip()
        return clean

    @property
    def topic_root(self) -> str:
        return self._root

    @property
    def availability_topic(self) -> str:
        return self._availability_topic

    def _prefix(self, name: str) -> str:
        return f"{self._name_prefix}{name}" if self._name_prefix else name

    def _node(self, room: str) -> str:
        return f"tv_visualizer_{room}{self._id_suffix}"

    def _state_topic(self, room: str, key: str) -> str:
        return f"{self._root}/{room}/{key}/state"

    def _command_topic(self, room: str, key: str) -> str:
        return f"{self._root}/{room}/{key}/set"

    def entity_ids(self, room: str) -> dict[str, Any]:
        """The ``state.ha`` map from docs/tv-protocol.md 3.8."""
        return {
            "preset": f"select.visualizer_{room}_preset",
            "overlay": f"select.visualizer_{room}_overlay",
            "no_lyrics_icon": f"switch.visualizer_{room}_no_lyrics_icon",
            "colors": [f"light.visualizer_{room}_color_{i}" for i in range(1, 5)],
            "brightness": f"number.visualizer_{room}_brightness",
            "lyric_offset_ms": f"number.visualizer_{room}_lyric_offset",
            "showing": f"switch.visualizer_{room}_showing",
            "source": f"select.visualizer_{room}_source",
        }

    def entity_index(self) -> list[dict[str, Any]]:
        """Discovery records this bridge would publish (also what the check script lists)."""
        index = []
        for topic, cfg in self._iter_configs():
            index.append({
                "name": cfg["name"],
                "default_entity_id": cfg["default_entity_id"],
                "unique_id": cfg["unique_id"],
                "config_topic": topic,
                "state_topic": cfg.get("state_topic"),
                "command_topic": cfg.get("command_topic"),
            })
        return index

    def retained_topics(self) -> list[str]:
        topics = [self._availability_topic]
        seen = set(topics)
        for topic, cfg in self._iter_configs():
            for item in (topic, cfg.get("state_topic")):
                if item and item not in seen:
                    seen.add(item)
                    topics.append(item)
        for room in self._rooms:
            for key in SENSOR_KEYS:
                item = self._state_topic(room, key)
                if item not in seen:
                    seen.add(item)
                    topics.append(item)
        return topics

    # --- catalogue and settings --------------------------------------------

    def set_catalogue(self, catalogue: list[dict]) -> None:
        """Replace the preset list and, once discovery is up, republish the preset selects."""
        self._set_catalogue(catalogue)
        if self._loop is not None and self._discovery_published and not self._stopping:
            self._hop(self._spawn, self._republish_presets())

    def set_sources(self, room: str, options: list[dict]) -> bool:
        """Replace one room's Music source choices. Republish that select only when the names change.

        ``options`` is ``{"id", "name"}`` including ``auto`` / ``Auto``. Returns whether the
        option list changed.
        """
        if room not in self._state or not isinstance(options, list):
            return False
        names: list[str] = []
        name_to_id: dict[str, str] = {}
        id_to_name: dict[str, str] = {}
        for item in options:
            if not isinstance(item, dict):
                continue
            pid = item.get("id")
            name = item.get("name")
            if not isinstance(pid, str) or not pid or not isinstance(name, str) or not name:
                continue
            if name in name_to_id:
                continue
            name_to_id[name] = pid
            id_to_name[pid] = name
            names.append(name)
        if AUTO_SOURCE not in name_to_id:
            names.insert(0, AUTO_SOURCE)
            name_to_id[AUTO_SOURCE] = "auto"
            id_to_name.setdefault("auto", AUTO_SOURCE)
        changed = names != self._source_names.get(room)
        self._source_names[room] = names
        self._source_name_to_id[room] = name_to_id
        self._source_id_to_name[room] = id_to_name
        pending = self._state[room].pop("source_pending", None)
        if isinstance(pending, str):
            resolved = self._source_id(room, pending)
            if resolved:
                self._state[room]["source"] = resolved
        if changed and self._loop is not None and self._discovery_published and not self._stopping:
            self._hop(self._spawn, self._republish_source(room))
        return changed

    def _source_id(self, room: str, text: str) -> str | None:
        raw = text.strip()
        if raw in (AUTO_SOURCE, "auto"):
            return "auto"
        mapped = (self._source_name_to_id.get(room) or {}).get(raw)
        if mapped:
            return mapped
        if raw in (self._source_id_to_name.get(room) or {}):
            return raw
        return None

    def _source_name(self, room: str, pid: str) -> str:
        if not pid or pid == "auto":
            return AUTO_SOURCE
        return (self._source_id_to_name.get(room) or {}).get(pid) or pid

    def _set_catalogue(self, catalogue: list[dict] | None) -> None:
        entries = []
        if catalogue:
            for entry in catalogue:
                if isinstance(entry, dict) and isinstance(entry.get("id"), str) and isinstance(entry.get("name"), str):
                    entries.append({"id": entry["id"], "name": entry["name"]})
        if not entries:
            entries = [{"id": p["id"], "name": p["name"]} for p in presets.public_catalogue()]
        self._catalogue = entries
        self._id_to_name: dict[str, str] = {}
        self._name_to_id: dict[str, str] = {}
        options: list[str] = []
        seen: set[str] = set()
        for entry in entries:
            self._id_to_name[entry["id"]] = entry["name"]
            self._name_to_id[entry["name"]] = entry["id"]
            if entry["name"] not in seen:
                seen.add(entry["name"])
                options.append(entry["name"])
        self._option_names = options

    def _fresh(self, room: str) -> dict[str, Any]:
        del room
        base = presets.normalize({})
        return {
            "preset": base["preset"],
            "overlay": base["overlay"],
            "no_lyrics_icon": base["no_lyrics_icon"],
            "brightness_pct": _snap(base["brightness"] * 100, 5, 0, 100),
            "lyric_offset_ms": 0,
            "showing": False,
            "source": "auto",
            "lights": {key: _default_light(i) for i, key in enumerate(COLOR_KEYS)},
        }

    def settings(self, room: str) -> dict[str, Any]:
        st = self._state.get(room)
        if st is None:
            return {}
        return {
            "preset": st["preset"],
            "overlay": st["overlay"],
            "no_lyrics_icon": bool(st.get("no_lyrics_icon", True)),
            "colors": self._colors(room),
            "brightness": st["brightness_pct"] / 100,
            "lyric_offset_ms": int(st["lyric_offset_ms"]),
            "showing": bool(st["showing"]),
            "source": st.get("source") or "auto",
        }

    def _colors(self, room: str) -> list[str]:
        lights = self._state[room]["lights"]
        out = []
        for key in COLOR_KEYS:
            light = lights[key]
            if light["on"]:
                out.append(_with_brightness(light["r"], light["g"], light["b"], light["brightness"]))
        return out

    def _assign_colors(self, room: str, colors: list[str]) -> None:
        """A colours list from the TV/browser: the first N slots on at full brightness, the rest off.

        Slots that are already showing this exact list are left alone, so writing HA's own
        effective colours back does not flatten a slot's raw colour and brightness.
        """
        if colors == self._colors(room):
            return
        lights = self._state[room]["lights"]
        for i, key in enumerate(COLOR_KEYS):
            if i < len(colors):
                channels = _hex_channels(colors[i])
                assert channels is not None
                r, g, b = channels
                lights[key].update(on=True, r=r, g=g, b=b, brightness=255)
            else:
                lights[key]["on"] = False

    # --- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        """Connect, restore, then publish discovery. Returns even if the broker is down."""
        if self._running:
            return
        self._running = True
        self._stopping = False
        self._loop = asyncio.get_running_loop()
        self._connack = asyncio.Event()
        self._initial_ready = asyncio.Event()
        self._load_cache()
        login = _read_login(self._login_file)
        if login is None:
            log.warning("MQTT login file is missing or unreadable; the bridge will stay offline")
            await self._announce_restore()
            if not self._initial_ready.is_set():
                self._initial_ready.set()
            return
        try:
            client = self._client_factory() if self._client_factory else self._new_client()
            self._arm(client, login)
            client.connect_async(self._host, self._port, keepalive=60)
            client.loop_start()
        except Exception:
            log.warning("MQTT client failed to start; the bridge will stay offline")
            self._client = None
            await self._announce_restore()
            return
        self._client = client
        try:
            await asyncio.wait_for(self._connack.wait(), self._connect_timeout)
        except asyncio.TimeoutError:
            self._log_outage("MQTT broker unavailable; retrying")
            await self._announce_restore()
            return
        await self._initial_ready.wait()

    def _new_client(self) -> Any:
        import paho.mqtt.client as mqtt
        client = mqtt.Client(
            callback_api_version=CallbackAPIVersion.VERSION2,
            client_id=self._hub_node,
            protocol=mqtt.MQTTv311,
        )
        client.suppress_exceptions = True
        # A down broker must not grow an unbounded queue of sensor updates.
        client.max_queued_messages_set(64)
        client.reconnect_delay_set(min_delay=1, max_delay=30)
        return client

    def _arm(self, client: Any, login: tuple[str, str]) -> None:
        username, password = login
        client.username_pw_set(username, password)
        del password
        client.will_set(self._availability_topic, OFFLINE, qos=1, retain=True)
        if self._client_factory:
            # The real constructor already set this; a fake should record the same call.
            reconnect = getattr(client, "reconnect_delay_set", None)
            if reconnect is not None:
                reconnect(1, 30)
        client.on_connect = self._cb_connect
        client.on_connect_fail = self._cb_connect_fail
        client.on_disconnect = self._cb_disconnect
        client.on_message = self._cb_message
        client.on_publish = self._cb_publish

    async def stop(self) -> None:
        """Publish availability ``offline`` (unless ``wipe`` already cleared it) and disconnect."""
        if not self._running and self._client is None:
            self._stopping = True
            return
        self._stopping = True
        self._running = False
        self._gen += 1
        self._cancel_sensor_timers()
        current = asyncio.current_task()
        pending = [task for task in self._tasks if task is not current and not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        client = self._client
        if client is not None and self.connected and not self._wiped:
            await self._publish_many([(self._availability_topic, OFFLINE)])
        self.connected = False
        self._client = None
        if client is not None:
            try:
                client.disconnect()
            except Exception:
                log.warning("MQTT disconnect failed")
            loop_stop = getattr(client, "loop_stop", None)
            if loop_stop is not None:
                try:
                    await asyncio.to_thread(loop_stop)
                except Exception:
                    log.warning("MQTT loop stop failed")
        for event in (self._connack, self._initial_ready):
            if event is not None and not event.is_set():
                event.set()

    async def wipe(self) -> bool:
        """Drop retained discovery, state and availability for this bridge. The check script only."""
        topics = self.retained_topics()
        self._wiped = True
        self._discovery_published = False
        if not self.connected:
            return False
        return await self._publish_many([(topic, "") for topic in topics])

    # --- paho callbacks (any thread) -> the asyncio loop -------------------

    def _hop(self, fn: Callable, *args: Any) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(fn, *args)
        except RuntimeError:
            return

    def _spawn(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _cb_connect(self, client: Any, userdata: Any, flags: Any, reason_code: Any, properties: Any) -> None:
        del client, userdata, flags, properties
        self._hop(self._spawn, self._on_connect(reason_code))

    def _cb_connect_fail(self, client: Any, userdata: Any) -> None:
        del client, userdata
        self._hop(self._note_outage)

    def _cb_disconnect(self, client: Any, userdata: Any, flags: Any, reason_code: Any, properties: Any) -> None:
        del client, userdata, flags, reason_code, properties
        self._hop(self._note_disconnect)

    def _cb_message(self, client: Any, userdata: Any, message: Any) -> None:
        del client, userdata
        payload = message.payload.decode("utf-8", "replace") if isinstance(message.payload, (bytes, bytearray)) else str(message.payload)
        self._hop(self._on_message, message.topic, payload)

    def _cb_publish(self, client: Any, userdata: Any, mid: int, reason_code: Any, properties: Any) -> None:
        del client, userdata, properties
        self._hop(self._resolve_publish, mid, not _reason_failed(reason_code))

    def _note_outage(self) -> None:
        self.connected = False
        if not self._stopping:
            self._log_outage("MQTT broker unavailable; retrying")

    def _note_disconnect(self) -> None:
        self.connected = False
        if not self._stopping:
            self._log_outage("MQTT broker unavailable; retrying")

    def _log_outage(self, message: str) -> None:
        if not self._outage_logged:
            log.warning("%s", message)
            self._outage_logged = True

    def _resolve_publish(self, mid: int, ok: bool) -> None:
        fut = self._waiters.pop(mid, None)
        if fut is not None and not fut.done():
            fut.set_result(ok)
            return
        self._early[mid] = ok
        if len(self._early) > 200:
            self._early.pop(next(iter(self._early)))

    # --- session -----------------------------------------------------------

    def _subscribe(self) -> None:
        client = self._client
        if client is None:
            return
        client.subscribe(f"{self._root}/+/+/state", qos=1)
        client.subscribe(f"{self._root}/+/+/set", qos=1)
        client.subscribe(HA_STATUS_TOPIC, qos=1)

    async def _on_connect(self, reason_code: Any) -> None:
        if self._stopping:
            return
        if _reason_failed(reason_code):
            self.connected = False
            self._log_outage("MQTT connection refused")
            return
        self._gen += 1
        gen = self._gen
        self.connected = True
        self._outage_logged = False
        self._accept_retained = True
        self._seen = set()
        self._all_seen = asyncio.Event()
        if self._connack is not None and not self._connack.is_set():
            self._connack.set()
        try:
            self._subscribe()
            # Retained messages queued by the subscribe are applied on this yield.
            await asyncio.sleep(0)
            if gen != self._gen or self._stopping:
                return
            if self._all_seen is not None and not self._all_seen.is_set():
                try:
                    await asyncio.wait_for(self._all_seen.wait(), self._restore_timeout)
                except asyncio.TimeoutError:
                    pass
            await self._finish_restore(gen)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("MQTT session failed")
        finally:
            if gen == self._gen and self._initial_ready is not None and not self._initial_ready.is_set():
                # start() is waiting. Announce whatever we have so the hub is not stuck.
                if not self._announced:
                    await self._announce_restore()
                self._initial_ready.set()

    async def _finish_restore(self, gen: int) -> None:
        if self._stopping or gen != self._gen:
            return
        # Apply retained messages already queued, then stop accepting them so our
        # own state publishes (which the broker echoes) cannot overwrite a command.
        await asyncio.sleep(0)
        if self._stopping or gen != self._gen:
            return
        self._accept_retained = False
        self._save_cache()
        if self._client is not None and self.connected:
            ok = await self._publish_discovery_and_states()
            # Even a partial ack counts: a later HA birth republishes the lot.
            self._discovery_published = True
            if ok:
                log.info("Home Assistant bridge online (%d rooms)", len(self._rooms))
            else:
                log.warning("MQTT discovery was only partly acknowledged")
        if self._stopping or gen != self._gen:
            return
        await self._announce_restore()
        if self._initial_ready is not None and not self._initial_ready.is_set():
            self._initial_ready.set()

    def _expected_count(self) -> int:
        return len(self._rooms) * len(WRITABLE)

    def _on_message(self, topic: str, payload: str) -> None:
        if topic == HA_STATUS_TOPIC:
            self._spawn(self._on_ha_status(payload))
            return
        parsed = self._parse_topic(topic)
        if parsed is None:
            return
        kind, room, key = parsed
        if kind == "set":
            self._spawn(self._on_command(room, key, payload))
            return
        if kind == "state" and self._accept_retained and payload.strip():
            if self._apply_retained(room, key, payload):
                self._seen.add((room, key))
                if len(self._seen) >= self._expected_count() and self._all_seen is not None and not self._all_seen.is_set():
                    self._all_seen.set()

    def _parse_topic(self, topic: str) -> tuple[str, str, str] | None:
        prefix = self._root + "/"
        if not topic.startswith(prefix):
            return None
        parts = topic[len(prefix):].split("/")
        if len(parts) != 3:
            return None
        room, key, leaf = parts
        if room == "hub" and key in ("open_all", "close_all") and leaf == "set":
            return leaf, room, key
        if room not in self._rooms or key not in WRITABLE:
            return None
        if leaf in ("state", "set"):
            return leaf, room, key
        return None

    async def _on_ha_status(self, payload: str) -> None:
        if payload.strip().lower() != ONLINE or not self._discovery_published or self._stopping:
            return
        await self._publish_discovery_and_states()

    # --- retained restore and cache ----------------------------------------

    def _apply_retained(self, room: str, key: str, payload: str) -> bool:
        text = payload.strip()
        if not text:
            return False
        st = self._state[room]
        if key == "showing":
            value = text.upper()
            if value not in ("ON", "OFF"):
                return False
            st["showing"] = value == "ON"
            return True
        if key == "no_lyrics_icon":
            value = text.upper()
            if value not in ("ON", "OFF"):
                return False
            st["no_lyrics_icon"] = value == "ON"
            return True
        if key == "preset":
            pid = self._name_to_id.get(text)
            if pid is None and text in self._id_to_name:
                pid = text
            if pid is None:
                return False
            st["preset"] = pid
            return True
        if key == "overlay":
            pid = self._overlay_id(text)
            if pid is None:
                return False
            st["overlay"] = pid
            return True
        if key in COLOR_KEYS:
            return self._apply_light_json(st["lights"][key], text)
        if key == "brightness":
            try:
                st["brightness_pct"] = _snap(float(text), 5, 0, 100)
            except ValueError:
                return False
            return True
        if key == "lyric_offset_ms":
            try:
                st["lyric_offset_ms"] = _snap(float(text), 50, -2000, 2000)
            except ValueError:
                return False
            return True
        if key == "source":
            pid = self._source_id(room, text)
            if pid is None:
                st["source_pending"] = text
                return True
            st["source"] = pid
            return True
        return False

    def _apply_light_json(self, light: dict, text: str) -> bool:
        try:
            cmd = json.loads(text)
        except json.JSONDecodeError:
            return False
        if not isinstance(cmd, dict) or "state" not in cmd:
            return False
        state = str(cmd.get("state", "")).strip().upper()
        if state not in ("ON", "OFF"):
            return False
        color = cmd.get("color")
        if isinstance(color, dict):
            try:
                if "r" in color:
                    light["r"] = _byte(color["r"])
                if "g" in color:
                    light["g"] = _byte(color["g"])
                if "b" in color:
                    light["b"] = _byte(color["b"])
            except (TypeError, ValueError):
                return False
        if "brightness" in cmd:
            try:
                light["brightness"] = _byte(cmd["brightness"])
            except (TypeError, ValueError):
                return False
        light["on"] = state == "ON"
        return True

    def _overlay_id(self, text: str) -> str | None:
        raw = text.strip()
        if raw == "icons":
            raw = "icon"
        elif raw == "off":
            raw = "none"
        if raw in presets.OVERLAYS:
            return raw
        for key, name in OVERLAY_NAMES.items():
            if raw == name:
                return key
        return None

    def _load_cache(self) -> None:
        try:
            data = json.loads(self._cache_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        rooms = data.get("rooms") if isinstance(data, dict) else None
        if not isinstance(rooms, dict):
            return
        for room, blob in rooms.items():
            if room not in self._state or not isinstance(blob, dict):
                continue
            self._apply_cache_room(self._state[room], blob)

    def _apply_cache_room(self, st: dict, blob: dict) -> None:
        preset = blob.get("preset")
        if isinstance(preset, str) and preset in self._id_to_name:
            st["preset"] = preset
        overlay = blob.get("overlay")
        if isinstance(overlay, str) and overlay in presets.OVERLAYS:
            st["overlay"] = overlay
        if isinstance(blob.get("no_lyrics_icon"), bool):
            st["no_lyrics_icon"] = blob["no_lyrics_icon"]
        if "brightness_pct" in blob:
            try:
                st["brightness_pct"] = _snap(float(blob["brightness_pct"]), 5, 0, 100)
            except (TypeError, ValueError):
                pass
        elif "brightness" in blob:
            try:
                st["brightness_pct"] = _snap(float(blob["brightness"]) * 100, 5, 0, 100)
            except (TypeError, ValueError):
                pass
        if "lyric_offset_ms" in blob:
            try:
                st["lyric_offset_ms"] = _snap(float(blob["lyric_offset_ms"]), 50, -2000, 2000)
            except (TypeError, ValueError):
                pass
        if isinstance(blob.get("showing"), bool):
            st["showing"] = blob["showing"]
        source = blob.get("source")
        if isinstance(source, str) and source.strip():
            st["source"] = source.strip()
        lights = blob.get("lights")
        if isinstance(lights, dict):
            for key in COLOR_KEYS:
                item = lights.get(key)
                if isinstance(item, dict):
                    self._apply_cached_light(st["lights"][key], item)
        elif "colors" in blob:
            colors = _parse_color_list(blob.get("colors"))
            if colors is not None:
                # No per-slot record: the list is the on slots at full brightness.
                for i, key in enumerate(COLOR_KEYS):
                    light = st["lights"][key]
                    if i < len(colors):
                        channels = _hex_channels(colors[i])
                        if channels:
                            light.update(on=True, r=channels[0], g=channels[1], b=channels[2], brightness=255)
                    else:
                        light["on"] = False

    @staticmethod
    def _apply_cached_light(light: dict, item: dict) -> None:
        if isinstance(item.get("on"), bool):
            light["on"] = item["on"]
        for channel in ("r", "g", "b", "brightness"):
            if channel in item:
                try:
                    light[channel] = _byte(item[channel])
                except (TypeError, ValueError):
                    pass

    def _save_cache(self) -> None:
        document = {"version": 1, "rooms": {room: self._cache_room(room) for room in self._rooms}}
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._cache_path.with_suffix(self._cache_path.suffix + ".tmp")
            tmp.write_text(_dumps(document), encoding="utf-8")
            os.replace(tmp, self._cache_path)
        except OSError:
            log.warning("could not write the settings cache")

    def _cache_room(self, room: str) -> dict[str, Any]:
        st = self._state[room]
        return {
            "preset": st["preset"],
            "overlay": st["overlay"],
            "no_lyrics_icon": bool(st.get("no_lyrics_icon", True)),
            "brightness_pct": st["brightness_pct"],
            "lyric_offset_ms": st["lyric_offset_ms"],
            "showing": st["showing"],
            "source": st.get("source") or "auto",
            "lights": {key: dict(st["lights"][key]) for key in COLOR_KEYS},
        }

    async def _announce_restore(self) -> None:
        """Tell the hub once per startup, and again only if a later reconnect actually changed a room."""
        current = {room: self.settings(room) for room in self._rooms}
        if not self._announced:
            self._announced = True
            self._snapshot = {room: _canon(values) for room, values in current.items()}
            for room in self._rooms:
                await self._emit(room, {**current[room], "_origin": "restore"})
            return
        for room in self._rooms:
            canon = _canon(current[room])
            if self._snapshot.get(room) != canon:
                self._snapshot[room] = canon
                await self._emit(room, {**current[room], "_origin": "restore"})

    async def _emit(self, room: str, values: dict) -> None:
        safe = dict(values)
        if "colors" in safe:
            safe["colors"] = list(safe["colors"])
        try:
            result = self._on_change(room, safe)
            if inspect.isawaitable(result):
                await result
        except Exception as err:
            log.warning("settings listener failed for %s (%s)", room, type(err).__name__)

    # --- commands from HA --------------------------------------------------

    async def _on_command(self, room: str, key: str, payload: str) -> None:
        if self._stopping:
            return
        if room == "hub" and key in ("open_all", "close_all"):
            await self._press_all(key)
            return
        if room not in self._state:
            return
        result = self._apply_command(room, key, payload)
        if result is None:
            self._send(self._state_topic(room, key), self._state_payload(room, key))
            return
        self._save_cache()
        self._send(self._state_topic(room, key), self._state_payload(room, key))
        if result:
            await self._emit(room, {**result, "_origin": "ha"})

    async def _press_all(self, key: str) -> None:
        if self._on_all is None:
            return
        action = "open" if key == "open_all" else "close"
        try:
            result = self._on_all(action)
            if inspect.isawaitable(result):
                await result
        except Exception as err:
            log.warning("all-rooms %s failed (%s)", action, type(err).__name__)

    def _apply_command(self, room: str, key: str, payload: str) -> dict | None:
        """None = reject (republish the current state). {} = stored, settings model unchanged."""
        st = self._state[room]
        text = payload.strip()
        if key == "showing":
            value = text.upper()
            if value not in ("ON", "OFF"):
                return None
            showing = value == "ON"
            if st["showing"] == showing:
                return {}
            st["showing"] = showing
            return {"showing": showing}
        if key == "no_lyrics_icon":
            value = text.upper()
            if value not in ("ON", "OFF"):
                return None
            on = value == "ON"
            if st.get("no_lyrics_icon", True) == on:
                return {}
            st["no_lyrics_icon"] = on
            return {"no_lyrics_icon": on}
        if key == "preset":
            pid = self._name_to_id.get(text)
            if pid is None and text in self._id_to_name:
                pid = text
            if pid is None:
                return None
            if st["preset"] == pid:
                return {}
            st["preset"] = pid
            return {"preset": pid}
        if key == "source":
            pid = self._source_id(room, text)
            if pid is None:
                st["source_pending"] = text
                return {}
            if st.get("source") == pid:
                return {}
            st["source"] = pid
            return {"source": pid}
        if key == "overlay":
            pid = self._overlay_id(text)
            if pid is None:
                return None
            if st["overlay"] == pid:
                return {}
            st["overlay"] = pid
            return {"overlay": pid}
        if key == "brightness":
            try:
                pct = _snap(float(text), 5, 0, 100)
            except ValueError:
                return None
            if st["brightness_pct"] == pct:
                return {}
            st["brightness_pct"] = pct
            return {"brightness": pct / 100}
        if key == "lyric_offset_ms":
            try:
                ms = _snap(float(text), 50, -2000, 2000)
            except ValueError:
                return None
            if st["lyric_offset_ms"] == ms:
                return {}
            st["lyric_offset_ms"] = ms
            return {"lyric_offset_ms": ms}
        if key in COLOR_KEYS:
            return self._apply_light_command(room, key, text)
        return None

    def _apply_light_command(self, room: str, key: str, text: str) -> dict | None:
        try:
            cmd = json.loads(text)
        except json.JSONDecodeError:
            return None
        if not isinstance(cmd, dict) or not any(k in cmd for k in ("state", "color", "brightness")):
            return None
        light = self._state[room]["lights"][key]
        before = self._colors(room)
        if "color" in cmd:
            color = cmd["color"]
            if not isinstance(color, dict):
                return None
            try:
                if "r" in color:
                    light["r"] = _byte(color["r"])
                if "g" in color:
                    light["g"] = _byte(color["g"])
                if "b" in color:
                    light["b"] = _byte(color["b"])
            except (TypeError, ValueError):
                return None
        if "brightness" in cmd:
            try:
                light["brightness"] = _byte(cmd["brightness"])
            except (TypeError, ValueError):
                return None
        if "state" in cmd:
            state = str(cmd["state"]).strip().upper()
            if state not in ("ON", "OFF"):
                return None
            light["on"] = state == "ON"
        after = self._colors(room)
        if after != before:
            return {"colors": after}
        return {}

    # --- writes from the hub (TV menu / browser) ---------------------------

    async def write(self, room: str, values: dict[str, Any]) -> bool:
        """Publish ``values`` as retained state. Does not call the listener.

        True once every publish has been sent (QoS 1, ``on_publish`` within
        ``publish_timeout``). False if the broker does not take them in time.
        """
        if room not in self._state or not isinstance(values, dict):
            return False
        st = self._state[room]
        keys: list[str] = []
        if "preset" in values:
            pid = values["preset"]
            if isinstance(pid, str) and pid in self._id_to_name and pid != st["preset"]:
                st["preset"] = pid
                keys.append("preset")
        if "overlay" in values:
            pid = values["overlay"]
            if isinstance(pid, str) and pid in presets.OVERLAYS and pid != st["overlay"]:
                st["overlay"] = pid
                keys.append("overlay")
        if isinstance(values.get("no_lyrics_icon"), bool) and values["no_lyrics_icon"] != st.get("no_lyrics_icon", True):
            st["no_lyrics_icon"] = values["no_lyrics_icon"]
            keys.append("no_lyrics_icon")
        if "brightness" in values:
            try:
                pct = _snap(float(values["brightness"]) * 100, 5, 0, 100)
            except (TypeError, ValueError):
                pct = None
            if pct is not None and pct != st["brightness_pct"]:
                st["brightness_pct"] = pct
                keys.append("brightness")
        if "lyric_offset_ms" in values:
            try:
                ms = _snap(float(values["lyric_offset_ms"]), 50, -2000, 2000)
            except (TypeError, ValueError):
                ms = None
            if ms is not None and ms != st["lyric_offset_ms"]:
                st["lyric_offset_ms"] = ms
                keys.append("lyric_offset_ms")
        if "showing" in values and isinstance(values["showing"], bool) and values["showing"] != st["showing"]:
            st["showing"] = values["showing"]
            keys.append("showing")
        if "source" in values and isinstance(values["source"], str):
            pid = values["source"].strip()
            if pid and "\n" not in pid and "\r" not in pid and pid != st.get("source"):
                st["source"] = pid
                keys.append("source")
        if "colors" in values:
            colors = _parse_color_list(values["colors"])
            if colors is not None and colors != self._colors(room):
                self._assign_colors(room, colors)
                keys.extend(COLOR_KEYS)
        if not keys:
            return True
        self._save_cache()
        if not self.connected or self._client is None:
            return False
        pairs = [(self._state_topic(room, key), self._state_payload(room, key)) for key in keys]
        return await self._publish_many(pairs)

    # --- sensors -----------------------------------------------------------

    def publish_status(self, room: str, info: dict[str, Any]) -> None:
        """Update the read-only sensors. Position, lyrics and per-second stats are ignored.

        Publishes only when the sensor payload changed, and at most once per
        ``sensor_min_interval`` seconds per sensor (the latest value is sent
        when the window opens).
        """
        if room not in self._rooms or not isinstance(info, dict):
            return
        snapshot = dict(info)
        if self._loop is None:
            self._status_queue.append((room, snapshot))
            return
        self._hop(self._accept_status, room, snapshot)

    def _accept_status(self, room: str, info: dict) -> None:
        self._handle_status(room, info)

    def _handle_status(self, room: str, info: dict) -> None:
        now = time.monotonic()
        for key, payload in self._sensor_updates(room, info).items():
            slot = (room, key)
            if self._sensor_sent.get(slot) == payload:
                self._sensor_desired.pop(slot, None)
                continue
            self._sensor_desired[slot] = payload
            last = self._sensor_sent_at.get(slot)
            if not self.connected:
                continue
            if last is None or now - last >= self._sensor_min_interval:
                self._flush_sensor(slot)
            elif slot not in self._sensor_timers and self._loop is not None:
                delay = self._sensor_min_interval - (now - last)
                self._sensor_timers[slot] = self._loop.call_later(delay, self._flush_sensor, slot)

    def _flush_sensor(self, slot: tuple[str, str]) -> None:
        self._sensor_timers.pop(slot, None)
        payload = self._sensor_desired.get(slot)
        if payload is None or payload == self._sensor_sent.get(slot):
            self._sensor_desired.pop(slot, None)
            return
        if not self.connected or self._client is None:
            return
        room, key = slot
        if self._send(self._state_topic(room, key), payload) is None:
            return
        self._sensor_sent[slot] = payload
        self._sensor_sent_at[slot] = time.monotonic()
        self._sensor_desired.pop(slot, None)

    def _flush_pending_sensors(self) -> None:
        for room, info in self._status_queue:
            self._handle_status(room, info)
        self._status_queue.clear()
        for slot in list(self._sensor_desired):
            self._flush_sensor(slot)

    def _cancel_sensor_timers(self) -> None:
        for handle in self._sensor_timers.values():
            handle.cancel()
        self._sensor_timers.clear()

    def _sensor_updates(self, room: str, info: dict) -> dict[str, str]:
        model = self._sensor_model.setdefault(room, {
            "status": "idle", "audio_mode": "", "source": "", "viewers": 0, "stream": "", "tv": "",
            "reason": "", "smoothness": "",
        })
        out: dict[str, str] = {}
        status_touched = False
        if "status" in info and info["status"] is not None:
            model["status"] = str(info["status"])
            status_touched = True
        if "audio_mode" in info and info["audio_mode"] is not None:
            model["audio_mode"] = str(info["audio_mode"])
            status_touched = True
            mode = model["audio_mode"]
            out["audio_mode"] = _dumps({"state": AUDIO_NAMES.get(mode, mode), "mode": mode})
        if "source" in info and info["source"] is not None:
            model["source"] = str(info["source"])
            status_touched = True
        if "viewers" in info and info["viewers"] is not None:
            try:
                model["viewers"] = int(info["viewers"])
                status_touched = True
            except (TypeError, ValueError):
                pass
        stream = _stream_text(info)
        if stream is not None:
            model["stream"] = stream
            status_touched = True
        tv = _tv_summary(info)
        if tv is not None:
            model["tv"] = tv
            status_touched = True
        if "reason" in info:
            model["reason"] = "" if info["reason"] is None else str(info["reason"])
            status_touched = True
        if isinstance(info.get("smoothness"), str) and info["smoothness"] != model.get("smoothness"):
            model["smoothness"] = info["smoothness"]     # banded verdict (portal/smoothness.py)
            status_touched = True
        if status_touched:
            out["status"] = _dumps({
                "state": model["status"],
                "audio_mode": model["audio_mode"],
                "source": model["source"],
                "viewers": model["viewers"],
                "stream": model["stream"],
                "tv": model["tv"],
                "reason": model.get("reason") or "",
                "smoothness": model.get("smoothness") or "",
            })
        track = _track_text(info)
        if track is not None:
            out["track"] = track
        shown = info.get("preset_name", info.get("current_preset"))
        if isinstance(shown, str) and shown.strip():
            out["current_preset"] = shown.strip()
        if "auto" in info:
            auto = info.get("auto") if isinstance(info.get("auto"), dict) else {}
            out["current_preset_attrs"] = _dumps({
                "auto": bool(auto), "picked": auto.get("name") or "", "picked_id": auto.get("preset") or "",
                "reason": auto.get("reason") or ""})
        return out

    # --- launcher ----------------------------------------------------------

    async def fire_launcher(self, room: str, action: str) -> bool:
        """POST the HA event ``open_event`` (default ``tv_visualizer_command``). The hub calls this.

        The long-lived token stays in the secrets file. It is not logged, and a
        JSON error from that file is not logged either (the message quotes the file).
        """
        if action not in ("open", "close") or not isinstance(room, str) or not room:
            return False
        token = _read_token(self._token_file)
        if token is None:
            log.warning("Home Assistant token file is missing or empty")
            return False
        url = f"{self._ha_url}/api/events/{self._open_event}"
        body = {"room": room, "command": "visualizer", "action": action, "hub": self._hub_url}
        timeout = aiohttp.ClientTimeout(total=10)
        status = 0
        try:
            async with aiohttp.ClientSession(headers={"User-Agent": USER_AGENT}, timeout=timeout) as session:
                async with session.post(
                    url, json=body,
                    headers={"Authorization": f"Bearer {token}"},
                    allow_redirects=False,
                ) as resp:
                    status = resp.status
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
            log.warning("launcher event failed")
            return False
        finally:
            del token
        if not 200 <= status < 300:
            log.warning("launcher event failed: HTTP %s", status)
            return False
        return True

    async def call_service(self, service: str, data: dict[str, Any]) -> bool:
        """POST one Home Assistant service. Used for a room's IR wake, once.

        The token and the service data (an IR code) are not logged.
        """
        if not isinstance(service, str) or "." not in service or not isinstance(data, dict):
            return False
        domain, name = service.split(".", 1)
        if not domain or not name:
            return False
        token = _read_token(self._token_file)
        if token is None:
            log.warning("Home Assistant token file is missing or empty")
            return False
        url = f"{self._ha_url}/api/services/{domain}/{name}"
        timeout = aiohttp.ClientTimeout(total=10)
        status = 0
        try:
            async with aiohttp.ClientSession(headers={"User-Agent": USER_AGENT}, timeout=timeout) as session:
                async with session.post(
                    url, json=data, headers={"Authorization": f"Bearer {token}"}, allow_redirects=False,
                ) as resp:
                    status = resp.status
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
            log.warning("Home Assistant service call failed")
            return False
        finally:
            del token
        if not 200 <= status < 300:
            log.warning("Home Assistant service call failed: HTTP %s", status)
            return False
        return True

    # --- discovery and publish ---------------------------------------------

    def _iter_configs(self) -> list[tuple[str, dict]]:
        configs = [self._hub_config(), *self._hub_buttons()]
        for room in self._rooms:
            device = self._room_device(room)
            for key, component, object_id, name in _ENTITIES:
                configs.append(self._entity_config(room, key, component, object_id, name, device))
        return configs

    def _room_device(self, room: str) -> dict[str, Any]:
        return {
            "identifiers": [self._node(room)],
            "name": self._prefix(f"{self._rooms[room]} Visualizer"),
            "manufacturer": "tv-visualizer",
            "model": "TV visualizer room",
            "via_device": self._hub_node,
        }

    def _entity_config(self, room: str, key: str, component: str, object_id: str, name: str,
                       device: dict) -> tuple[str, dict]:
        cfg: dict[str, Any] = {
            "name": self._prefix(name),
            "default_entity_id": f"{component}.visualizer_{room}_{object_id}",
            "unique_id": f"tv_visualizer_{room}_{key}{self._id_suffix}",
            "state_topic": self._state_topic(room, key),
            "availability_topic": self._availability_topic,
            "payload_available": ONLINE,
            "payload_not_available": OFFLINE,
            "qos": 1,
            "device": device,
        }
        if key in WRITABLE:
            cfg["command_topic"] = self._command_topic(room, key)
        if key == "showing":
            # name null: HA names the entity after its device ("Living Room Visualizer"); MQTT
            # discovery always prefixes the device name, so "Visualizer" read "... Visualizer Visualizer"
            cfg["name"] = None
            cfg["payload_on"] = "ON"
            cfg["payload_off"] = "OFF"
            cfg["icon"] = "mdi:television-play"
        elif key == "no_lyrics_icon":
            # used by the "Lyrics, bouncing icon when idle" overlay: off shows only the visual
            cfg["payload_on"] = "ON"
            cfg["payload_off"] = "OFF"
            cfg["icon"] = "mdi:disc"
        elif key == "preset":
            cfg["options"] = list(self._option_names)
        elif key == "source":
            cfg["options"] = list(self._source_names.get(room) or [AUTO_SOURCE])
            cfg["icon"] = "mdi:music"
        elif key == "overlay":
            cfg["options"] = [name for key, name in OVERLAY_NAMES.items() if key in presets.OVERLAYS]
        elif key in COLOR_KEYS:
            cfg["schema"] = "json"
            cfg["supported_color_modes"] = ["rgb"]
            cfg["brightness"] = True
            cfg["icon"] = "mdi:palette"
        elif key == "brightness":
            cfg.update(min=0, max=100, step=5, mode="slider", unit_of_measurement="%")
        elif key == "lyric_offset_ms":
            cfg.update(min=-2000, max=2000, step=50, mode="box", unit_of_measurement="ms")
        elif key == "status":
            cfg["value_template"] = _STATUS_VALUE
            cfg["json_attributes_topic"] = cfg["state_topic"]
            cfg["json_attributes_template"] = _STATUS_ATTRS
        elif key == "current_preset":
            # Auto's pick and its plain reason ride as attributes (hub payload "auto")
            cfg["json_attributes_topic"] = self._state_topic(room, "current_preset_attrs")
        elif key == "audio_mode":
            cfg["value_template"] = _STATUS_VALUE
            cfg["json_attributes_topic"] = cfg["state_topic"]
            cfg["json_attributes_template"] = _AUDIO_ATTRS
        topic = f"homeassistant/{component}/{self._node(room)}/{key}/config"
        return topic, cfg

    def _hub_config(self) -> tuple[str, dict]:
        cfg = {
            "name": self._prefix("Hub URL"),
            "default_entity_id": f"sensor.tv_visualizer_hub{self._id_suffix}",
            "unique_id": f"tv_visualizer_hub_url{self._id_suffix}",
            "state_topic": self._hub_state_topic,
            "value_template": _STATUS_VALUE,
            "json_attributes_topic": self._hub_state_topic,
            "json_attributes_template": _HUB_ATTRS,
            "availability_topic": self._availability_topic,
            "payload_available": ONLINE,
            "payload_not_available": OFFLINE,
            "qos": 1,
            "device": self._hub_device(),
        }
        return f"homeassistant/sensor/{self._hub_node}/hub_url/config", cfg

    def _hub_device(self) -> dict[str, Any]:
        return {
            "identifiers": [self._hub_node],
            "name": self._prefix("TV Visualizer Hub"),
            "manufacturer": "tv-visualizer",
            "model": "TV visualizer hub",
        }

    def _hub_buttons(self) -> list[tuple[str, dict]]:
        device = self._hub_device()
        specs = (
            ("open_all", "tv_visualizer_open_all", "Open all visualizers", "mdi:television-play"),
            ("close_all", "tv_visualizer_close_all", "Close all visualizers", "mdi:television-off"),
        )
        out = []
        for key, object_id, name, icon in specs:
            cfg = {
                "name": self._prefix(name),
                "default_entity_id": f"button.{object_id}{self._id_suffix}",
                "unique_id": f"tv_visualizer_{key}{self._id_suffix}",
                "command_topic": f"{self._root}/hub/{key}/set",
                "payload_press": "PRESS",
                "availability_topic": self._availability_topic,
                "payload_available": ONLINE,
                "payload_not_available": OFFLINE,
                "qos": 1,
                "icon": icon,
                "device": device,
            }
            out.append((f"homeassistant/button/{self._hub_node}/{key}/config", cfg))
        return out

    def _state_payload(self, room: str, key: str) -> str:
        st = self._state[room]
        if key == "showing":
            return "ON" if st["showing"] else "OFF"
        if key == "no_lyrics_icon":
            return "ON" if st.get("no_lyrics_icon", True) else "OFF"
        if key == "preset":
            return self._id_to_name.get(st["preset"], st["preset"])
        if key == "overlay":
            return OVERLAY_NAMES.get(st["overlay"], st["overlay"])
        if key == "source":
            return self._source_name(room, st.get("source") or "auto")
        if key in COLOR_KEYS:
            return _dumps(_light_message(st["lights"][key]))
        if key == "brightness":
            return str(st["brightness_pct"])
        if key == "lyric_offset_ms":
            return str(st["lyric_offset_ms"])
        raise KeyError(key)

    def _hub_payload(self) -> str:
        return _dumps({"state": self._hub_url, "url": self._hub_url})

    async def _publish_discovery_and_states(self) -> bool:
        if self._client is None or not self.connected or self._stopping:
            return False
        configs = [(topic, _dumps(cfg)) for topic, cfg in self._iter_configs()]
        states = [
            (self._state_topic(room, key), self._state_payload(room, key))
            for room in self._rooms for key in WRITABLE
        ]
        states.append((self._hub_state_topic, self._hub_payload()))
        self._flush_pending_sensors()
        # Identical discovery and retained state stay on the broker. Publishing them again
        # is what made the Pi record the same entities on every reconnect and every HA birth.
        ok_configs = await self._publish_changed(configs)
        ok_states = await self._publish_changed(states)
        ok_online = await self._publish_many([(self._availability_topic, ONLINE)])
        return ok_configs and ok_states and ok_online

    async def _publish_changed(self, pairs: list[tuple[str, str]]) -> bool:
        fresh = [(topic, payload) for topic, payload in pairs if self._sent_payload.get(topic) != payload]
        if not fresh:
            return True
        ok = await self._publish_many(fresh)
        if ok:
            for topic, payload in fresh:
                self._sent_payload[topic] = payload
        return ok

    async def _republish_source(self, room: str) -> None:
        if self._client is None or not self.connected or self._stopping or room not in self._rooms:
            return
        device = self._room_device(room)
        topic, cfg = self._entity_config(room, "source", *_BY_KEY["source"], device)
        await self._publish_changed([
            (topic, _dumps(cfg)),
            (self._state_topic(room, "source"), self._state_payload(room, "source")),
        ])

    async def _republish_presets(self) -> None:
        if self._client is None or not self.connected or self._stopping:
            return
        pairs = []
        for room in self._rooms:
            device = self._room_device(room)
            topic, cfg = self._entity_config(room, "preset", *_BY_KEY["preset"], device)
            pairs.append((topic, _dumps(cfg)))
            pairs.append((self._state_topic(room, "preset"), self._state_payload(room, "preset")))
        await self._publish_changed(pairs)

    def _send(self, topic: str, payload: str) -> Any:
        client = self._client
        if client is None:
            return None
        try:
            return client.publish(topic, payload, qos=1, retain=True)
        except (ValueError, OSError, RuntimeError):
            return None

    async def _publish_many(self, pairs: list[tuple[str, str]]) -> bool:
        if not pairs:
            return True
        loop = self._loop
        if loop is None or self._client is None:
            return False
        futs: list[asyncio.Future] = []
        mids: list[int] = []
        for topic, payload in pairs:
            info = self._send(topic, payload)
            if info is None:
                return False
            rc, mid = _publish_ids(info)
            if rc not in _QUEUED_RC:
                return False
            if mid in self._early:
                fut: asyncio.Future = loop.create_future()
                fut.set_result(self._early.pop(mid))
            else:
                fut = loop.create_future()
                self._waiters[mid] = fut
            futs.append(fut)
            mids.append(mid)
        # Register every waiter before yielding, or a fast on_publish is lost.
        done, pending = await asyncio.wait(futs, timeout=self._publish_timeout)
        if pending:
            for mid, fut in zip(mids, futs):
                self._waiters.pop(mid, None)
                if not fut.done():
                    fut.cancel()
            return False
        return all(bool(fut.result()) for fut in done)


def _publish_ids(info: Any) -> tuple[int, int]:
    if isinstance(info, tuple):
        return int(info[0]), int(info[1])
    return int(getattr(info, "rc", 0) or 0), int(info.mid)


def _stream_text(info: dict) -> str | None:
    stream = info.get("stream")
    if isinstance(stream, str) and stream.strip():
        return stream.strip()
    width, height, codec, fps = info.get("width"), info.get("height"), info.get("codec"), info.get("fps")
    if width and height and codec and fps:
        return f"{width}x{height} {codec} {fps}fps"
    return None


def _tv_summary(info: dict) -> str | None:
    """A stable line. Timings that move every second (late_ms, rtt, offset) are left out."""
    text = info.get("tv")
    if isinstance(text, str) and text.strip():
        return text.strip()
    stats = info.get("stats")
    if stats is None:
        stats = info.get("tv_stats")
    if isinstance(stats, str) and stats.strip():
        return stats.strip()
    if isinstance(stats, dict):
        parts = []
        # shown/dropped climb on every frame. They stay in /api/state, not in HA.
        if stats.get("decoder"):
            return str(stats["decoder"])
        return None
    return None


def _track_text(info: dict) -> str | None:
    if "track" not in info and "artist" not in info and "title" not in info:
        return None
    track = info.get("track")
    if isinstance(track, str):
        return track.strip() or "Nothing playing"
    if isinstance(track, dict):
        artist = str(track.get("artist") or "").strip()
        title = str(track.get("title") or "").strip()
    else:
        artist = str(info.get("artist") or "").strip()
        title = str(info.get("title") or "").strip()
    if artist and title:
        return f"{artist} - {title}"
    return artist or title or "Nothing playing"
