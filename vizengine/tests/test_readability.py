"""Gaps around a swollen word, phrase handoff, and the sofa-distance size floor.

Lyric text here is invented. Nothing in this file is a real line from a song.
"""
import unittest
from types import SimpleNamespace

import numpy as np

from vizengine.stage import spring
from vizengine.stage.primitives import (
    DX, DY, GAP_EM, GROW, ISOLATE_K, OVERLAP_CLEAR, SCALE, SX, PhraseInst,
)


def _inst(n, align="center"):
    inst = PhraseInst.__new__(PhraseInst)
    inst.n = n
    inst.origin = np.zeros(2)
    inst.c0 = np.zeros((n, 2))
    inst.width = np.full(n, 80.0)
    inst.size = np.full(n, 40.0)
    inst.cap = np.full(n, 0.70)
    inst.row = np.zeros(n, dtype=int)
    inst.x = np.zeros((n, 11))
    inst.x[:, SCALE] = 1.0
    inst.x[:, SX] = 1.0
    inst.lay = SimpleNamespace(align=align)
    return inst


def _gaps(inst):
    """Painted gaps, in em of the smaller word, between neighbours on a row."""
    c = inst.centers()
    tr = 1.0 + 0.2 * np.maximum(inst.x[:, 5], 0.0)  # TRACK
    sc = np.maximum(inst.x[:, SCALE], 0.05)
    sx = np.maximum(inst.x[:, SX], 0.2)
    half = 0.5 * inst.width * tr * sc * sx
    out = []
    for r in np.unique(inst.row):
        idx = np.nonzero(inst.row == r)[0]
        order = idx[np.argsort(c[idx, 0])]
        for a, b in zip(order, order[1:]):
            gap = (c[b, 0] - half[b]) - (c[a, 0] + half[a])
            out.append(gap / min(inst.size[a], inst.size[b]))
    return out


class SwellGapTest(unittest.TestCase):
    def test_a_slammed_word_keeps_a_gap(self):
        inst = _inst(3)
        # three words on one row, a short layout gap, the middle one slammed open
        inst.c0[:, 0] = [40.0, 130.0, 220.0]
        inst.c0[:, 1] = 30.0
        inst.x[1, SCALE] = 1.85
        inst.x[1, SX] = 1.05
        gaps = _gaps(inst)
        self.assertEqual(len(gaps), 2)
        for g in gaps:
            self.assertGreaterEqual(g, GAP_EM - 0.02, round(g, 3))

    def test_track_stretch_still_makes_room(self):
        inst = _inst(2, align="left")
        inst.c0[:, 0] = [40.0, 140.0]
        inst.c0[:, 1] = 20.0
        inst.x[0, 5] = 1.0  # TRACK
        before = inst.centers()[1, 0] - inst.centers()[0, 0]
        # recompute from a fresh call: centres already include the stretch
        c = inst.centers()
        # the stretched word's extra width (0.2 * width) is not stolen from the gap
        self.assertGreater(c[1, 0] - c[0, 0], before - 0.1)
        self.assertGreaterEqual(min(_gaps(inst)), GAP_EM - 0.02)

    def test_a_swell_does_not_land_on_the_other_row(self):
        inst = _inst(2)
        inst.row[:] = [0, 1]
        inst.c0[0] = [80.0, 40.0]
        inst.c0[1] = [80.0, 100.0]
        inst.size[:] = 50.0
        inst.width[:] = 90.0
        inst.cap[:] = 0.72
        inst.x[0, SCALE] = 1.9
        c = inst.centers()
        sc = inst.x[:, SCALE]
        half = 0.5 * inst.cap * inst.size * sc
        self.assertLessEqual(c[0, 1] + half[0], c[1, 1] - half[1] + 0.6)


