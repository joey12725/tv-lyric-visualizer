"""Two fake-engine renditions share keyframes, and a viewer can move between them."""

import asyncio
import shutil
import time
import unittest

from portal.engine import EngineManager


async def until(cond, timeout=12.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        await asyncio.sleep(0.05)
    return False


def drain(client):
    items = []
    while not client.queue.empty():
        items.append(client.queue.get_nowait())
    return items


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is needed for the fake engine")
class MultiRenditionTest(unittest.IsolatedAsyncioTestCase):
    async def test_aligned_keyframes_and_a_live_switch(self):
        mgr = EngineManager(
            mode="fake", width=160, height=90, fps=10, look="tidewater", demo=True,
            on_status=lambda _msg: None, on_start=lambda: None, on_change=lambda: None,
            renditions="160x90@250,80x48@80",
        )
        task = asyncio.create_task(mgr.run())
        try:
            ready = await until(lambda: all(s.init and s.gop and s.gop[0].keyframe for s in mgr.streams), 15)
            self.assertTrue(ready, mgr.describe())
            self.assertEqual(len(mgr.streams), 2)
            left = mgr.streams[0].gop[0].media_time
            right = mgr.streams[1].gop[0].media_time
            self.assertIsNotNone(left)
            self.assertIsNotNone(right)
            self.assertAlmostEqual(left, right, delta=0.2)
            self.assertTrue(mgr.streams[0].gop[0].keyframe and mgr.streams[1].gop[0].keyframe)

            client = mgr.attach(remote="viewer")
            self.assertTrue(await until(lambda: client.primed and client.queue.qsize() > 0, 5))
            mgr.set_viewer_quality("low", "viewer")
            seen = []
            found = False
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                seen.extend(drain(client))
                if any(isinstance(item, str) and '"switch": true' in item and '"index": 1' in item for item in seen):
                    found = True
                    break
                await asyncio.sleep(0.05)
            self.assertTrue(found, client.rendition)
            self.assertEqual(client.rendition, 1)
            self.assertGreaterEqual(client.switches, 1)
        finally:
            await mgr.stop()
            task.cancel()
            await asyncio.sleep(0.2)


if __name__ == "__main__":
    unittest.main()
