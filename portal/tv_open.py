"""Open a room's visualizer from Home Assistant, from any TV state.

The hub calls :meth:`TvOpener.open_room` when someone turns the room's switch on.
It fires the Home Assistant open event, then (when enabled) wakes the panel and starts
the client activity over ADB. Which TV belongs to which room is ``config/tvs.json``
(see ``config/tvs.example.json``). Fire OS accepts one network ADB client. When Home Assistant's
androidtv entity for that TV exists and is not ``unavailable``, the wakeup and the
``am start`` go through HA's ``androidtv.adb_command`` (HA already holds the slot).
Direct ADB is the fallback, including when ``adb connect`` fails or the device is
``offline`` or ``unauthorized``. A Fire TV with the panel off has no network: the
room's IR ``wake`` service is sent once, and only when ping does not answer.
Nothing here talks to a speaker. The HA token is never logged.

Every step is async and bounded by a timeout. Tests pass ``runner``, ``tcp_open``,
``ping``, ``wake``, ``scan``, ``ha_state`` and ``ha_adb`` so this never has to
touch a real TV.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

import aiohttp

log = logging.getLogger("portal.tv_open")

DEVICES_PATH = "config/tvs.json"
ADB_BIN = "adb"
HA_URL = "http://homeassistant.local:8123"
USER_AGENT = "tv-lyric-visualizer/0.1"
# The bundled Android TV client (android/). A device entry may name another app's activity.
ACTIVITY = "io.github.tvlyricviz/.VisualizerActivity"
TCP_TIMEOUT = 3.0
PING_TIMEOUT = 2.0
ADB_TIMEOUT = 8.0
WAKE_WAIT = 60.0
WAKE_COOLDOWN = 90.0


def _lan_prefix() -> str | None:
    """``a.b.c.`` of this machine's IPv4 LAN address (a /24 guess), or None."""
    import socket
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))   # TEST-NET-1: picks the default route, sends nothing
        addr = probe.getsockname()[0]
    except OSError:
        return None
    finally:
        probe.close()
    parts = addr.split(".")
    if len(parts) != 4 or addr.startswith("127."):
        return None
    return ".".join(parts[:3]) + "."

Fire = Callable[[], Awaitable[None]]
Runner = Callable[[list[str], float], Awaitable[tuple[int, str]]]
Probe = Callable[[str, float], Awaitable[bool]]
WakeFn = Callable[[dict[str, Any]], Awaitable[bool]]
ScanFn = Callable[[set[str]], Awaitable[str | None]]
StateFn = Callable[[str], Awaitable[str | None]]
HaAdbFn = Callable[[str, str], Awaitable[bool]]


@dataclass
class OpenReport:
    ok: bool
    reason: str
    steps: list[str] = field(default_factory=list)
    at: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "reason": self.reason, "steps": list(self.steps), "at": self.at}


def _report(ok: bool, reason: str, steps: list[str]) -> OpenReport:
    return OpenReport(ok, reason, list(steps), time.time())


