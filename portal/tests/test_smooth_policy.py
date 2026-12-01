"""The rung policy steps down on small but steady late drops or uneven presentation on the TV."""

from __future__ import annotations

import unittest

from portal.stream_policy import Health, Sample, ceiling

LIVING = {"display": {"width": 3840, "height": 2160, "refresh_hz": 60},
          "decoders": [{"mime": "video/hevc", "hw": True, "max_width": 3840, "max_height": 2160,
                        "max_fps": 60, "profiles": ["main"]}]}


def _run(reports):
    """Feed one TV report every 5 s after the settling window; return the cap after each."""
    health = Health()
    health.ensure("room", ceiling(LIVING, None), 0)
    health.note_switch("room", 0)
    caps = []
    t = 20.0
    for row in reports:
        health.feed("room", t, Sample(fps=30.0, reanchors=0, tvs=[("v", row)]))
        health.finish(t)
        health.decide(t)
        caps.append(health.rooms["room"].cap)
        t += 5.0
    return caps


class SmoothPolicyTest(unittest.TestCase):
    def test_two_reports_dropping_three_percent_step_down(self):
        rows = [{"shown": 145 * i, "dropped_late": 5 * i} for i in range(1, 5)]
        caps = _run(rows)
        self.assertEqual(caps[0], 0)
        self.assertGreaterEqual(caps[-1], 1)

    def test_one_percent_is_left_alone(self):
        rows = [{"shown": 148 * i, "dropped_late": 2 * i} for i in range(1, 6)]
        self.assertEqual(_run(rows)[-1], 0)

    def test_uneven_presentation_counts_like_late_drops(self):
        rows = [{"shown": 150 * i, "dropped_late": 0,
                 "present": {"n": 150, "even": 144, "short": 3, "long": 3, "hitch": 0}} for i in range(1, 5)]
        self.assertGreaterEqual(_run(rows)[-1], 1)
        even = [{"shown": 150 * i, "dropped_late": 0,
                 "present": {"n": 150, "even": 150, "short": 0, "long": 0, "hitch": 0}} for i in range(1, 5)]
        self.assertEqual(_run(even)[-1], 0)


if __name__ == "__main__":
    unittest.main()
