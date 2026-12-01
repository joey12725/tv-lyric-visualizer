"""The four-colour gradient map, and one frame of it through the composite.

map_pixel is the CPU copy of the user-colour branch of grade() in vizengine/composite.py.
"""

import unittest

import numpy as np

from vizengine.stage import icons as _icons          # load the stage package before composite
from vizengine import presets
from vizengine.composite import FRAG, GENTLE_TRANSITIONS, FLASH_MAX_PER_S, FlashGuard

del _icons

NEON = ["#0d0221", "#ff00a0", "#00f0ff", "#f9f871"]
WARM = ["#2b1a0e", "#8c3b1e", "#e07a3a", "#ffd9a0"]


def _luma(c):
    c = np.asarray(c, float)
    return float(0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2])


def _finish(col, brightness=0.5):
    """Contrast 1, saturation 1, then the shader's brightness and shoulder."""
    col = np.asarray(col, float).copy()
    col = np.maximum(col, 0.0)
    col = col * presets.brightness_gain(brightness)
    hi = np.maximum(col - 0.82, 0.0)
    return np.minimum(col, 0.82) + 0.18 * (1.0 - np.exp(-hi / 0.18))


class RampTest(unittest.TestCase):
    def test_the_shader_uses_the_same_formula(self):
        self.assertIn("pow(clamp(l, 0.0, 1.0), 0.85)", FRAG)
        self.assertIn("mix(pl, min(l, 1.4), 0.55)", FRAG)
        self.assertIn("mix(0.4, 1.0, clamp(brt * 2.0, 0.0, 1.0))", FRAG)
        self.assertIn("mix(bgain, 1.3, clamp(brt * 2.0 - 1.0, 0.0, 1.0))", FRAG)

    def test_luma_rises(self):
        for colors in (NEON, WARM, ["#c04040"], ["#102040", "#e8c070"],
                       ["#1a1030", "#8040a0", "#f0d080"], ["#ffffff", "#000000", "#808080"]):
            ramp = presets.palette_ramp(colors)
            self.assertEqual(ramp.shape, (6, 3), colors)
            lumas = [_luma(s) for s in ramp]
            for a, b in zip(lumas, lumas[1:]):
                self.assertGreater(b, a + 1e-4, colors)

    def test_one_colour_is_a_monochrome_ramp(self):
        ramp = presets.palette_ramp(["#c04040"])
        self.assertLess(_luma(ramp[0]), 0.08)
        self.assertGreater(_luma(ramp[-1]), 0.9)
        # the colour itself sits in the middle, not washed out to white
        red = presets._as_rgb("#c04040")
        self.assertLess(float(np.abs(ramp[2] - red).max()), 1e-6)

    def test_two_and_three_colours_are_kept(self):
        for colors in (["#102040", "#e8c070"], ["#1a1030", "#8040a0", "#f0d080"]):
            ramp = presets.palette_ramp(colors)
            for c in colors:
                rgb = presets._as_rgb(c)
                self.assertLess(min(float(np.abs(stop - rgb).max()) for stop in ramp), 1e-6, c)

    def test_four_colours_are_the_interior_stops(self):
        for colors in (NEON, WARM, ["#111111", "#555555", "#aaaaaa", "#f5f5f5"]):
            ramp = presets.palette_ramp(colors)
            ordered = sorted((presets._as_rgb(c) for c in colors), key=_luma)
            for stop, rgb in zip(ramp[1:5], ordered):
                self.assertLess(float(np.abs(stop - rgb).max()), 1e-6)

    def test_unsorted_input_is_sorted_and_stable(self):
        a = presets.palette_ramp(list(reversed(NEON)))
        b = presets.palette_ramp(NEON)
        np.testing.assert_allclose(a, b)
        self.assertIsNone(presets.palette_ramp([]))
        self.assertIsNone(presets.palette_ramp(["nope", 3]))

    def test_strength_zero_is_identity(self):
        ramp = presets.palette_ramp(NEON)
        px = np.array([0.2, 0.55, 0.1])
        np.testing.assert_allclose(presets.map_pixel(px, ramp, 0.0, 0.0), px)
        np.testing.assert_allclose(presets.map_pixel(px, ramp, 0.0, 1.0), px)
        np.testing.assert_allclose(presets.map_pixel(px, None, 1.0, 0.0), px)

    def test_a_grey_ramp_shows_every_colour(self):
        ramp = presets.palette_ramp(NEON)
        outs = []
        for t in (0.2, 0.4, 0.6, 0.8):
            L = t ** (1.0 / 0.85)
            outs.append(presets.map_pixel([L, L, L], ramp, 1.0, 0.0))
        # dark purple, hot pink, cyan, yellow: not one tint
        self.assertGreater(outs[0][2], outs[0][0])          # blue-violet
        self.assertGreater(outs[1][0], outs[1][1] + 0.4)    # pink
        self.assertGreater(outs[2][1], outs[2][0] + 0.4)    # cyan
        self.assertGreater(outs[3][0], outs[3][2] + 0.3)    # yellow
        self.assertGreater(outs[3][1], outs[3][2] + 0.3)
        # and a flat red, mapped across its own dark-to-light range, is not all one hue either
        reds = [presets.map_pixel([L, L * 0.15, L * 0.1], ramp, 1.0, 0.0)
                for L in (0.08, 0.25, 0.55, 0.9)]
        hues = [np.argmax(c) for c in reds]
        self.assertGreater(len(set(int(h) for h in hues)), 1)

    def test_hue_keep_restores_the_pixels_hue(self):
        ramp = presets.palette_ramp(NEON)
        px = np.array([0.7, 0.05, 0.05])
        kept = presets.map_pixel(px, ramp, 1.0, 1.0)
        full = presets.map_pixel(px, ramp, 1.0, 0.0)
        # hue_keep 1 is the pixel's own hue; hue_keep 0 has left it
        self.assertGreater(kept[0] - kept[1], full[0] - full[1])

    def test_the_same_pixel_twice_does_not_move(self):
        ramp = presets.palette_ramp(WARM)
        a = presets.map_pixel([0.4, 0.4, 0.4], ramp, 0.8, 0.2)
        b = presets.map_pixel([0.4, 0.4, 0.4], ramp, 0.8, 0.2)
        np.testing.assert_array_equal(a, b)


