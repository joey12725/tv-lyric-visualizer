"""Portal's window keeps a textured second picture, and marquee sits in the dark.

Lyric text is not used here.

    .venv/bin/python -m pytest vizengine/tests/test_portal_marquee.py
"""
import json
import math
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from vizengine import looks
from vizengine.tests import HAVE_CENSUS

ROOT = Path(__file__).resolve().parents[2]
PACK = ROOT / "third_party" / "presets" / "cream-of-the-crop"
POOLS = ROOT / "vizengine" / "data" / "pools.json"
CENSUS = ROOT / "vizengine" / "data" / "census.json"


class _Rng:
    def next(self):
        return 0.2


class MarqueePlacementTest(unittest.TestCase):
    def _stage(self):
        from vizengine.stage.field import GRID_H, GRID_W
        from vizengine.stage.stage import Stage
        s = Stage.__new__(Stage)
        s.W, s.H = 1920, 1080
        s.insts = []
        s.prev_anchor = None
        s.grid_motion = None
        s.dials = {"variety": 1.0}
        # the bright surface fills the frame below a dark top band, which is where
        # the 3D bars sit: the old search (biased to the bottom) lands on them
        g = np.full((GRID_H, GRID_W, 4), 0.05, np.float32)
        g[5:, :, 0] = 0.90
        s.grid = g
        return s

    def test_a_phrase_takes_the_dark_margin_and_then_a_new_spot(self):
        s = self._stage()
        look = looks.get_look("marquee")
        lay = SimpleNamespace(w=0.16 * s.W, h=0.10 * s.H, align="left")
        ph = SimpleNamespace(role="lead")
        x, y = s._place(ph, lay, look, _Rng())
        _busy, m, mx = s._box_stats(x, y, lay.w, lay.h)
        self.assertLess(m, 0.22, m)
        self.assertLess(mx, 0.38, mx)
        # the previous bottom-centre bias sits on the bright surface
        ox, oy = 0.50 * s.W - lay.w * 0.5, 0.84 * s.H - lay.h * 0.5
        _b, old, _ = s._box_stats(ox, oy, lay.w, lay.h)
        self.assertGreater(old, 0.50)
        s.prev_anchor = (x + lay.w * 0.5, y + lay.h * 0.5)
        x2, y2 = s._place(ph, lay, look, _Rng())
        dist = math.hypot((x2 + lay.w * 0.5) - s.prev_anchor[0], (y2 + lay.h * 0.5) - s.prev_anchor[1])
        self.assertGreater(dist, 0.18 * s.W)
        _b, m2, mx2 = s._box_stats(x2, y2, lay.w, lay.h)
        self.assertLess(m2, 0.22)
        self.assertLess(mx2, 0.38)

    def test_a_corner_beats_a_box_that_only_averages_dark(self):
        # bright diamond in the middle, black corners. A short line fits in a corner.
        # A box centred on the bottom edge would average dark and still touch the diamond.
        from vizengine.stage.field import GRID_H, GRID_W
        s = self._stage()
        g = np.full((GRID_H, GRID_W, 4), 0.04, np.float32)
        g[4:14, 8:24, 0] = 0.92
        s.grid = g
        look = looks.get_look("marquee")
        lay = SimpleNamespace(w=0.22 * s.W, h=0.12 * s.H, align="left")
        ph = SimpleNamespace(role="lead")
        x, y = s._place(ph, lay, look, _Rng())
        _b, m, mx = s._box_stats(x, y, lay.w, lay.h)
        self.assertLess(mx, 0.38, (m, mx, x / s.W, y / s.H))
        self.assertLess(m, 0.16)

    def test_black_gaps_between_bars_do_not_count_as_a_dark_spot(self):
        # the bars average out dark in the blurred mean; the sharp peak is the bar
        from vizengine.stage.field import GRID_H, GRID_W
        s = self._stage()
        g = np.full((GRID_H, GRID_W, 4), 0.03, np.float32)
        g[5:13, 8:24, 0] = 0.26
        g[5:13, 8:24, 2] = 0.88
        s.grid = g
        look = looks.get_look("marquee")
        lay = SimpleNamespace(w=0.20 * s.W, h=0.10 * s.H, align="left")
        x, y = s._place(SimpleNamespace(role="lead"), lay, look, _Rng())
        _b, m, mx = s._box_stats(x, y, lay.w, lay.h)
        self.assertLess(mx, 0.38, (m, mx))
        # the box itself is not the bar field
        cx = (x + lay.w * 0.5) / s.W
        cy = (y + lay.h * 0.5) / s.H
        self.assertTrue(cy < 0.28 or cy > 0.72 or cx < 0.22 or cx > 0.78, (cx, cy))


