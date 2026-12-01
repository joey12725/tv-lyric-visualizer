"""TV stream endpoint against a fake hub, plus the reference client in-process."""

import asyncio
import base64
import importlib.util
import json
import struct
import time
import unittest
from pathlib import Path
from unittest import mock

from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer

from portal.hub_api import CHANGE_CONFIG, CHANGE_SETTINGS, ROOMS
from portal.tests.test_annexb import (
    IDR,
    NON_SYNC,
    SLICE,
    START,
    SYNC,
    length_prefixed,
    make_fragment,
    make_init,
    nal_types,
)
from portal.tv_stream import (
    CLOSE_HELLO,
    CLOSE_OFF,
    CLOSE_ORIGIN,
    CLOSE_PROTOCOL,
    CLOSE_ROOM,
    CLOSE_TOO_SLOW,
    add_routes,
    frame_show_us,
    origin_allowed,
)

ROOT = Path(__file__).resolve().parents[2]


def load_sim():
    path = ROOT / "scripts" / "tv_client_sim.py"
    spec = importlib.util.spec_from_file_location("tv_client_sim", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def hello(room: str = "living_room", protocol: int = 1) -> dict:
    return {"type": "hello", "protocol": protocol, "room": room,
            "display": {"width": 1920, "height": 1080, "refresh_hz": 60},
            "decoders": [{"mime": "video/avc", "hw": True, "profiles": ["high"]}]}


class QueueClient:
    """Enough of a VideoClient for the stream task: a queue and a byte counter."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue = asyncio.Queue()
        self.bytes = 0
        self.notes: list[tuple[int, int]] = []

    def note_socket(self, buffered: int, wrote: int) -> None:
        self.notes.append((int(buffered), int(wrote)))

    def push(self, item) -> None:
        if isinstance(item, (bytes, bytearray)):
            self.bytes += len(item)
        self.queue.put_nowait(item)


class FakeVideo:
    def __init__(self) -> None:
        self.init: bytes | None = None
        self.codec = "avc1.64001f"
        self.width = 320
        self.height = 240
        self.fps = 30
        self.epoch = 7
        self.sync = {"media_time": 0.0, "show_wall": 100.0}
        self.margin = None
        self.gop: list[bytes] = []
        self.clients: list[QueueClient] = []

    def attach(self) -> QueueClient:
        client = QueueClient()
        self.clients.append(client)
        if self.init is not None:
            client.push(json.dumps({
                "type": "init", "codec": self.codec, "epoch": self.epoch,
                "width": self.width, "height": self.height, "fps": self.fps,
            }))
            client.push(self.init)
            for frag in self.gop:
                client.push(frag)
        return client

    def detach(self, client: QueueClient) -> None:
        if client in self.clients:
            self.clients.remove(client)

    def broadcast(self, item) -> None:
        for client in list(self.clients):
            client.push(item)


class FakeView:
    def __init__(self, room: str, video: FakeVideo) -> None:
        self.room = room
        self.session = room
        self.display_offset_ms = -20.0
        self.video = video
        self.settings_values = {
            "preset": "soft-ribbons", "overlay": "lyrics", "colors": [],
            "brightness": 0.85, "lyric_offset_ms": 0, "showing": True,
        }
        self.listeners = []
        self.sets = []
        self.stats = {}
        self.checks = []

    def settings(self):
        return dict(self.settings_values)

    def options(self):
        return {
            "presets": [{"id": "soft-ribbons", "name": "Soft Ribbons", "description": "",
                         "universal": True, "flash": "low", "overlays": ["lyrics", "none"]}],
            "overlays": [{"id": "lyrics", "name": "Lyrics"}, {"id": "none", "name": "None"}],
            "colors": {"count": 4, "swatches": []},
            "brightness": {"min": 0.0, "max": 1.0, "step": 0.05},
            "lyric_offset_ms": {"min": -2000, "max": 2000, "step": 50},
        }

    def state(self):
        return {"room": self.room, "status": "playing", "playing": True, "position": 1.0,
                "audio_mode": "demo", "source": "demo", "preset_name": "Soft Ribbons",
                "viewers": 1}

    def subscribe(self, listener):
        self.listeners.append(listener)

        def unsubscribe():
            if listener in self.listeners:
                self.listeners.remove(listener)

        return unsubscribe

    def emit(self, kind: str) -> None:
        for listener in list(self.listeners):
            listener(kind)

    async def set_values(self, values, origin):
        self.sets.append((dict(values), origin))
        self.settings_values.update(values)
        self.emit(CHANGE_SETTINGS)
        return {"ok": True}

    def note_client_stats(self, client_id, stats):
        self.stats[client_id] = stats

    def note_decode_check(self, viewer, message, verdict):
        self.checks.append((viewer, message, verdict))


class FakeProvider:
    def __init__(self, video: FakeVideo) -> None:
        self.video = video
        self.acquired = []
        self.released = []

    def known_room(self, room: str) -> bool:
        return room in ROOMS

    async def acquire(self, room, viewer, caps):
        view = FakeView(room, self.video)
        self.acquired.append((room, viewer, caps, view))
        return view

    async def release(self, room, viewer):
        self.released.append((room, viewer))


def load_stream():
    init = make_init(timescale=1000, width=320, height=240)
    # A prediction before the keyframe must be dropped; the keyframe must be first.
    gop = [
        make_fragment([(length_prefixed(SLICE), NON_SYNC)], 0),
        make_fragment([(length_prefixed(IDR), SYNC)], 0),
        make_fragment([(length_prefixed(SLICE), NON_SYNC)], 1000),
    ]
    video = FakeVideo()
    video.init = init
    video.gop = gop
    return video


class OriginTest(unittest.TestCase):
    def test_rules(self):
        class Req:
            def __init__(self, headers):
                self.headers = headers

        self.assertTrue(origin_allowed(Req({})))
        self.assertTrue(origin_allowed(Req({
            "Host": "127.0.0.1:8787", "Origin": "http://127.0.0.1:8787",
        })))
        self.assertFalse(origin_allowed(Req({
            "Host": "127.0.0.1:8787", "Origin": "http://evil.example",
        })))
        self.assertFalse(origin_allowed(Req({
            "Host": "127.0.0.1:8787", "Origin": "http://127.0.0.1:9",
        })))


class ScheduleTest(unittest.TestCase):
    def test_lateness_rules(self):
        sim = load_sim()
        period = 33_333
        self.assertFalse(sim.would_show(50_000, period, 10_000_000, False, False))
        self.assertTrue(sim.would_show(50_000, period, None, False, False))
        self.assertTrue(sim.would_show(50_000, period, 300_000_000, False, False))
        self.assertTrue(sim.would_show(50_000, period, 0, True, False))
        self.assertTrue(sim.would_show(0, period, 0, False, True))
        self.assertTrue(sim.would_show(-400_000, period, 0, False, False))


class StreamTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.video = load_stream()
        self.provider = FakeProvider(self.video)
        app = web.Application()
        app["hub"] = self.provider
        add_routes(app)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    def _open(self, room: str = "living_room", **kwargs):
        return self.client.ws_connect(f"/tv/stream?room={room}&v=1", **kwargs)

    async def _text(self, ws, timeout: float = 2):
        msg = await asyncio.wait_for(ws.receive(), timeout)
        self.assertEqual(msg.type, WSMsgType.TEXT, msg)
        return json.loads(msg.data)

    async def _until(self, ws, pred, timeout: float = 2):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            msg = await asyncio.wait_for(ws.receive(), end - time.monotonic())
            if msg.type == WSMsgType.TEXT:
                data = json.loads(msg.data)
                if pred(data):
                    return data
            elif msg.type == WSMsgType.BINARY and pred(msg.data):
                return msg.data
            elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED):
                return msg
        self.fail("timed out waiting for a message")

    async def _close_code(self, ws) -> int | None:
        for _ in range(4):
            msg = await asyncio.wait_for(ws.receive(), 2)
            if msg.type == WSMsgType.CLOSE:
                return msg.data
            if msg.type == WSMsgType.CLOSED:
                return ws.close_code
        return ws.close_code

    async def test_info(self):
        resp = await self.client.get("/tv/info")
        body = await resp.json()
        self.assertEqual(body, {
            "service": "tv-visualizer", "protocol": 4, "min_protocol": 1,
            "rooms": ["living_room", "bedroom", "patio"],
            "stream": "/tv/stream", "hub_version": "0.1",
        })

    async def test_frames_headers_keyframe_first_and_control(self):
        ws = await self._open()
        await ws.send_json(hello())
        texts = []
        frames = []
        end = time.monotonic() + 2
        while time.monotonic() < end and len(frames) < 2:
            msg = await asyncio.wait_for(ws.receive(), end - time.monotonic())
            if msg.type == WSMsgType.TEXT:
                texts.append(json.loads(msg.data))
            elif msg.type == WSMsgType.BINARY:
                frames.append(msg.data)
        kinds = [t["type"] for t in texts]
        self.assertIn("settings", kinds)
        self.assertIn("options", kinds)
        self.assertIn("state", kinds)
        config = next(t for t in texts if t["type"] == "config")
        self.assertEqual(config["codec"], "h264")
        self.assertEqual(config["mime"], "video/avc")
        self.assertEqual(config["profile"], "high")
        self.assertEqual((config["width"], config["height"], config["fps"]), (320, 240, 30))
        self.assertEqual(config["epoch"], 7)
        self.assertEqual(config["lead_ms"], 400)
        self.assertEqual(config["display_offset_ms"], -20)
        self.assertEqual(config["room"], "living_room")
        csd0 = base64.b64decode(config["csd"][0])
        self.assertTrue(csd0.startswith(START))
        self.assertEqual(len(frames), 2)
        self.assertEqual(nal_types(frames[0][24:]), [7, 8, 5])  # the leading non-key was skipped
        for frame in frames:   # the header is exactly 24 bytes: the payload starts on a start code
            self.assertEqual(struct.calcsize(">BBHIqq"), 24)
            self.assertEqual(frame[24:28], START)

        def fields(frame: bytes):
            self.assertGreaterEqual(len(frame), 24)
            self.assertEqual(frame[0], 24)
            return struct.unpack_from(">BBHIqq", frame)

        h0 = fields(frames[0])
        h1 = fields(frames[1])
        self.assertEqual(h0[1] & 1, 1)
        self.assertEqual(h0[1] & 2, 0)
        self.assertEqual(h0[2], 7)
        self.assertEqual(h0[3], 0)
        self.assertEqual(h0[4], 0)
        self.assertEqual(h0[5], 99_980_000)
        self.assertEqual(h1[1], 0)
        self.assertEqual(h1[3], 1)
        self.assertEqual(h1[4], 1_000_000)
        self.assertEqual(h1[5], 100_980_000)
        self.assertEqual(h0[5], frame_show_us(0, self.video.sync, -20))

        t0 = time.time_ns() // 1000
        await ws.send_json({"type": "ping", "id": 17, "t0": t0})
        pong = await self._until(ws, lambda m: isinstance(m, dict) and m.get("type") == "pong")
        t3 = time.time_ns() // 1000
        self.assertEqual(pong["id"], 17)
        self.assertEqual(pong["t0"], t0)
        self.assertLessEqual(pong["t1"], pong["t2"])
        self.assertLess(abs(pong["t2"] - t3), 2_000_000)
        rtt = (t3 - t0) - (pong["t2"] - pong["t1"])
        offset = ((pong["t1"] - t0) + (pong["t2"] - t3)) / 2
        self.assertGreater(rtt, -5_000)
        self.assertLess(rtt, 2_000_000)
        self.assertLess(abs(offset), 2_000_000)

        await ws.send_json({"type": "set", "id": 5, "values": {"preset": "neon-grid"}})
        result = await self._until(ws, lambda m: isinstance(m, dict) and m.get("type") == "set_result")
        settings = await self._until(ws, lambda m: isinstance(m, dict) and m.get("type") == "settings"
                                     and m.get("values", {}).get("preset") == "neon-grid")
        self.assertEqual(result, {"type": "set_result", "id": 5, "ok": True})
        self.assertEqual(settings["values"]["preset"], "neon-grid")
        view = self.provider.acquired[-1][3]
        self.assertEqual(view.sets[-1], ({"preset": "neon-grid"}, "tv"))

        await ws.send_json({"type": "stats", "received": 2, "decoded": 2, "shown": 2, "dropped_late": 0,
                            "offset_us": 10, "rtt_us": 20, "decoder": "sim", "queue": 1})
        for _ in range(20):
            if view.stats:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(list(view.stats.values())[0]["decoder"], "sim")

        # The sync mapping jumps by far more than one frame: the next picture is discontinuous.
        self.video.sync = {"media_time": 0.0, "show_wall": 110.0}
        self.video.broadcast(make_fragment([(length_prefixed(SLICE), NON_SYNC)], 2000))
        jumped = await self._until(ws, lambda m: isinstance(m, (bytes, bytearray)))
        flags = jumped[1]
        _, _, _, seq, media_us, show_us = struct.unpack_from(">BBHIqq", jumped)
        self.assertEqual(flags & 2, 2)
        self.assertEqual(flags & 1, 0)
        self.assertEqual(seq, 2)
        self.assertEqual(media_us, 2_000_000)
        self.assertEqual(show_us, 111_980_000)

        await ws.close()
        for _ in range(30):
            if self.provider.released:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(self.provider.released[0][0], "living_room")
        self.assertEqual(self.provider.released[0][1], self.provider.acquired[0][1])

    async def test_alias_room_and_matching_origin(self):
        info = self.client.make_url("/")
        origin = f"{info.scheme}://{info.host}:{info.port}"
        ws = await self._open("backyard", origin=origin)
        await ws.send_json(hello("backyard"))
        config = await self._until(ws, lambda m: isinstance(m, dict) and m.get("type") == "config")
        self.assertEqual(config["room"], "patio")
        self.assertEqual(self.provider.acquired[-1][0], "patio")
        await ws.close()

    async def test_origin_is_refused_before_acquire(self):
        ws = await self._open(origin="http://evil.example")
        err = await self._text(ws)
        self.assertEqual(err["type"], "error")
        self.assertEqual(err["code"], "forbidden_origin")
        self.assertEqual(await self._close_code(ws), CLOSE_ORIGIN)
        self.assertFalse(self.provider.acquired)

    async def test_unknown_room_and_protocol(self):
        ws = await self._open("attic")
        await ws.send_json(hello("attic"))
        err = await self._text(ws)
        self.assertEqual(err["code"], "unknown_room")
        self.assertEqual(await self._close_code(ws), CLOSE_ROOM)
        self.assertFalse(self.provider.acquired)

        ws = await self._open()
        await ws.send_json(hello(protocol=99))
        err = await self._text(ws)
        self.assertEqual(err["code"], "unsupported_protocol")
        self.assertEqual(await self._close_code(ws), CLOSE_PROTOCOL)

    async def test_missing_hello_times_out(self):
        with mock.patch("portal.tv_stream.HELLO_TIMEOUT", 0.2):
            ws = await self._open()
            err = await self._text(ws, timeout=2)
            self.assertEqual(err["code"], "missing_hello")
            self.assertEqual(await self._close_code(ws), CLOSE_HELLO)
        self.assertFalse(self.provider.acquired)

    async def test_state_is_repeated(self):
        with mock.patch("portal.tv_stream.STATE_INTERVAL", 0.1):
            ws = await self._open()
            await ws.send_json(hello())
            states = 0
            end = time.monotonic() + 1.2
            while time.monotonic() < end and states < 3:
                msg = await asyncio.wait_for(ws.receive(), 1.2)
                if msg.type == WSMsgType.TEXT and json.loads(msg.data).get("type") == "state":
                    states += 1
            self.assertGreaterEqual(states, 3)
            await ws.close()

    async def test_showing_off_stops_the_socket(self):
        ws = await self._open()
        await ws.send_json(hello())
        await self._until(ws, lambda m: isinstance(m, dict) and m.get("type") == "settings")
        view = self.provider.acquired[-1][3]
        view.settings_values["showing"] = False
        view.emit(CHANGE_SETTINGS)
        stop = await self._until(ws, lambda m: isinstance(m, dict) and m.get("type") == "stop")
        self.assertEqual(stop, {"type": "stop", "reason": "off"})
        self.assertEqual(await self._close_code(ws), CLOSE_OFF)

    async def test_a_change_while_already_off_keeps_the_socket(self):
        ws = await self._open()
        await ws.send_json(hello())
        await self._until(ws, lambda m: isinstance(m, dict) and m.get("type") == "settings")
        view = self.provider.acquired[-1][3]
        view.settings_values["showing"] = False
        view.emit(CHANGE_SETTINGS)          # on -> off: stop
        await self._until(ws, lambda m: isinstance(m, dict) and m.get("type") == "stop")
        ws2 = await self._open()
        await ws2.send_json(hello())
        await self._until(ws2, lambda m: isinstance(m, dict) and m.get("type") == "settings")
        view2 = self.provider.acquired[-1][3]
        view2.settings_values["showing"] = False
        view2.settings_values["preset"] = "rapids"
        view2.emit(CHANGE_SETTINGS)         # off and still off: only new settings
        msg = await self._until(ws2, lambda m: isinstance(m, dict) and m.get("type") == "settings")
        self.assertEqual(msg["values"]["preset"], "rapids")
        self.assertFalse(ws2.closed)

    async def test_cut_loose_closes_4000(self):
        self.video.init = None
        self.video.gop = []
        ws = await self._open()
        await ws.send_json(hello())
        await self._until(ws, lambda m: isinstance(m, dict) and m.get("type") == "settings")
        self.video.broadcast(None)
        self.assertEqual(await self._close_code(ws), CLOSE_TOO_SLOW)

    async def test_new_epoch_sends_a_new_config_and_a_discontinuity(self):
        ws = await self._open()
        await ws.send_json(hello())
        await self._until(ws, lambda m: isinstance(m, (bytes, bytearray)))
        self.video.epoch = 8
        self.video.broadcast(json.dumps({"type": "reset"}))
        self.video.broadcast(json.dumps({
            "type": "init", "codec": self.video.codec, "epoch": 8,
            "width": self.video.width, "height": self.video.height, "fps": self.video.fps,
        }))
        self.video.broadcast(self.video.init)
        self.video.broadcast(make_fragment([(length_prefixed(IDR), SYNC)], 0))
        config = await self._until(ws, lambda m: isinstance(m, dict) and m.get("type") == "config" and m.get("epoch") == 8)
        self.assertEqual(config["epoch"], 8)
        frame = await self._until(ws, lambda m: isinstance(m, (bytes, bytearray)))
        header_len, flags, epoch, seq = struct.unpack_from(">BBHI", frame)
        self.assertEqual(header_len, 24)
        self.assertEqual(epoch, 8)
        self.assertEqual(seq, 0)
        self.assertEqual(flags & 1, 1)
        self.assertEqual(flags & 2, 2)
        await ws.close()

    async def test_handover_bumps_the_epoch_and_stats_pass_through(self):
        ws = await self._open()
        await ws.send_json(hello(protocol=3))
        config = await self._until(ws, lambda m: isinstance(m, dict) and m.get("type") == "config")
        first = config["epoch"]
        frame = await self._until(ws, lambda m: isinstance(m, (bytes, bytearray)))
        self.assertEqual(struct.unpack_from(">BBHIqq", frame)[2], first & 0xFFFF)
        client = self.video.clients[-1]
        self.assertTrue(client.notes)
        client.handover_epoch = first + 1   # portal/handover.py marks a moved viewer like this
        client.push(json.dumps({
            "type": "init", "epoch": first + 1, "width": 320, "height": 240, "fps": 30,
        }))
        client.push(make_init(timescale=1000, width=320, height=240))
        client.push(make_fragment([(length_prefixed(IDR), SYNC)], 3000))
        nxt = await self._until(
            ws, lambda m: isinstance(m, dict) and m.get("type") == "config" and m.get("epoch") == first + 1)
        self.assertEqual(nxt["epoch"], first + 1)
        new_frame = await self._until(ws, lambda m: isinstance(m, (bytes, bytearray)))
        self.assertEqual(struct.unpack_from(">BBHIqq", new_frame)[2], (first + 1) & 0xFFFF)
        # same show-time timeline: keyframe, no discontinuity, so the TV keeps its buffered frames
        self.assertEqual(new_frame[1] & 3, 1)
        # an engine restart (no handover mark) is still a discontinuity
        client.push(json.dumps({"type": "init", "epoch": first + 7, "width": 320, "height": 240, "fps": 30}))
        client.push(make_init(timescale=1000, width=320, height=240))
        client.push(make_fragment([(length_prefixed(IDR), SYNC)], 6000))
        restart = await self._until(ws, lambda m: isinstance(m, (bytes, bytearray))
                                    and struct.unpack_from(">BBHIqq", m)[2] == (first + 7) & 0xFFFF)
        self.assertEqual(restart[1] & 3, 3)
        view = self.provider.acquired[-1][3]
        await ws.send_json({
            "type": "stats", "shown": 10, "dropped_late": 1, "resets": 2, "decoder_failed": False,
            "decode_ms_p50": 4, "decode_ms_p95": 9, "rendered": 10, "rendered_late": 0,
            "switch_gap_ms": 30, "wifi": {"link_mbps": 72, "rssi": -48},
        })
        for _ in range(20):
            if view.stats:
                break
            await asyncio.sleep(0.01)
        stored = list(view.stats.values())[0]
        self.assertEqual(stored["resets"], 2)
        self.assertIs(stored["decoder_failed"], False)
        self.assertEqual(stored["wifi"], {"link_mbps": 72, "rssi": -48})
        self.assertEqual(stored["decode_ms_p95"], 9)
        self.assertEqual(stored["switch_gap_ms"], 30)
        await ws.close()

    async def test_config_event_uses_the_current_init(self):
        self.video.init = None
        self.video.gop = []
        ws = await self._open()
        await ws.send_json(hello())
        await self._until(ws, lambda m: isinstance(m, dict) and m.get("type") == "settings")
        self.video.init = make_init()
        self.video.epoch = 3
        self.provider.acquired[-1][3].emit(CHANGE_CONFIG)
        config = await self._until(ws, lambda m: isinstance(m, dict) and m.get("type") == "config")
        self.assertEqual(config["epoch"], 3)
        self.assertEqual(config["codec"], "h264")
        await ws.close()

    async def test_decode_check_is_v4_only_and_is_compared_off_the_loop(self):
        from portal import tv_stream as stream_mod

        old = await self._open()
        await old.send_json(hello(protocol=1))
        await self._until(old, lambda m: isinstance(m, dict) and m.get("type") == "config")
        v1 = next(session for session in stream_mod._sessions.values() if session.protocol == 1)
        await v1.request_decode_check({"count": 3})
        self.assertFalse(hasattr(v1, "_check_seq"))

        ws = await self._open()
        await ws.send_json(hello(protocol=4))
        await self._until(ws, lambda m: isinstance(m, dict) and m.get("type") == "config")
        v4 = next(session for session in stream_mod._sessions.values() if session.protocol == 4)
        await v4.request_decode_check({
            "count": 3, "spacing_ms": 700, "width": 960, "height": 540, "hold_ms": 3000,
        })
        request = await self._until(
            ws, lambda m: isinstance(m, dict) and m.get("type") == "decode_check_request",
        )
        self.assertEqual(request["count"], 3)
        self.assertEqual(request["width"], 960)
        self.assertEqual(request["hold_ms"], 3000)
        await ws.send_json({"type": "decode_check", "id": request["id"], "error": "unsupported"})
        view = self.provider.acquired[-1][3]
        for _ in range(50):
            if view.checks:
                break
            await asyncio.sleep(0.02)
        self.assertEqual(len(view.checks), 1)
        _viewer, message, verdict = view.checks[0]
        self.assertEqual(message["error"], "unsupported")
        self.assertFalse(verdict["ok"])
        self.assertFalse(verdict["conclusive"])
        self.assertEqual(verdict["reason"], "unsupported")
        await old.close()
        await ws.close()

    async def test_sim_runs_against_the_endpoint(self):
        self.video.sync = {"media_time": 0.0, "show_wall": time.time() + 2.0}
        sim = load_sim()
        hub = str(self.client.make_url("/")).rstrip("/")
        summary = await sim.run_client(
            hub, "living_room", seconds=0.8, decode=False, sets=[("preset", "neon-grid")],
        )
        self.assertGreaterEqual(summary["frames"], 2, summary)
        self.assertTrue(summary["keyframe_first"])
        self.assertEqual(summary["seq_gaps"], 0)
        self.assertEqual(summary["config"]["codec"], "h264")
        self.assertEqual(summary["config"]["profile"], "high")
        self.assertGreaterEqual(summary["keyframes"], 1)
        self.assertEqual(summary["dropped_late"], 0)
        self.assertIsNotNone(summary["lead_ms"]["p50"])
        self.assertGreater(summary["lead_ms"]["min"], 0)
        self.assertIsNotNone(summary["clock"]["offset_us"])
        self.assertGreater(summary["clock"]["rtt_us"], -5_000)
        self.assertLess(summary["clock"]["rtt_us"], 500_000)
        self.assertTrue(summary["sets"][0]["ok"])
        self.assertLess(summary["sets"][0]["ms"], 1000)
        self.assertEqual(summary["sets"][0]["value"], "neon-grid")
        self.assertGreaterEqual(summary["settings_count"], 1)
        self.assertGreaterEqual(summary["state_count"], 1)
        self.assertEqual(summary["settings"]["preset"], "neon-grid")


if __name__ == "__main__":
    unittest.main()
