"""Adaptive bitrate: hysteresis in the pure chooser, and switches only on keyframes."""

import unittest

from portal.engine import EngineManager, abr_decision, quality_index
from portal.mp4 import Fragment

RATES = [9_000_000.0, 4_500_000.0, 1_800_000.0]


def decide(**overrides):
    args = dict(current=0, count=3, locked=None, throughput_bps=20_000_000.0, bitrates_bps=RATES,
                queue_delay_s=0.0, backlog_for_s=0.0, headroom_for_s=0.0, since_switch_s=0.0)
    args.update(overrides)
    return abr_decision(**args)


def drain(client):
    items = []
    while not client.queue.empty():
        items.append(client.queue.get_nowait())
    return items


class AbrDecisionTest(unittest.TestCase):
    def test_one_rendition_stays_put(self):
        self.assertEqual(abr_decision(
            current=0, count=1, locked=None, throughput_bps=1.0, bitrates_bps=[9_000_000.0],
            queue_delay_s=2.0, backlog_for_s=2.0, headroom_for_s=0.0, since_switch_s=0.0,
        ), 0)

    def test_down_fast_onto_the_rung_that_fits(self):
        # 5 Mbit/s: 9 is too big, 4.5 fits inside 5 * 0.9
        self.assertEqual(decide(throughput_bps=5_000_000, backlog_for_s=0.5), 1)
        # 3 Mbit/s: 4.5 does not fit, 1.8 does
        self.assertEqual(decide(throughput_bps=3_000_000, backlog_for_s=0.5), 2)

    def test_unknown_throughput_steps_down_once(self):
        self.assertEqual(decide(throughput_bps=None, backlog_for_s=0.5), 1)
        self.assertEqual(decide(current=1, throughput_bps=None, backlog_for_s=0.5), 2)

    def test_up_waits_for_a_probe_and_moves_one_rung(self):
        fast = dict(current=2, throughput_bps=12_000_000, headroom_for_s=8.0, since_switch_s=8.0)
        self.assertEqual(decide(**fast), 1)
        early = dict(fast, headroom_for_s=3.0)
        recent = dict(fast, since_switch_s=1.0)
        self.assertEqual(decide(**early), 2)
        self.assertEqual(decide(**recent), 2)

    def test_up_is_one_rung_and_waits_out_the_probe(self):
        # spare capacity is not in the byte count, so a quiet queue climbs one rung
        self.assertEqual(decide(current=2, throughput_bps=5_000_000, headroom_for_s=30, since_switch_s=30), 1)
        self.assertNotEqual(decide(current=2, throughput_bps=5_000_000, headroom_for_s=30, since_switch_s=30), 0)
        # still behind the current rung: do not climb
        self.assertEqual(decide(current=2, throughput_bps=500_000, headroom_for_s=30, since_switch_s=30), 2)

    def test_manual_override(self):
        self.assertEqual(decide(locked=2, throughput_bps=40_000_000), 2)
        self.assertIsNone(quality_index("auto", 3))
        self.assertEqual(quality_index("high", 3), 0)
        self.assertEqual(quality_index("medium", 3), 1)
        self.assertEqual(quality_index("low", 3), 2)
        self.assertEqual(quality_index("medium", 2), 1)
        self.assertEqual(quality_index("low", 1), 0)


class SwitchTest(unittest.TestCase):
    def _manager(self):
        return EngineManager(
            mode="fake", width=320, height=180, fps=30, look="tidewater", demo=True,
            on_status=lambda _msg: None, on_start=lambda: None, on_change=lambda: None,
            renditions="320x180@400,160x90@120",
        )

    def test_switch_only_at_a_later_keyframe(self):
        mgr = self._manager()
        self.assertEqual(len(mgr.streams), 2)
        init = b"\x00\x00\x00\x18ftyp" + b"\x00" * 20
        for stream in mgr.streams:
            stream.init = init
            stream.codec = "avc1.640028"
        mgr.init = init
        mgr.codec = "avc1.640028"
        mgr.epoch = 3
        client = mgr.attach(remote="viewer")
        drain(client)

        mgr._on_fragment(0, Fragment(b"high", False, 0.50, 1))
        self.assertIn(b"high", drain(client))
        mgr.set_viewer_quality("low", "viewer")
        self.assertEqual(client.rendition, 0)
        self.assertEqual(client.want, 1)

        mgr._on_fragment(1, Fragment(b"low-delta", False, 0.60, 2))
        midway = drain(client)
        self.assertNotIn(b"low-delta", midway)
        self.assertFalse(any(isinstance(item, str) and '"switch": true' in item for item in midway))

        mgr._on_fragment(0, Fragment(b"high-still", False, 0.70, 3))
        self.assertIn(b"high-still", drain(client))

        # a keyframe from before the pictures already sent is not a place to switch
        mgr._on_fragment(1, Fragment(b"old-key", True, 0.20, 4))
        self.assertNotIn(b"old-key", drain(client))
        self.assertEqual(client.rendition, 0)

        mgr._on_fragment(1, Fragment(b"low-key", True, 1.00, 5))
        switched = drain(client)
        texts = [item for item in switched if isinstance(item, str)]
        self.assertTrue(any('"switch": true' in text and '"index": 1' in text for text in texts))
        self.assertLess(switched.index(init), switched.index(b"low-key"))
        self.assertEqual(client.rendition, 1)
        self.assertEqual(client.switches, 1)


if __name__ == "__main__":
    unittest.main()