def _run_guard(frames, gentle):
    g = FlashGuard(shape=(3, 4))
    g.gentle = gentle
    shown, prev = [], None
    for cells in frames:
        cells = np.asarray(cells, np.float64).ravel()
        a = g.step(cells, 1.0 / 30.0).ravel()
        out = cells if prev is None else cells + (prev - cells) * a
        shown.append(out)
        prev = out
    return g, np.asarray(shown)


class GentleLimiterTest(unittest.TestCase):
    def test_gentle_holds_a_strobe_and_lets_a_slower_flash_through(self):
        # 12 transitions a second is the strobe line (see GENTLE_TRANSITIONS).
        self.assertEqual(GENTLE_TRANSITIONS, 12)
        strobe = [np.full(12, 0.75 if i % 2 else 0.05) for i in range(180)]
        g, shown = _run_guard(strobe, True)
        self.assertGreater(g.limited_frames, 100)
        self.assertLess(float(np.abs(np.diff(shown.mean(1)[120:])).max()), 0.05)
        # a toggle every four frames is 7.5 transitions a second: calm trims it, gentle does not
        slow = [np.full(12, 0.75 if (i // 4) % 2 == 0 else 0.05) for i in range(180)]
        gentle, gshown = _run_guard(slow, True)
        calm, _cshown = _run_guard(slow, False)
        self.assertEqual(gentle.limited_frames, 0)
        np.testing.assert_allclose(gshown, slow)
        self.assertGreater(calm.limited_frames, 0)
        # calm still caps a real strobe at three flashes a second
        cg, cshown = _run_guard(strobe, False)
        self.assertGreater(cg.limited_frames, 100)
        self.assertLessEqual(_flashes(cshown.mean(1)), FLASH_MAX_PER_S)


def _flashes(y, fps=30.0, swing=0.10, dark=0.80):
    turns, direction = [], 0
    lo = hi = ext = float(y[0])
    for i, v in enumerate(y):
        v = float(v)
        if direction == 0:
            lo, hi = min(lo, v), max(hi, v)
            if v - lo >= swing and lo < dark:
                direction, ext = 1, v
                turns.append(i)
            elif hi - v >= swing and v < dark:
                direction, ext = -1, v
                turns.append(i)
        elif (v - ext) * direction > 0:
            ext = v
        elif abs(v - ext) >= swing and min(v, ext) < dark:
            direction, ext = -direction, v
            turns.append(i)
    span = int(round(fps))
    return max((sum(1 for u in turns[i:] if u <= t + span) for i, t in enumerate(turns)), default=0) // 2


class GradientFrameTest(unittest.TestCase):
    """One frame of a flat grey gradient through the real composite, palette on."""

    def setUp(self):
        try:
            from vizengine import gl as G
            from vizengine.stage import Stage
            from vizengine import FONTS_DIR
            self.ctx = G.create_context()
        except Exception as exc:
            self.skipTest("no GL context: %r" % (exc,))
        if not FONTS_DIR.is_dir():
            self.ctx.release()
            self.skipTest("fonts missing: run scripts/setup.sh")
        self.Stage = Stage
        self.FONTS_DIR = FONTS_DIR

    def tearDown(self):
        ctx = getattr(self, "ctx", None)
        if ctx is not None:
            ctx.release()

    def test_settings_drive_look_overlay_limiter_and_colours(self):
        stage = self.Stage(self.ctx, 320, 180, str(self.FONTS_DIR))
        got = stage.apply_settings({
            "preset": "glasswork", "overlay": "icon",
            "colors": NEON, "brightness": 0.2,
        })
        self.assertEqual(got["preset"], "glasswork")
        self.assertEqual(stage.look["id"], "glasswork")
        self.assertEqual(stage.overlay, "icons")          # "icon" -> the stage's icons
        self.assertTrue(stage.comp.gentle)
        self.assertTrue(stage.comp.calm)
        self.assertEqual(stage.comp.limiter_stats()["level"], "gentle")
        self.assertAlmostEqual(stage.brightness, 0.2)
        self.assertEqual(len(stage.user_palette), 4)
        room = stage._room_palette()
        self.assertIsNotNone(room)
        self.assertGreaterEqual(len(room), 2)
        # a preset that asks for calm, and an overlay the preset declines
        stage.apply_settings({"preset": "drift", "overlay": "lyrics", "colors": []})
        self.assertEqual(stage.look["id"], "drift")
        self.assertEqual(stage.overlay, "lyrics")         # drift shows lyrics since 2026-11-30
        self.assertFalse(stage.comp.gentle)
        self.assertTrue(stage.comp.calm)
        self.assertEqual(stage.comp.limiter_stats()["level"], "calm")
        self.assertIsNone(stage.user_palette)
        # calm message overrides, the next settings message clears the override
        stage.set_calm(False)
        self.assertEqual(stage.comp.limiter_stats()["level"], "off")
        stage.apply_settings({"preset": "low-lamp"})
        self.assertEqual(stage.comp.limiter_stats()["level"], "calm")
        # auto follows the look it picked
        stage.apply_settings({"preset": "auto", "colors": NEON})
        self.assertTrue(stage.auto)
        active = presets.preset_for_look(stage.look["id"])
        self.assertEqual(stage.comp.limiter_stats()["level"], active["limiter"])
        self.assertAlmostEqual(stage.palette_strength, active["palette"]["strength"])

    def test_a_grey_gradient_comes_out_in_the_palette(self):
        w, h = 320, 180
        stage = self.Stage(self.ctx, w, h, str(self.FONTS_DIR))
        stage.apply_settings({"preset": "tidewater", "overlay": "none", "colors": NEON, "brightness": 0.5})
        stage.set_calm(False)                             # the colour check is the grade, not the limiter
        stage.prepare(1.0, 1.0 / 30.0, {})
        stage.grade_cur["contrast"] = 1.0
        stage.grade_cur["sat"] = 1.0
        ramp = presets.palette_ramp(NEON)
        # one flat grey per interior stop, so the sample is that stop and not a blend of two
        bands = []
        px = np.zeros((h, w, 4), np.uint8)
        band = w // 4
        for i, t in enumerate((0.2, 0.4, 0.6, 0.8)):
            L = t ** (1.0 / 0.85)
            b = int(round(np.clip(L, 0, 1) * 255))
            px[:, i * band:(i + 1) * band, :3] = b
            px[:, i * band:(i + 1) * band, 3] = 255
            bands.append(b / 255.0)
        px[..., 3] = 255
        tex = self.ctx.texture((w, h), 4, data=px.tobytes())
        tex.filter = (self.ctx.NEAREST, self.ctx.NEAREST)
        out = self.ctx.texture((w, h), 4)
        fbo = self.ctx.framebuffer(color_attachments=[out])
        stage.composite(fbo, tex, None, 1.0, 1.0 / 30.0, {})
        got = np.frombuffer(fbo.read(components=3), np.uint8).reshape(h, w, 3).astype(np.float64) / 255.0
        for i, L in enumerate(bands):
            x0 = i * band + band // 4
            x1 = x0 + band // 2
            patch = got[h // 2 - 8:h // 2 + 8, x0:x1].mean(axis=(0, 1))
            expect = _finish(presets.map_pixel([L, L, L], ramp, stage.strength_cur, stage.hue_keep_cur))
            np.testing.assert_allclose(patch, expect, atol=0.04, err_msg="band %d" % i)
        # the four bands are not the same hue
        means = [got[:, i * band:(i + 1) * band].mean(axis=(0, 1)) for i in range(4)]
        self.assertGreater(means[1][0], means[1][1] + 0.3)     # pink
        self.assertGreater(means[2][1], means[2][0] + 0.3)     # cyan
        # brightness 0 is about 0.4x on a stop the shoulder does not touch
        stage.brightness_cur = 0.0
        stage.composite(fbo, tex, None, 1.0, 1.0 / 30.0, {})
        dim = np.frombuffer(fbo.read(components=3), np.uint8).reshape(h, w, 3).astype(np.float64) / 255.0
        bright = float(got[:, :band].mean())
        dark = float(dim[:, :band].mean())
        self.assertGreater(bright, 0.02)
        self.assertAlmostEqual(dark / bright, 0.4, delta=0.08)


if __name__ == "__main__":
    unittest.main()
