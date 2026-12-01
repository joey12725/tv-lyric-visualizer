"""Stroke, scan, grid, payoff font, wake/ripple floors, icon contrast, and the look fixes.

Lyric text here is invented. Nothing in this file is a real line from a song.

    .venv/bin/python -m pytest vizengine/tests/test_type_features.py
"""
import colorsys
import math
import unittest
from types import SimpleNamespace

import numpy as np

from vizengine import looks
from vizengine.stage.icons import contrast_index, family_anchor, icon_palette, pick_hit_color
from vizengine.stage.primitives import vivid_stroke_color
from vizengine.stage.planner import HERO_GAP_EM, Phrase, PWord, _clean_lines, layout_phrase
from vizengine.stage.primitives import DX, DY, PhraseInst, radial_dirs


def _line(words, t=10.0, e=20.0):
    return {"t": t, "e": e, "role": "lead", "text": " ".join(words)}


class LineSpreadTest(unittest.TestCase):
    def test_a_padded_line_finishes_and_leaves_the_gap_silent(self):
        words = "north river paper stone lantern".split()
        lines, _tier = _clean_lines({"tier": "line", "lines": [_line(words, 10.0, 20.0)]})
        ws = lines[0]["words"]
        self.assertEqual(len(ws), 5)
        # 10 s of line for 5 words is past the pad; the spread is compressed
        self.assertLess(ws[-1][2] - ws[0][1], 3.2)
        self.assertGreater(ws[-1][2], ws[0][1])
        self.assertAlmostEqual(ws[0][1], 10.0, places=3)
        # the line's own end stays, so the gap after the last word is silence
        self.assertGreater(lines[0]["e"] - ws[-1][2], 5.0)

    def test_a_short_line_still_uses_the_line(self):
        words = "north river paper".split()
        lines, _tier = _clean_lines({"tier": "line", "lines": [_line(words, 4.0, 6.0)]})
        ws = lines[0]["words"]
        # 2 s is under 0.45*3+0.8, so the words run across nearly the whole line
        self.assertGreater(ws[-1][2] - ws[0][1], 1.5)


class SweepClockTest(unittest.TestCase):
    def _clock(self):
        inst = PhraseInst.__new__(PhraseInst)
        inst.ph = SimpleNamespace(t0=0.0, t1=4.0)
        inst.line_mode = "sweep"
        inst.tv = None
        inst._onset_step = False
        return inst

    def test_the_voice_band_cannot_drag_the_clock_by_half_a_second(self):
        inst = self._clock()
        t = 0.0
        dt = 1 / 30
        while t <= 2.0 + 1e-9:
            inst._sweep_clock(t, dt, {"has_audio": True, "mid": 0.0, "onset": 0.0})
            last = t
            t += dt
        # quiet voice: behind the song clock, but only by the new clamp (0.18 s on a 4 s line)
        self.assertGreaterEqual(inst.tv, last - 0.18 - 1e-6)
        self.assertLessEqual(inst.tv, last + 0.12 + 1e-6)
        self.assertLess(inst.tv, last - 0.05)   # it did lag; the clamp is not a no-op

    def test_an_onset_steps_a_lagging_clock_forward_once(self):
        inst = self._clock()
        inst.tv = 1.30                         # a tenth behind the nominal 1.4, inside the clamp
        inst._sweep_clock(1.4, 1 / 30, {"has_audio": True, "mid": 0.2, "onset": 0.8})
        self.assertGreaterEqual(inst.tv, 1.40)
        held = inst.tv
        inst._sweep_clock(1.4 + 1 / 30, 1 / 30, {"has_audio": True, "mid": 0.2, "onset": 0.9})
        # the second frame of the same hit does not step again
        self.assertLess(inst.tv - held, 0.12)