@unittest.skipUnless(HAVE_CENSUS, "vizengine/data/census.json is made by `python -m vizengine.tools.census run`")
class PortalPoolTest(unittest.TestCase):
    def test_the_second_picture_is_dark_and_patterned(self):
        data = json.loads(POOLS.read_text("utf-8"))
        side_a = data["portal"]["a"]
        side_b = data["portal"]["b"]
        self.assertGreaterEqual(len(side_a), 4)
        self.assertGreaterEqual(len(side_b), 4)
        census = {p["path"]: p for p in json.loads(CENSUS.read_text("utf-8"))["presets"]}
        for rel in side_b:
            self.assertTrue((PACK / rel).is_file(), rel)
            p = census[rel]
            span = p["lum_p90"] - p["lum_p10"]
            # a bright, low-contrast picture is what the window crushed to a white disc
            self.assertLessEqual(p["lum_mean"], 0.40, rel)
            self.assertGreaterEqual(span, 0.40, rel)
            self.assertLessEqual(p["white_frac"], 0.08, rel)


class PortalWindowTest(unittest.TestCase):
    """A bright but textured B must still show that texture through the portal window."""

    def setUp(self):
        try:
            from vizengine import gl as G
            self.ctx = G.create_context()
        except Exception as exc:
            self.skipTest(f"no GL context: {exc!r}")

    def tearDown(self):
        self.ctx.release()

    def _stripes(self, w, h, period=8):
        img = np.zeros((h, w, 4), np.float32)
        for x in range(w):
            # both bands are bright: the old luma stretch clamped both to the same white
            img[:, x, :3] = 0.96 if (x // period) % 2 else 0.78
            img[:, x, 3] = 1.0
        return img

    def _draw(self, rings, field_on):
        from vizengine.composite import Compositor
        from vizengine.stage.field import INST_FLOATS, FieldPass
        ctx = self.ctx
        w, h = 160, 96
        atlas = ctx.texture((4, 4), 1, dtype="f1")
        field = FieldPass(ctx, w, h, atlas)
        if field_on:
            inst = np.zeros((1, INST_FLOATS), np.float32)
            br = 400.0
            half = br * (1.0 + 2.0 / 3.0)
            inst[0, 0:6] = (w * 0.5 - half, h * 0.5 - half, 2 * half, 0, 0, 2 * half)
            inst[0, 11] = 8.0
            inst[0, 12] = 2 * br
            inst[0, 14] = 1.0
            inst[0, 15] = 1.0          # window
            inst[0, 22] = 1.0          # circle, not a glyph
            ctx.viewport = (0, 0, field.fw, field.fh)
            field.render(inst, 0.0, 0.0, 0.0)
        a = ctx.texture((w, h), 4, dtype="f4")
        a.write(np.full((h, w, 4), (0.12, 0.10, 0.18, 1.0), np.float32).tobytes())
        b = ctx.texture((w, h), 4, dtype="f4")
        b.filter = (ctx.NEAREST, ctx.NEAREST)
        b.write(np.ascontiguousarray(self._stripes(w, h)).tobytes())
        out = ctx.texture((w, h), 4)
        fbo = ctx.framebuffer(color_attachments=[out])
        comp = Compositor(ctx, w, h)
        comp.calm = False
        comp.draw(fbo, a, b, field, {
            "scalars": {
                "u_bkeep": 1.0, "u_bmix": 1.0, "u_bremap": 0.4,
                "u_nring": 1.0 if rings is not None else 0.0,
                "u_clear": (0.0, 0.0, 0.0, 0.0),
                "u_grade": 0.0, "u_user": 0.0, "u_gain": 1.0,
                "u_contrast": 1.0, "u_sat": 1.0, "u_brightness": 0.5,
                "u_flood": (0.0, 0.0, 0.0, 0.0),
                "u_caustic": 0.0, "u_deflect": 0.0, "u_detail": 0.0,
                "u_nicon": 0.0, "u_nrip": 0.0,
            },
            "palette": np.zeros((6, 3), np.float32),
            "rings": rings,
        })
        raw = np.frombuffer(fbo.read(components=3), np.uint8).reshape(h, w, 3)
        return raw.astype(np.float32) / 255.0

    def _spread(self, rgb):
        # luma of the two stripe classes, sampled away from the boundary
        lum = rgb @ np.array([0.2126, 0.7152, 0.0722], np.float32)
        dark = lum[:, 2:6].mean()
        bright = lum[:, 10:14].mean()
        return float(dark), float(bright), float(lum.std())

    def test_the_ring_is_not_a_flat_colour(self):
        w, h = 160, 96
        rings = np.zeros((4, 4), np.float32)
        rings[0] = (w * 0.5, h * 0.5, 0.0, 400.0)   # a filled disc: the idle blob's shape
        dark, bright, std = self._spread(self._draw(rings, False))
        self.assertGreater(bright - dark, 0.05, (dark, bright, std))
        self.assertLess(bright, 0.94, bright)       # not crushed to white
        self.assertGreater(std, 0.02, std)

    def test_the_blob_window_is_not_a_flat_colour(self):
        dark, bright, std = self._spread(self._draw(None, True))
        self.assertGreater(bright - dark, 0.05, (dark, bright, std))
        self.assertLess(bright, 0.94, bright)
        self.assertGreater(std, 0.02, std)
