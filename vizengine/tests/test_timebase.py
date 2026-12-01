"""The song clock the engine draws with: even per frame, corrections eased in, seeks taken at once."""

from __future__ import annotations

import random
import unittest

from vizengine.control import SLEW_RATE, Transport

FPS = 30
PERIOD = 1.0 / FPS


def _frames(tr: Transport, start_wall: float, n: int, updates: dict[int, dict] | None = None) -> list[float]:
    """Song time of ``n`` frames shown one period apart; ``updates[i]`` arrives before frame i."""
    out = []
    for i in range(n):
        if updates and i in updates:
            tr.update(updates[i])
        out.append(tr.song_time(start_wall + i * PERIOD))
    return out


class SongClockTest(unittest.TestCase):
    def setUp(self):
        self.t0 = 1_800_000_000.0
        self.tr = Transport()
        self.tr.update({"playing": True, "position": 10.0, "at": self.t0, "track_id": "a"})

    def test_plain_playback_advances_one_period_per_frame(self):
        ts = _frames(self.tr, self.t0, 60)
        steps = [b - a for a, b in zip(ts, ts[1:])]
        for s in steps:
            self.assertAlmostEqual(s, PERIOD, delta=1e-6)

    def test_small_correction_is_eased_not_stepped(self):
        # Music Assistant says the song is 30 ms further on than we thought
        upd = {30: {"playing": True, "position": 10.0 + 30 * PERIOD + 0.030, "at": self.t0 + 30 * PERIOD,
                    "track_id": "a"}}
        ts = _frames(self.tr, self.t0, 120, upd)
        steps = [b - a for a, b in zip(ts, ts[1:])]
        self.assertLessEqual(max(steps), PERIOD * (1 + SLEW_RATE) + 1e-6)
        self.assertGreaterEqual(min(steps), PERIOD * (1 - SLEW_RATE) - 1e-6)
        # ...and it has fully caught up within 0.030 / SLEW_RATE seconds (0.6 s = 18 frames)
        self.assertAlmostEqual(ts[-1], 10.0 + 119 * PERIOD + 0.030, places=6)
        self.assertEqual(self.tr.slews, 1)

    def test_backward_correction_slows_but_never_reverses(self):
        upd = {10: {"playing": True, "position": 10.0 + 10 * PERIOD - 0.080, "at": self.t0 + 10 * PERIOD,
                    "track_id": "a"}}
        ts = _frames(self.tr, self.t0, 90, upd)
        steps = [b - a for a, b in zip(ts, ts[1:])]
        self.assertTrue(all(s > 0 for s in steps))
        self.assertAlmostEqual(ts[-1], 10.0 + 89 * PERIOD - 0.080, places=6)

    def test_seek_is_taken_at_once(self):
        upd = {20: {"playing": True, "position": 95.0, "at": self.t0 + 20 * PERIOD, "track_id": "a"}}
        ts = _frames(self.tr, self.t0, 30, upd)
        self.assertAlmostEqual(ts[20], 95.0, places=6)

    def test_new_track_and_resume_snap(self):
        upd = {5: {"playing": True, "position": 0.02, "at": self.t0 + 5 * PERIOD, "track_id": "b"}}
        ts = _frames(self.tr, self.t0, 10, upd)
        self.assertAlmostEqual(ts[5], 0.02, places=6)
        self.tr.update({"playing": False, "position": 0.5, "at": self.t0 + 1})
        self.assertAlmostEqual(self.tr.song_time(self.t0 + 2), 0.5)
        self.tr.update({"playing": True, "position": 0.52, "at": self.t0 + 3})
        self.assertAlmostEqual(self.tr.song_time(self.t0 + 3), 0.52, places=6)

    def test_offset_change_applies_at_once(self):
        _frames(self.tr, self.t0, 3)
        self.tr.offset = 0.25
        self.assertAlmostEqual(self.tr.song_time(self.t0 + 3 * PERIOD), 10.0 + 3 * PERIOD + 0.25, places=6)

    def test_noisy_reports_keep_frame_steps_within_five_percent(self):
        # reports every second with +-25 ms error (what a non-Sendspin player's queue does)
        rng = random.Random(4)
        upd = {}
        for i in range(30, 30 * 60, 30):
            upd[i] = {"playing": True, "position": 10.0 + i * PERIOD + rng.uniform(-0.025, 0.025),
                      "at": self.t0 + i * PERIOD, "track_id": "a"}
        ts = _frames(self.tr, self.t0, 30 * 60, upd)
        steps = [b - a for a, b in zip(ts, ts[1:])]
        worst = max(abs(s - PERIOD) for s in steps)
        self.assertLessEqual(worst, PERIOD * SLEW_RATE + 1e-6)
        # and the clock stays within 30 ms of the truth
        for i, t in enumerate(ts):
            self.assertLess(abs(t - (10.0 + i * PERIOD)), 0.030)


if __name__ == "__main__":
    unittest.main()
