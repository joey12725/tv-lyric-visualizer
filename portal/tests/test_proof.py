"""Frame proof: the access-unit ring, the TV request, and the PNG endpoint."""

import asyncio
import json
import shutil
import struct
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from portal import proof as proof_mod
from portal import tv_stream as tv_stream_mod
from portal.proof import FrameRing, KeptAU, decode_annexb, proof_file, proof_filename, prune_proofs
from portal.tests.test_tv_stream import FakeProvider, hello, load_stream
from portal.tv_stream import add_routes, live_sessions


def au(epoch, media, sent, keyframe, payload=b"\x00\x00\x00\x01", codec="h264"):
    return KeptAU(epoch, media, media, keyframe, payload, codec, 64, 64, float(sent))


class RingTest(unittest.TestCase):
    def test_a_fresh_frame_keeps_its_keyframe_and_old_gops_go(self):
        ring = FrameRing(window_s=4, max_bytes=10 ** 9)
        ring.add(au(1, 0, 0.0, True), now=12)
        ring.add(au(1, 1, 1.0, False), now=12)
        ring.add(au(1, 2, 10.0, True), now=12)
        ring.add(au(1, 3, 11.0, False), now=12)
        self.assertEqual([item.media_us for item in ring.aus], [2, 3])
        self.assertTrue(ring.aus[0].keyframe)

        # The keyframe is older than the window, and the frame it opens is not.
        held = FrameRing(window_s=4, max_bytes=10 ** 9)
        held.add(au(3, 0, 0.0, True), now=0)
        held.add(au(3, 1, 9.0, False), now=9)
        held.trim(10)
        self.assertEqual([item.media_us for item in held.aus], [0, 1])
        self.assertTrue(held.aus[0].keyframe)

    def test_byte_cap_drops_whole_gops_and_keeps_the_newest(self):
        ring = FrameRing(window_s=100, max_bytes=100)
        ring.add(au(1, 0, 1, True, b"K" * 60), now=4)
        ring.add(au(1, 1, 2, False, b"D" * 60), now=4)
        ring.add(au(1, 2, 3, True, b"K" * 40), now=4)
        ring.add(au(1, 3, 4, False, b"D" * 40), now=4)
        self.assertEqual([item.media_us for item in ring.aus], [2, 3])
        self.assertTrue(ring.aus[0].keyframe)
        self.assertLessEqual(sum(len(item.payload) for item in ring.aus), 100)

        huge = FrameRing(window_s=100, max_bytes=30)
        huge.add(au(1, 0, 1, True, b"K" * 80), now=2)
        huge.add(au(1, 1, 2, False, b"D" * 10), now=2)
        self.assertEqual([item.media_us for item in huge.aus], [0, 1])
        self.assertTrue(huge.aus[0].keyframe)

    def test_lookup_is_exact_and_does_not_cross_an_epoch(self):
        ring = FrameRing(window_s=100, max_bytes=10 ** 9)
        ring.add(au(1, 5, 1, True, b"a"), now=3)
        ring.add(au(1, 6, 2, False, b"b"), now=3)
        ring.add(au(2, 6, 3, True, b"c"), now=3)
        found, gop = ring.lookup(1, 6)
        self.assertEqual(found.payload, b"b")
        self.assertEqual([item.payload for item in gop], [b"a", b"b"])
        self.assertEqual(ring.lookup(2, 6)[1][0].payload, b"c")
        self.assertIsNone(ring.lookup(1, 7)[0])
        # Same media time in a new epoch is not the previous epoch's frame.
        self.assertEqual(ring.lookup(2, 5)[0], None)

    def test_names_prune_and_reject_a_path_that_leaves_the_room(self):
        when = 1_700_000_000.0
        name = proof_filename(when, 4, 20)
        self.assertTrue(name.endswith("-e4-20.png"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            room = root / "living_room"
            room.mkdir()
            for i in range(52):
                item = proof_filename(when + i, 1, i)
                (room / item).write_bytes(b"\x89PNG\r\n\x1a\n")
                (room / item).with_suffix(".json").write_text("{}")
            prune_proofs("living_room", root=root)
            kept = sorted(room.glob("*.png"))
            self.assertEqual(len(kept), 50)
            self.assertFalse((room / proof_filename(when, 1, 0)).exists())
            self.assertFalse((room / proof_filename(when, 1, 0)).with_suffix(".json").exists())
            self.assertTrue((room / proof_filename(when + 51, 1, 51)).exists())
            good = proof_file("living_room", proof_filename(when + 51, 1, 51), root=root)
            self.assertEqual(good, (room / proof_filename(when + 51, 1, 51)).resolve())
        self.assertIsNone(proof_file("living_room", "../secret.png"))
        self.assertIsNone(proof_file("living_room", "not-a-proof.png"))
        self.assertIsNone(proof_file("../living_room", name))
        self.assertIsNone(proof_file("nope", name))


class DecodeTest(unittest.TestCase):
    def test_ffmpeg_keeps_the_last_picture_of_a_tiny_h264_stream(self):
        if shutil.which("ffmpeg") is None:
            self.skipTest("ffmpeg is not installed")
        raw = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error",
             "-f", "lavfi", "-i", "testsrc=size=64x64:rate=10",
             "-frames:v", "4", "-c:v", "libx264", "-preset", "ultrafast",
             "-pix_fmt", "yuv420p", "-g", "4", "-bf", "0",
             "-f", "h264", "pipe:1"],
            check=False, capture_output=True, timeout=20,
        )
        self.assertEqual(raw.returncode, 0, raw.stderr)
        self.assertIn(b"\x00\x00\x00\x01", raw.stdout[:16])
        ring = FrameRing()
        ring.add(au(1, 0, time.time(), True, raw.stdout, "h264"))
        found, gop = ring.lookup(1, 0)
        self.assertIsNotNone(found)
        blob = b"".join(item.payload for item in gop)
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "frame.png"
            decode_annexb(blob, "h264", dest)
            data = dest.read_bytes()
        self.assertTrue(data.startswith(b"\x89PNG"))
        self.assertGreater(len(data), 32)


