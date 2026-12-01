"""Bouncing-icon options: the default icon, the fine outline, the colour modes, the corner effects
and the corner test."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import numpy as np

from vizengine.stage import icons as icons_mod          # (imports the stage package first)
from vizengine.stage.fonts import Glyph


class _Book:
    generation = 0

    def store_bitmap(self, arr, left=0.0, top=0.0):
        h, w = arr.shape
        return Glyph(1, 1, w, h, 0, 0, 1, 1)


PAL = [np.array(c, float) for c in ((1, 0, 0), (0, 1, 0), (0, 0, 1), (1, 1, 0), (0, 1, 1))]
ROOM = [np.array(c, float) for c in ((1, 0.2, 0.2), (0.2, 1, 0.3), (0.1, 0.5, 1))]


def _layer(user_dir="/nonexistent", **cfg):
    layer = icons_mod.IconLayer(icons_mod.IconLibrary(_Book(), user_dir=user_dir), 1280, 720)
    layer.configure(**cfg)
    return layer


def _run(layer, seconds, room=None):
    """[(colour index before, after)] for every frame with exactly one wall hit, and all events."""
    hits, events = [], []
    for _ in range(int(seconds * 30)):
        before = layer.bodies[0].col_i if layer.bodies else None
        layer.update(1 / 30, {}, None, 0.5, PAL, lambda *a: None, room)
        events += layer.events
        if layer.events.count("wall") == 1 and before is not None:
            hits.append((before, layer.bodies[0].col_i))
    return hits, events


class DefaultIconTest(unittest.TestCase):
    def test_a_default_file_is_the_default_else_the_badge(self):
        from PIL import Image, ImageDraw
        with tempfile.TemporaryDirectory() as tmp:
            lib = icons_mod.IconLibrary(_Book(), user_dir=tmp)
            self.assertEqual(lib.default_id(), "badge")
            img = Image.new("RGBA", (430, 200), (0, 0, 0, 0))            # white on transparent, wide
            ImageDraw.Draw(img).ellipse([10, 10, 420, 190], fill=(255, 255, 255, 255))
            img.save(Path(tmp) / "default.png")
            self.assertEqual(lib.default_id(), "default")
            layer = icons_mod.IconLayer(lib, 1920, 1080)
            self.assertEqual((layer.icon_id, layer.count), ("default", 1))
            ic = lib.get("default")
            self.assertAlmostEqual(ic.hw / ic.hh, 411 / 181, delta=0.06)   # the file's own proportion
            # default size: the larger side is 14 to 18 % of the picture's width, whatever the dial
            for presence in (0.0, 0.5, 1.0):
                layer.update(1 / 30, {}, None, presence, PAL, lambda *a: None)
                self.assertTrue(0.14 <= 2 * layer._half()[0] / 1920 <= 0.18, presence)
            layer.configure(icon=None, count=None)                         # "no choice" keeps it
            self.assertEqual(layer.icon_id, "default")

    def test_fine_outline(self):
        lib = icons_mod.IconLibrary(_Book(), user_dir="/nonexistent")
        hi = lib.get("star").hi()
        self.assertEqual(hi.shape, (icons_mod.HI_SIDE, icons_mod.HI_SIDE))
        self.assertAlmostEqual(float(hi.max()), icons_mod.HI_SPREAD_EM, places=3)     # well inside
        self.assertAlmostEqual(float(hi[0, 0]), -icons_mod.HI_SPREAD_EM, places=3)    # far outside
        c = icons_mod.HI_SIDE // 2
        self.assertGreater(float(hi[c, c]), 0.05)
        # it is the same shape as the coarse field: both agree on inside/outside away from the edge
        lo = lib.get("star").sdf
        ys, xs = np.mgrid[0:icons_mod.BITMAP, 0:icons_mod.BITMAP]
        em_x = (xs + 0.5) / icons_mod.ICON_EM - icons_mod.QUAD_EM / 2
        em_y = (ys + 0.5) / icons_mod.ICON_EM - icons_mod.QUAD_EM / 2
        hx = np.clip(((em_x + icons_mod.HI_QUAD_EM / 2) * icons_mod.HI_EM).astype(int), 0, icons_mod.HI_SIDE - 1)
        hy = np.clip(((em_y + icons_mod.HI_QUAD_EM / 2) * icons_mod.HI_EM).astype(int), 0, icons_mod.HI_SIDE - 1)
        fine = hi[hy, hx].astype(float)
        sure = (np.abs(fine) > 0.03) & (np.abs(em_x) < 0.6) & (np.abs(em_y) < 0.6)
        self.assertGreater(sure.sum(), 1000)
        self.assertGreater(((lo > 127) == (fine > 0))[sure].mean(), 0.995)


class ColourModeTest(unittest.TestCase):
    def test_random_never_repeats_the_colour_it_has(self):
        hits, _ = _run(_layer(color="random"), 90)
        self.assertGreater(len(hits), 10)
        self.assertTrue(all(a != b for a, b in hits))
        self.assertGreater(len({b for _, b in hits}), 3)

    def test_cycle_steps_through_the_palette_in_order(self):
        hits, _ = _run(_layer(color="cycle"), 60)
        self.assertGreater(len(hits), 6)
        self.assertTrue(all(b == (a + 1) % len(PAL) for a, b in hits))

    def test_off_keeps_the_colour(self):
        layer = _layer(color="off")
        hits, _ = _run(layer, 40)
        self.assertGreater(len(hits), 4)
        self.assertEqual(len({b for _, b in hits} | {a for a, _ in hits}), 1)

    def test_room_uses_the_palette_message_and_falls_back_to_cycle(self):
        layer = _layer(color="room")
        hits, _ = _run(layer, 40, room=ROOM)
        self.assertTrue(all(b == (a + 1) % len(ROOM) for a, b in hits))
        b = layer.bodies[0]
        self.assertLess(min(float(np.abs(b.col - r).max()) for r in ROOM), 0.05)   # one of the room's colours
        layer = _layer(color="room")
        hits, _ = _run(layer, 40, room=None)                                       # no palette: cycle
        self.assertTrue(hits and all(b == (a + 1) % len(PAL) for a, b in hits))
        self.assertIsNone(icons_mod.room_palette([(1, 0, 0)]))                     # one colour is no palette
        self.assertIsNone(icons_mod.room_palette(None))
        self.assertEqual(len(icons_mod.room_palette([(0.5, 0, 0), (0, 0.5, 0), (0.5, 0, 0)])), 2)

    def test_bad_values_are_ignored(self):
        layer = _layer(color="rainbow", corner="explode")
        self.assertEqual((layer.color_mode, layer.corner_effect), ("random", "flood"))


class CornerTest(unittest.TestCase):
    def _corner(self, effect):
        layer = _layer(corner=effect)
        layer.update(1 / 30, {}, None, 0.5, PAL, lambda *a: None)
        layer.aim("corner", lead=0.5)
        events = []
        for _ in range(30):
            layer.update(1 / 30, {}, None, 0.5, PAL, lambda *a: None)
            events += layer.events
        self.assertEqual(events.count("corner"), 1, effect)
        return layer

    def test_each_effect(self):
        zero = (0.0, 0.0, 0.0, 0.0)
        for effect in ("flood", "off"):
            shock, burst, _ = self._corner(effect).fx_uniforms()
            self.assertEqual((shock, burst), (zero, zero), effect)
        layer = self._corner("shockwave")
        shock, burst, _ = layer.fx_uniforms()
        self.assertEqual(shock[:2], (1280.0, 720.0))
        self.assertGreater(shock[3], 30.0)                         # a strong displacement, in px
        self.assertEqual(burst, zero)
        layer = self._corner("burst")
        shock, burst, col = layer.fx_uniforms()
        self.assertEqual(shock, zero)
        self.assertGreater(burst[3], 0.9)
        b = layer.bodies[0]
        np.testing.assert_allclose(col[:3], PAL[b.col_i])           # the colour the icon took
        for _ in range(int(30 * (icons_mod.BURST_SECONDS + 0.2))):
            layer.update(1 / 30, {}, None, 0.5, PAL, lambda *a: None)
        self.assertEqual(layer.fx_uniforms()[1], zero)              # and it ends

    def test_burst_is_a_slow_sweep_not_a_flash(self):
        """Any one place takes the colour once and gives it back once, each over a quarter of a
        second or more: far inside three changes a second."""
        layer = self._corner("burst")
        probe = np.array([400.0, 300.0])
        trace = []
        for _ in range(int(30 * icons_mod.BURST_SECONDS) + 10):
            layer.update(1 / 30, {}, None, 0.5, PAL, lambda *a: None)
            _, (cx, cy, front, amount), col = layer.fx_uniforms()
            r = float(np.hypot(*(probe - (cx, cy))))
            x = min(max((front + col[3] - r) / (2 * col[3]), 0.0), 1.0)
            trace.append(amount * x * x * (3 - 2 * x))
        trace = np.array(trace)
        self.assertGreater(trace.max(), 0.9)
        self.assertLess(float(np.abs(np.diff(trace)).max()), 0.2)   # no step from one frame to the next
        turns = np.sign(np.diff(trace)[np.abs(np.diff(trace)) > 1e-4])
        self.assertLessEqual(int((np.diff(turns) != 0).sum()), 1)   # up once, down once

    def test_corner_test_button(self):
        for seed in range(6):
            layer = icons_mod.IconLayer(icons_mod.IconLibrary(_Book(), user_dir="/nonexistent"), 1920, 1080,
                                        seed=seed)
            for _ in range(30 * (1 + seed)):
                layer.update(1 / 30, {}, None, 0.5, PAL, lambda *a: None)
            before = layer.bodies[0].p.copy()
            secs = layer.corner_test()
            self.assertLessEqual(secs, 3.0)
            np.testing.assert_allclose(layer.bodies[0].p, before)   # steered from where it is: no jump
            events, frames = [], 0
            while "corner" not in events and frames < 30 * 5:
                p0 = layer.bodies[0].p.copy()
                layer.update(1 / 30, {}, None, 0.5, PAL, lambda *a: None)
                events += layer.events
                frames += 1
                self.assertLess(float(np.linalg.norm(layer.bodies[0].p - p0)), 1920 * 0.02)   # hurried, not thrown
            self.assertIn("corner", events, seed)
            self.assertLessEqual(frames / 30, 3.2, seed)
            b = layer.bodies[0]
            self.assertGreater(min(abs(b.d[0]), abs(b.d[1])), 0.35)   # leaves on a diagonal
            for _ in range(60):
                layer.update(1 / 30, {}, None, 0.5, PAL, lambda *a: None)
            self.assertLess(b.rush, 5.0)                               # and back to its own speed

    def test_corner_test_before_the_icon_exists(self):
        layer = _layer()
        layer.corner_test()                                           # nothing on screen yet
        _, events = _run(layer, 3.4)
        self.assertEqual(events.count("corner"), 1)


if __name__ == "__main__":
    unittest.main()