class PayoffAndLooksTest(unittest.TestCase):
    def test_payoff_font_starts_at_the_looks_class(self):
        self.assertEqual(int(looks.get_look("marquee").get("payoff_cls", 2)), 3)
        self.assertEqual(int(looks.get_look("tidewater").get("payoff_cls", 2)), 2)

    def test_the_eight_fixes_are_on_the_looks(self):
        tw = looks.get_look("tidewater")
        self.assertAlmostEqual(tw["burn_melt"], 0.55)
        self.assertAlmostEqual(tw["ghost_drift"], 0.22)
        pd = looks.get_look("pressure-drop")
        self.assertAlmostEqual(pd["gloss"], 0.35)
        self.assertAlmostEqual(pd["burn_melt"], 0.85)
        rp = looks.get_look("rapids")
        self.assertAlmostEqual(rp["burn"], 0.35)
        self.assertAlmostEqual(rp["burn_melt"], 0.6)
        self.assertAlmostEqual(rp["ghost_curl"], 0.35)
        mq = looks.get_look("marquee")
        self.assertAlmostEqual(mq["base_size"], 0.12)
        self.assertAlmostEqual(mq["rim"], 0.06)
        self.assertEqual(mq["emphasis"]["theme"]["grad"], 0.0)
        self.assertEqual(mq["emphasis"]["title"]["grad"], 1.0)
        gw = looks.get_look("glasswork")
        self.assertAlmostEqual(gw["burn"], 0.18)
        self.assertAlmostEqual(gw["ghost_glow"], 0.08)
        ll = looks.get_look("low-lamp")
        self.assertEqual(ll["max_words"], 7)
        self.assertFalse(ll.get("ping_pong"))
        dr = looks.get_look("drift")
        self.assertTrue(dr["lyrics"])
        self.assertEqual(dr["style"], "ink")
        self.assertEqual(dr["anchor"], "fixed")
        self.assertAlmostEqual(dr["region"][1], 0.62)
        po = looks.get_look("portal")
        self.assertTrue(po["lyrics"])
        self.assertEqual(po["style"], "portal")
        self.assertEqual(po["max_words"], 2)
        self.assertAlmostEqual(po["b_remap"], 0.4)   # keeps more of the second picture's own tones: 0.85 crushed it to a flat disc
        self.assertEqual(po["fonts"]["main"][0], "unbounded")


class StrokeWidthTest(unittest.TestCase):
    def test_the_monoline_is_a_thin_constant_width(self):
        from vizengine.stage.stage import STROKE_EM, STROKE_MIN_PX, stroke_width_px
        self.assertGreaterEqual(STROKE_EM, 0.03)
        self.assertLessEqual(STROKE_EM, 0.04)
        self.assertEqual(STROKE_MIN_PX, 3.0)
        # a small em still holds 3 px at 1080p; a large em stays the em width, not a filled stem
        self.assertAlmostEqual(stroke_width_px(40, 1080), 3.0)
        self.assertAlmostEqual(stroke_width_px(200, 1080), STROKE_EM * 200)
        self.assertLess(stroke_width_px(200, 1080), 0.05 * 200)


class PortalClearTest(unittest.TestCase):
    def _stage(self):
        from vizengine.stage.stage import Stage
        s = Stage.__new__(Stage)
        s.W, s.H, s.wall = 1920, 1080, 1.7
        return s

    def _misses(self, rings, clear):
        from vizengine.stage.stage import _dist_to_rect
        x0, y0, x1, y1 = clear
        for cx, cy, inner, outer in rings:
            if inner > 1.0:
                for px, py in ((x0, y0), (x1, y0), (x0, y1), (x1, y1)):
                    self.assertLess(math.hypot(px - cx, py - cy), inner + 0.5)
            else:
                self.assertGreaterEqual(_dist_to_rect(cx, cy, x0, y0, x1, y1), outer - 1.0)

    def test_a_phrase_sits_in_the_hole_of_the_ring(self):
        rings, clear = self._stage()._portal_around([(760.0, 470.0, 400.0, 160.0)], 0.8, 0.6, 0.7)
        self.assertGreater(clear[2] - clear[0], 400.0)
        self.assertTrue(any(r[2] > 1.0 for r in rings))
        self._misses(rings, clear)

    def test_a_wide_line_gets_a_disc_beside_it(self):
        rings, clear = self._stage()._portal_around([(80.0, 430.0, 1760.0, 200.0)], 0.4, 0.2, 0.5)
        self.assertTrue(rings)
        self.assertTrue(all(inner < 1.0 for _cx, _cy, inner, _o in rings))
        self._misses(rings, clear)


