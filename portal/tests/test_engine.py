"""Engine supervision: fallback to the fake engine, relay bookkeeping, restart."""

import asyncio
import os
import shutil
import signal
import sys
import time
import unittest

from portal.engine import EngineManager, VideoClient


async def until(cond, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        await asyncio.sleep(0.05)
    return False


class BrokenRealEngine(EngineManager):
    """The 'real' engine is a process that dies at once, as a half-installed one would."""

    def _command(self):
        if self.kind == "real":
            return [sys.executable, "-c", "import sys; sys.stderr.write('boom: no GL context\\n'); sys.exit(3)"]
        return super()._command()

    @staticmethod
    def real_available():
        return True


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is needed for the fake engine")
class EngineManagerTest(unittest.IsolatedAsyncioTestCase):
    async def test_fallback_relay_and_restart(self):
        statuses, starts = [], []
        mgr = BrokenRealEngine(mode="real", width=640, height=360, fps=30, look="tidewater", demo=True,
                               on_status=statuses.append, on_start=lambda: starts.append(time.time()),
                               on_change=lambda: None)
        task = asyncio.create_task(mgr.run())
        try:
            # two failed starts of the real engine, then the fake one takes over
            self.assertTrue(await until(lambda: mgr.kind == "fake" and len(mgr.gop) > 0, 20.0), mgr.describe())
            self.assertIn("boom", mgr.fallback_reason)
            self.assertEqual(mgr.codec[:5], "avc1.")
            self.assertTrue(mgr.gop[0].keyframe)
            self.assertTrue(await until(lambda: mgr.sync is not None and mgr.margin is not None))
            self.assertTrue(any(s.get("type") == "looks" and len(s["looks"]) == 9 for s in statuses))
            self.assertTrue(await until(lambda: any(s.get("type") == "stats" for s in statuses)))
            # fragments arrive ahead of their show time (the engine renders LEAD seconds early)
            self.assertGreater(mgr.margin, 0.2)

            # a viewer joining mid-stream gets: init message, init segment, then a keyframe fragment
            client = mgr.attach()
            first = client.queue.get_nowait()
            self.assertIn('"type": "init"', first)
            self.assertEqual(client.queue.get_nowait()[4:8], b"ftyp")
            self.assertEqual(client.queue.get_nowait(), mgr.gop[0].data)

            # control reaches the engine and comes back in its stats
            self.assertTrue(mgr.send({"type": "look", "id": "rapids"}))
            self.assertTrue(await until(lambda: statuses[-1].get("look") == "rapids" or
                                        any(s.get("look") == "rapids" for s in statuses[-3:])))

            # kill it: the manager restarts it, bumps the epoch and tells viewers to reset
            epoch, n_starts = mgr.epoch, len(starts)
            os.killpg(mgr.proc.pid, signal.SIGKILL)
            self.assertTrue(await until(lambda: mgr.epoch > epoch and len(mgr.gop) > 0, 15.0))
            self.assertGreater(len(starts), n_starts)  # on_start ran again so state can be replayed
            items = []
            while not client.queue.empty():
                items.append(client.queue.get_nowait())
            texts = [i for i in items if isinstance(i, str)]
            self.assertTrue(any('"reset"' in t for t in texts))
            self.assertTrue(any('"init"' in t and f'"epoch": {mgr.epoch}' in t for t in texts))
        finally:
            await mgr.stop()
            task.cancel()
            await asyncio.sleep(0.2)

    def test_slow_viewer_is_bounded_not_disconnected(self):
        # A viewer that stops reading used to be cut off once 240 fragments piled up.
        # It now sheds non-keyframes and stays connected, with the queue capped.
        client = VideoClient()
        dropped = []
        client.on_drop = lambda: dropped.append(True)
        for _ in range(1000):
            client.push(b"x" * 1000)
        self.assertFalse(client.dropped)
        self.assertEqual(dropped, [])
        self.assertLessEqual(client.media_queued, 1.5 + 1 / 30)
        self.assertLess(client.queue.qsize(), 80)
        self.assertGreater(client.dropped_frames, 0)


if __name__ == "__main__":
    unittest.main()
