#!/usr/bin/env python3
"""Local stand-in for a TV in the decoder lab.

Connects to scripts/decoder_lab.py, decodes the Annex-B stream with ffmpeg,
and answers ``decode_check_request`` with JPEG thumbnails. ``--inject-green``
draws green lines on those thumbnails so the lab's detector can be proven
without a television.

    .venv/bin/python scripts/decoder_lab_client.py --hub http://127.0.0.1:8792
    .venv/bin/python scripts/decoder_lab_client.py --hub http://127.0.0.1:8792 --inject-green
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import struct
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from portal.decode_check import decode_last_rgb, encode_jpeg, scale_rgb  # noqa: E402

HEADER_LEN = 24


@dataclass
class Held:
    epoch: int
    media_us: int
    keyframe: bool
    payload: bytes


def hub_ws(hub: str, room: str) -> str:
    parts = urlsplit(hub if "://" in hub else "http://" + hub)
    scheme = "wss" if parts.scheme == "https" else "ws"
    query = urlencode({"room": room, "v": 4})
    return f"{scheme}://{parts.netloc}/tv/stream?{query}"


def hello_message(args: argparse.Namespace, room: str) -> dict[str, Any]:
    return {
        "type": "hello",
        "protocol": 4,
        "room": room,
        "client": {
            "app": "decoder-lab-client",
            "version": "0.1.0",
            "model": args.model,
            "sdk": args.sdk,
            "abi": "x86_64",
        },
        "display": {"width": 3840, "height": 2160, "refresh_hz": 60.0,
                    "modes": [[3840, 2160, 60.0], [1920, 1080, 60.0]]},
        "decoders": [
            {"mime": "video/hevc", "name": args.decoder, "hw": True,
             "max_width": 3840, "max_height": 2160, "max_fps": 60, "profiles": ["main"]},
            {"mime": "video/avc", "name": "lab.h264", "hw": True,
             "max_width": 3840, "max_height": 2160, "max_fps": 60,
             "profiles": ["high", "main", "baseline"]},
        ],
        "network": "wifi",
    }


def paint_green(image: Any) -> Any:
    """Three horizontal green bars, thick enough to survive a block average."""
    import numpy as np
    frame = np.array(image, copy=True)
    height = frame.shape[0]
    thickness = max(2, height // 48)
    for frac in (0.2, 0.5, 0.78):
        row = min(height - thickness, int(height * frac))
        frame[row:row + thickness, :] = (0, 255, 0)
    return frame


def pick_frames(held: list[Held], epoch: int, count: int, spacing_us: int) -> list[Held]:
    rows = [item for item in held if item.epoch == epoch]
    if not rows:
        return []
    chosen: list[Held] = []
    target = rows[-1].media_us
    for _ in range(max(1, count)):
        found = None
        for item in reversed(rows):
            if item.media_us <= target:
                found = item
                break
        if found is None:
            break
        if chosen and found.media_us == chosen[-1].media_us:
            break
        chosen.append(found)
        target = found.media_us - spacing_us
    return list(reversed(chosen))


def gop_through(held: list[Held], frame: Held) -> list[Held]:
    rows = [item for item in held if item.epoch == frame.epoch and item.media_us <= frame.media_us]
    if not rows:
        return []
    start = len(rows) - 1
    while start > 0 and not rows[start].keyframe:
        start -= 1
    if not rows[start].keyframe:
        return []
    return rows[start:]


class Client:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.room = args.room
        self.held: list[Held] = []
        self.epoch = 0
        self.codec = "h264"
        self.width = 0
        self.height = 0
        self.received = 0
        self.answered = 0
        self._ping = 0
        self._write = asyncio.Lock()

    def note_config(self, data: dict[str, Any]) -> None:
        self.epoch = int(data.get("epoch") or 0)
        self.codec = str(data.get("codec") or "h264")
        self.width = int(data.get("width") or 0)
        self.height = int(data.get("height") or 0)
        self.held = [item for item in self.held if item.epoch == self.epoch]

    def note_frame(self, packet: bytes) -> None:
        if len(packet) < HEADER_LEN:
            return
        header_len, flags, epoch, _seq, media_us, _show = struct.unpack_from(">BBHIqq", packet)
        if header_len < 24 or header_len > len(packet):
            return
        self.held.append(Held(int(epoch), int(media_us), bool(flags & 1), bytes(packet[header_len:])))
        self.received += 1
        # Keep a few seconds. 30 fps * 8 s, plus the keyframe that opens the window.
        if len(self.held) > self.args.fps * 8:
            self.held = self.held[-self.args.fps * 6:]

    async def answer(self, ws: Any, data: dict[str, Any]) -> None:
        count = int(data.get("count") or 1)
        spacing_us = int(data.get("spacing_ms") or 700) * 1000
        width = int(data.get("width") or 960)
        height = int(data.get("height") or 540)
        frames = pick_frames(self.held, self.epoch, count, spacing_us)
        encoded = []
        for frame in frames:
            group = gop_through(self.held, frame)
            if not group or self.width < 2 or self.height < 2:
                continue
            blob = b"".join(item.payload for item in group)
            try:
                picture = await asyncio.to_thread(
                    decode_last_rgb, blob, self.codec, self.width, self.height, len(group),
                )
                thumb = scale_rgb(picture, width, height)
            except (OSError, RuntimeError, ValueError) as exc:
                print(f"decode failed: {exc}", flush=True)
                continue
            if self.args.inject_green:
                thumb = paint_green(thumb)
            jpeg = await asyncio.to_thread(encode_jpeg, thumb, 92)
            encoded.append({
                "epoch": frame.epoch,
                "media_us": frame.media_us,
                "width": int(thumb.shape[1]),
                "height": int(thumb.shape[0]),
                "jpeg": base64.b64encode(jpeg).decode("ascii"),
            })
        if not encoded:
            body: dict[str, Any] = {"type": "decode_check", "id": data.get("id"), "error": "no_frames"}
        else:
            body = {
                "type": "decode_check",
                "id": data.get("id"),
                "path": "texture",
                "decoder": self.args.decoder,
                "codec": self.codec,
                "stream_w": self.width,
                "stream_h": self.height,
                "frames": encoded,
            }
        async with self._write:
            await ws.send_str(json.dumps(body, separators=(",", ":")))
        self.answered += 1
        print(f"answered decode_check id={data.get('id')} frames={len(encoded)}", flush=True)

    async def stats(self, ws: Any) -> None:
        while True:
            await asyncio.sleep(5)
            if ws.closed:
                return
            self._ping += 1
            now = time.time_ns() // 1000
            async with self._write:
                await ws.send_str(json.dumps({
                    "type": "ping", "id": self._ping, "t0": now,
                }, separators=(",", ":")))
                await ws.send_str(json.dumps({
                "type": "stats",
                "received": self.received,
                "decoded": self.received,
                "shown": self.received,
                "dropped_late": 0,
                "resets": 0,
                "late_ms_p50": 2,
                "late_ms_p95": 5,
                "decode_ms_p50": 2,
                "decode_ms_p95": 4,
                "rendered": self.received,
                "rendered_late": 0,
                "decoder": self.args.decoder,
                "epoch": self.epoch,
                "width": self.width,
                "height": self.height,
                "codec": self.codec,
                "queue": 0,
            }, separators=(",", ":")))

    async def run(self) -> int:
        import aiohttp
        url = hub_ws(self.args.hub, self.room)
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=5)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.ws_connect(url, heartbeat=10, max_msg_size=16 * 1024 * 1024) as ws:
                await ws.send_str(json.dumps(hello_message(self.args, self.room), separators=(",", ":")))
                ticker = asyncio.create_task(self.stats(ws))
                deadline = time.monotonic() + self.args.seconds
                try:
                    while time.monotonic() < deadline:
                        try:
                            msg = await asyncio.wait_for(ws.receive(), timeout=1.0)
                        except asyncio.TimeoutError:
                            continue
                        if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            break
                        if msg.type == aiohttp.WSMsgType.BINARY:
                            self.note_frame(msg.data)
                        elif msg.type == aiohttp.WSMsgType.TEXT:
                            data = json.loads(msg.data)
                            if not isinstance(data, dict):
                                continue
                            kind = data.get("type")
                            if kind == "config":
                                self.note_config(data)
                                print(f"config epoch={self.epoch} {self.codec} {self.width}x{self.height}", flush=True)
                            elif kind == "decode_check_request":
                                await self.answer(ws, data)
                            elif kind == "stop":
                                break
                finally:
                    ticker.cancel()
                    with_context = asyncio.CancelledError
                    try:
                        await ticker
                    except with_context:
                        pass
        print(f"frames={self.received} checks={self.answered}", flush=True)
        return 0 if self.answered else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Answer a decoder lab's decode_check_request")
    parser.add_argument("--hub", default="http://127.0.0.1:8792")
    parser.add_argument("--room", default="lab")
    parser.add_argument("--seconds", type=float, default=30)
    parser.add_argument("--fps", type=int, default=30)
    parser.add_argument("--model", default="LABSIM")
    parser.add_argument("--decoder", default="lab.sim")
    parser.add_argument("--sdk", type=int, default=25)
    parser.add_argument("--inject-green", action="store_true",
                        help="draw green lines on the thumbnails before JPEG")
    args = parser.parse_args()
    try:
        return asyncio.run(Client(args).run())
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