class IconContrastTest(unittest.TestCase):
    def test_family_turns_stay_inside_a_fifth_of_the_wheel(self):
        pal = np.array([[0.05, 0.02, 0.01], [0.3, 0.1, 0.05], [0.7, 0.3, 0.1],
                        [0.95, 0.7, 0.4], [1.0, 0.95, 0.85]])
        for c in icon_palette(pal, seed=3):
            h = colorsys.rgb_to_hsv(*(min(max(float(x), 0), 1) for x in c))[0]
            # amber family: a turn of 0.22 may reach yellow-green, not magenta or blue
            self.assertLess(h, 0.45, h)
            self.assertGreaterEqual(h, 0.0)

    def test_a_user_palette_picks_the_colour_that_steps_off_the_picture(self):
        # picture is amber; red is the same family, blue is the step off
        palette = [np.array([0.9, 0.45, 0.1]), np.array([0.15, 0.35, 0.95]), np.array([0.85, 0.5, 0.15])]
        env = (0.55, colorsys.rgb_to_hsv(0.9, 0.45, 0.1)[0])
        i = contrast_index(palette, 0, env)
        self.assertEqual(i, 1)
        picked = palette[i]
        h = colorsys.rgb_to_hsv(*picked)[0]
        dh = min(abs(h - env[1]) % 1.0, 1.0 - abs(h - env[1]) % 1.0)
        self.assertGreater(dh, 1.0 / 6.0)

    def test_a_near_white_ramp_still_changes_to_a_saturated_family_colour(self):
        # wire-tunnel: the light stops are almost white, the one chromatic stop is blue
        pal = np.array([[0.008, 0.016, 0.039], [0.047, 0.094, 0.188], [0.239, 0.431, 0.659],
                        [0.835, 0.894, 1.0], [1.0, 1.0, 1.0]])
        cols = icon_palette(pal, seed=4)
        anchor = family_anchor(pal)
        self.assertGreater(anchor, 0.45)
        self.assertLess(anchor, 0.75)
        for i, c in enumerate(cols):
            h, s, v = colorsys.rgb_to_hsv(*(float(x) for x in c))
            self.assertGreaterEqual(s, 0.55, c)
            self.assertGreaterEqual(v, 0.7, c)
            dh = abs(h - anchor) % 1.0
            dh = min(dh, 1.0 - dh)
            self.assertLessEqual(dh, 0.21, (h, anchor))
            nxt = cols[(i + 1) % len(cols)]
            nh = colorsys.rgb_to_hsv(*(float(x) for x in nxt))[0]
            gap = abs(h - nh) % 1.0
            gap = min(gap, 1.0 - gap)
            # a wall hit has to be obvious: a real hue step, or a big lightness step
            self.assertGreaterEqual(gap, 0.10, (h, nh))
        # a wall hit has to land on one of those steps, in either colour mode
        for i in range(len(cols)):
            for mode in ("cycle", "random"):
                nxt = pick_hit_color(cols, i, mode, lambda: 0.4)
                self.assertNotEqual(nxt, i)
                nh = colorsys.rgb_to_hsv(*(float(x) for x in cols[nxt]))[0]
                h = colorsys.rgb_to_hsv(*(float(x) for x in cols[i]))[0]
                gap = abs(h - nh) % 1.0
                self.assertGreaterEqual(min(gap, 1.0 - gap), 0.10)

    def test_the_icon_does_not_take_the_lyric_stroke(self):
        # the logo branch fills the silhouette in the hit colour. The lyric stroke width
        # (stroke_px / u_stroke) is for words only; using it filled the icon counters.
        from pathlib import Path
        src = Path(__file__).resolve().parents[1].joinpath("composite.py").read_text(encoding="utf-8")
        i = src.find("mode > 2.5")
        self.assertGreater(i, 0)
        j = src.find("the hit:", i)
        block = src[i:j]
        self.assertNotIn("stroke_px", block)
        self.assertNotIn("u_stroke", block)
        self.assertIn("hc", block)


class EmphasisOnsetTest(unittest.TestCase):
    def test_rows_are_the_reason_and_the_time_only(self):
        from vizengine.tools.emphasis_audit import emphasis_onsets
        def w(focus, t):
            return SimpleNamespace(focus=focus, t=t)
        plan = SimpleNamespace(phrases=[
            SimpleNamespace(role="lead", words=[w("title", 12.0), w("", 12.4), w("last", 40.0)]),
            SimpleNamespace(role="lead", words=[w("title", 80.0), w("held", 90.0)]),
            SimpleNamespace(role="bg", words=[w("theme", 3.0)]),
        ])
        rows = emphasis_onsets(plan, per_reason=1)
        self.assertEqual([(r, t) for r, t in rows], [("title", 12.0), ("held", 90.0), ("last", 40.0)])
        for reason, _t in rows:
            self.assertIn(reason, ("title", "theme", "pair", "held", "last"))