def _fields(frame: bytes):
    return struct.unpack_from(">BBHIqq", frame)


class ProofEndpointTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = mock.patch.object(proof_mod, "PROOF_ROOT", Path(self.tmp.name))
        self.root.start()
        self.decoded = []

        def fake_decode(blob, codec, dest, timeout=10):
            self.decoded.append((codec, bytes(blob)))
            Path(dest).parent.mkdir(parents=True, exist_ok=True)
            Path(dest).write_bytes(b"\x89PNG\r\n\x1a\n")

        self.decode = mock.patch.object(tv_stream_mod, "decode_annexb", fake_decode)
        self.decode.start()
        self.video = load_stream()
        self.provider = FakeProvider(self.video)
        app = web.Application()
        app["hub"] = self.provider
        add_routes(app)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.decode.stop()
        self.root.stop()
        self.tmp.cleanup()
        tv_stream_mod._sessions.clear()

    def _open(self, room="living_room"):
        return self.client.ws_connect(f"/tv/stream?room={room}&v=1")

    async def _until(self, ws, pred, timeout=2):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            msg = await asyncio.wait_for(ws.receive(), end - time.monotonic())
            if msg.type == web.WSMsgType.TEXT:
                data = json.loads(msg.data)
                if pred(data):
                    return data
            elif msg.type == web.WSMsgType.BINARY and pred(msg.data):
                return msg.data
        self.fail("timed out waiting")

    async def _connected(self, room="living_room"):
        ws = await self._open(room)
        await ws.send_json(hello(room))
        frame = await self._until(ws, lambda item: isinstance(item, bytes) and (item[1] & 1))
        return ws, _fields(frame)

    async def test_errors_before_a_picture_is_named(self):
        missing = await self.client.get("/tv/proof", params={"room": "attic"})
        self.assertEqual(missing.status, 400)
        self.assertEqual((await missing.json())["error"], "unknown_room")
        none = await self.client.get("/tv/proof", params={"room": "living_room"})
        self.assertEqual(none.status, 200)
        self.assertEqual((await none.json())["error"], "no_tv")
        foreign = await self.client.get(
            "/tv/proof", params={"room": "living_room"}, headers={"Origin": "http://evil.example"},
        )
        self.assertEqual(foreign.status, 403)
        odd = await self.client.get("/tv/proof/living_room/not-a-proof.png")
        self.assertEqual(odd.status, 404)
        escaped = await self.client.get("/tv/proof/living_room/..%2Fsecret.png")
        self.assertEqual(escaped.status, 404)

    async def test_the_named_frame_is_decoded_and_the_clock_offset_is_applied(self):
        ws, header = await self._connected()
        epoch, media, show = header[2], header[4], header[5]
        session = live_sessions("living_room")[0]
        self.assertTrue(session.ring.aus[0].keyframe)
        self.assertIn(media, [item.media_us for item in session.ring.aus])
        session._client_offset_us = 5_000_000
        at_us = time.time_ns() // 1000 - 5_000_000 - 80_000

        task = asyncio.create_task(self.client.get("/tv/proof", params={"room": "living_room"}))
        req = await self._until(ws, lambda item: isinstance(item, dict) and item.get("type") == "proof_request")
        await ws.send_json({
            "type": "displayed", "id": req["id"], "epoch": epoch, "media_us": media, "show_us": show,
            "at_us": at_us, "source": "rendered", "width": 320, "height": 240, "codec": "h264",
        })
        resp = await task
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertEqual(body["room"], "living_room")
        self.assertEqual(body["viewer"], session.viewer[:8])
        self.assertEqual(body["displayed"]["source"], "rendered")
        self.assertEqual(body["frame"]["epoch"], epoch)
        self.assertEqual(body["frame"]["media_us"], media)
        self.assertEqual(body["frame"]["show_us"], show)
        self.assertEqual(body["frame"]["codec"], "h264")
        self.assertEqual((body["frame"]["width"], body["frame"]["height"]), (320, 240))
        self.assertAlmostEqual(body["lag_ms"], 80.0, delta=1000)
        self.assertLess(body["lag_ms"], 1000)
        self.assertTrue(body["png"].startswith("/tv/proof/living_room/"))
        self.assertTrue(body["png"].endswith(f"-e{epoch}-{media}.png"))
        self.assertEqual(self.decoded[0][0], "h264")
        self.assertTrue(self.decoded[0][1])
        png = await self.client.get(body["png"])
        self.assertEqual(png.status, 200)
        self.assertTrue((await png.read()).startswith(b"\x89PNG"))
        sidecar = Path(self.tmp.name) / "living_room" / (body["png"].rsplit("/", 1)[-1])
        saved = json.loads(sidecar.with_suffix(".json").read_text())
        self.assertEqual(saved["frame"]["media_us"], media)
        await ws.close()

    async def test_timeout_none_and_a_frame_the_ring_does_not_hold(self):
        ws, _header = await self._connected()
        real = tv_stream_mod.PROOF_WAIT_S
        tv_stream_mod.PROOF_WAIT_S = 0.2
        try:
            task = asyncio.create_task(self.client.get("/tv/proof", params={"room": "living_room"}))
            await self._until(ws, lambda item: isinstance(item, dict) and item.get("type") == "proof_request")
            resp = await task
            self.assertEqual((await resp.json())["error"], "timeout")
        finally:
            tv_stream_mod.PROOF_WAIT_S = real

        task = asyncio.create_task(self.client.get("/tv/proof", params={"room": "living_room"}))
        req = await self._until(ws, lambda item: isinstance(item, dict) and item.get("type") == "proof_request")
        await ws.send_json({"type": "displayed", "id": req["id"], "none": True})
        body = await (await task).json()
        self.assertEqual(body["error"], "none_shown")
        self.assertTrue(body["displayed"]["none"])

        task = asyncio.create_task(self.client.get("/tv/proof", params={"room": "living_room"}))
        req = await self._until(ws, lambda item: isinstance(item, dict) and item.get("type") == "proof_request")
        await ws.send_json({
            "type": "displayed", "id": req["id"], "epoch": 7, "media_us": 999_999_999,
            "show_us": 1, "at_us": 1, "source": "rendered", "width": 1, "height": 1, "codec": "h264",
        })
        body = await (await task).json()
        self.assertEqual(body["error"], "not_in_ring")
        self.assertEqual(body["displayed"]["media_us"], 999_999_999)

        def boom(*_args, **_kwargs):
            raise RuntimeError("decoder refused")

        with mock.patch.object(tv_stream_mod, "decode_annexb", boom):
            task = asyncio.create_task(self.client.get("/tv/proof", params={"room": "living_room"}))
            req = await self._until(ws, lambda item: isinstance(item, dict) and item.get("type") == "proof_request")
            await ws.send_json({
                "type": "displayed", "id": req["id"], "epoch": 7, "media_us": 0,
                "show_us": 1, "at_us": 1, "source": "released", "width": 320, "height": 240, "codec": "h264",
            })
            body = await (await task).json()
        self.assertEqual(body["error"], "decode_failed")
        self.assertEqual(body["frame"]["media_us"], 0)
        await ws.close()

    async def test_viewer_prefix_selects_that_socket_and_the_newest_is_the_default(self):
        ws1, _one = await self._connected()
        first = live_sessions("living_room")[0]
        ws2, _two = await self._connected()
        newest = live_sessions("living_room")[0]
        self.assertNotEqual(newest.viewer, first.viewer)

        task = asyncio.create_task(self.client.get("/tv/proof", params={"room": "living_room"}))
        req = await self._until(ws2, lambda item: isinstance(item, dict) and item.get("type") == "proof_request")
        await ws2.send_json({"type": "displayed", "id": req["id"], "none": True})
        body = await (await task).json()
        self.assertEqual(body["viewer"], newest.viewer[:8])
        self.assertEqual(body["error"], "none_shown")

        task = asyncio.create_task(self.client.get(
            "/tv/proof", params={"room": "living_room", "viewer": first.viewer[:4]},
        ))
        req = await self._until(ws1, lambda item: isinstance(item, dict) and item.get("type") == "proof_request")
        await ws1.send_json({"type": "displayed", "id": req["id"], "none": True})
        body = await (await task).json()
        self.assertEqual(body["viewer"], first.viewer[:8])
        await ws1.close()
        await ws2.close()