class TvOpener:
    """ADB plus one IR wake. ``adb`` and ``ir_wake`` come from ``config/local.json`` ``tv_open``."""

    def __init__(self, *, devices_path: str = DEVICES_PATH, hub_url: str, adb: bool = True,
                 ir_wake: bool = True, adb_bin: str = ADB_BIN, cache_path: Path | None = None,
                 runner: Runner | None = None, tcp_open: Probe | None = None,
                 ping: Probe | None = None, wake: WakeFn | None = None,
                 scan: ScanFn | None = None, ha_url: str | None = None,
                 token_file: str | None = None, ha_state: StateFn | None = None,
                 ha_adb: HaAdbFn | None = None, scan_lan: bool = False,
                 activity: str = ACTIVITY) -> None:
        self.devices_path = devices_path
        self.hub_url = hub_url.rstrip("/")
        self.adb = bool(adb)
        self.ir_wake = bool(ir_wake)
        self.adb_bin = adb_bin
        self.cache_path = cache_path
        self.ha_url = (ha_url or HA_URL).rstrip("/")
        self.token_file = token_file
        self._runner = runner or self._run_adb
        self._tcp = tcp_open or self._tcp_open
        self._ping = ping or self._ping_host
        self._wake = wake
        self._scan = scan or self._scan_lan
        self._ha_state = ha_state
        self._ha_adb = ha_adb
        self._woke_at: dict[str, float] = {}
        self.scan_lan = bool(scan_lan or scan is not None)
        self.activity = activity

    async def open_room(self, room: str, fire: Fire) -> OpenReport:
        """Fire the launcher event, then try ADB. Never blocks the caller past each step's timeout."""
        steps = ["event"]
        try:
            await fire()
        except Exception:
            log.warning("tv open %s: launcher event failed", room)
            steps.append("event_failed")
        log.info("tv open %s: launcher event", room)
        if not self.adb:
            log.info("tv open %s: adb disabled", room)
            return _report(True, "event_only", steps)
        device = self._device(room)
        if device is None:
            log.info("tv open %s: no device entry", room)
            return _report(False, "unreachable", steps)
        entity = self._ha_entity(device)
        host = await self._host_for(room, device, steps)
        if not host:
            log.info("tv open %s: no host", room)
            return _report(False, "unreachable", steps)
        # HA's entity can still say "off" for a while after a Fire TV lost its network (panel off):
        # an adb_command then "succeeds" without reaching the TV. Use HA's link only while the TV
        # answers on the network; otherwise fall through to the IR wake below.
        state = await self._entity_state(entity)
        if entity and _ha_ready(state) and (
                await self._tcp(host, TCP_TIMEOUT) or await self._ping(host, PING_TIMEOUT)):
            opened = await self._start_via_ha(room, entity, steps)
            if opened is not None and opened.ok:
                return opened
            log.info("tv open %s: HA adb did not start the activity", room)
            steps.append("ha_adb_fallback")
        if await self._tcp(host, TCP_TIMEOUT):
            log.info("tv open %s: adb port open on %s", room, host)
            steps.append("tcp")
            return await self._start_activity(room, host, steps, entity)
        log.info("tv open %s: adb port closed on %s", room, host)
        steps.append("tcp_closed")
        if await self._ping(host, PING_TIMEOUT):
            # The panel is on the network. An IR power command would toggle it off.
            log.info("tv open %s: ping ok, adb closed; not sending wake", room)
            steps.append("ping_ok_no_adb")
            return _report(False, "unreachable", steps)
        log.info("tv open %s: no ping", room)
        steps.append("no_ping")
        if not self.ir_wake or not isinstance(device.get("wake"), dict):
            return _report(False, "asleep", steps)
        if not await self._wake_once(room, device["wake"], steps):
            return _report(False, "asleep", steps)
        deadline = time.monotonic() + WAKE_WAIT
        while time.monotonic() < deadline:
            port_up = await self._tcp(host, TCP_TIMEOUT)
            woken = await self._entity_state(entity)
            # Whichever comes back first: HA leaving off/unavailable, or the ADB port.
            if _ha_awake(woken) and entity:
                log.info("tv open %s: HA entity up after wake", room)
                steps.append("ha_after_wake")
                opened = await self._start_via_ha(room, entity, steps)
                if opened is not None and opened.ok:
                    return opened
            if port_up:
                log.info("tv open %s: adb up after wake", room)
                steps.append("tcp_after_wake")
                return await self._start_activity(room, host, steps, entity)
            await asyncio.sleep(2.0)
        log.info("tv open %s: adb did not come up after wake", room)
        steps.append("adb_timeout")
        return _report(False, "asleep", steps)

    def _device(self, room: str) -> dict[str, Any] | None:
        try:
            raw = json.loads(Path(self.devices_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None
        for key in (room, room.replace("_", "-")):
            device = raw.get(key)
            if isinstance(device, dict):
                return device
        return None

    def _activity(self, device: dict[str, Any] | None) -> str:
        value = (device or {}).get("activity")
        if isinstance(value, str) and "/" in value and not any(c.isspace() for c in value):
            return value
        return self.activity

    async def _host_for(self, room: str, device: dict[str, Any], steps: list[str]) -> str | None:
        host = device.get("host")
        if isinstance(host, str) and host.strip():
            return host.strip()
        cached = self._cached(room)
        if cached and await self._tcp(cached, TCP_TIMEOUT):
            steps.append("cached_host")
            log.info("tv open %s: using cached host %s", room, cached)
            return cached
        hint = device.get("hint") if isinstance(device.get("hint"), str) else None
        if hint and hint != cached and await self._tcp(hint, TCP_TIMEOUT):
            self._remember(room, hint)
            steps.append("hint_host")
            log.info("tv open %s: hint host %s answered", room, hint)
            return hint
        known = {str(item) for item in (cached, hint) if item}
        for other in self._known_hosts():
            known.add(other)
        if not self.scan_lan:
            return None
        found = await self._scan(known)
        if found:
            self._remember(room, found)
            steps.append("scanned_host")
            log.info("tv open %s: scan found %s", room, found)
        return found

    def _known_hosts(self) -> list[str]:
        try:
            raw = json.loads(Path(self.devices_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        hosts = []
        if isinstance(raw, dict):
            for value in raw.values():
                if isinstance(value, dict) and isinstance(value.get("host"), str) and value["host"]:
                    hosts.append(value["host"])
        return hosts

    def _cached(self, room: str) -> str | None:
        if self.cache_path is None or not self.cache_path.is_file():
            return None
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        host = data.get(room) if isinstance(data, dict) else None
        return host if isinstance(host, str) and host else None

    def _remember(self, room: str, host: str) -> None:
        if self.cache_path is None:
            return
        try:
            current = {}
            if self.cache_path.is_file():
                loaded = json.loads(self.cache_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    current = {k: v for k, v in loaded.items() if isinstance(v, str)}
            current[room] = host
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(current), encoding="utf-8")
            tmp.replace(self.cache_path)
        except (OSError, ValueError) as err:
            log.warning("tv open: could not cache host (%s)", type(err).__name__)

    async def _wake_once(self, room: str, wake: dict[str, Any], steps: list[str]) -> bool:
        last = self._woke_at.get(room)   # None: never woken (monotonic time can be small after boot)
        if last is not None and time.monotonic() - last < WAKE_COOLDOWN:
            log.info("tv open %s: wake already sent", room)
            steps.append("wake_skipped")
            return True
        if self._wake is None:
            steps.append("wake_unavailable")
            return False
        self._woke_at[room] = time.monotonic()
        log.info("tv open %s: IR wake once", room)
        try:
            ok = await self._wake(wake)
        except Exception:
            log.warning("tv open %s: wake failed", room)
            steps.append("wake_failed")
            return False
        steps.append("wake" if ok else "wake_failed")
        return bool(ok)

    def _ha_entity(self, device: dict[str, Any]) -> str | None:
        explicit = device.get("haEntity")
        if isinstance(explicit, str) and explicit.strip():
            return explicit.strip()
        host = device.get("host")
        if isinstance(host, str) and host.strip():
            return "media_player.fire_tv_" + host.strip().replace(".", "_")
        return None

    async def _start_via_ha(self, room: str, entity: str, steps: list[str]) -> OpenReport | None:
        woke = await self._ha_command(entity, "input keyevent KEYCODE_WAKEUP")
        log.info("tv open %s: HA wakeup %s", room, "ok" if woke else "failed")
        steps.append("ha_wakeup" if woke else "ha_wakeup_failed")
        if not woke:
            return None
        activity = self._activity(self._device(room))
        command = f"am start -n {activity} --es hub {self.hub_url} --es room {room} --es reason ha"
        started = await self._ha_command(entity, command)
        log.info("tv open %s: HA am start %s", room, "ok" if started else "failed")
        if not started:
            steps.append("ha_am_start_failed")
            return None
        steps.append("ha_am_start")
        return _report(True, "opened", steps)

    async def _entity_state(self, entity: str | None) -> str | None:
        if not entity:
            return None
        if self._ha_state is not None:
            try:
                state = await self._ha_state(entity)
            except Exception:
                log.info("tv open: HA state lookup failed")
                return None
            return state if isinstance(state, str) else None
        if not self.token_file:
            return None
        return await self._rest_state(entity)

    async def _ha_command(self, entity: str, command: str) -> bool:
        if self._ha_adb is not None:
            try:
                return bool(await self._ha_adb(entity, command))
            except Exception:
                log.info("tv open: HA adb command failed")
                return False
        if not self.token_file:
            return False
        return await self._rest_adb(entity, command)

    async def _rest_state(self, entity: str) -> str | None:
        token = _read_ha_token(self.token_file)
        if token is None:
            return None
        url = f"{self.ha_url}/api/states/{entity}"
        status = 0
        body: Any = None
        try:
            timeout = aiohttp.ClientTimeout(total=ADB_TIMEOUT)
            async with aiohttp.ClientSession(headers={"User-Agent": USER_AGENT}, timeout=timeout) as session:
                async with session.get(
                    url, headers={"Authorization": f"Bearer {token}"}, allow_redirects=False,
                ) as resp:
                    status = resp.status
                    if status == 200:
                        body = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError):
            log.info("tv open: HA state unavailable")
            return None
        finally:
            del token
        if status == 404 or not isinstance(body, dict):
            return None
        state = body.get("state")
        return state if isinstance(state, str) else None

    async def _rest_adb(self, entity: str, command: str) -> bool:
        token = _read_ha_token(self.token_file)
        if token is None:
            return False
        url = f"{self.ha_url}/api/services/androidtv/adb_command"
        status = 0
        try:
            timeout = aiohttp.ClientTimeout(total=ADB_TIMEOUT)
            async with aiohttp.ClientSession(headers={"User-Agent": USER_AGENT}, timeout=timeout) as session:
                async with session.post(
                    url, json={"entity_id": entity, "command": command},
                    headers={"Authorization": f"Bearer {token}"}, allow_redirects=False,
                ) as resp:
                    status = resp.status
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
            log.info("tv open: HA adb command failed")
            return False
        finally:
            del token
        if not 200 <= status < 300:
            log.info("tv open: HA adb command failed: HTTP %s", status)
            return False
        return True

    async def _start_activity(self, room: str, host: str, steps: list[str],
                              entity: str | None = None) -> OpenReport:
        try:
            return await self._start_activity_adb(room, host, steps, entity)
        finally:
            if entity:
                # Fire OS has one network-ADB slot. Holding it (or leaving the adb server
                # retrying an "offline" entry) would lock Home Assistant's androidtv
                # integration out of that TV, so release it after every direct attempt.
                await self._runner([self.adb_bin, "disconnect", f"{host}:5555"], ADB_TIMEOUT)
                steps.append("adb_released")

    async def _start_activity_adb(self, room: str, host: str, steps: list[str],
                                  entity: str | None = None) -> OpenReport:
        serial = f"{host}:5555"
        code, _out = await self._runner([self.adb_bin, "connect", serial], ADB_TIMEOUT)
        log.info("tv open %s: adb connect %s -> %s", room, host, code)
        problem = None
        if code == 0:
            _listed, listing = await self._runner([self.adb_bin, "devices"], ADB_TIMEOUT)
            problem = _serial_problem(listing, serial)
        if code != 0 or problem:
            steps.append("adb_connect_failed" if code != 0 else f"adb_{problem}")
            log.info("tv open %s: direct adb unusable (%s)", room, problem or "connect")
            if entity:
                opened = await self._start_via_ha(room, entity, steps)
                if opened is not None and opened.ok:
                    return opened
            return _report(False, "unreachable", steps)
        steps.append("adb_connect")
        await self._runner(
            [self.adb_bin, "-s", serial, "shell", "input", "keyevent", "KEYCODE_WAKEUP"],
            ADB_TIMEOUT,
        )
        log.info("tv open %s: keyevent wakeup", room)
        steps.append("wakeup")
        device = self._device(room) or {}
        code, out = await self._runner(
            [self.adb_bin, "-s", serial, "shell", "am", "start", "-n", self._activity(device),
             "--es", "hub", self.hub_url, "--es", "room", room, "--es", "reason", "ha"],
            ADB_TIMEOUT,
        )
        if _denied(out):
            # An app whose activity is not exported (a launcher, say) may take a broadcast instead:
            # tvs.json "broadcast": {"action": "<intent action>", "receiver": "<pkg>/<receiver>"}.
            steps.append("am_start_denied")
            cast = device.get("broadcast") if isinstance(device.get("broadcast"), dict) else {}
            action, receiver = str(cast.get("action") or ""), str(cast.get("receiver") or "")
            if not action or not receiver or any(c.isspace() for c in action + receiver):
                log.info("tv open %s: activity not exported and no broadcast configured", room)
                return _report(False, "launcher_not_running", steps)
            log.info("tv open %s: activity not exported; broadcasting", room)
            code, out = await self._runner(
                [self.adb_bin, "-s", serial, "shell", "am", "broadcast",
                 "-a", action, "-n", receiver,
                 "--es", "command", "visualizer", "--es", "action", "open",
                 "--es", "hub", self.hub_url],
                ADB_TIMEOUT,
            )
            steps.append("broadcast")
            if code != 0 or _denied(out):
                log.info("tv open %s: broadcast failed", room)
                return _report(False, "launcher_not_running", steps)
            log.info("tv open %s: broadcast ok", room)
            return _report(True, "opened", steps)
        if code != 0:
            log.info("tv open %s: am start failed", room)
            steps.append("am_start_failed")
            return _report(False, "launcher_not_running", steps)
        log.info("tv open %s: activity started", room)
        steps.append("am_start")
        return _report(True, "opened", steps)

    async def _run_adb(self, args: list[str], timeout: float) -> tuple[int, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
        except OSError as err:
            log.warning("tv open: could not run adb (%s)", type(err).__name__)
            return 1, ""
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            try:
                await proc.wait()
            except Exception:
                pass
            return 1, "timeout"
        text = ((out or b"") + b"\n" + (err or b"")).decode("utf-8", "replace")
        return int(proc.returncode or 0), text

    async def _tcp_open(self, host: str, timeout: float) -> bool:
        try:
            _reader, writer = await asyncio.wait_for(asyncio.open_connection(host, 5555), timeout)
        except (OSError, asyncio.TimeoutError):
            return False
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return True

    async def _ping_host(self, host: str, timeout: float) -> bool:
        try:
            proc = await asyncio.create_subprocess_exec(
                "ping", "-c", "1", "-W", "1", host,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError:
            return False
        try:
            code = await asyncio.wait_for(proc.wait(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            return False
        return code == 0

    async def _scan_lan(self, skip: set[str]) -> str | None:
        """Find one host on the LAN answering tcp/5555 that is not already a known TV."""
        loop = asyncio.get_running_loop()
        found: asyncio.Future[str] = loop.create_future()
        sem = asyncio.Semaphore(48)

        async def probe(host: str) -> None:
            if found.done():
                return
            async with sem:
                if found.done():
                    return
                if await self._tcp(host, 0.4) and not found.done():
                    found.set_result(host)

        prefix = _lan_prefix()
        if prefix is None:
            return None
        tasks = [
            asyncio.create_task(probe(f"{prefix}{n}"))
            for n in range(1, 255) if f"{prefix}{n}" not in skip
        ]
        if not tasks:
            return None
        try:
            await asyncio.wait_for(asyncio.shield(found), 3.0)
        except asyncio.TimeoutError:
            pass
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
        if found.done() and not found.cancelled():
            return found.result()
        return None


def _denied(text: str) -> bool:
    lowered = text.lower()
    return "permission denial" in lowered or "not exported" in lowered


def _ha_ready(state: str | None) -> bool:
    """HA's androidtv entity is present and holding a link we can send commands on."""
    return isinstance(state, str) and bool(state) and state != "unavailable"


def _ha_awake(state: str | None) -> bool:
    """After an IR wake, the entity has left off and unavailable."""
    return _ha_ready(state) and state != "off"


def _serial_problem(listing: str, serial: str) -> str | None:
    for line in (listing or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == serial:
            state = parts[1].lower()
            if state in ("offline", "unauthorized"):
                return state
    return None


def _read_ha_token(path: str | None) -> str | None:
    """The Home Assistant token from ``path`` (see ``portal.ha_bridge._read_token``). Never logged."""
    if not path:
        return None
    from .ha_bridge import _read_token
    return _read_token(path)