class StrokeEmphasisColorTest(unittest.TestCase):
    def test_a_pale_payoff_becomes_a_saturated_step_of_the_family(self):
        pale = np.array([0.84, 0.89, 1.0])
        family = np.array([0.24, 0.43, 0.66])
        title = vivid_stroke_color(pale, family, "title", 0)
        theme = vivid_stroke_color(pale, family, "theme", 0)
        ht, st, _vt = colorsys.rgb_to_hsv(*(float(x) for x in title))
        hm, sm, _vm = colorsys.rgb_to_hsv(*(float(x) for x in theme))
        self.assertGreaterEqual(st, 0.7)
        self.assertGreaterEqual(sm, 0.7)
        self.assertGreater(ht, 0.45)
        self.assertLess(ht, 0.75)
        gap = abs(ht - hm) % 1.0
        self.assertGreater(min(gap, 1.0 - gap), 0.08)
        up = vivid_stroke_color(pale, family, "pair", 1)
        down = vivid_stroke_color(pale, family, "pair", -1)
        hu = colorsys.rgb_to_hsv(*(float(x) for x in up))[0]
        hd = colorsys.rgb_to_hsv(*(float(x) for x in down))[0]
        pg = abs(hu - hd) % 1.0
        self.assertGreater(min(pg, 1.0 - pg), 0.2)

    def test_a_saturated_payoff_is_kept(self):
        hot = np.array([0.89, 0.24, 0.54])
        family = np.array([0.24, 0.43, 0.66])
        out = vivid_stroke_color(hot, family, "title", 0)
        self.assertLess(float(np.abs(out - hot).max()), 0.08)


class GridQuantiseTest(unittest.TestCase):
    def test_width_snaps_onto_the_lattice_when_the_scale_is_modest(self):
        from vizengine.stage.stage import Stage
        word = SimpleNamespace(x=0.0, y=10.0, size=40.0, width=200.0)
        lay = SimpleNamespace(w=200.0, h=50.0, words=[word])
        Stage._quantise_to_grid(None, lay, 160.0)     # one cell of a 1920-wide 12-column grid
        self.assertAlmostEqual(lay.w, 160.0)
        self.assertAlmostEqual(word.width, 160.0)
        self.assertAlmostEqual(word.size, 32.0)

    def test_a_wild_scale_is_left_alone(self):
        from vizengine.stage.stage import Stage
        word = SimpleNamespace(x=0.0, y=0.0, size=80.0, width=40.0)
        lay = SimpleNamespace(w=40.0, h=80.0, words=[word])
        Stage._quantise_to_grid(None, lay, 160.0)     # 40 -> 160 is a 4x scale
        self.assertAlmostEqual(lay.w, 40.0)
        self.assertAlmostEqual(word.size, 80.0)


class ScanRevealTest(unittest.TestCase):
    def test_glyphs_ahead_of_the_beam_leave_the_field(self):
        inst = PhraseInst.__new__(PhraseInst)
        inst.line_mode = "scan"
        inst.reveal = None
        inst.tv = 1.10
        inst.ph = SimpleNamespace(t0=0.0, t1=4.0)
        inst.n = 2
        # word 0 has been sung; word 1 is 0.10 s into its own onset
        inst.onset = np.array([0.20, 1.00])
        inst.wend = np.array([0.90, 2.40])
        inst.gu = np.array([0.15, 0.90, 0.55, 0.90])
        gw = np.array([0, 0, 1, 1])
        out = np.zeros((4, 32), np.float32)
        out[:, 10] = 0.02
        out[:, 13] = 0.2
        out[:, 16] = 1.0
        inst._scan_reveal(out, 4, 1.10, gw)
        # word 0 finished drawing within 0.18 s of its onset, so both of its glyphs are in
        self.assertGreater(out[0, 10], -0.5)
        self.assertGreater(out[1, 10], -0.5)
        # word 1: the leading edge is in and bright, the tail is still ahead of the beam
        self.assertGreater(out[2, 10], -0.5)
        self.assertGreater(out[2, 13], 1.0)
        self.assertLess(out[3, 10], -1.0)
        self.assertEqual(out[3, 16], 0.0)


