"""A rung change is a second engine, then a cut at a keyframe."""

import asyncio
import json
import shutil
import time
import unittest
from unittest import mock

from portal.engine import EngineManager
from portal.handover import SwitchingEngine
from portal.stream_policy import Rung


def until(cond, timeout=25.0):
    async def wait():
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if cond():
                return True
            await asyncio.sleep(0.05)
        return False
    return wait()


def rung(name, width, height, bitrate=2000, codec="h264"):
    return Rung(name, codec, width, height, bitrate)


class IdleEngine(EngineManager):
    async def run(self):
        self.running = True
        try:
            while not self._stop:
                await asyncio.sleep(0.01)
        finally:
            self.running = False


class HandoverTimeoutTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_handover_that_never_starts_is_abandoned(self):
        failed = []

        def factory(chosen):
            return IdleEngine(
                mode="fake", width=chosen.width, height=chosen.height, fps=30, look="tidewater",
                demo=True, on_status=lambda _msg: None, on_start=lambda: None, on_change=lambda: None,
                renditions=f"{chosen.width}x{chosen.height}@{chosen.bitrate_k}",
            )

        facade = SwitchingEngine(
            factory, rung("720p-h264", 320, 240), on_failed=lambda: failed.append("climb"),
        )
        task = asyncio.create_task(facade.run())
        try:
            self.assertTrue(await until(lambda: facade.running, 2))
            with mock.patch("portal.handover.HANDOVER_TIMEOUT", 0.2):
                facade.retarget(rung("1080p-h264", 640, 360), "climb", step_up=True)
                self.assertEqual(facade.handover, "1080p-h264")
                self.assertTrue(await until(lambda: failed == ["climb"] and facade.handover is None, 2))
            self.assertEqual(facade.switches, 0)
            self.assertTrue(facade.running)
        finally:
            await facade.stop()
            task.cancel()
            await asyncio.sleep(0.05)


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is needed for the fake engine")
class HandoverSwitchTest(unittest.IsolatedAsyncioTestCase):
    async def test_clients_move_at_a_keyframe_and_only_the_new_engine_is_replayed(self):
        sent: dict[int, list] = {}
        statuses: list[tuple[int, str]] = []
        holder: dict[str, SwitchingEngine] = {}

        def on_start():
            holder["facade"].send({"type": "look", "id": "rapids"})

        def factory(chosen):
            engine = EngineManager(
                mode="fake", width=chosen.width, height=chosen.height, fps=30, look="tidewater",
                demo=True, on_status=lambda msg: statuses.append((id(engine), msg.get("type"))),
                on_start=on_start, on_change=lambda: None,
                renditions=f"{chosen.width}x{chosen.height}@{chosen.bitrate_k}", codec="libx264",
            )
            sent[id(engine)] = []
            original = engine.send

            def send(msg, eng=engine, call=original):
                sent[id(eng)].append(msg)
                return call(msg)

            engine.send = send
            return engine

        first = rung("low", 320, 240)
        second = rung("high", 640, 360, bitrate=4000)
        facade = SwitchingEngine(factory, first)
        holder["facade"] = facade
        task = asyncio.create_task(facade.run())
        try:
            self.assertTrue(await until(lambda: facade.init is not None and facade.sync is not None
                                        and len(facade.gop) > 0), facade.describe())
            client = facade.attach()
            opening = client.queue.get_nowait()
            self.assertIn('"type": "init"', opening)
            first_epoch = json.loads(opening)["epoch"]
            old = facade._active
            facade.send({"type": "pcm", "data": "handover-audio"})
            facade.retarget(second, "two rooms share the GPU", step_up=True)
            self.assertTrue(await until(lambda: facade.switches == 1), facade.describe())
            self.assertNotIn(client, old.clients)
            self.assertIn(client, facade._active.clients)
            # the TV socket is told this epoch is a handover (no discontinuity)
            self.assertEqual(client.handover_epoch, first_epoch + 1)
            # the session heard the incoming engine's catalogue (what it understands)
            new_id = id(facade._active)
            self.assertIn((new_id, "looks"), statuses)
            items = []
            while not client.queue.empty():
                items.append(client.queue.get_nowait())
            # A little of the new engine, so a late frame from the old one would show up.
            self.assertTrue(await until(lambda: not client.queue.empty()))
            while not client.queue.empty():
                items.append(client.queue.get_nowait())
            inits = [json.loads(item) for item in items if isinstance(item, str) and '"init"' in item]
            self.assertTrue(inits, items[:4])
            self.assertEqual(inits[0]["epoch"], first_epoch + 1)
            self.assertEqual(inits[0]["width"], 640)
            self.assertTrue(all(msg["epoch"] == first_epoch + 1 for msg in inits))
            init_at = next(i for i, item in enumerate(items) if isinstance(item, str) and '"init"' in item)
            self.assertEqual(items[init_at + 1][4:8], b"ftyp")
            self.assertTrue(any(isinstance(item, (bytes, bytearray)) and item is not items[init_at + 1]
                                for item in items[init_at + 2:]))
            old_pcm = [msg for msg in sent[id(old)] if msg.get("type") == "pcm"]
            new_pcm = [msg for msg in sent[id(facade._active)] if msg.get("type") == "pcm"]
            self.assertEqual(old_pcm, [{"type": "pcm", "data": "handover-audio"}])
            self.assertEqual(new_pcm, [{"type": "pcm", "data": "handover-audio"}])
            old_looks = [msg for msg in sent[id(old)] if msg.get("type") == "look"]
            new_looks = [msg for msg in sent[id(facade._active)] if msg.get("type") == "look"]
            self.assertEqual(old_looks, [{"type": "look", "id": "rapids"}])
            self.assertEqual(new_looks, [{"type": "look", "id": "rapids"}])
            described = facade.describe()
            self.assertEqual(described["rung"], "high")
            self.assertIsNone(described["handover"])
            self.assertEqual(described["switches"], 1)
            self.assertEqual(described["last_switch"]["from"], "low")
            self.assertEqual(described["last_switch"]["to"], "high")
            self.assertGreaterEqual(described["last_switch"]["ms"], 0)
        finally:
            await facade.stop()
            task.cancel()
            await asyncio.sleep(0.1)


if __name__ == "__main__":
    unittest.main()