class PhraseClearTest(unittest.TestCase):
    def test_the_old_phrase_has_no_ink_once_the_new_one_has_started(self):
        # Two phrases share a box. 0.15 s after the new phrase's first word starts,
        # the old one contributes nothing to the field.
        old = _inst(2)
        old.state = "live"
        old.started = np.ones(2, dtype=bool)
        old.x[:, GROW] = 1.0
        old.v = np.zeros_like(old.x)
        old.g = old.x.copy()
        old.w = np.full_like(old.x, 8.0)
        old.z = np.ones_like(old.x)
        old.rel_style = "evaporate"
        old.look = {"release": "evaporate", "drift": "down", "anchor": "fixed"}
        old.mp = {"k_release": 6.0}
        old.dials = {"liquid": 0.7}
        old.c0[:] = [[20.0, 10.0], [80.0, 10.0]]
        old.origin = np.array([100.0, 400.0])
        old.width[:] = 60.0
        old.frame = (1280.0, 720.0)
        old.t_hold = np.zeros(2)
        old.quick = False
        old.ph = SimpleNamespace(idx=0, t1=4.0, next_t0=4.2)
        old.style = "ink"
        old.t_release = 6.0
        old.overlap_by = None
        old.rel_delay = np.zeros(2)
        old.drops = []
        old.caret = spring.Spring2((0.0, 0.0), w=4.0, z=1.0)
        old.lay = SimpleNamespace(align="center", words=[])
        old.line_mode = None
        old.sustain = np.zeros(2, dtype=bool)
        old.held_focus = np.zeros(2, dtype=bool)
        old.onset = np.array([2.0, 2.4])
        old.wend = np.array([2.5, 3.2])
        old.start = old.onset - 0.1
        old.ent = np.full(2, 0.12)
        old.slammed = np.ones(2, dtype=bool)
        old.wait = np.zeros(2)
        old.cls = np.zeros(2)
        old.emph = np.zeros(2)
        old.t_track = np.ones(2)
        old.t_rise = np.zeros(2)
        old.t_slam = np.ones(2)
        old.t_pol = np.zeros(2, dtype=bool)
        old.pole = np.zeros(2)
        old.pol_state = np.ones(2)
        old.pol_init = True
        old.events = []
        old.box = (100.0, 400.0, 160.0, 40.0)
        old.last_t = None
        old.punchy = False
        old.n = 2
        new_start = 4.0
        old.arm_overlap_clear(new_start + OVERLAP_CLEAR)
        self.assertTrue(old.paints())
        t = 3.7
        while t < new_start + OVERLAP_CLEAR + 1e-9:
            old.update(t, 1.0 / 30.0, lambda *a, **k: 0.2, 0.0, None)
            t += 1.0 / 30.0
        self.assertFalse(old.paints())
        self.assertLessEqual(float(old.x[:, GROW].max()), 0.05)


class RadialFlightTest(unittest.TestCase):
    def test_a_radial_smear_flies_out_and_stays_readable(self):
        inst = PhraseInst.__new__(PhraseInst)
        inst.state = "live"
        inst.n = 2
        inst.look = {"drift": "radial", "release": "smear", "smear_unit": True, "anchor": "fixed"}
        inst.mp = {"k_release": 8.0}
        inst.dials = {"liquid": 0.25}
        inst.x = np.zeros((2, 11))
        inst.v = np.zeros((2, 11))
        inst.g = np.zeros((2, 11))
        inst.w = np.full((2, 11), 8.0)
        inst.z = np.ones((2, 11))
        inst.x[:, GROW] = inst.g[:, GROW] = 1.0
        inst.x[:, SCALE] = inst.g[:, SCALE] = 1.0
        inst.x[:, SX] = inst.g[:, SX] = 1.0
        inst.c0 = np.array([[-420.0, 0.0], [480.0, -40.0]])
        inst.origin = np.array([960.0, 540.0])
        inst.width = np.array([100.0, 80.0])
        inst.size = np.array([52.0, 52.0])
        inst.frame = (1920.0, 1080.0)
        inst.t_hold = np.zeros(2)
        inst.quick = False
        inst.ph = SimpleNamespace(idx=2)
        inst.style = "ink"
        inst.rel_style = "smear"
        inst.begin_release()
        self.assertGreaterEqual(inst.rel_dur, 0.50)
        self.assertLessEqual(inst.rel_dur, 0.85)
        self.assertFalse(np.allclose(inst.g[:, DX], inst.g[0, DX]))
        # left word leaves left, right word leaves right
        self.assertLess(inst.g[0, DX], -1.0)
        self.assertGreater(inst.g[1, DX], 1.0)
        self.assertGreater(float(inst.g[:, SCALE].min()), 1.4)
        dt = 1.0 / 60.0
        t = 0.0
        while t < 0.42:
            inst.x, inst.v = spring.step(inst.x, inst.v, inst.g, inst.w, inst.z, dt)
            # the release loop would hold GROW until the delay; mirror that
            if t < inst.rel_grow_delay:
                inst.g[:, GROW] = 1.0
            t += dt
        moved = np.hypot(inst.x[:, DX], inst.x[:, DY])
        self.assertGreater(float(moved.min()), 1.0)
        self.assertGreater(float(inst.x[:, GROW].min()), 0.45)
        self.assertGreater(float(inst.x[:, SCALE].min()), 1.15)


class SizeFloorTest(unittest.TestCase):
    def test_constants(self):
        from vizengine.stage.planner import MIN_ASIDE_EM, MIN_WORD_EM
        self.assertGreaterEqual(MIN_WORD_EM, 0.066)
        self.assertGreaterEqual(MIN_ASIDE_EM, 0.050)
        self.assertLess(MIN_ASIDE_EM, MIN_WORD_EM)

    def test_a_crowded_line_wraps_before_it_shrinks_under_the_floor(self):
        from vizengine import FONTS_DIR
        import os
        if not os.path.isdir(str(FONTS_DIR)):
            self.skipTest("fonts missing")
        try:
            from vizengine import gl as G
            ctx = G.create_context()
        except Exception as exc:
            self.skipTest("no GL context: %r" % (exc,))
        try:
            from vizengine import looks
            from vizengine.stage.fonts import FontBook
            from vizengine.stage.planner import MIN_ASIDE_EM, MIN_WORD_EM, build_plan, layout_phrase
            from vizengine.tests.test_art_direction import _score, _word_line
            book = FontBook(ctx, str(FONTS_DIR))
            plan = build_plan(_score([_word_line(5, 8, 0.35)], tier="word"), max_words=8)
            ph = plan.phrases[0]
            for w in ph.words:
                w.cls = 0
            look = looks.get_look("drift")
            dials = {"presence": 1.0, "size": 1.0, "liquid": 0.4, "punch": 0.2}
            lay = layout_phrase(ph, look, dials, book, 960, 540)
            floor = MIN_WORD_EM * 540
            self.assertGreaterEqual(min(w.size for w in lay.words), floor * 0.998)
            self.assertGreaterEqual(lay.rows, 2)
            aside = build_plan(_score([_word_line(5, 3, 0.4, role="bg")], tier="word"), max_words=8)
            aph = aside.phrases[0]
            alay = layout_phrase(aph, look, dials, book, 960, 540)
            self.assertEqual(alay.template, "aside")
            self.assertGreaterEqual(min(w.size for w in alay.words), MIN_ASIDE_EM * 540 * 0.998)
        finally:
            ctx.release()