def _phrase(texts):
    words = []
    t = 1.0
    for i, tx in enumerate(texts):
        words.append(PWord(tx, t, t + 0.4, gap_prev=0.15 if i else 9.0))
        t += 0.45
    return Phrase(0, words, t0=1.0, t1=t, unit="word", seed=3)


def _gaps_em(lay):
    out = []
    words = lay.words
    for a, b in zip(words, words[1:]):
        if a.row != b.row:
            continue
        out.append((b.x - (a.x + a.width)) / min(a.size, b.size))
    return out


class HeroGapTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from vizengine import FONTS_DIR, gl as G
        if not FONTS_DIR.is_dir():
            raise unittest.SkipTest("fonts missing")
        try:
            cls.ctx = G.create_context()
        except Exception as exc:
            raise unittest.SkipTest("no GL context: %r" % (exc,))
        from vizengine.stage.fonts import FontBook
        cls.book = FontBook(cls.ctx, str(FONTS_DIR))

    @classmethod
    def tearDownClass(cls):
        ctx = getattr(cls, "ctx", None)
        if ctx is not None:
            ctx.release()

    def _lay(self, look_id, texts):
        look = looks.get_look(look_id)
        dials = {"presence": 0.8, "size": 0.5, "liquid": 0.4, "punch": 0.5}
        return layout_phrase(_phrase(texts), look, dials, self.book, 1920, 1080)

    def test_a_one_letter_word_does_not_crush_the_row(self):
        # invented words. A one-letter word used to put the whole phrase on one line
        # with a gap the rim closed.
        for look_id in ("portal", "pressure-drop", "ring-orbit", "concentric"):
            lay = self._lay(look_id, ["NORTH", "A", "RIVER"])
            self.assertEqual(lay.template, "hero", look_id)
            gaps = _gaps_em(lay)
            for g in gaps:
                self.assertGreaterEqual(g, 0.45, (look_id, round(g, 3)))
            self.assertGreaterEqual(HERO_GAP_EM, 0.5)

    def test_short_words_on_one_hero_row_keep_a_clear_gap(self):
        for look_id in ("portal", "pressure-drop"):
            lay = self._lay(look_id, ["GO", "ON", "NOW"])
            gaps = _gaps_em(lay)
            self.assertTrue(gaps, look_id)
            for g in gaps:
                self.assertGreaterEqual(g, HERO_GAP_EM * 0.95, (look_id, round(g, 3)))


class RadialDriftTest(unittest.TestCase):
    def test_opposite_sides_leave_opposite_ways(self):
        centers = [(200.0, 540.0), (960.0, 540.0), (1700.0, 200.0)]
        d = radial_dirs(centers, (1920.0, 1080.0))
        self.assertLess(d[0, 0], -0.9)          # left of centre, further left
        self.assertAlmostEqual(d[1, 0], 0.0, places=5)
        self.assertAlmostEqual(d[1, 1], -1.0, places=5)   # on the centre, upward
        self.assertGreater(d[2, 0], 0.5)        # right and above, out that way
        self.assertLess(d[2, 1], 0.0)
        # not one shared vector
        self.assertGreater(abs(d[0, 0] - d[2, 0]), 1.0)

    def test_a_radial_smear_does_not_share_one_drift_vector(self):
        from vizengine import FONTS_DIR, gl as G
        if not FONTS_DIR.is_dir():
            self.skipTest("fonts missing")
        try:
            ctx = G.create_context()
        except Exception as exc:
            self.skipTest("no GL context: %r" % (exc,))
        try:
            from vizengine.stage.fonts import FontBook
            book = FontBook(ctx, str(FONTS_DIR))
            look = dict(looks.get_look("star-streak"))
            look["drift"] = "radial"
            look.pop("smear_unit", None)
            dials = {"liquid": 0.25, "punch": 0.55, "size": 0.35, "mask": 0.0,
                     "bleed": 0.4, "variety": 0.2, "presence": 0.55}
            colors = {"word": (1, 1, 1), "payoff": (1, 0.8, 0.2), "payoff2": (0.4, 0.6, 1),
                      "gradient": False, "tint": 0.0, "tint_word": 0.0}
            ph = _phrase(["AMBER", "LANTERN", "RIVER"])
            lay = layout_phrase(ph, look, dials, book, 1920, 1080)
            inst = PhraseInst(ph, lay, (700.0, 420.0), look, dials, 0.5, 4.0, "ink", colors)
            inst.frame = (1920.0, 1080.0)
            inst.drift_dir = np.array([1.0, 0.0])
            inst.begin_release()
            self.assertFalse(np.allclose(inst.g[:, DX], inst.g[0, DX]))
            dirs = radial_dirs(inst.c0 + inst.origin, inst.frame)
            self.assertGreater(float(np.dot(inst.g[:, DX], dirs[:, 0])), 0.0)
            self.assertGreater(float(np.dot(inst.g[:, DY], dirs[:, 1])), 0.0)
        finally:
            ctx.release()


