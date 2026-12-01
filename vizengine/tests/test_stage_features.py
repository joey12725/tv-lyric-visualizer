"""Tests for the bouncing icons, the flash limiter, the glyph atlas overflow and aside brackets.

All text here is made up for the test (generated from code point ranges or invented words).

    .venv/bin/python -m pytest vizengine/tests

The stage tests need a headless GL context and the fonts from scripts/setup.sh; they are skipped
when either is missing.
"""

import math
import unittest

import numpy as np

from vizengine import FONTS_DIR
from vizengine.stage import icons as icons_mod          # (imports the stage package first)
from vizengine.composite import FLASH_MAX_PER_S, FlashGuard
from vizengine.stage.fonts import Glyph
from vizengine.stage.planner import build_plan


# --------------------------------------------------------------------------- flash limiter
def _flashes(y, fps=30.0, swing=0.10, dark=0.80):
    """Independent of the limiter's own bookkeeping. Transitions are found from the extremes of
    the series: a change of at least ``swing`` against the last one, the darker state below
    ``dark``. Two make a flash; returns the most whole flashes inside any one second."""
    turns, direction = [], 0
    lo = hi = ext = y[0]
    for i, v in enumerate(y):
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


def _run_guard(frames, dt=1 / 30, shape=(3, 4)):
    """Feed a sequence of per-cell candidate frames (relative luminance); return the guard and
    the values shown per frame."""
    g = FlashGuard(shape=shape)
    shown = []
    prev = None
    for cells in frames:
        cells = np.asarray(cells, np.float64).ravel()
        a = g.step(cells, dt).ravel()
        out = cells if prev is None else cells + (prev - cells) * a
        shown.append(out)
        prev = out
    return g, np.array(shown)


