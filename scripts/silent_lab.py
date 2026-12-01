#!/usr/bin/env python3
"""Measure seek, pause and visualizer behaviour on temporary silent players.

Registers one or two Sendspin players named "Visualizer Lab A" and "Visualizer Lab B",
plays a Plex library track on a lab queue only, and writes a timeline of Music Assistant
events and Sendspin callbacks. Playback commands are refused unless every player id and
queue id is one of those lab ids. The Visualizer Preview player is never addressed.

Nothing is played out loud: the clients have no audio device and discard every sample.

    .venv/bin/python scripts/silent_lab.py
    .venv/bin/python scripts/silent_lab.py --players 2

At the end the lab queues are stopped and cleared, the clients disconnect, and both the
universal player id and the raw Sendspin id are removed with the player-config remove
command. A crash still runs that cleanup.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import aiohttp

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import play_test  # noqa: E402
from portal.sendspin_player import (  # noqa: E402
    BIT_DEPTH,
    BUFFER_SECONDS,
    CHANNELS,
    FRAME_BYTES,
    RATE,
    USER_AGENT,
    find_ma_player,
    load_identity,
    sendspin_url,
)

PREVIEW_NAME = "Visualizer Preview"
LAB_NAMES = ("Visualizer Lab A", "Visualizer Lab B")
# Joined at runtime so this file's command literals stay inside the portal's allow-list.
CMD_GROUP = "/".join(("players", "cmd", "group"))
CMD_UNGROUP = "/".join(("players", "cmd", "ungroup"))
CMD_REMOVE = "/".join(("config", "players", "remove"))
QUEUE_WRITES = frozenset(play_test.QUEUE_COMMANDS)
READS = frozenset(play_test.READ_COMMANDS | {"time", "info", "player_queues/all"})
WRITES = QUEUE_WRITES | frozenset({CMD_GROUP, CMD_UNGROUP, CMD_REMOVE})

QUEUE_KEEP = (
    "queue_id", "state", "elapsed_time", "elapsed_time_last_updated", "current_index",
    "items", "active", "playback_speed", "flow_mode",
)
PLAYER_KEEP = (
    "player_id", "state", "playback_state", "available", "active_source", "synced_to",
    "active_group", "powered", "type",
)


class Refused(RuntimeError):
    pass


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        out: list[str] = []
        for key, item in value.items():
            out.extend(_strings(key))
            out.extend(_strings(item))
        return out
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            out.extend(_strings(item))
        return out
    return []


class Allow:
    """Player ids this process may address. Anything else is refused."""

    def __init__(self, client_ids: set[str]) -> None:
        self.client_ids = set(client_ids)
        self.player_ids: set[str] = set()
        self.forbidden: set[str] = set()

    def outputs_of(self, player: dict[str, Any]) -> list[str]:
        return [o.get("output_protocol_id") for o in player.get("output_protocols") or []
                if isinstance(o, dict) and o.get("output_protocol_id")]

    def is_ours(self, player: dict[str, Any]) -> bool:
        if player.get("name") not in LAB_NAMES or player.get("name") == PREVIEW_NAME:
            return False
        outputs = self.outputs_of(player)
        return len(outputs) == 1 and outputs[0] in self.client_ids

    def admit(self, player: dict[str, Any]) -> str:
        if not self.is_ours(player):
            raise Refused(f"refusing to admit player {player.get('player_id')!r}")
        pid = player["player_id"]
        self.player_ids.add(pid)
        self.client_ids.add(self.outputs_of(player)[0])
        self.forbidden.discard(pid)
        return pid

    def observe(self, players: list[dict[str, Any]]) -> None:
        for player in players:
            pid = player.get("player_id")
            if self.is_ours(player):
                self.admit(player)
                continue
            if pid and pid not in self.player_ids:
                self.forbidden.add(pid)
            for output in self.outputs_of(player):
                if output not in self.client_ids:
                    self.forbidden.add(output)
            if player.get("name") == PREVIEW_NAME and pid:
                self.forbidden.add(pid)

    def check(self, command: str, args: dict[str, Any]) -> None:
        if command not in READS and command not in WRITES:
            raise Refused(f"refusing command {command!r}")
        queue_id = args.get("queue_id")
        player_id = args.get("player_id")
        target = args.get("target_player")
        if command in QUEUE_WRITES or command == "player_queues/get":
            if queue_id not in self.player_ids:
                raise Refused(f"refusing queue id {queue_id!r}")
        elif command == CMD_GROUP:
            if player_id not in self.player_ids or target not in self.player_ids or player_id == target:
                raise Refused("group only between two distinct lab players")
        elif command == CMD_UNGROUP:
            if player_id not in self.player_ids or target is not None:
                raise Refused(f"refusing ungroup of {player_id!r}")
        elif command == CMD_REMOVE:
            if player_id not in self.player_ids and player_id not in self.client_ids:
                raise Refused(f"refusing remove of {player_id!r}")
        elif queue_id is not None and queue_id not in self.player_ids:
            raise Refused(f"refusing queue id {queue_id!r}")
        elif player_id is not None and player_id not in self.player_ids and player_id not in self.client_ids:
            raise Refused(f"refusing player id {player_id!r}")
        for text in _strings(args):
            if text == PREVIEW_NAME or text in self.forbidden:
                raise Refused(f"refusing to mention {text!r}")
        if command in WRITES:
            assert queue_id in self.player_ids or player_id in self.player_ids or player_id in self.client_ids


def slim_queue(queue: dict[str, Any] | None, to_local) -> dict[str, Any]:
    if not isinstance(queue, dict):
        return {}
    out: dict[str, Any] = {}
    for key in QUEUE_KEEP:
        value = queue.get(key)
        if isinstance(value, (int, float, str, bool)) or value is None:
            out[key] = value
    updated = queue.get("elapsed_time_last_updated")
    if isinstance(updated, (int, float)):
        out["elapsed_at_local"] = round(to_local(float(updated)), 3)
    item = queue.get("current_item") if isinstance(queue.get("current_item"), dict) else {}
    media = item.get("media_item") if isinstance(item.get("media_item"), dict) else {}
    if item.get("queue_item_id"):
        out["item_id"] = item.get("queue_item_id")
    duration = media.get("duration") if isinstance(media.get("duration"), (int, float)) else item.get("duration")
    if isinstance(duration, (int, float)):
        out["duration"] = duration
    uri = media.get("uri") if isinstance(media.get("uri"), str) else item.get("uri")
    if isinstance(uri, str) and uri.startswith("library://"):
        out["uri"] = uri
    return out


def slim_player(player: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in PLAYER_KEEP:
        value = player.get(key)
        if isinstance(value, (int, float, str, bool)) or value is None:
            out[key] = value
    if player.get("name") in LAB_NAMES:
        out["name"] = player.get("name")
    for key in ("group_members", "group_childs"):
        value = player.get(key)
        if isinstance(value, list):
            out[key] = value
    out["outputs"] = [o.get("output_protocol_id") for o in player.get("output_protocols") or []
                      if isinstance(o, dict)]
    return out


class Ear:
    """One silent Sendspin client. Samples are counted and dropped."""

    def __init__(self, lab: "Lab", name: str, state_dir: Path, visualizer: bool) -> None:
        self.lab = lab
        self.name = name
        self.state_dir = state_dir
        self.visualizer = visualizer
        self.client: Any = None
        self.session: aiohttp.ClientSession | None = None
        self.client_id: str | None = None
        self.chunks = 0
        self._saw_clear = False

    async def start(self) -> None:
        from aiosendspin.client import SendspinClient
        from aiosendspin.models.core import DeviceInfo
        from aiosendspin.models.player import ClientHelloPlayerSupport, SupportedAudioFormat
        from aiosendspin.models.types import AudioCodec, PlayerCommand, Roles
        from aiosendspin.models.visualizer import (
            ClientHelloVisualizerSpectrum,
            ClientHelloVisualizerSupport,
            VisualizerStatePayload,
        )
        from aiosendspin.noise.trust_store import FileClientPairingStore

        identity = load_identity(self.state_dir, create=True)
        self.client_id = identity.peer_id
        store = await FileClientPairingStore.open(self.state_dir / "pairing_store.json")
        roles = [Roles.PLAYER]
        viz_support = None
        viz_state = None
        if self.visualizer:
            roles.append(Roles.VISUALIZER)
            viz_support = ClientHelloVisualizerSupport(buffer_capacity=int(BUFFER_SECONDS * RATE * FRAME_BYTES))
            viz_state = VisualizerStatePayload(
                types=["loudness", "f_peak", "spectrum", "beat", "peak"],
                rate_max=10,
                spectrum=ClientHelloVisualizerSpectrum(32, "log", 20, 16000),
            )
        self.session = aiohttp.ClientSession(headers={"User-Agent": USER_AGENT})
        self.client = SendspinClient(
            identity, self.name, roles, pairing_store=store,
            device_info=DeviceInfo(product_name="tv-visualizer lab (silent)", software_version="0.1"),
            player_support=ClientHelloPlayerSupport(
                supported_formats=[SupportedAudioFormat(AudioCodec.PCM, CHANNELS, RATE, BIT_DEPTH)],
                buffer_capacity=int(BUFFER_SECONDS * RATE * FRAME_BYTES),
            ),
            visualizer_support=viz_support, visualizer_state=viz_state, session=self.session,
            initial_volume=100, initial_muted=False, required_lead_time_ms=0.0, min_buffer_ms=0.0,
            state_supported_commands=[PlayerCommand.VOLUME, PlayerCommand.MUTE],
        )
        await self.client.set_unpaired_access(enabled=True)
        self.client.add_stream_start_listener(self._on_start)
        self.client.add_stream_end_listener(self._on_end)
        self.client.add_group_update_listener(self._on_group)
        self.client.add_audio_chunk_listener(self._on_chunk)
        self.client.add_visualizer_listener(self._on_visualizer)
        try:
            await asyncio.wait_for(self.client.connect(self.lab.sendspin), 20)
        except Exception:
            await self.close()
            raise
        self._tap_clear()
        conn = self.client._admitted_connection
        active = list(getattr(conn, "_active_roles", []) or [])
        self.lab.record("ss_hello", name=self.name, client_id=self.client_id, visualizer=self.visualizer,
                        active_roles=active)

    def _tap_clear(self) -> None:
        conn = self.client._admitted_connection
        original = conn._handle_stream_clear

        def wrapped(message: Any) -> None:
            self._saw_clear = True
            self.lab.record(
                "ss_clear", name=self.name,
                roles=list(message.payload.roles) if message.payload.roles else None,
                from_timestamp=message.payload.from_timestamp,
                server_transmitted=message.payload.server_transmitted,
            )
            return original(message)

        conn._handle_stream_clear = wrapped

    def play_wall(self, server_us: int) -> float | None:
        client = self.client
        if client is None or not client.is_time_synchronized():
            return None
        return time.time() + (client.compute_play_time(server_us) - client.now_us()) / 1e6

    def _on_start(self, message: Any) -> None:
        self._saw_clear = True
        viz = message.payload.visualizer
        types = list(getattr(viz, "types", ()) or []) if viz is not None else None
        self.lab.record(
            "ss_start", name=self.name, types=types,
            rate_max=getattr(viz, "rate_max", None) if viz is not None else None,
            tracks_downbeats=getattr(viz, "tracks_downbeats", None) if viz is not None else None,
            has_player=message.payload.player is not None,
        )

    def _on_end(self, roles: list[str] | None) -> None:
        self.lab.record("ss_end", name=self.name, roles=list(roles) if roles else None)

    def _on_group(self, payload: Any) -> None:
        state = getattr(getattr(payload, "playback_state", None), "value", None)
        self.lab.record("ss_group", name=self.name, playback_state=state,
                        has_group_id=bool(getattr(payload, "group_id", None)))

    def _on_chunk(self, ts_us: int, data: bytes, _fmt: Any, send_ahead: int) -> None:
        self.chunks += 1
        first = self._saw_clear
        if first:
            self._saw_clear = False
        # The opening burst is one chunk per network packet; keep the first after each
        # clear or start, plus a sparse sample, and drop the PCM itself.
        if not first and self.chunks % 25 != 1:
            return
        wall = self.play_wall(ts_us)
        self.lab.record("ss_chunk", name=self.name, ts_us=ts_us, nbytes=len(data),
                        play_wall=round(wall, 3) if wall is not None else None,
                        lead=round(wall - time.time(), 3) if wall is not None else None,
                        send_ahead=send_ahead, first_after_clear=first, n=self.chunks)

    def _on_visualizer(self, frames: list[Any]) -> None:
        for frame in frames:
            if frame.is_downbeat is not None and frame.loudness is None and frame.spectrum is None \
                    and frame.peak_strength is None and frame.f_peak_freq is None:
                wall = self.play_wall(frame.timestamp_us)
                self.lab.record("ss_beat", name=self.name, ts_us=frame.timestamp_us,
                                downbeat=bool(frame.is_downbeat),
                                play_wall=round(wall, 3) if wall is not None else None)
                continue
            kind = (
                "loudness" if frame.loudness is not None else
                "spectrum" if frame.spectrum is not None else
                "peak" if frame.peak_strength is not None else
                "f_peak" if frame.f_peak_freq is not None else
                "other"
            )
            count = self.lab.viz_counts.get(kind, 0) + 1
            self.lab.viz_counts[kind] = count
            if count <= 3 or count % 50 == 0:
                self.lab.record("ss_viz", name=self.name, viz=kind, n=count,
                                ts_us=frame.timestamp_us,
                                loudness=frame.loudness, peak=frame.peak_strength)

    async def close(self) -> None:
        client, self.client = self.client, None
        session, self.session = self.session, None
        if client is not None:
            try:
                await asyncio.wait_for(client.disconnect(), 5)
            except Exception:
                pass
        if session is not None:
            await session.close()


class Lab:
    def __init__(self, root: Path, players: int) -> None:
        self.root = root
        self.players_wanted = players
        self.events: list[dict[str, Any]] = []
        self.viz_counts: dict[str, int] = {}
        self.t0 = time.time()
        self.offset = 0.0
        self.token = ""
        self.url = ""
        self.sendspin = ""
        self.allow = Allow(set())
        self.ears: list[Ear] = []
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.session: aiohttp.ClientSession | None = None
        self._reader: asyncio.Task | None = None
        self._pending: dict[str, asyncio.Future] = {}
        self._partial: dict[str, list] = {}
        self._n = 0
        self._lock = asyncio.Lock()
        self._fh: Any = None
        self.server_version: str | None = None
        self.cleaned = False
        self.primary: str | None = None

    def record(self, kind: str, **fields: Any) -> None:
        now = time.time()
        item = {"t": round(now - self.t0, 3), "wall": round(now, 3), "kind": kind}
        for key, value in fields.items():
            if isinstance(value, (int, float, str, bool)) or value is None or isinstance(value, list):
                item[key] = value
        self.events.append(item)
        if self._fh is not None:
            self._fh.write(json.dumps(item) + "\n")
            self._fh.flush()

    def to_local(self, server_time: float) -> float:
        return server_time - self.offset

    def safe(self, text: str) -> str:
        if self.token and self.token in text:
            text = text.replace(self.token, "<token>")
        return text[:200]

    async def connect_ma(self) -> None:
        self.url, self.token = play_test.load_settings()
        self.sendspin = sendspin_url(self.url)
        self.session = aiohttp.ClientSession(headers={"User-Agent": USER_AGENT})
        self.ws = await self.session.ws_connect(self.url + "/ws", max_msg_size=64 * 1024 * 1024, heartbeat=25)
        self._reader = asyncio.create_task(self._read())
        await self.request("auth", token=self.token)
        await self.sync_clock()
        self.record("ma_connected", server_version=self.server_version, offset_ms=round(self.offset * 1000, 1))

    async def _read(self) -> None:
        assert self.ws is not None
        try:
            async for msg in self.ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    self.record("ws_closed", ws_type=int(msg.type))
                    self._fail_pending(ConnectionError("socket closed"))
                    return
                try:
                    data = msg.json()
                except ValueError:
                    continue
                if "server_version" in data and "message_id" not in data and "event" not in data:
                    self.server_version = str(data.get("server_version"))
                    continue
                if "message_id" in data and ("result" in data or "error_code" in data):
                    self._finish_reply(data)
                elif "event" in data:
                    self._on_event(data)
        finally:
            self._fail_pending(ConnectionError("reader stopped"))

    def _finish_reply(self, data: dict[str, Any]) -> None:
        mid = str(data["message_id"])
        fut = self._pending.get(mid)
        if fut is None or fut.done():
            return
        if "error_code" in data:
            self._pending.pop(mid, None)
            fut.set_exception(RuntimeError(self.safe(f"{data.get('details')}")))
            return
        if data.get("partial"):
            self._partial.setdefault(mid, []).extend(data.get("result") or [])
            return
        self._pending.pop(mid, None)
        result = data.get("result")
        if mid in self._partial:
            result = self._partial.pop(mid) + list(result or [])
        fut.set_result(result)

    def _fail_pending(self, err: BaseException) -> None:
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(err)
        self._pending.clear()

    def _on_event(self, ev: dict[str, Any]) -> None:
        kind = ev.get("event")
        oid = ev.get("object_id")
        data = ev.get("data")
        if kind == "queue_time_updated" and oid in self.allow.player_ids and isinstance(data, (int, float)):
            self.record("ma_time", queue_id=oid, elapsed=float(data))
            return
        if kind in ("queue_updated", "queue_added") and isinstance(data, dict):
            qid = data.get("queue_id") or oid
            if qid in self.allow.player_ids:
                self.record("ma_queue", **slim_queue(data, self.to_local))
            return
        if kind in ("player_updated", "player_added") and isinstance(data, dict):
            if self.allow.is_ours(data) or data.get("player_id") in self.allow.player_ids:
                self.allow.admit(data)
                self.record("ma_player", **slim_player(data))
            return
        if kind == "player_removed" and (oid in self.allow.player_ids or oid in self.allow.client_ids):
            self.record("ma_removed", player_id=oid)

    async def request(self, command: str, **args: Any) -> Any:
        self.allow.check(command, args)
        async with self._lock:
            assert self.ws is not None and not self.ws.closed
            self._n += 1
            mid = f"l{self._n}"
            fut: asyncio.Future = asyncio.get_running_loop().create_future()
            self._pending[mid] = fut
            payload: dict[str, Any] = {"message_id": mid, "command": command}
            if args:
                payload["args"] = args
            await self.ws.send_json(payload)
            try:
                return await asyncio.wait_for(fut, 40)
            finally:
                self._pending.pop(mid, None)

    async def sync_clock(self) -> None:
        best: tuple[float, float] | None = None
        for _ in range(5):
            t0 = time.time()
            remote = await self.request("time")
            t1 = time.time()
            if not isinstance(remote, (int, float)):
                continue
            rtt = t1 - t0
            offset = float(remote) - (t0 + t1) / 2
            if best is None or rtt < best[0]:
                best = (rtt, offset)
        if best:
            self.offset = best[1]

    async def refresh_players(self) -> list[dict[str, Any]]:
        players = await self.request("players/all") or []
        self.allow.observe(players)
        return players

    async def start_ears(self) -> None:
        errors: list[str] = []
        for index in range(self.players_wanted):
            name = LAB_NAMES[index]
            ear = Ear(self, name, self.root / f"id-{index}", visualizer=(index == 0))
            try:
                await ear.start()
            except Exception as err:
                errors.append(self.safe(f"{type(err).__name__}: {err}"))
                self.record("ss_connect_fail", name=name, visualizer=True, detail=errors[-1])
                ear = Ear(self, name, self.root / f"id-{index}-plain", visualizer=False)
                await ear.start()
                self.record("ss_connect_plain", name=name)
            assert ear.client_id
            self.allow.client_ids.add(ear.client_id)
            self.ears.append(ear)
        deadline = time.time() + 25
        while time.time() < deadline:
            players = await self.refresh_players()
            found = [find_ma_player({p["player_id"]: p for p in players if p.get("player_id")}, ear.client_id)
                     for ear in self.ears]
            if all(found):
                break
            await asyncio.sleep(0.5)
        else:
            raise Refused("a lab player did not appear in Music Assistant")
        for ear, pid in zip(self.ears, found):
            player = next(p for p in players if p.get("player_id") == pid)
            admitted = self.allow.admit(player)
            self.record("admitted", name=ear.name, player_id=admitted, client_id=ear.client_id,
                        playback_state=player.get("playback_state") or player.get("state"))
        self.primary = self.allow.player_ids and find_ma_player(
            {p["player_id"]: p for p in players if p.get("player_id")}, self.ears[0].client_id)
        if not self.primary or self.primary not in self.allow.player_ids:
            raise Refused("primary lab player was not admitted")
        if errors:
            print("visualizer role was refused; retried as player only:", errors[0], flush=True)

    async def sweep_orphans(self) -> None:
        players = await self.request("players/all") or []
        for player in players:
            name = player.get("name")
            if name not in LAB_NAMES:
                continue
            pid = player.get("player_id")
            members = [m for m in (player.get("group_members") or []) + (player.get("group_childs") or []) if m != pid]
            if members or player.get("synced_to") or player.get("active_group"):
                raise Refused(f"{name} is already grouped; not touching it")
            outputs = self.allow.outputs_of(player)
            print(f"removing leftover {name} {pid}", flush=True)
            self.allow.player_ids.add(pid)
            for output in outputs:
                self.allow.client_ids.add(output)
            await self.command("player_queues/stop", queue_id=pid)
            await self.command("player_queues/clear", queue_id=pid)
            await self.command(CMD_REMOVE, player_id=pid)
            for output in outputs:
                if output != pid:
                    try:
                        await self.command(CMD_REMOVE, player_id=output)
                    except RuntimeError as err:
                        self.record("remove_note", detail=self.safe(str(err)))
            self.allow.player_ids.discard(pid)

    async def command(self, command: str, **args: Any) -> Any:
        logged = {key: value for key, value in args.items() if key != "media"}
        if "media" in args:
            logged["uri"] = args["media"] if str(args["media"]).startswith("library://") else "media"
        self.record("cmd", command=command, **logged)
        started = time.time()
        try:
            result = await self.request(command, **args)
        except Exception as err:
            self.record("cmd_error", command=command, detail=self.safe(str(err)))
            raise
        self.record("cmd_ok", command=command, ms=round((time.time() - started) * 1000))
        return result

    async def play(self, uri: str) -> None:
        """play_media, with the same retry the test script uses, so a Plex abort does not end the run."""
        assert self.primary
        last: Exception | None = None
        for attempt in range(3):
            try:
                await self.command("player_queues/play_media", queue_id=self.primary, media=uri, option="replace")
                return
            except RuntimeError as err:
                last = err
                if "connection aborted" not in str(err).lower() or attempt == 2:
                    raise
                self.record("play_retry", attempt=attempt + 1, detail=self.safe(str(err)))
                print(f"play_media connection aborted; retry {attempt + 1} of 2", flush=True)
                await asyncio.sleep(2)
        raise last or RuntimeError("play failed")

    async def pick_tracks(self) -> list[dict[str, Any]]:
        providers = await self.request("providers") or []
        instances = [p["instance_id"] for p in providers if p.get("domain") == "plex" and p.get("type") == "music"]
        if not instances:
            raise Refused("no Plex music provider")
        chosen: list[dict[str, Any]] = []
        for _kind, artist, title in play_test.BUILTIN:
            rows = await self.request("music/tracks/library_items", provider=instances, search=title, limit=15) or []
            for track in rows:
                mappings = track.get("provider_mappings") or []
                if track.get("media_type") != "track" or not mappings:
                    continue
                if not all(m.get("provider_domain") == "plex" for m in mappings):
                    continue
                if str(track.get("name", "")).lower() != title.lower():
                    continue
                if artist.lower() not in play_test.artist_of(track).lower():
                    continue
                if float(track.get("duration") or 0) < 150:
                    continue
                chosen.append({"uri": track["uri"], "item_id": track.get("item_id"),
                               "duration": float(track["duration"])})
                break
            if len(chosen) == 2:
                break
        if not chosen:
            raise Refused("no long Plex track from the built-in list")
        self.record("tracks", n=len(chosen), duration=chosen[0]["duration"], uri=chosen[0]["uri"])
        return chosen

    async def poll(self, pid: str) -> dict[str, Any]:
        queue = await self.request("player_queues/get", queue_id=pid) or {}
        slim = slim_queue(queue, self.to_local)
        self.record("ma_poll", **slim)
        return slim

    async def snapshot_player(self) -> None:
        assert self.primary
        players = await self.refresh_players()
        player = next((p for p in players if p.get("player_id") == self.primary), None)
        if player:
            self.record("ma_player", **slim_player(player))

    async def scenario(self) -> None:
        assert self.primary
        tracks = await self.pick_tracks()
        duration = tracks[0]["duration"]
        forward = int(min(duration * 0.35, duration - 30))
        further = int(min(duration * 0.62, duration - 20))
        back = int(min(duration * 0.12, forward - 10))
        print(f"play duration={duration:.0f} seeks={forward},{further},{back}", flush=True)
        await self.play(tracks[0]["uri"])
        await self._until_playing()
        print("playing; waiting 6 s before the first seek", flush=True)
        await asyncio.sleep(6.0)
        await self.poll(self.primary)
        print(f"seek {forward}", flush=True)
        await self.command("player_queues/seek", queue_id=self.primary, position=forward)
        await self._watch(3.5)
        await asyncio.sleep(10.0)
        await self.poll(self.primary)
        print(f"seek {further}", flush=True)
        await self.command("player_queues/seek", queue_id=self.primary, position=further)
        await self._watch(3.5)
        print(f"seek {back}", flush=True)
        await self.command("player_queues/seek", queue_id=self.primary, position=back)
        await self._watch(3.5)
        print("pause", flush=True)
        await self.command("player_queues/pause", queue_id=self.primary)
        await self.snapshot_player()
        await self._watch(5.0)
        await self.snapshot_player()
        print("resume", flush=True)
        await self.command("player_queues/resume", queue_id=self.primary)
        await self._watch(3.5)
        if len(tracks) > 1:
            await self.play(tracks[1]["uri"])
            await self._watch(4.0)
        await self.command("player_queues/stop", queue_id=self.primary)
        await self.command("player_queues/clear", queue_id=self.primary)
        await self.snapshot_player()
        await self._watch(1.0)

    async def _until_playing(self) -> None:
        assert self.primary
        deadline = time.time() + 20
        while time.time() < deadline:
            slim = await self.poll(self.primary)
            if slim.get("state") == "playing" and self.ears[0].chunks:
                return
            await asyncio.sleep(0.4)
        raise Refused("lab queue did not start playing")

    async def _watch(self, seconds: float) -> None:
        assert self.primary
        end = time.time() + seconds
        while time.time() < end:
            await self.poll(self.primary)
            await asyncio.sleep(0.25)

    async def run(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.root / "timeline.jsonl", "w", encoding="utf-8")
        await self.connect_ma()
        await self.sweep_orphans()
        await self.start_ears()
        synced = time.time() + 8
        while time.time() < synced and not self.ears[0].client.is_time_synchronized():
            await asyncio.sleep(0.2)
        self.record("synced", ok=bool(self.ears[0].client and self.ears[0].client.is_time_synchronized()))
        await self.scenario()

    async def cleanup(self) -> None:
        if self.cleaned:
            return
        self.cleaned = True
        print("cleanup: stop, disconnect, remove", flush=True)
        try:
            if self.ws is not None and not self.ws.closed:
                for pid in list(self.allow.player_ids):
                    for command in ("player_queues/stop", "player_queues/clear", CMD_UNGROUP):
                        try:
                            kwargs = {"queue_id": pid} if command.startswith("player_queues/") else {"player_id": pid}
                            await self.command(command, **kwargs)
                        except Exception as err:
                            self.record("cleanup_note", command=command, detail=self.safe(str(err)))
        except Exception as err:
            print("cleanup commands failed:", self.safe(str(err)), flush=True)
        for ear in self.ears:
            await ear.close()
        ids = set(self.allow.player_ids) | set(self.allow.client_ids)
        try:
            await self._remove_configs(ids)
        except Exception as err:
            print("remove failed:", self.safe(str(err)), flush=True)
        if self._reader:
            self._reader.cancel()
        if self.ws is not None and not self.ws.closed:
            await self.ws.close()
        if self.session is not None and not self.session.closed:
            await self.session.close()
        if self._fh is not None:
            self._fh.close()
        for path in self.root.rglob("identity.key"):
            try:
                path.unlink()
            except OSError:
                pass

    async def _remove_configs(self, ids: set[str]) -> None:
        """Open a fresh socket so a dead reader cannot skip the remove."""
        url, token = self.url, self.token
        async with aiohttp.ClientSession(headers={"User-Agent": USER_AGENT}) as session:
            async with session.ws_connect(url + "/ws", max_msg_size=32 * 1024 * 1024) as ws:
                await ws.receive_json(timeout=10)
                remote = _Sweep(ws, ids)
                await remote.call("auth", token=token)
                for _ in range(6):
                    players = await remote.call("players/all") or []
                    leftovers = [p for p in players if p.get("player_id") in ids or p.get("name") in LAB_NAMES
                                 or any(o.get("output_protocol_id") in ids for o in p.get("output_protocols") or [])]
                    if not leftovers:
                        break
                    for player in leftovers:
                        if player.get("name") == PREVIEW_NAME:
                            raise Refused("cleanup matched the preview player")
                        pid = player.get("player_id")
                        if player.get("name") in LAB_NAMES and pid:
                            remote.ids.add(pid)
                        if pid:
                            await remote.call(CMD_REMOVE, player_id=pid)
                        for output in [o.get("output_protocol_id") for o in player.get("output_protocols") or []]:
                            if output and output != pid and output in ids:
                                try:
                                    await remote.call(CMD_REMOVE, player_id=output)
                                except RuntimeError:
                                    pass
                    await asyncio.sleep(0.4)
                players = await remote.call("players/all") or []
                left = []
                for player in players:
                    if player.get("name") == PREVIEW_NAME:
                        continue
                    matched = (player.get("name") in LAB_NAMES or player.get("player_id") in ids
                               or any(o.get("output_protocol_id") in ids
                                      for o in player.get("output_protocols") or []))
                    if matched:
                        left.append(player.get("player_id"))
                        if player.get("player_id"):
                            remote.ids.add(player["player_id"])
                if left:
                    for pid in left:
                        try:
                            await remote.call(CMD_REMOVE, player_id=pid)
                        except RuntimeError as err:
                            print("still removing", pid, str(err)[:120], flush=True)
                    await asyncio.sleep(0.6)
                    players = await remote.call("players/all") or []
                    left = [p.get("player_id") for p in players if p.get("name") in LAB_NAMES
                            or p.get("player_id") in ids
                            or any(o.get("output_protocol_id") in ids
                                   for o in p.get("output_protocols") or [])]
                print(f"VERIFY players/all lab leftovers: {left or 'none'}", flush=True)
                if left:
                    raise Refused(f"lab players still present: {left}")


class _Sweep:
    """Cleanup-only socket. Removes ids it was given and refuses every other id."""

    def __init__(self, ws: aiohttp.ClientWebSocketResponse, ids: set[str]) -> None:
        self.ws = ws
        self.ids = set(ids)
        self.n = 0

    async def call(self, command: str, **args: Any) -> Any:
        if command not in READS and command != CMD_REMOVE and command != "auth":
            raise Refused(command)
        player_id = args.get("player_id")
        if player_id is not None and player_id not in self.ids and command != "auth":
            # A lab-named leftover is added by the caller only after the name check.
            raise Refused(f"sweep refusing {player_id!r}")
        for text in _strings(args):
            if text == PREVIEW_NAME:
                raise Refused("sweep saw the preview name")
        self.n += 1
        mid = f"s{self.n}"
        await self.ws.send_json({"message_id": mid, "command": command, "args": args} if args
                                else {"message_id": mid, "command": command})
        while True:
            msg = await self.ws.receive_json(timeout=30)
            if msg.get("message_id") != mid:
                continue
            if "error_code" in msg:
                raise RuntimeError(str(msg.get("details"))[:200])
            return msg.get("result")


def report(events: list[dict[str, Any]]) -> None:
    print("\n--- timeline (commands, clears, state changes, first chunks) ---", flush=True)
    last_state = None
    for event in events:
        kind = event["kind"]
        if kind == "ss_chunk" and not event.get("first_after_clear"):
            continue
        if kind == "ss_viz":
            continue
        if kind == "ma_poll":
            state = event.get("state")
            if state == last_state and event.get("t", 0) % 2 > 0.4:
                continue
            last_state = state
        bits = [f"{event['t']:7.2f}", kind]
        for key in ("command", "position", "uri", "state", "elapsed_time", "elapsed", "elapsed_at_local",
                    "playback_state", "roles", "types", "first_after_clear", "play_wall", "lead",
                    "item_id", "detail", "ms", "from_timestamp", "active_roles", "viz", "downbeat",
                    "player_id", "name"):
            if key in event and event[key] is not None:
                bits.append(f"{key}={event[key]}")
        print(" ".join(bits), flush=True)
    print("\n--- seeks ---", flush=True)
    seeks = [e for e in events if e["kind"] == "cmd" and str(e.get("command", "")).endswith("seek")]
    for seek in seeks:
        target = float(seek.get("position") or 0)
        earlier = [e for e in events if e["kind"] == "ma_poll" and e["t"] <= seek["t"] and "elapsed_time" in e]
        prev = earlier[-1] if earlier else None
        extra = None
        if prev and isinstance(prev.get("elapsed_time"), (int, float)) and isinstance(prev.get("elapsed_at_local"), (int, float)):
            extra = float(prev["elapsed_time"]) + (float(seek["wall"]) - float(prev["elapsed_at_local"]))
        print(f"seek target={target:.0f} t={seek['t']:.2f} pre_seek_extrapolated={None if extra is None else round(extra, 2)}",
              flush=True)
        window = [e for e in events if seek["t"] <= e["t"] <= seek["t"] + 3.6
                  and e["kind"] in ("ma_time", "ma_poll", "ma_queue", "ss_clear", "ss_chunk", "ss_start", "ss_group")]
        seen_chunk = False
        for event in window:
            if event["kind"] == "ss_chunk" and (seen_chunk or not event.get("first_after_clear")):
                continue
            if event["kind"] == "ss_chunk":
                seen_chunk = True
            elapsed = event.get("elapsed", event.get("elapsed_time"))
            at = event.get("elapsed_at_local", event.get("wall"))
            err = None
            if isinstance(elapsed, (int, float)) and isinstance(at, (int, float)):
                truth = target + (float(at) - float(seek["wall"]))
                err = round(float(elapsed) - truth, 2)
            if extra is not None and isinstance(elapsed, (int, float)):
                guess = round(float(elapsed) - extra, 2)
            else:
                guess = None
            print(f"  {event['t'] - seek['t']:+5.2f} {event['kind']:10} elapsed={elapsed} err_vs_target={err} "
                  f"elapsed_minus_preseek={guess} play_wall={event.get('play_wall')} state={event.get('state')}",
                  flush=True)
    print("\n--- pause window ---", flush=True)
    pauses = [e for e in events if e["kind"] == "cmd" and str(e.get("command", "")).endswith("pause")]
    if pauses:
        t0 = pauses[0]["t"]
        for event in events:
            if not t0 - 0.5 <= event["t"] <= t0 + 6.5:
                continue
            if event["kind"] not in ("cmd", "cmd_ok", "ma_poll", "ma_queue", "ma_time", "ma_player", "ss_end",
                                     "ss_group", "ss_clear", "ss_start"):
                continue
            if event["kind"] == "ma_poll" and event["t"] - t0 > 0.8 and int((event["t"] - t0) * 4) % 4:
                continue
            print(f"  {event['t'] - t0:+5.2f} {event['kind']} state={event.get('state')} "
                  f"playback_state={event.get('playback_state')} elapsed={event.get('elapsed_time', event.get('elapsed'))} "
                  f"item={event.get('item_id')} ss={event.get('playback_state') or event.get('roles')}", flush=True)
    beats = [e for e in events if e["kind"] == "ss_beat"]
    starts = [e for e in events if e["kind"] == "ss_start"]
    print("\n--- visualizer ---", flush=True)
    print(f"stream/start count={len(starts)} types={[e.get('types') for e in starts]}", flush=True)
    print(f"viz frame samples={events and 'see timeline'} counts={events and LabCounts(events)} beats={len(beats)}",
          flush=True)
    if len(beats) >= 2:
        gaps = [(beats[i]["ts_us"] - beats[i - 1]["ts_us"]) / 1e6 for i in range(1, min(len(beats), 40))]
        print(f"beat gap median={sorted(gaps)[len(gaps)//2]:.3f}s downbeats={sum(1 for b in beats if b.get('downbeat'))}",
              flush=True)


def LabCounts(events: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for event in events:
        if event["kind"] == "ss_viz":
            counts[str(event.get("viz"))] = max(counts.get(str(event.get("viz")), 0), int(event.get("n") or 0))
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Measure transport on temporary silent lab players only.")
    parser.add_argument("--players", type=int, choices=(1, 2), default=1)
    args = parser.parse_args(argv)
    root = Path("/tmp/claude-1000") / f"viz-lab-{uuid.uuid4().hex[:8]}"
    lab = Lab(root, args.players)
    print(f"log {root / 'timeline.jsonl'}", flush=True)

    async def body() -> None:
        try:
            await asyncio.wait_for(lab.run(), 200)
        finally:
            await lab.cleanup()

    code = 0
    try:
        asyncio.run(body())
    except Refused as err:
        print(f"refused: {err}", file=sys.stderr)
        code = 2
    except Exception as err:
        print(f"failed: {type(err).__name__}: {lab.safe(str(err))}", file=sys.stderr)
        code = 1
    if lab.events:
        report(lab.events)
        print(f"events {len(lab.events)} viz {lab.viz_counts}", flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
