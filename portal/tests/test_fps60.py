"""A room at 60 fps: its rungs cost double in the encoder budget; 30 stays the default."""

from __future__ import annotations

import unittest

from portal.rooms import resolve_rooms
from portal.stream_policy import Offer, allocate, at_fps, ceiling

CAPS_1080 = {"display": {"width": 1920, "height": 1080, "refresh_hz": 60.0},
             "decoders": [{"mime": "video/hevc", "hw": True, "max_width": 3840, "max_height": 2160,
                           "max_fps": 60, "profiles": ["main"]}]}
CAPS_4K = {"display": {"width": 3840, "height": 2160, "refresh_hz": 60.0},
           "decoders": [{"mime": "video/hevc", "hw": True, "max_width": 3840, "max_height": 2160,
                         "max_fps": 60, "profiles": ["main"]}]}


class Fps60Test(unittest.TestCase):
    def test_at_fps_doubles_the_cost_and_raises_the_bitrate(self):
        ladder = ceiling(CAPS_1080)
        sixty = at_fps(ladder, 60)
        self.assertEqual([r.name for r in sixty], [r.name for r in ladder])
        self.assertEqual(sixty[0].pixels, 2 * ladder[0].pixels)
        self.assertGreater(sixty[0].bitrate_k, ladder[0].bitrate_k)
        self.assertEqual(at_fps(ladder, 30), ladder)

    def test_budget_counts_a_60_fps_room_double(self):
        living = Offer("living_room", ceiling(CAPS_4K), 0, 0.0)
        patio = Offer("patio", at_fps(ceiling(CAPS_1080), 60), 0, 1.0)
        plan = allocate([living, patio], 12.5)
        # 2160p30 (8.3 MP) + 1080p60 (4.1 MP as 30 fps-equivalent) = 12.4: both keep their size
        self.assertEqual(plan["living_room"].height, 2160)
        self.assertEqual(plan["patio"].height, 1080)
        self.assertEqual(plan["patio"].fps, 60)
        plan = allocate([living, Offer("patio", at_fps(ceiling(CAPS_4K), 60), 0, 1.0)], 12.5)
        self.assertLessEqual(sum(r.pixels for r in plan.values()), 12_500_000)

    def test_rooms_json_fps(self):
        rooms = resolve_rooms({"patio": {"fps": 60}, "bedroom": {"fps": 45}}, [], set())
        self.assertEqual(rooms["patio"].fps, 60)
        self.assertEqual(rooms["bedroom"].fps, 30)
        self.assertEqual(rooms["living_room"].fps, 30)
        self.assertEqual(rooms["patio"].public()["fps"], 60)


if __name__ == "__main__":
    unittest.main()