class FlashGuardTest(unittest.TestCase):
    def test_full_screen_strobe_is_held_to_the_limit(self):
        # 15 Hz full-screen strobe: bright and dark frames alternate for six seconds
        frames = [np.full(12, 0.7 if i % 2 else 0.1) for i in range(180)]
        self.assertGreater(_flashes([f.mean() for f in frames]), 12)
        g, shown = _run_guard(frames)
        mean = shown.mean(axis=1)
        self.assertLessEqual(_flashes(mean), FLASH_MAX_PER_S)
        self.assertLess(np.abs(np.diff(mean[90:])).max(), 0.03)     # settled: no visible flicker left
        self.assertGreater(g.limited_frames, 100)

    def test_split_screen_alternation_is_limited_too(self):
        # left and right halves swap every frame: the whole-picture mean never moves
        frames = []
        for i in range(150):
            f = np.zeros((3, 4))
            f[:, :2], f[:, 2:] = (0.75, 0.1) if i % 2 else (0.1, 0.75)
            frames.append(f.ravel())
        _g, shown = _run_guard(frames)
        self.assertLessEqual(max(_flashes(shown[:, j]) for j in range(12)), FLASH_MAX_PER_S)
        self.assertLess(np.abs(np.diff(shown[90:, 0])).max(), 0.05)

    def test_calm_content_is_untouched(self):
        rng = np.random.default_rng(1)
        base = rng.uniform(0.1, 0.6, 12)
        g = FlashGuard(shape=(3, 4))
        for i in range(300):
            t = i / 30
            # slow drift, a 2 Hz beat pulse that jumps up and decays (one flash a beat), fine grain
            cells = base + 0.1 * math.sin(t * 0.7) + 0.2 * math.exp(-((t * 2) % 1.0) * 5) + rng.normal(0, 0.004, 12)
            a = g.step(np.clip(cells, 0, 1), 1 / 30)
            self.assertEqual(float(a.max()), 0.0, f"frame {i}")
        self.assertEqual(g.limited_frames, 0)

    def test_three_flashes_a_second_pass_whatever_their_size(self):
        t = np.arange(300) / 30.0
        square = 0.45 + 0.4 * np.where((np.arange(300) // 5) % 2 == 0, 1.0, -1.0)      # 3 Hz, full depth
        pulses = 0.1 + 0.8 * np.exp(-((t * 3.0) % 1.0) * 4.0)                           # 180 beats a minute
        for name, sig in (("square", square), ("pulses", pulses)):
            self.assertEqual(_flashes(sig), 3, name)
            g, shown = _run_guard(np.repeat(sig[:, None], 12, axis=1))
            self.assertEqual(g.limited_frames, 0, name)
            np.testing.assert_array_equal(shown[:, 0], sig, err_msg=name)

    def test_only_the_excess_is_taken_off(self):
        # four pulses a second over the whole picture: three of the four still show at full depth
        t = np.arange(300) / 30.0
        sig = 0.1 + 0.6 * np.exp(-((t * 4.0) % 1.0) * 5.0)
        self.assertEqual(_flashes(sig), 4)
        g, shown = _run_guard(np.repeat(sig[:, None], 12, axis=1))
        out = shown[:, 0]
        self.assertLessEqual(_flashes(out), FLASH_MAX_PER_S)
        full = sum(1 for i in range(1, 299) if out[i] > 0.6 and out[i] >= out[i - 1] and out[i] > out[i + 1])
        self.assertGreaterEqual(full, 0.7 * 3 * 10 - 3)         # near three a second, not smoothed away
        self.assertLess(g.limited_frames, 200)

    def test_single_flash_and_hard_cut_pass(self):
        frames = [np.full(12, 0.2)] * 30 + [np.full(12, 0.9)] * 2 + [np.full(12, 0.2)] * 30 + [np.full(12, 0.7)] * 30
        g, shown = _run_guard(frames)
        self.assertEqual(g.limited_frames, 0)
        np.testing.assert_allclose(shown, np.array(frames))

    def test_a_small_flashing_area_is_left_alone(self):
        # 16 x 9 cells; 20 of the 144 (14 % of the picture, under a quarter) strobe at full depth
        frames = []
        for i in range(120):
            f = np.full((9, 16), 0.3)
            f[2:6, 3:8] = 0.8 if i % 2 else 0.05
            frames.append(f)
        g, _shown = _run_guard(frames, shape=(9, 16))
        self.assertEqual(g.limited_frames, 0)

    def test_a_flashing_third_does_not_hold_the_rest_of_the_picture(self):
        g = FlashGuard()
        held_elsewhere, held_there = 0.0, 0.0
        for i in range(120):
            f = np.full((9, 16), 0.3) + 0.01 * math.sin(i * 0.2)   # the rest drifts gently
            f[:, :6] = 0.8 if i % 2 else 0.05                       # 37 % of the picture strobing
            a = g.step(f, 1 / 30)
            held_elsewhere = max(held_elsewhere, float(a[:, 6:].max()))
            if i > 60:
                held_there = max(held_there, float(a[:, :6].min()))
        self.assertGreater(g.limited_frames, 60)
        self.assertGreater(held_there, 0.8)
        self.assertEqual(held_elsewhere, 0.0)

    def test_a_dark_flicker_under_a_tenth_of_full_luminance_is_not_a_flash(self):
        # black against 30 % grey as coded is 0.07 of relative luminance: below the rule's 10 %
        frames = [np.full(12, 0.073 if i % 2 else 0.0) for i in range(120)]
        g, _shown = _run_guard(frames)
        self.assertEqual(g.limited_frames, 0)

    def test_bright_states_above_the_dark_limit_do_not_count(self):
        frames = [np.full(12, 0.97 if i % 2 else 0.84) for i in range(120)]     # both states brighter than 0.80
        g, _shown = _run_guard(frames)
        self.assertEqual(g.limited_frames, 0)

    def test_saturated_red_flashes_are_limited_at_equal_luminance(self):
        g = FlashGuard(shape=(3, 4))
        prev, out = None, []
        for i in range(150):
            red = np.full(12, 0.9 if i % 2 else 0.0)
            a = g.step(np.full(12, 0.21), 1 / 30, red).ravel()
            prev = red if prev is None else red + (prev - red) * a
            out.append(float(prev.mean()))
        self.assertLessEqual(_flashes(out, swing=20 / 320, dark=9.0), FLASH_MAX_PER_S)
        self.assertGreater(g.limited_frames, 100)


# --------------------------------------------------------------------------- icons
class _FakeBook:
    generation = 0

    def store_bitmap(self, arr, left=0.0, top=0.0):
        h, w = arr.shape
        return Glyph(1, 1, w, h, 0, 0, 1, 1)


PAL = [np.array(c, float) for c in ((1, 0, 0), (0, 1, 0), (0, 0, 1), (1, 1, 0))]


def _layer(count=1, w=1280, h=720):
    layer = icons_mod.IconLayer(icons_mod.IconLibrary(_FakeBook(), user_dir="/nonexistent"), w, h)
    layer.configure("badge", count, 0.5)
    return layer


class IconsTest(unittest.TestCase):
    def test_builtin_shapes(self):
        ids = [b[0] for b in icons_mod.BUILTINS]
        self.assertGreaterEqual(len(ids), 5)
        for _id, _name, fn in icons_mod.BUILTINS:
            mask, hw, hh = icons_mod._builtin_mask(fn)
            sdf = icons_mod.mask_to_sdf(mask)
            self.assertEqual(sdf.shape, (icons_mod.BITMAP, icons_mod.BITMAP))
            self.assertEqual(int(sdf[0, 0]), 0)                       # far outside
            self.assertGreater(int(sdf.max()), 140)                   # inside is above the 128 outline
            self.assertAlmostEqual(max(hw, hh), 0.5, places=2)
            inside = (sdf > 127).mean() * icons_mod.QUAD_EM ** 2      # area in em^2
            self.assertTrue(0.12 < inside < 0.85, _id)

    def test_bounces_stay_inside_change_colour_and_ripple(self):
        layer = _layer()
        feats = {}                                    # no score, no beats, no audio features at all
        seen_cols = set()
        for _ in range(30 * 60):
            layer.update(1 / 30, feats, None, 0.5, PAL, lambda *a: None)
            b = layer.bodies[0]
            hw, hh = layer._half()
            self.assertTrue(hw - 1e-6 <= b.p[0] <= 1280 - hw + 1e-6 and hh - 1e-6 <= b.p[1] <= 720 - hh + 1e-6)
            self.assertAlmostEqual(float(np.linalg.norm(b.d)), 1.0, places=6)
            if "wall" in layer.events:
                seen_cols.add(b.col_i)
                self.assertTrue(layer.ripples and layer.ripple_uniforms()[:, 3].max() >= 0.0)
        self.assertGreater(layer.wall_hits, 8)
        self.assertGreater(len(seen_cols), 1)
        self.assertLess(layer.speed.x / 30, 10.0 * 720 / 1080 * 1.6)     # px per frame stays modest

    def test_colour_changes_on_every_wall_hit(self):
        layer = _layer()
        last = None
        for _ in range(30 * 40):
            before = layer.bodies[0].col_i if layer.bodies else None
            layer.update(1 / 30, {}, None, 0.5, PAL, lambda *a: None)
            if layer.events.count("wall") == 1 and before is not None:
                self.assertNotEqual(layer.bodies[0].col_i, before)
                last = layer.bodies[0].col_i
        self.assertIsNotNone(last)

    def test_corner_hit_is_the_big_event(self):
        layer = _layer()
        layer.update(1 / 30, {}, None, 0.5, PAL, lambda *a: None)
        layer.aim("corner", lead=1.0)
        self.assertIsNotNone(layer.corner_soon())
        events = []
        for _ in range(60):
            layer.update(1 / 30, {}, None, 0.5, PAL, lambda *a: None)
            events += layer.events
        self.assertEqual(events.count("corner"), 1)
        self.assertEqual(layer.corner_hits, 1)
        np.testing.assert_allclose(layer.flood_c, (1280, 720))

    def test_corner_hits_are_rare(self):
        layer = _layer()
        for _ in range(30 * 600):                     # ten minutes
            layer.update(1 / 30, {}, None, 0.5, PAL, lambda *a: None)
        self.assertGreater(layer.wall_hits, 100)
        self.assertLess(layer.corner_hits, layer.wall_hits * 0.08)

    def test_several_icons_bounce_off_each_other(self):
        layer = _layer(count=5)
        bumps = 0
        for _ in range(30 * 120):
            layer.update(1 / 30, {"has_beats": True, "beat_phase": 0.0, "has_audio": True}, 0.5, 0.5, PAL,
                         lambda *a: None)
            bumps += layer.events.count("bump")
            hw, hh = layer._half()
            rad = 0.5 * (hw + hh)
            for i, a in enumerate(layer.bodies):
                for c in layer.bodies[i + 1:]:
                    self.assertGreater(float(np.linalg.norm(a.p - c.p)), 1.5 * rad)
        self.assertEqual(len(layer.bodies), 5)
        self.assertGreater(bumps, 0)
        rows = layer.instances({"style": "ink"}, {"liquid": 0.5, "bleed": 0.5}, 32)
        self.assertEqual(rows.shape, (5, 32))

    def test_onsets_squash_without_a_beat_grid(self):
        layer = _layer()
        layer.update(1 / 30, {"has_audio": True, "onset": 0.0}, None, 0.5, PAL, lambda *a: None)
        layer.bodies[0].p[:] = (640, 360)
        layer.update(1 / 30, {"has_audio": True, "onset": 0.9}, None, 0.5, PAL, lambda *a: None)
        layer.update(1 / 30, {"has_audio": True, "onset": 0.9}, None, 0.5, PAL, lambda *a: None)
        sx, sy = layer.bodies[0].sq.x
        self.assertGreater(sx, 1.0)
        self.assertLess(sy, 1.0)

    def test_tempo_sets_the_speed(self):
        slow, fast = _layer(), _layer()
        for _ in range(300):
            slow.update(1 / 30, {"has_beats": True, "has_audio": True}, 1.0, 0.5, PAL, lambda *a: None)   # 60 bpm
            fast.update(1 / 30, {"has_beats": True, "has_audio": True}, 0.4, 0.5, PAL, lambda *a: None)   # 150 bpm
        self.assertGreater(fast.speed.x, slow.speed.x * 1.4)


# --------------------------------------------------------------------------- planner: asides
def _score(lines):
    return {"track": {"id": "t"}, "tier": "word", "bpm": 120, "lines": lines}


class AsideTest(unittest.TestCase):
    def test_short_aside_is_one_phrase(self):
        words = [{"w": w, "t": 10 + 0.4 * i, "e": 10.3 + 0.4 * i} for i, w in
                 enumerate(["(zib", "zab", "zob", "zub", "zeb)"])]
        plan = build_plan(_score([{"t": 10, "e": 12.3, "role": "bg", "words": words}]), max_words=3)
        bg = [p for p in plan.phrases if p.role == "bg"]
        self.assertEqual(len(bg), 1)
        self.assertTrue(bg[0].words[0].text.startswith("(") and bg[0].words[-1].text.endswith(")"))

    def test_long_aside_keeps_brackets_balanced_in_each_part(self):
        names = ["(wa"] + [f"w{i}" for i in range(10)] + ["wz)"]
        words = [{"w": w, "t": 10 + 0.4 * i, "e": 10.3 + 0.4 * i} for i, w in enumerate(names)]
        plan = build_plan(_score([{"t": 10, "e": 15, "role": "bg", "words": words}]), max_words=4)
        bg = [p for p in plan.phrases if p.role == "bg"]
        self.assertGreater(len(bg), 1)
        for p in bg:
            text = " ".join(w.text for w in p.words)
            self.assertEqual(text.count("("), text.count(")"), text)
            self.assertTrue(text.startswith("(") and text.endswith(")"), text)


# --------------------------------------------------------------------------- stage (GL)
def _long_mixed_score():
    """A long made-up run: invented Latin syllables and consecutive CJK code points."""
    syll = ["ka", "lo", "mi", "ren", "tu", "vash", "ondo", "pel", "quix", "zar", "eth", "ibo"]
    lines = []
    cjk = 0x4E00
    t = 1.0
    for li in range(60):
        words = []
        for wi in range(5):
            if (li + wi) % 2:
                text = "".join(chr(cjk + k) for k in range(3))
                cjk += 3
            else:
                text = (syll[(li * 5 + wi) % 12] + syll[(li + wi * 7) % 12]).capitalize() + "ÀÉÎÕÜçñßøł"[(li + wi) % 10]
            words.append({"w": text, "t": round(t, 3), "e": round(t + 0.3, 3), "conf": 0.95})
            t += 0.36
        lines.append({"t": words[0]["t"], "e": words[-1]["e"], "role": "lead", "words": words})
        t += 0.2
    return {"track": {"id": "atlas-test", "duration": t + 2}, "tier": "word", "bpm": 110, "lines": lines}, t


class StageTest(unittest.TestCase):
    def setUp(self):
        try:
            from vizengine import gl as G
            from vizengine.stage import Stage
            self.ctx = G.create_context()
        except Exception as exc:
            self.skipTest(f"no GL context: {exc!r}")
        if not FONTS_DIR.is_dir():
            self.ctx.release()
            self.skipTest("fonts missing: run scripts/setup.sh")
        self.Stage = Stage

    def tearDown(self):
        self.ctx.release()

    def _atlas_matches(self, stage):
        """Every glyph of every phrase on screen points at the rectangle the atlas holds now."""
        from vizengine.stage.fonts import ATLAS_SIZE
        n = 0
        for inst in stage.insts:
            for j, lg in enumerate(inst._lglyphs):
                g = stage.book._glyphs.get((lg.face.key, lg.gid))
                self.assertIsNotNone(g, "a glyph on screen is not in the atlas")
                want = (g.u / ATLAS_SIZE, g.v / ATLAS_SIZE, (g.u + g.w) / ATLAS_SIZE, (g.v + g.h) / ATLAS_SIZE)
                np.testing.assert_allclose(inst.guv[j], want, rtol=0, atol=1e-6)
                n += 1
        return n

    def test_atlas_overflow_relayouts_live_phrases(self):
        stage = self.Stage(self.ctx, 640, 360, str(FONTS_DIR))
        stage.book.atlas_size = 1200                 # room for under a hundred glyphs: overflows soon
        score, end = _long_mixed_score()
        stage.set_look("marquee", snap=True)
        stage.set_score(score)
        dt = 1 / 30
        t, checked, shown = 0.5, 0, 0
        while t < min(end, 60.0):
            stage.prepare(t, dt, {})
            checked += self._atlas_matches(stage)
            shown = max(shown, int(stage.field.n_inst))
            self.assertEqual(stage._atlas_gen, stage.book.generation)
            t += dt
        self.assertGreater(stage.book.wipes, 3, "the test did not overflow the atlas")
        self.assertGreater(checked, 1000)
        self.assertGreater(shown, 5)
        # a wipe costs an upload, not a raster: the CPU copies are kept
        self.assertGreater(len(stage.book._bitmaps), 50)

    def test_overlay_modes_and_old_lyrics_switch(self):
        from vizengine import demo
        stage = self.Stage(self.ctx, 640, 360, str(FONTS_DIR))
        stage.set_score(demo.build_score())
        self.assertEqual(stage.overlay, "lyrics")
        stage.set_lyrics_enabled(False)
        self.assertEqual(stage.overlay, "off")
        stage.set_lyrics_enabled(True)
        self.assertEqual(stage.overlay, "lyrics")
        stage.set_overlay("icons", "star", 3, 0.8)
        self.assertFalse(stage.lyrics_enabled)
        stage.set_lyrics_enabled(False)              # the old "lyrics off" leaves icons alone
        self.assertEqual(stage.overlay, "icons")
        stage.set_overlay("nonsense", None, 99, 7)   # bad values are clamped or ignored
        self.assertEqual((stage.overlay, stage.icons.count, stage.icons.distort), ("icons", 6, 1.0))
        dt = 1 / 30
        for look in ("tidewater", "pressure-drop", "glasswork", "drift", "portal"):
            stage.set_look(look, snap=True)
            for i in range(20):
                stage.prepare(30.0 + i * dt, dt, {})     # no beats, no audio features
            self.assertEqual(int(stage.field.n_inst), 6, look)
            self.assertFalse([i for i in stage.insts if i.state == "live"], look)
            self.assertEqual(stage.status()["overlay"], "icons")
        self.assertTrue(stage.wants_b())             # portal look: icons are windows onto B
        stage.set_look("drift", snap=True)
        stage.prepare(31.0, dt, {})
        stage.icons.aim("corner", lead=0.2)
        for i in range(12):
            stage.prepare(31.1 + i * dt, dt, {})
        self.assertEqual(stage.icons.corner_hits, 1)
        self.assertTrue(stage.wants_b())             # the corner-hit flood shows visual B
        self.assertGreater(stage.flood.g, 0.5)
        names = [i["id"] for i in stage.icon_catalog()]
        self.assertTrue({"badge", "star", "heart", "note", "ghost"} <= set(names))
        stage.set_overlay("icons", "no-such-icon")   # falls back to the default shape
        stage.prepare(32.0, dt, {})
        self.assertEqual(int(stage.field.n_inst), 6)

    def test_limiter_runs_in_the_composite(self):
        stage = self.Stage(self.ctx, 640, 360, str(FONTS_DIR))
        ctx = self.ctx
        a = ctx.texture((640, 360), 4)
        out = ctx.texture((640, 360), 4)
        fbo = ctx.framebuffer(color_attachments=[out])
        bright, dark = bytes([230]) * (640 * 360 * 4), bytes([20]) * (640 * 360 * 4)

        def run(calm):
            stage.set_calm(calm)
            lum = []
            for i in range(90):
                a.write(bright if i % 2 else dark)       # 15 Hz full-screen strobe as "visual A"
                stage.prepare(40 + i / 30, 1 / 30, {})
                stage.composite(fbo, a, None, 40 + i / 30, 1 / 30, {})
                px = np.frombuffer(fbo.read(components=3), np.uint8) / 255.0
                lum.append(float(np.where(px <= 0.04045, px / 12.92, ((px + 0.055) / 1.055) ** 2.4).mean()))
            return _flashes(lum)

        stage.set_lyrics_enabled(False)
        before, after = run(False), run(True)
        self.assertGreater(before, 10)
        self.assertLessEqual(after, FLASH_MAX_PER_S)
        st = stage.status()["limiter"]
        self.assertTrue(st["calm"] and st["limited"] > 0.5)


if __name__ == "__main__":
    unittest.main()
