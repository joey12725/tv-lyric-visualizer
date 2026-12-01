"""A tiny stand-in for Music Assistant, written from the 2.10.14 source.

It speaks just enough of the WebSocket API (/ws) and of the MilkDrop Visualizer
relay (/milkdrop_visualizer) to exercise portal.ma and portal.audio_tap without
a real server.  It checks that the client only ever sends read commands.
"""

from __future__ import annotations

import asyncio
import json
import math
import struct
import time

from aiohttp import WSMsgType, web

TOKEN = "test-token"
RATE = 44100
LEAD = 5.0


class MockMA:
    def __init__(self, *, clock_skew: float = 0.0, relay: bool = True) -> None:
        self.clock_skew = clock_skew  # server wall clock minus real wall clock
        self.relay_enabled = relay
        self.relay_epoch = 1234.5  # the relay clock is monotonic: unrelated to wall time
        self.commands: list[str] = []
        self.sockets: list[web.WebSocketResponse] = []
        self.song_zero = time.time() - 30.0  # real wall time at which the song was at 0
        self.queue = {
            "queue_id": "player1", "active": True, "display_name": "Kitchen", "available": True, "items": 3,
            "state": "playing", "elapsed_time": 0.0, "elapsed_time_last_updated": 0.0, "playback_speed": 1.0,
            "current_item": {
                "queue_id": "player1", "queue_item_id": "qi-1", "name": "Nobody - Test Pattern Blues", "duration": 200,
                "image": {"type": "thumb", "path": "http://example.invalid/a.jpg", "remotely_accessible": True},
                "media_item": {
                    "item_id": "42", "provider": "library", "name": "Test Pattern Blues", "media_type": "track",
                    "uri": "library://track/42", "duration": 200, "artists": [{"name": "Nobody"}, {"name": "Someone"}],
                    "album": {"name": "Bench"}, "external_ids": [["isrc", "XX0000000001"]],
                    "provider_mappings": [{"item_id": "abc", "provider_domain": "filesystem", "provider_instance": "fs1"}],
                    "metadata": {},
                },
            },
        }
        self.players = [
            {"player_id": "player1", "name": "Kitchen", "available": True, "type": "player", "provider": "x",
             "playback_state": "playing", "active_source": "player1"},
            {"player_id": "player2", "name": "Attic", "available": True, "type": "player", "provider": "x",
             "playback_state": "idle", "active_source": None},
        ]
        self._refresh_position()

    def now(self) -> float:
        return time.time() + self.clock_skew

    def relay_now_us(self) -> int:
        return int((time.monotonic() + self.relay_epoch) * 1e6)

    def _refresh_position(self) -> None:
        if self.queue["state"] != "playing":
            return  # a paused queue keeps the position it stopped at
        self.queue["elapsed_time"] = time.time() - self.song_zero
        self.queue["elapsed_time_last_updated"] = self.now()

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/ws", self.ws)
        if self.relay_enabled:
            app.router.add_get("/milkdrop_visualizer", self.relay)
        return app

    async def push_event(self, event: str, object_id: str, data) -> None:
        for ws in self.sockets:
            await ws.send_json({"event": event, "object_id": object_id, "data": data})

    async def ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"server_id": "mock", "server_version": "2.10.14", "schema_version": 65,
                            "min_supported_schema_version": 28, "status": "running"})
        authed = False
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            cmd = json.loads(msg.data)
            name, mid, args = cmd["command"], cmd["message_id"], cmd.get("args") or {}
            self.commands.append(name)
            if name == "time":
                await ws.send_json({"message_id": mid, "result": self.now(), "partial": False})
            elif name == "auth":
                if args.get("token") != TOKEN:
                    await ws.send_json({"message_id": mid, "error_code": 23, "details": "Invalid or expired token"})
                    continue
                authed = True
                self.sockets.append(ws)
                await ws.send_json({"message_id": mid, "result": {"authenticated": True, "user": {"username": "tester"}}})
            elif not authed:
                await ws.send_json({"message_id": mid, "error_code": 20, "details": "Authentication required."})
            elif name == "players/all":
                # exercise partial results too
                await ws.send_json({"message_id": mid, "result": self.players[:1], "partial": True})
                await ws.send_json({"message_id": mid, "result": self.players[1:], "partial": False})
            elif name == "player_queues/all":
                self._refresh_position()
                idle = {"queue_id": "player2", "active": False, "display_name": "Attic", "available": True, "items": 0,
                        "state": "idle", "elapsed_time": 0, "elapsed_time_last_updated": self.now(), "current_item": None}
                await ws.send_json({"message_id": mid, "result": [self.queue, idle]})
            elif name == "player_queues/get":
                self._refresh_position()
                await ws.send_json({"message_id": mid, "result": self.queue if args.get("queue_id") == "player1" else None})
            elif name == "metadata/get_track_lyrics":
                lrc = "[00:01.00]first original line\n[00:04.00]second original line\n"
                await ws.send_json({"message_id": mid, "result": [None, lrc]})
            elif name == "music/item":
                await ws.send_json({"message_id": mid, "result": {"audio_metadata": {"bpm": 96.0}}})
            else:
                await ws.send_json({"message_id": mid, "error_code": 12, "details": f"Invalid command: {name}"})
        if ws in self.sockets:
            self.sockets.remove(ws)
        return ws

    async def relay(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        first = await ws.receive()
        data = json.loads(first.data) if first.type == WSMsgType.TEXT else {}
        if data.get("type") != "auth" or data.get("token") != TOKEN:
            await ws.close(code=4001, message=b"Invalid or expired token")
            return ws
        await ws.send_str('{"type": "auth_ok"}')
        await ws.send_json({"type": "stream/start", "payload": {"visualizer": {"types": ["waveform", "beat", "color"]}}})
        await ws.send_json({"type": "color", "payload": {"primary": [255, 0, 16], "accent": None, "background_dark": [1, 2, 3]}})

        async def answer() -> None:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    d = json.loads(msg.data)
                    if d.get("type") == "client/time":
                        now = self.relay_now_us()
                        await ws.send_json({"type": "server/time", "payload": {
                            "client_transmitted": d["payload"]["client_transmitted"],
                            "server_received": now, "server_transmitted": now}})
                    elif d.get("type") == "client/goodbye":
                        return

        task = asyncio.create_task(answer())
        try:
            # like the real tap: an anchor (relay time of song zero), 1024-sample windows
            # stamped at the END of the window, released LEAD seconds before audible
            anchor_us = self.relay_now_us() - int((time.time() - self.song_zero) * 1e6)
            playhead = time.time() - self.song_zero
            k = int(max(0.0, playhead - 1.0) * RATE / 1024)
            for beat in range(int(playhead) + 1, int(playhead) + 9):
                await ws.send_bytes(struct.pack(">BqB", 17, anchor_us + beat * 1_000_000, 1 if beat % 4 == 0 else 0))
            while not ws.closed and not task.done():
                end_media = (k + 1) * 1024 / RATE
                ts = anchor_us + int(end_media * 1e6)
                if ts > self.relay_now_us() + int(LEAD * 1e6):
                    await asyncio.sleep(0.02)
                    continue
                # a 440 Hz tone whose phase is a function of media time, so tests can check alignment
                samples = bytes(int(128 + 100 * math.sin(2 * math.pi * 440 * ((k * 1024 + i) / RATE))) for i in range(1024))
                await ws.send_bytes(struct.pack(">Bq", 22, ts) + samples)
                k += 1
        except (ConnectionError, RuntimeError):
            pass
        finally:
            task.cancel()
        return ws
