"""Offline renders rest while a real-time engine runs (they share the GPU)."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from vizengine import render


class OfflineYieldTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        render._rt_seen[0] = -1e9

    def tearDown(self):
        self.tmp.cleanup()
        render._rt_seen[0] = -1e9

    def test_marker_of_a_live_process_counts_and_a_dead_one_does_not(self):
        with mock.patch.object(render, "_RT_DIR", self.dir):
            self.assertFalse(render.realtime_alive())
            (self.dir / "999999999").write_text("")          # no such pid
            render._rt_seen[0] = -1e9
            self.assertFalse(render.realtime_alive())
            mark = render._mark_realtime()
            render._rt_seen[0] = -1e9
            self.assertTrue(render.realtime_alive())
            mark.unlink()

    def test_yield_sleeps_only_when_a_realtime_engine_runs(self):
        ctx = mock.Mock()
        with mock.patch.object(render, "realtime_alive", return_value=False):
            render._offline_yield(ctx, time.perf_counter())
        ctx.finish.assert_not_called()
        with mock.patch.object(render, "realtime_alive", return_value=True), \
                mock.patch.object(render.time, "sleep") as sleep:
            render._offline_yield(ctx, time.perf_counter() - 0.02)
        ctx.finish.assert_called_once()
        self.assertAlmostEqual(sleep.call_args[0][0], 0.02 * render.OFFLINE_YIELD, delta=0.01)

    def test_offline_engines_take_one_turn_at_a_time(self):
        import fcntl
        ctx = mock.Mock()
        with mock.patch.object(render, "_RT_DIR", self.dir), \
                mock.patch.object(render, "realtime_alive", return_value=True), \
                mock.patch.object(render.time, "sleep"):
            render._offline_turn()
            self.assertIsNotNone(render._turn[0])
            other = open(self.dir / ".offline.lock", "a")
            with self.assertRaises(OSError):          # another engine has to wait
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            render._offline_yield(ctx, time.perf_counter())
            self.assertIsNone(render._turn[0])
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)   # free again
            other.close()


if __name__ == "__main__":
    unittest.main()
