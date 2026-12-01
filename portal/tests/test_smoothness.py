from __future__ import annotations

import unittest

from portal.smoothness import Smoothness


def sample(reanchors=0, drops=0, tv=None, fps=30.0):
    tvs = [("abcdef1234", tv)] if tv is not None else []
    return {"fps": fps, "reanchors": reanchors, "clients": [{"dropped_frames": drops}], "tvs": tvs}


def tv_row(n, uneven, late=0, hitch=0):
    return {"dropped_late": late, "present": {"total_n": n, "total_uneven": uneven, "hitch": hitch,
                                              "per_frame": 2},
            "display_hz": 60.0, "jitter_ms_p95": 4, "buffer_ms": 420, "clock_steps": 0}


class SmoothnessTest(unittest.TestCase):
    def test_quiet_minute_is_smooth(self):
        s = Smoothness()
        for i in range(61):
            s.feed(sample(tv=tv_row(30 * i, 0)), now=float(i))
        blob = s.blob()
        self.assertEqual(blob["verdict"], "smooth")
        self.assertEqual(blob["tvs"][0]["uneven_per_min"], 0.0)
        self.assertEqual(blob["tvs"][0]["even_pct"], 100.0)
        self.assertEqual(s.text(), "smooth")

    def test_judder_every_twenty_seconds_is_slight(self):
        s = Smoothness()
        for i in range(61):
            s.feed(sample(tv=tv_row(30 * i, i // 20)), now=float(i))
        blob = s.blob()
        self.assertAlmostEqual(blob["tvs"][0]["uneven_per_min"], 3.0)
        self.assertEqual(blob["verdict"], "slight judder")

    def test_reanchors_count_as_stutter_and_counter_reset_is_not_negative(self):
        s = Smoothness()
        for i in range(30):
            s.feed(sample(reanchors=i), now=float(i))
        self.assertEqual(s.blob()["verdict"], "stutters")
        s.reset()
        s.feed(sample(reanchors=50), now=100.0)
        s.feed(sample(reanchors=0), now=130.0)      # a new engine started counting again
        self.assertGreaterEqual(s.blob()["engine_reanchors_per_min"], 0.0)

    def test_old_samples_leave_the_window(self):
        s = Smoothness(window_s=60)
        for i in range(30):
            s.feed(sample(reanchors=i), now=float(i))
        for i in range(30, 200):
            s.feed(sample(reanchors=29), now=float(i))
        self.assertEqual(s.blob()["engine_reanchors_per_min"], 0.0)
        self.assertEqual(s.blob()["verdict"], "smooth")

    def test_text_waits_for_twenty_seconds(self):
        s = Smoothness()
        for i in range(5):
            s.feed(sample(), now=float(i))
        self.assertIsNone(s.text())


if __name__ == "__main__":
    unittest.main()