class IsolateTest(unittest.TestCase):
    def test_overlap_raises_k_between_phrases(self):
        a = _inst(1)
        b = _inst(1)
        a.isolate = True
        a.ng = 1
        a.x = np.zeros((1, 11))
        a.x[:, SCALE] = 1.0
        a.x[:, SX] = 1.0
        a.x[:, 4] = 12.0  # K
        a.gw = np.array([0])
        a.size = np.array([40.0])
        a.width = np.array([80.0])
        a.cap = np.array([0.7])
        a.gx = np.zeros((1, 2))
        a.gy = np.zeros(1)
        a.gew = np.ones(1) * 0.4
        a.geh = np.ones(1) * 0.6
        a.gu = np.zeros(1)
        a.guv = np.zeros((1, 4), np.float32)
        a.emph = np.zeros(1)
        a.wcol = np.ones((1, 3))
        a.wcol2 = np.ones((1, 3))
        a.wgrad = np.zeros(1)
        a.wtint = np.zeros(1)
        a.rot = 0.0
        a.colors = {"word": (1, 1, 1), "tint_word": 0.0}
        a.mp = {"stagger": 0.1, "k_hold": 40.0, "tau_new": 0.4}
        a.glassy = 0.0
        a.style = "ink"
        a.line_mode = None
        a.reveal = None
        a.onset = np.array([0.0])
        a.wend = np.array([0.4])
        a.start = np.array([-0.1])
        a.ent = np.array([0.1])
        a.sustain = np.zeros(1, dtype=bool)
        a.t_lit = np.zeros(1)
        a.state = "live"
        a.rel_t = 0.0
        a.rel_delay = np.zeros(1)
        a.drops = []
        a.necks = []
        a.started = np.ones(1, dtype=bool)
        a.emit = 0.0
        rows = a.instances(0.2, 0.0)
        self.assertGreaterEqual(float(rows[0, 11]), ISOLATE_K)
        b.isolate = False


class HoleWidthTest(unittest.TestCase):
    def test_words_of_a_hole_look_fit_its_max_width(self):
        """Looks whose words sit in a hole of the picture (sunburst, arc rings ...) set max_w:
        a phrase wraps and shrinks to that width instead of lying across the rays."""
        from vizengine import FONTS_DIR, looks
        import os
        if not os.path.isdir(str(FONTS_DIR)):
            self.skipTest("fonts missing")
        try:
            from vizengine import gl as G
            ctx = G.create_context()
        except Exception as exc:
            self.skipTest("no GL context: %r" % (exc,))
        try:
            from vizengine.stage.fonts import FontBook
            from vizengine.stage.planner import build_plan, layout_phrase
            from vizengine.tests.test_art_direction import _score, _word_line
            book = FontBook(ctx, str(FONTS_DIR))
            plan = build_plan(_score([_word_line(5, 3, 0.35)], tier="word"), max_words=3)
            ph = plan.phrases[0]
            dials = {"presence": 1.0, "size": 1.0, "liquid": 0.2, "punch": 0.5}
            for lid in ("sunburst", "arc-rings", "line-mandala", "square-tunnel"):
                look = looks.get_look(lid)
                self.assertTrue(look.get("max_w"), lid)
                lay = layout_phrase(ph, look, dials, book, 960, 540)
                self.assertLessEqual(lay.w, 960 * float(look["max_w"]) + 1.0, lid)
        finally:
            ctx.release()


class IdleCalmTest(unittest.TestCase):
    def test_nothing_playing_runs_the_calm_rule(self):
        from vizengine.composite import Compositor
        c = Compositor.__new__(Compositor)
        c.limiter = None
        c._calm_override = None
        c.limiter_level = "gentle"
        c._sync_limiter()
        self.assertTrue(c.gentle)
        c.set_idle(True)
        self.assertTrue(c.calm)
        self.assertFalse(c.gentle)
        c.set_idle(False)
        self.assertTrue(c.gentle)
        c.limiter_level = "off"
        c._sync_limiter()
        self.assertFalse(c.calm)
        c.set_idle(True)
        self.assertTrue(c.calm)
        c.set_calm_override(False)
        self.assertFalse(c.calm)
