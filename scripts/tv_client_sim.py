#!/usr/bin/env python3
"""Reference TV client for docs/tv-protocol.md.

Connects to a hub, sends hello, runs the section 3.4 clock sync, and schedules
each frame the way section 3.5 would (lateness against the local show time, late
frames dropped). Optionally decodes the Annex-B stream with ffmpeg and writes
one picture to a PNG. Nothing is played out loud.

    .venv/bin/python scripts/tv_client_sim.py --hub http://127.0.0.1:8787 --room living_room --seconds 30
    .venv/bin/python scripts/tv_client_sim.py --rooms living_room,bedroom,patio --seconds 60 --json
    .venv/bin/python scripts/tv_client_sim.py --room patio --set preset=neon-grid
    .venv/bin/python scripts/tv_client_sim.py --room patio --snapshot out/patio.png
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import math
import shutil
import struct
import sys
import time
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

import aiohttp

PING_FAST = 8
PING_GAP = 0.1
PING_STEADY = 2.0
STATS_INTERVAL = 5.0
RTT_LIMIT_US = 200_000
LATE_FRAME_SLACK_NS = 250_000_000
EXTREME_US = 5_000_000


def default_caps() -> dict[str, Any]:
    """A Fire TV Stick 4K class hello: 3840x2160 panel, hardware H.264 and HEVC."""
    return {
        "client": {
            "app": "tv-client-sim", "version": "0.1.0", "model": "AFTMM",
            "sdk": 28, "abi": "armeabi-v7a",
        },
        "display": {
            "width": 3840, "height": 2160, "refresh_hz": 60.0,
            "modes": [[3840, 2160, 60.0], [1920, 1080, 60.0]],
        },
        "decoders": [
            {
                "mime": "video/avc", "name": "OMX.MTK.VIDEO.DECODER.AVC", "hw": True,
                "max_width": 3840, "max_height": 2160, "max_fps": 60,
                "profiles": ["baseline", "main", "high"], "max_level": "5.1",
            },
            {
                "mime": "video/hevc", "name": "OMX.MTK.VIDEO.DECODER.HEVC", "hw": True,
                "max_width": 3840, "max_height": 2160, "max_fps": 60,
                "profiles": ["main", "main10"], "max_level": "5.1",
            },
        ],
        "max_bitrate_mbps": None,
        "network": "wifi",
    }


def would_show(lateness_us: float, period_us: int, since_shown_ns: int | None,
               discontinuity: bool, show_unknown: bool) -> bool:
    """Section 3.5: show, unless the picture is more than one frame late and a
    picture was shown in the last 250 ms. A discontinuity starts a fresh schedule.
    ``show_us == 0`` is shown as soon as it arrives."""
    if show_unknown or discontinuity:
        return True
    if lateness_us > period_us:
        if since_shown_ns is None or since_shown_ns >= LATE_FRAME_SLACK_NS:
            return True
        return False
    return True


class Clock:
    """offset = hub_clock - local_clock, from the sample with the smallest rtt."""

    def __init__(self) -> None:
        self.samples: deque[dict[str, float]] = deque(maxlen=16)
        self.fast_left = 0
        self._id = 0

    def next_id(self) -> int:
        self._id += 1
        return self._id

    def note_pong(self, t0: int, t1: int, t2: int, t3: int) -> None:
        rtt = (t3 - t0) - (t2 - t1)
        offset = ((t1 - t0) + (t2 - t3)) / 2
        self.samples.append({
            "offset": offset, "rtt": rtt,
            "mono_ns": time.monotonic_ns(), "wall_us": t3,
        })

    def best(self) -> dict[str, float] | None:
        if not self.samples:
            return None
        good = [s for s in self.samples if s["rtt"] <= RTT_LIMIT_US]
        pool = good or list(self.samples)
        return min(pool, key=lambda s: s["rtt"])

    def local_now_us(self) -> float:
        """Local wall microseconds, advanced with the monotonic clock from the best sample."""
        sample = self.best()
        if sample is None:
            return time.time_ns() / 1000
        return sample["wall_us"] + (time.monotonic_ns() - sample["mono_ns"]) / 1000

    def offset(self) -> float:
        sample = self.best()
        return 0.0 if sample is None else sample["offset"]


def stream_url(hub: str, room: str) -> str:
    parts = urlsplit(hub if "://" in hub else "http://" + hub)
    scheme = "wss" if parts.scheme == "https" else "ws"
    return f"{scheme}://{parts.netloc}/tv/stream?{urlencode({'room': room, 'v': '1'})}"


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[rank - 1]


def _parse_set(text: str) -> tuple[str, Any]:
    if "=" not in text:
        raise SystemExit(f"--set expects key=value, got {text!r}")
    key, raw = text.split("=", 1)
    if key == "colors":   # "#ff0000,#00ff00" -> a list, as the settings echo carries it
        return key, [c.strip().lower() for c in raw.split(",") if c.strip()]
    return key, _parse_value(raw)


def _parse_value(text: str) -> Any:
    lowered = text.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if lowered == "null":
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


async def run_client(hub: str, room: str, *, seconds: float = 30.0,
                     sets: list[tuple[str, Any]] | None = None, decode: bool = True,
                     snapshot: str | None = None, caps: dict[str, Any] | None = None,
                     session: aiohttp.ClientSession | None = None) -> dict[str, Any]:
    """One room. Returns a JSON-serialisable summary. Never plays audio."""
    own = session is None
    if session is None:
        session = aiohttp.ClientSession()
    try:
        return await _run(session, hub, room, seconds, list(sets or []), decode, snapshot, caps)
    finally:
        if own:
            await session.close()


async def _run(session: aiohttp.ClientSession, hub: str, room: str, seconds: float,
               sets: list[tuple[str, Any]], decode: bool, snapshot: str | None,
               caps: dict[str, Any] | None) -> dict[str, Any]:
    hello = copy.deepcopy(caps or default_caps())
    hello["type"] = "hello"
    hello["protocol"] = 1
    hello["room"] = room
    summary_decoders = list(hello.get("decoders") or [])
    summary: dict[str, Any] = {
        "room": room, "frames": 0, "keyframes": 0, "seq_gaps": 0, "shown": 0,
        "dropped_late": 0, "epoch_drops": 0, "bad_frames": 0, "keyframe_first": None,
        "fps": None, "decoded": 0, "decode_error": None, "snapshot": None, "snapshot_error": None,
        "config": None, "clock": {"offset_us": None, "rtt_us": None, "samples": 0},
        "lead_ms": {"p50": None, "p95": None, "min": None},
        "settings": None, "settings_count": 0, "state": None, "state_count": 0,
        "sets": [], "close_code": None, "error": None,
        "_decoders": summary_decoders,
    }
    clock = Clock()
    deadline = time.monotonic() + seconds
    stop = asyncio.Event()
    try:
        timeout = aiohttp.ClientWSTimeout(ws_close=2)
        async with session.ws_connect(stream_url(hub, room), heartbeat=10, timeout=timeout) as ws:
            await ws.send_json(hello)
            ping_task = asyncio.create_task(_ping_loop(ws, clock, stop))
            stats_task = asyncio.create_task(_stats_loop(ws, clock, summary, stop))
            decoder = _Decoder(summary) if decode else None
            try:
                await _receive(ws, summary, clock, sets, decoder, snapshot, deadline)
            finally:
                stop.set()
                ping_task.cancel()
                stats_task.cancel()
                await asyncio.gather(ping_task, stats_task, return_exceptions=True)
                if decoder is not None:
                    summary["decoded"], summary["decode_error"] = await decoder.finish()
                if snapshot and summary.get("_annex"):
                    err = await _write_png(summary.pop("_annex"), summary.get("config"), snapshot)
                    summary["snapshot"] = None if err else snapshot
                    summary["snapshot_error"] = err
                else:
                    summary.pop("_annex", None)
            summary["close_code"] = ws.close_code
    except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as exc:
        summary["error"] = str(exc)
    _finish_summary(summary, clock)
    return summary


async def _receive(ws: aiohttp.ClientWebSocketResponse, summary: dict[str, Any], clock: Clock,
                   sets: list[tuple[str, Any]], decoder: _Decoder | None, snapshot: str | None,
                   deadline: float) -> None:
    leads: list[float] = []
    media: list[int] = []
    last_seq: int | None = None
    last_epoch: int | None = None
    last_shown_ns: int | None = None
    extreme = 0
    annex = bytearray()
    next_set = 0
    inflight: dict[str, Any] | None = None
    started_sets = False
    summary["_annex"] = annex

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            msg = await asyncio.wait_for(ws.receive(), remaining)
        except asyncio.TimeoutError:
            break
        if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED):
            summary["close_code"] = msg.data if msg.type == aiohttp.WSMsgType.CLOSE else ws.close_code
            break
        if msg.type == aiohttp.WSMsgType.ERROR:
            summary["error"] = "websocket error"
            break
        if msg.type == aiohttp.WSMsgType.TEXT:
            data = json.loads(msg.data)
            if not started_sets and sets:
                started_sets = True
                inflight, next_set = await _send_set(ws, sets, next_set, inflight)
            kind = data.get("type")
            if kind == "pong":
                _take_pong(clock, data)
            elif kind == "config":
                summary["config"] = _config_view(data)
                if decoder is not None and decoder.codec != data.get("codec"):
                    await decoder.restart(data.get("codec") or "h264")
            elif kind == "settings":
                summary["settings"] = data.get("values")
                summary["settings_count"] += 1
                inflight, next_set = await _match_set(ws, sets, data.get("values") or {}, inflight, next_set, summary)
            elif kind == "state":
                summary["state"] = data
                summary["state_count"] += 1
            elif kind == "set_result" and inflight is not None and data.get("id") == inflight["id"] and not data.get("ok"):
                inflight["ok"] = False
                inflight["ms"] = (time.monotonic() - inflight["t0"]) * 1000
                inflight["error"] = data.get("error")
                summary["sets"].append(_set_view(inflight))
                inflight = None
                inflight, next_set = await _send_set(ws, sets, next_set, inflight)
            elif kind == "error":
                summary["error"] = data.get("message") or data.get("code")
            elif kind == "stop":
                summary["stop"] = data.get("reason")
                break
            continue
        if msg.type != aiohttp.WSMsgType.BINARY:
            continue
        frame = _parse_frame(msg.data)
        if frame is None:
            summary["bad_frames"] += 1
            continue
        cfg = summary["config"] or {}
        cfg_epoch = cfg.get("epoch")
        if cfg_epoch is not None and frame["epoch"] != (int(cfg_epoch) & 0xFFFF):
            summary["epoch_drops"] += 1
            continue
        if last_seq is not None and frame["epoch"] == last_epoch and frame["seq"] != last_seq + 1:
            summary["seq_gaps"] += frame["seq"] - last_seq - 1 if frame["seq"] > last_seq else 1
        last_seq = frame["seq"]
        last_epoch = frame["epoch"]
        summary["frames"] += 1
        if frame["keyframe"]:
            summary["keyframes"] += 1
        if summary["keyframe_first"] is None:
            summary["keyframe_first"] = bool(frame["keyframe"])
        media.append(frame["media_us"])
        now_ns = time.monotonic_ns()
        local_now = clock.local_now_us()
        if frame["show_us"] == 0:
            lateness = 0.0
            lead_ms = None
        else:
            local_show = frame["show_us"] - clock.offset()
            lateness = local_now - local_show
            lead_ms = (local_show - local_now) / 1000
            leads.append(lead_ms)
        since = None if last_shown_ns is None else now_ns - last_shown_ns
        period = int(round(1_000_000 / (cfg.get("fps") or 30)))
        show = would_show(lateness, period, since, frame["discontinuity"], frame["show_us"] == 0)
        if show:
            summary["shown"] += 1
            last_shown_ns = now_ns
        else:
            summary["dropped_late"] += 1
        if frame["show_us"] and abs(lateness) > EXTREME_US:
            extreme += 1
            if extreme >= 10:
                clock.fast_left = PING_FAST
                extreme = 0
        else:
            extreme = 0
        if frame["payload"]:
            if snapshot is not None and len(annex) < 8 * 1024 * 1024:
                annex.extend(frame["payload"])
            if decoder is not None:
                await decoder.write(frame["payload"])
    summary["_leads"] = leads
    summary["_media"] = media
    if inflight is not None:
        inflight["ok"] = False
        inflight["ms"] = (time.monotonic() - inflight["t0"]) * 1000
        summary["sets"].append(_set_view(inflight))


def _parse_frame(buf: bytes) -> dict[str, Any] | None:
    if not buf:
        return None
    header_len = buf[0]
    if header_len < 24 or len(buf) < header_len:
        return None
    flags, epoch, seq, media_us, show_us = struct.unpack_from(">BHIqq", buf, 1)
    return {
        "flags": flags, "keyframe": bool(flags & 1), "discontinuity": bool(flags & 2),
        "epoch": epoch, "seq": seq, "media_us": media_us, "show_us": show_us,
        "payload": buf[header_len:],
    }


def _take_pong(clock: Clock, data: dict[str, Any]) -> None:
    t0, t1, t2 = data.get("t0"), data.get("t1"), data.get("t2")
    if not all(isinstance(t, (int, float)) and not isinstance(t, bool) for t in (t0, t1, t2)):
        return
    clock.note_pong(int(t0), int(t1), int(t2), time.time_ns() // 1000)


def _config_view(data: dict[str, Any]) -> dict[str, Any]:
    keep = ("codec", "mime", "profile", "width", "height", "fps", "epoch", "lead_ms",
            "display_offset_ms", "room", "session")
    view = {k: data.get(k) for k in keep}
    view["csd_count"] = len(data.get("csd") or [])
    return view


async def _send_set(ws, sets, next_set, inflight):
    if inflight is not None or next_set >= len(sets) or ws.closed:
        return inflight, next_set
    key, value = sets[next_set]
    inflight = {"key": key, "value": value, "id": next_set + 1, "t0": time.monotonic(), "ok": False, "ms": None}
    await ws.send_json({"type": "set", "id": inflight["id"], "values": {key: value}})
    return inflight, next_set + 1


async def _match_set(ws, sets, values, inflight, next_set, summary):
    if inflight is not None and _same(values.get(inflight["key"]), inflight["value"]):
        inflight["ok"] = True
        inflight["ms"] = (time.monotonic() - inflight["t0"]) * 1000
        summary["sets"].append(_set_view(inflight))
        inflight = None
        inflight, next_set = await _send_set(ws, sets, next_set, inflight)
    return inflight, next_set


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool):
        return abs(float(a) - float(b)) < 1e-6
    return a == b


def _set_view(inflight: dict[str, Any]) -> dict[str, Any]:
    out = {"key": inflight["key"], "value": inflight["value"], "ok": inflight["ok"],
           "ms": None if inflight["ms"] is None else round(inflight["ms"], 3)}
    if inflight.get("error"):
        out["error"] = inflight["error"]
    return out


def _finish_summary(summary: dict[str, Any], clock: Clock) -> None:
    leads = summary.pop("_leads", [])
    media = summary.pop("_media", [])
    summary.pop("_annex", None)
    summary.pop("_decoders", None)
    if len(media) >= 2 and media[-1] > media[0]:
        summary["fps"] = round((len(media) - 1) * 1_000_000 / (media[-1] - media[0]), 3)
    summary["lead_ms"] = {
        "p50": _round(_percentile(leads, 50)),
        "p95": _round(_percentile(leads, 95)),
        "min": _round(min(leads) if leads else None),
    }
    best = clock.best()
    summary["clock"] = {
        "offset_us": None if best is None else round(best["offset"]),
        "rtt_us": None if best is None else round(best["rtt"]),
        "samples": len(clock.samples),
    }


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 3)


async def _ping_loop(ws, clock: Clock, stop: asyncio.Event) -> None:
    async def burst(count: int) -> None:
        for _ in range(count):
            if stop.is_set() or ws.closed:
                return
            t0 = time.time_ns() // 1000
            try:
                await ws.send_json({"type": "ping", "id": clock.next_id(), "t0": t0})
            except (ConnectionError, RuntimeError):
                return
            try:
                await asyncio.wait_for(stop.wait(), PING_GAP)
                return
            except asyncio.TimeoutError:
                pass

    try:
        await burst(PING_FAST)
        while not stop.is_set() and not ws.closed:
            try:
                await asyncio.wait_for(stop.wait(), PING_STEADY)
                return
            except asyncio.TimeoutError:
                pass
            if clock.fast_left:
                count, clock.fast_left = clock.fast_left, 0
                await burst(count)
            else:
                t0 = time.time_ns() // 1000
                try:
                    await ws.send_json({"type": "ping", "id": clock.next_id(), "t0": t0})
                except (ConnectionError, RuntimeError):
                    return
    except asyncio.CancelledError:
        return


async def _stats_loop(ws, clock: Clock, summary: dict[str, Any], stop: asyncio.Event) -> None:
    try:
        while not stop.is_set() and not ws.closed:
            try:
                await asyncio.wait_for(stop.wait(), STATS_INTERVAL)
                return
            except asyncio.TimeoutError:
                pass
            best = clock.best()
            leads = summary.get("_leads") or []
            try:
                await ws.send_json({
                    "type": "stats",
                    "received": summary["frames"],
                    "decoded": summary["decoded"],
                    "shown": summary["shown"],
                    "dropped_late": summary["dropped_late"],
                    "late_ms_p50": _round(_percentile([-x for x in leads], 50)),
                    "late_ms_p95": _round(_percentile([-x for x in leads], 95)),
                    "offset_us": None if best is None else round(best["offset"]),
                    "rtt_us": None if best is None else round(best["rtt"]),
                    "decoder": _decoder_name(summary),
                    "queue": 0,
                })
            except (ConnectionError, RuntimeError, TypeError):
                return
    except asyncio.CancelledError:
        return


def _decoder_name(summary: dict[str, Any]) -> str | None:
    codec = (summary.get("config") or {}).get("codec")
    mime = "video/hevc" if codec == "hevc" else "video/avc"
    for decoder in summary.get("_decoders") or []:
        if decoder.get("mime") == mime:
            return decoder.get("name")
    return codec


class _Decoder:
    def __init__(self, summary: dict[str, Any]) -> None:
        self.summary = summary
        self.proc: asyncio.subprocess.Process | None = None
        self.codec: str | None = None
        self.decoded = 0
        self._reader: asyncio.Task | None = None
        self.error: str | None = None

    async def restart(self, codec: str) -> None:
        await self.finish()
        self.decoded = 0
        self.codec = codec
        if shutil.which("ffmpeg") is None:
            self.error = "ffmpeg is not installed"
            return
        fmt = "hevc" if codec == "hevc" else "h264"
        try:
            self.proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostats",
                "-fflags", "nobuffer", "-flags", "low_delay",
                "-progress", "pipe:2", "-f", fmt, "-i", "pipe:0", "-f", "null", "-",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            self.error = str(exc)
            self.proc = None
            return
        self._reader = asyncio.create_task(self._read(self.proc))

    async def _read(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr is not None
        while True:
            line = await proc.stderr.readline()
            if not line:
                return
            text = line.decode("utf-8", "replace").strip()
            if text.startswith("frame="):
                try:
                    self.decoded = int(text.split("=", 1)[1])
                    self.summary["decoded"] = self.decoded
                except ValueError:
                    pass

    async def write(self, payload: bytes) -> None:
        if self.proc is None or self.proc.stdin is None or self.proc.stdin.is_closing():
            return
        try:
            self.proc.stdin.write(payload)
            await self.proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, RuntimeError):
            self.error = "ffmpeg closed the decode pipe"

    async def finish(self) -> tuple[int, str | None]:
        proc, reader = self.proc, self._reader
        self.proc = None
        self._reader = None
        if proc is None:
            return self.decoded, self.error
        if proc.stdin is not None and not proc.stdin.is_closing():
            proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), 5)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
        if reader is not None:
            try:
                await asyncio.wait_for(reader, 1)
            except asyncio.TimeoutError:
                reader.cancel()
        if proc.returncode not in (0, None) and not self.error:
            self.error = f"ffmpeg exited {proc.returncode}"
        return self.decoded, self.error


async def _write_png(payload: bytes, config: dict[str, Any] | None, path: str) -> str | None:
    if shutil.which("ffmpeg") is None:
        return "ffmpeg is not installed"
    fmt = "hevc" if config and config.get("codec") == "hevc" else "h264"
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", fmt, "-i", "pipe:0", "-frames:v", "1", path,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate(payload)
    if proc.returncode != 0 or not Path(path).is_file():
        return err.decode("utf-8", "replace")[-400:] or "ffmpeg wrote no frame"
    return None


def _apply_hevc(caps: dict[str, Any], hevc: bool | None) -> None:
    decoders = list(caps.get("decoders") or [])
    if hevc is False:
        caps["decoders"] = [d for d in decoders if d.get("mime") != "video/hevc"]
    elif hevc is True and not any(d.get("mime") == "video/hevc" for d in decoders):
        caps["decoders"] = decoders + [d for d in default_caps()["decoders"] if d["mime"] == "video/hevc"]


def format_report(rooms: list[dict[str, Any]]) -> str:
    lines = []
    for room in rooms:
        cfg = room.get("config") or {}
        clock = room.get("clock") or {}
        lead = room.get("lead_ms") or {}
        lines.append(room["room"])
        if room.get("error"):
            lines.append(f"  error: {room['error']}")
        if cfg:
            lines.append(
                f"  config: {cfg.get('codec')} {cfg.get('profile')} "
                f"{cfg.get('width')}x{cfg.get('height')} @ {cfg.get('fps')} fps "
                f"epoch {cfg.get('epoch')} lead {cfg.get('lead_ms')} ms"
            )
        lines.append(
            f"  frames: {room['frames']}  keyframes: {room['keyframes']}  "
            f"seq gaps: {room['seq_gaps']}  fps: {room.get('fps')}  "
            f"decoded: {room.get('decoded')}"
        )
        lines.append(
            f"  clock: offset {clock.get('offset_us')} us  rtt {clock.get('rtt_us')} us  "
            f"({clock.get('samples')} samples)"
        )
        lines.append(
            f"  lead ms: p50 {lead.get('p50')}  p95 {lead.get('p95')}  min {lead.get('min')}  "
            f"late drops: {room['dropped_late']}  shown: {room['shown']}"
        )
        if room.get("sets"):
            for item in room["sets"]:
                lines.append(f"  set {item['key']}={item['value']!r}: {item.get('ms')} ms ok={item['ok']}")
        lines.append(f"  settings: {json.dumps(room.get('settings'), default=str)}")
        state = room.get("state") or {}
        lines.append(f"  state: status={state.get('status')} playing={state.get('playing')} "
                     f"seen {room.get('state_count')}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TV visualizer protocol client (no audio)")
    parser.add_argument("--hub", default="http://127.0.0.1:8787")
    parser.add_argument("--room", default=None)
    parser.add_argument("--rooms", default=None, help="comma-separated rooms, run together")
    parser.add_argument("--seconds", type=float, default=30)
    parser.add_argument("--json", action="store_true", help="print a machine-readable summary")
    parser.add_argument("--set", action="append", default=[], metavar="key=value",
                        help="send a set after connect and time the settings echo; repeatable")
    parser.add_argument("--snapshot", default=None, help="write one decoded frame as PNG")
    parser.add_argument("--decode", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--caps", default=None, help="JSON file merged over the default hello")
    parser.add_argument("--hevc", action=argparse.BooleanOptionalAction, default=None,
                        help="force the HEVC decoder on or off in hello")
    args = parser.parse_args(argv)
    if args.seconds <= 0:
        parser.error("--seconds must be positive")
    if args.rooms:
        rooms = [part.strip() for part in args.rooms.split(",") if part.strip()]
    elif args.room:
        rooms = [args.room]
    else:
        rooms = ["living_room"]
    caps = default_caps()
    if args.caps:
        caps.update(json.loads(Path(args.caps).read_text()))
    _apply_hevc(caps, args.hevc)
    sets = [_parse_set(item) for item in args.set]
    multiple = len(rooms) > 1

    async def _all() -> list[dict[str, Any]]:
        async with aiohttp.ClientSession() as session:
            jobs = []
            for index, room in enumerate(rooms):
                snap = args.snapshot
                if snap and multiple:
                    path = Path(snap)
                    snap = str(path.with_name(f"{path.stem}_{room}{path.suffix}"))
                elif snap and index:
                    snap = None
                jobs.append(run_client(
                    args.hub, room, seconds=args.seconds, sets=sets, decode=args.decode,
                    snapshot=snap, caps=caps, session=session,
                ))
            return list(await asyncio.gather(*jobs))

    rooms_out = asyncio.run(_all())
    ok = all(room.get("frames", 0) > 0 and not room.get("snapshot_error") for room in rooms_out)
    if args.json:
        print(json.dumps({"ok": ok, "rooms": rooms_out}, indent=2, default=str))
    else:
        print(format_report(rooms_out))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