class AutoColorsTest(unittest.TestCase):
    def test_auto_with_user_colours_picks_a_universal(self):
        from vizengine import FONTS_DIR, gl as G, presets
        if not FONTS_DIR.is_dir():
            self.skipTest("fonts missing")
        try:
            ctx = G.create_context()
        except Exception as exc:
            self.skipTest("no GL context: %r" % (exc,))
        try:
            from vizengine.stage import Stage
            stage = Stage(ctx, 320, 180, str(FONTS_DIR))
            words = "amber lantern river paper stone garden winter copper harbour".split()
            lines = []
            for i in range(70):
                lines.append({"t": 2.5 * i, "e": 2.5 * i + 2.4, "role": "lead",
                              "text": " ".join(words[(i + k) % len(words)] for k in range(9))})
            score = {"track": {"id": "t", "title": "Test", "duration": 180.0}, "tier": "line",
                     "bpm": 95.0, "lines": lines, "sections": [], "beats": [], "downbeats": []}
            stage.set_score(score)
            stage.apply_settings({"preset": "auto", "colors": ["#102040", "#e8c070", "#40a0c0", "#f4f0e6"]})
            self.assertTrue(stage.auto)
            self.assertIn(stage.look["id"], ("wire-tunnel", "scope-line", "grid-floor", "ring-orbit"))
            stage.apply_settings({"preset": "auto", "colors": []})
            self.assertIn(stage.look["id"], presets.PRESETS_BY_ID)
            self.assertNotIn("your colours", stage.status()["auto"]["reason"])
            self.assertTrue(presets.preset_for_look(stage.look["id"]))
        finally:
            ctx.release()


if __name__ == "__main__":
    unittest.main()


class EvaporateHandoffTest(unittest.TestCase):
    """Low Lamp's evaporate handoff must never push the next line far off the voice."""

    def test_back_to_back_lines_wait_at_most_the_cap(self):
        from vizengine.stage import stage as stage_mod
        fake = SimpleNamespace(dials={"liquid": 0.7})
        older = SimpleNamespace(state="live", ph=SimpleNamespace(t1=10.0), t_start=8.0,
                                t_release=10.5, rel_t=0.0)
        newer = SimpleNamespace(start=np.array([10.0, 10.3, 10.6]), t_start=10.0)
        stage_mod.Stage._clear_evaporate(fake, older, newer, 10.0)
        self.assertLessEqual(float(newer.t_start) - 10.0, stage_mod.EVAP_MAX_WAIT + 1e-6)
        self.assertAlmostEqual(float(newer.start[1] - newer.start[0]), 0.3)
        self.assertLessEqual(older.t_release, 10.0 + 1e-6)     # the old line was sent off

    def test_a_gap_long_enough_costs_nothing(self):
        from vizengine.stage import stage as stage_mod
        fake = SimpleNamespace(dials={"liquid": 0.7})
        older = SimpleNamespace(state="live", ph=SimpleNamespace(t1=10.0), t_start=8.0,
                                t_release=10.2, rel_t=0.0)
        newer = SimpleNamespace(start=np.array([13.0, 13.4]), t_start=13.0)
        stage_mod.Stage._clear_evaporate(fake, older, newer, 9.0)
        self.assertAlmostEqual(float(newer.t_start), 13.0)
