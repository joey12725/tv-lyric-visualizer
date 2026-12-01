"""Regression tests from the adversarial review: icon files that must be handled safely, the
flash limiter where it could be bypassed, and Auto on odd scores.

The SVG tests need rsvg-convert, the GL test a headless context; each is skipped without it.
All text is made up.
"""

import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from vizengine.stage import icons as icons_mod          # (imports the stage package first)
from vizengine import looks
from vizengine.composite import FLASH_MAX_PER_S, Compositor, FlashGuard
from vizengine.stage.fonts import Glyph


class _Book:
    generation = 0

    def store_bitmap(self, arr, left=0.0, top=0.0):
        h, w = arr.shape
        return Glyph(1, 1, w, h, 0, 0, 1, 1)


def _png(path, size, mode="RGBA", fill=(0, 0, 0, 0), box=None):
    from PIL import Image
    img = Image.new(mode, size, fill)
    if box:
        img.paste((255, 255, 255, 255), box)
    img.save(path)


class IconFilesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _lib(self):
        return icons_mod.IconLibrary(_Book(), user_dir=str(self.dir))

    def test_broken_empty_and_shapeless_files_fall_back_to_the_default(self):
        (self.dir / "empty.png").write_bytes(b"")
        (self.dir / "garbage.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"junk" * 50)
        (self.dir / "text.svg").write_text("not an svg at all")
        _png(self.dir / "clear.png", (64, 64))
        _png(self.dir / "flat.png", (64, 64), "RGB", (10, 20, 30))
        _png(self.dir / "onepx.png", (1, 1), fill=(255, 0, 0, 255))
        lib = self._lib()
        with mock.patch("sys.stderr"):
            for name in ("empty", "garbage", "text", "clear", "flat", "onepx", "no-such-icon", "../../etc/passwd"):
                self.assertEqual(lib.get(name).id, icons_mod.DEFAULT_ICON, name)

    def test_extreme_shapes_still_give_a_usable_icon(self):
        _png(self.dir / "wide.png", (2000, 40), box=(10, 18, 1990, 21))
        _png(self.dir / "tall.png", (40, 2000), box=(18, 10, 21, 1990))
        _png(self.dir / "tiny.png", (8, 8), box=(2, 2, 6, 6))
        lib = self._lib()
        for name, wide in (("wide", True), ("tall", False), ("tiny", None)):
            ic = lib.get(name)
            self.assertEqual(ic.id, name)
            self.assertEqual(ic.sdf.shape, (icons_mod.BITMAP, icons_mod.BITMAP))
            self.assertTrue(0.0 < ic.hw <= 0.5 and 0.0 < ic.hh <= 0.5, (name, ic.hw, ic.hh))
            if wide is not None:
                self.assertEqual(ic.hw > ic.hh, wide)
            layer = icons_mod.IconLayer(lib, 1280, 720)
            layer.configure(name, 3, 0.5)
            pal = [np.array(c, float) for c in ((1, 0, 0), (0, 1, 0))]
            for _ in range(120):
                layer.update(1 / 30, {}, None, 0.5, pal, lambda *a: None)
            rows = layer.instances({"style": "ink"}, {}, 32)
            self.assertTrue(np.isfinite(rows).all(), name)
            for b in layer.bodies:
                self.assertTrue(0 <= b.p[0] <= 1280 and 0 <= b.p[1] <= 720, name)

    def test_a_huge_image_is_refused_before_it_is_decoded(self):
        # 13000 x 13000 one-bit: a 20 kB file that decoded to RGBA is 676 MB. Pillow lets it through
        # (its own limit is higher), and the loader used to convert it whole: 1.3 GB peak, 1.1 s.
        _png(self.dir / "big.png", (13000, 13000), "1", 1)
        self.assertLess((self.dir / "big.png").stat().st_size, 1_000_000)
        lib = self._lib()
        import warnings
        with mock.patch("PIL.Image.Image.convert", side_effect=AssertionError("decoded the image")), \
                mock.patch("sys.stderr"), warnings.catch_warnings():
            warnings.simplefilter("ignore")
            t0 = time.perf_counter()
            self.assertRaises(ValueError, icons_mod._file_alpha, self.dir / "big.png")
            self.assertLess(time.perf_counter() - t0, 0.5)
        with mock.patch("sys.stderr"), warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.assertEqual(lib.get("big").id, icons_mod.DEFAULT_ICON)

    def test_an_oversized_file_is_not_opened(self):
        _png(self.dir / "ok.png", (64, 64), box=(8, 8, 56, 56))
        with mock.patch.object(icons_mod, "MAX_FILE_BYTES", 10):
            self.assertRaises(ValueError, icons_mod._file_alpha, self.dir / "ok.png")
        self.assertEqual(self._lib().get("ok").id, "ok")

    def test_unknown_ids_from_the_page_are_not_remembered_without_end(self):
        lib = self._lib()
        with mock.patch("sys.stderr"):
            for i in range(2000):
                lib.get(f"junk-{i}")
        self.assertLessEqual(len(lib._failed), 256)

    def test_no_imagemagick_fallback_for_svg(self):
        (self.dir / "a.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg" width="9" height="9"><rect width="9" height="9"/></svg>')
        ran = []
        with mock.patch.object(icons_mod.shutil, "which", lambda name: None if name == "rsvg-convert" else "/usr/bin/" + name), \
                mock.patch.object(icons_mod.subprocess, "run", lambda *a, **k: ran.append(a)):
            self.assertRaises(RuntimeError, icons_mod._svg_to_png, self.dir / "a.svg")
        self.assertEqual(ran, [])


@unittest.skipUnless(shutil.which("rsvg-convert"), "rsvg-convert (librsvg) is not installed")
class SvgSafetyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "icons"
        self.dir.mkdir()
        self.other = Path(self.tmp.name) / "elsewhere"
        self.other.mkdir()
        _png(self.other / "private.png", (100, 100), fill=(255, 255, 255, 255))
        (self.other / "private.txt").write_text("PRIVATE")

    def tearDown(self):
        self.tmp.cleanup()

    def _alpha(self, name, body, head=""):
        path = self.dir / name
        path.write_text(head + '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
                        'width="100" height="100">' + body + "</svg>")
        return icons_mod._file_alpha(path)

    def test_a_plain_svg_loads(self):
        a = self._alpha("ok.svg", '<rect x="10" y="30" width="80" height="40"/>')
        self.assertGreater(float(a.mean()), 0.2)

    def test_scripts_and_handlers_are_ignored(self):
        t0 = time.perf_counter()
        a = self._alpha("script.svg", '<script>for(;;){}</script><circle cx="50" cy="50" r="40" onload="for(;;){}"/>')
        self.assertLess(time.perf_counter() - t0, 2.0)          # nothing ran
        self.assertGreater(float(a.mean()), 0.3)                # the circle is still drawn

    def test_references_outside_the_icon_folder_are_not_followed(self):
        target = (self.other / "private.png").as_uri()
        for body in (f'<image width="100" height="100" xlink:href="{target}"/>',
                     f'<image width="100" height="100" href="{self.other / "private.png"}"/>',
                     '<image width="100" height="100" href="../elsewhere/private.png"/>',
                     '<image width="100" height="100" href="http://127.0.0.1:9/x.png"/>'):
            a = self._alpha("ext.svg", body)
            self.assertEqual(float(a.max()), 0.0, body[:60])    # nothing of the other file was drawn

    def test_external_entities_and_entity_bombs_do_not_load(self):
        import subprocess
        head = f'<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY x SYSTEM "{(self.other / "private.txt").as_uri()}">]>'
        try:
            a = self._alpha("xxe.svg", '<text x="0" y="60" font-size="30">&x;</text>', head)
            self.assertEqual(float(a.max()), 0.0)
        except subprocess.CalledProcessError:
            pass                                                # refused outright: also fine
        bomb = '<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY a "aaaaaaaaaa">' + "".join(
            f'<!ENTITY {chr(98 + i)} "{("&" + chr(97 + i) + ";") * 10}">' for i in range(9)) + "]>"
        t0 = time.perf_counter()
        with self.assertRaises((subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, OSError)):
            a = self._alpha("lol.svg", "<text>&j;</text>", bomb)
            if float(a.max()) == 0.0:
                raise ValueError("nothing drawn")
        self.assertLess(time.perf_counter() - t0, icons_mod.SVG_TIMEOUT + 1.5)

    def test_a_slow_svg_is_cut_off_and_falls_back(self):
        body = ('<defs><filter id="f"><feGaussianBlur stdDeviation="900"/><feTurbulence baseFrequency="0.9" '
                'numOctaves="12"/><feMorphology radius="400"/></filter></defs>' + '<g filter="url(#f)">' * 6
                + '<rect width="4000" height="4000"/>' + "</g>" * 6)
        (self.dir / "slow.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg" width="4000" height="4000">' + body + "</svg>")
        lib = icons_mod.IconLibrary(_Book(), user_dir=str(self.dir))
        with mock.patch.object(icons_mod, "SVG_TIMEOUT", 0.3), mock.patch("sys.stderr"):
            t0 = time.perf_counter()
            self.assertEqual(lib.get("slow").id, icons_mod.DEFAULT_ICON)
            self.assertLess(time.perf_counter() - t0, 2.0)
            t0 = time.perf_counter()
            lib.get("slow")                                     # remembered as failed: no second attempt
            self.assertLess(time.perf_counter() - t0, 0.1)


# --------------------------------------------------------------------------- flash limiter
def _flashes(y, fps=30.0, swing=0.10, dark=0.80):
    """Independent of the limiter's own bookkeeping. Transitions are found from the extremes of
    the series (relative luminance): a change of at least ``swing`` against the last one, the
    darker state below ``dark``. Two make a flash; the most whole flashes inside any one second."""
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


def _linear(c):
    c = np.asarray(c, np.float64)
    return np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)


def _shown(frames, dt=1 / 30):
    g = FlashGuard(shape=(3, 4))
    out, prev = [], None
    for c in frames:
        a = g.step(c, dt).ravel()
        prev = c.copy() if prev is None else c + (prev - c) * a
        out.append(prev.copy())
    return np.array(out)


class FlashBypassTest(unittest.TestCase):
    def setUp(self):
        self.t = np.arange(8 * 30) / 30.0

    def _square(self, hz):
        return np.sign(np.sin(2 * np.pi * hz * self.t + 0.1))

    def test_no_waveform_rate_or_depth_gets_past_from_the_first_second(self):
        for hz in (3.5, 4, 5, 7.5, 10, 15):
            for amp in (0.12, 0.2, 0.4, 0.75):
                for name, wave in (("square", self._square(hz)), ("sine", np.sin(2 * np.pi * hz * self.t)),
                                   ("saw", 1.0 - 2.0 * ((hz * self.t) % 1.0))):
                    sig = 0.4 + 0.5 * amp * wave
                    out = _shown(np.repeat(sig[:, None], 12, axis=1))
                    self.assertLessEqual(_flashes(out.mean(axis=1)), FLASH_MAX_PER_S, (name, hz, amp))

    def test_short_bursts_with_rests_are_limited_too(self):
        for hz in (7.5, 10, 15):
            for on, period in ((0.4, 1.5), (0.6, 2.0), (0.3, 1.0)):
                sig = np.where((self.t % period) < on, 0.4 + 0.35 * self._square(hz), 0.4)
                self.assertGreaterEqual(_flashes(sig), FLASH_MAX_PER_S)
                out = _shown(np.repeat(sig[:, None], 12, axis=1))
                self.assertLessEqual(_flashes(out.mean(axis=1)), FLASH_MAX_PER_S, (hz, on, period))

    def test_areas_flashing_against_each_other_do_not_hide_behind_a_steady_mean(self):
        s = 0.4 + 0.35 * self._square(10)
        frames = np.empty((len(s), 12))
        frames[:, ::2], frames[:, 1::2] = s[:, None], (0.8 - s)[:, None]
        self.assertLess(float(np.ptp(frames.mean(axis=1))), 1e-9)
        out = _shown(frames)
        self.assertLessEqual(max(_flashes(out[:, j]) for j in range(12)), FLASH_MAX_PER_S)

    def test_a_swing_centred_on_the_first_value_is_still_counted(self):
        # the first frame sits in the middle: neither state is a full swing away from it
        s = 0.4 + 0.06 * self._square(15)
        s[0] = 0.4
        self.assertGreater(_flashes(s), FLASH_MAX_PER_S)
        out = _shown(np.repeat(s[:, None], 12, axis=1))
        self.assertLessEqual(_flashes(out.mean(axis=1)), FLASH_MAX_PER_S)

    def test_odd_frame_times_do_not_switch_it_off(self):
        s = 0.4 + 0.35 * self._square(10)
        for dt in (0.0, -1.0, float("inf"), float("nan"), 1 / 60, 1 / 24):
            g = FlashGuard(shape=(3, 4))
            prev, out = None, []
            for v in s:
                c = np.full(12, v)
                a = g.step(c, dt).ravel()
                self.assertTrue(np.isfinite(a).all() and (a >= 0).all() and (a <= 1).all(), dt)
                prev = c if prev is None else c + (prev - c) * a
                out.append(float(prev.mean()))
            if dt in (1 / 60, 1 / 24):
                self.assertLessEqual(_flashes(out, fps=1 / dt), FLASH_MAX_PER_S, dt)


class FinePatternTest(unittest.TestCase):
    """The decision for patterns too fine to move a cell's mean (no GL)."""

    def _run(self, make, frames=90):
        from vizengine.composite import FineGuard
        g = FineGuard()
        held = 0
        last = None
        for i in range(frames):
            last = g.step(make(i), 1 / 30)
            held += last is not None
        return held, last

    def test_a_checkerboard_that_inverts_every_frame_is_held(self):
        yy, xx = np.mgrid[0:108, 0:192]
        board = ((yy // 2 + xx // 2) % 2).astype(np.float32)
        held, last = self._run(lambda i: board * 0.7 if i % 2 else (1.0 - board) * 0.7)
        self.assertGreater(held, 70)
        self.assertGreater(float(last.min()), 0.85)

    def test_a_pattern_that_moves_is_not_mistaken_for_one_that_flashes(self):
        yy, xx = np.mgrid[0:108, 0:192]
        # bright bars 6 elements wide, 24 apart, sliding 2 elements a frame: every element is
        # crossed by a bar two and a half times a second
        held, _last = self._run(lambda i: (((xx + 2 * i) % 24) < 6).astype(np.float32) * 0.7, frames=150)
        self.assertEqual(held, 0)

    def test_a_small_alternating_patch_is_left_alone(self):
        yy, xx = np.mgrid[0:108, 0:192]
        patch = (yy < 40) & (xx < 60)                               # 12 % of the picture
        board = ((yy // 2 + xx // 2) % 2).astype(np.float32)
        held, _last = self._run(lambda i: np.where(patch, board if i % 2 else 1.0 - board, 0.2).astype(np.float32) * 0.7)
        self.assertEqual(held, 0)


class LimitedFallbackTest(unittest.TestCase):
    """When the stage fails on a frame the host shows visual A without it. That path used to copy
    A straight to the output, past the limiter."""

    def setUp(self):
        try:
            from vizengine import gl as G
            self.ctx = G.create_context()
        except Exception as exc:
            self.skipTest(f"no GL context: {exc!r}")

    def tearDown(self):
        self.ctx.release()

    def _run(self, comp, frames=90):
        ctx = self.ctx
        w, h = comp.W, comp.H
        a = ctx.texture((w, h), 4)
        out = ctx.texture((w, h), 4)
        fbo = ctx.framebuffer(color_attachments=[out])
        bright, dark = bytes([230]) * (w * h * 4), bytes([20]) * (w * h * 4)
        lum = []
        for i in range(frames):
            a.write(bright if i % 2 else dark)               # 15 Hz full-screen strobe as "visual A"
            comp.passthrough(fbo, a, 1 / 30)
            lum.append(float(_linear(np.frombuffer(fbo.read(components=3), np.uint8) / 255.0).mean()))
        return lum

    def test_the_fallback_picture_is_limited_and_otherwise_unchanged(self):
        comp = Compositor(self.ctx, 320, 180)
        comp.calm = False
        raw = self._run(comp)
        self.assertGreater(_flashes(raw), 10)                 # with the limiter off it is the strobe itself
        self.assertAlmostEqual(max(raw), float(_linear(230 / 255)), delta=0.01)
        self.assertAlmostEqual(min(raw), float(_linear(20 / 255)), delta=0.01)
        comp.calm = True
        self.assertLessEqual(_flashes(self._run(comp)), FLASH_MAX_PER_S)

    def test_the_fallback_keeps_the_picture_the_right_way_up(self):
        ctx = self.ctx
        comp = Compositor(ctx, 64, 36)
        px = np.zeros((36, 64, 4), np.uint8)
        px[:18] = 200                                         # rows 0..17 of the texture are bright
        a = ctx.texture((64, 36), 4, data=px.tobytes())
        out = ctx.texture((64, 36), 4)
        fbo = ctx.framebuffer(color_attachments=[out])
        for calm in (False, True):
            comp.calm = calm
            comp.passthrough(fbo, a, 1 / 30)
            got = np.frombuffer(fbo.read(components=4), np.uint8).reshape(36, 64, 4)
            np.testing.assert_array_equal(got[..., :3], px[..., :3], err_msg=f"calm={calm}")

    def test_the_render_loop_uses_it(self):
        import inspect
        from vizengine import render
        frame = inspect.getsource(render.Engine.render_frame)
        self.assertIn("self._show_a_without_stage(", frame)
        self.assertNotIn("self.blit.render(self.final.fbo", frame)      # no unlimited copy of A left in the frame
        self.assertIn("comp.passthrough(self.final.fbo, self.target_a.tex", inspect.getsource(
            render.Engine._show_a_without_stage))


class FormerLimiterGapsTest(unittest.TestCase):
    """Two ways past the first limiter, which judged the mean display-coded luma of large blocks:
    a fine pattern that inverts (every block's mean stays put) and two colours of equal
    brightness. Both are now seen. Also here: what the limiter must leave alone, on the GPU path."""

    def setUp(self):
        try:
            from vizengine import gl as G
            self.ctx = G.create_context()
        except Exception as exc:
            self.skipTest(f"no GL context: {exc!r}")

    def tearDown(self):
        self.ctx.release()

    def _play(self, make, calm=True, frames=60, size=(320, 180)):
        ctx, (w, h) = self.ctx, size
        comp = Compositor(ctx, w, h)
        comp.calm = calm
        a = ctx.texture((w, h), 4)
        out = ctx.texture((w, h), 4)
        fbo = ctx.framebuffer(color_attachments=[out])
        shown = []
        for i in range(frames):
            a.write(make(i, w, h).tobytes())
            comp.passthrough(fbo, a, 1 / 30)
            shown.append(np.frombuffer(fbo.read(components=3), np.uint8).reshape(h, w, 3).copy())
        return comp, shown

    def _pixel_change(self, make):
        """Mean frame-to-frame change per pixel (0..1) in the second second of a 15 Hz alternation."""
        _comp, shown = self._play(make)
        f = [x.astype(np.float64) / 255.0 for x in shown]
        return float(np.mean([np.abs(f[i] - f[i - 1]).max(axis=2).mean() for i in range(31, 60)]))

    def test_fine_stripes_that_invert_every_frame(self):
        def make(i, w, h):
            px = np.zeros((h, w, 4), np.uint8)
            px[:, (np.arange(w) // 8) % 2 == i % 2] = 235      # every pixel flashes at 15 Hz; block means never move
            return px
        self.assertLess(self._pixel_change(make), 0.2)

    def test_two_colours_of_equal_brightness_alternating(self):
        def make(i, w, h):
            px = np.zeros((h, w, 4), np.uint8)
            px[...] = (255, 0, 0, 255) if i % 2 else (0, 60, 255, 255)   # saturated red against blue, same luma
            return px
        self.assertLess(self._pixel_change(make), 0.2)

    def test_calm_content_comes_out_bit_for_bit(self):
        rng = np.random.default_rng(3)
        base = rng.integers(0, 256, (180, 320, 4), dtype=np.uint8)
        yy, xx = np.mgrid[0:180, 0:320]

        def make(i, w, h):
            # detail that scrolls, a slow fade, a beat pulse twice a second, one hard cut
            px = np.roll(base, 3 * i, axis=1).astype(np.float64)
            px *= 0.55 + 0.25 * np.sin(i / 30 * 0.8) + 0.2 * np.exp(-((i / 30 * 2) % 1.0) * 5)
            if i >= 45:
                px = px[::-1]
            return np.clip(px, 0, 255).astype(np.uint8)
        comp, on = self._play(make, calm=True, frames=90)
        _c, off = self._play(make, calm=False, frames=90)
        self.assertEqual(comp.limiter_stats()["limited"], 0.0)
        for i, (x, y) in enumerate(zip(on, off)):
            np.testing.assert_array_equal(x, y, err_msg=f"frame {i}")

    def test_a_strobe_on_the_gpu_path_stays_within_three_flashes_in_every_cell(self):
        def make(i, w, h):
            px = np.zeros((h, w, 4), np.uint8)
            px[...] = 230 if i % 2 else 20
            px[:, w // 2:] = 20 if i % 2 else 230               # the halves against each other
            return px
        comp, shown = self._play(make, frames=120)
        lum = np.array([(_linear(x / 255.0) @ np.array([0.2126, 0.7152, 0.0722])).reshape(9, 20, 16, 20).mean(axis=(1, 3)).ravel()
                        for x in shown])
        self.assertLessEqual(max(_flashes(lum[:, j]) for j in range(lum.shape[1])), FLASH_MAX_PER_S)
        self.assertGreater(comp.limiter_stats()["limited"], 0.8)


# --------------------------------------------------------------------------- Auto
class AutoLookOddScoresTest(unittest.TestCase):
    def _score(self, **extra):
        lines = [{"t": 4.0 * i, "e": 4.0 * i + 3.0, "words": [{"w": w, "t": 4.0 * i} for w in ("la", "lo", "li", "lu")]}
                 for i in range(30)]
        return dict({"lines": lines, "track": {"duration": 130.0}, "bpm": 120}, **extra)

    def test_mood_values_of_any_type_do_not_raise(self):
        ids = set(looks.LOOKS_BY_ID)
        for energy in ("0.2", "low", None, [], {}, True, float("nan"), float("inf"), -5, 0.1):
            for key in ("energy", "valence", "speechiness", "acousticness"):
                self.assertIn(looks.auto_look(self._score(mood={key: energy})), ids, (key, energy))
        self.assertEqual(looks.auto_look(self._score(mood={"energy": "0.2"})),
                         looks.auto_look(self._score(mood={"energy": 0.2})))

    def test_malformed_scores_still_get_a_look(self):
        ids = set(looks.LOOKS_BY_ID)
        for score in (None, [], "x", {"lines": "x"}, {"lines": [None, 3, {"words": "x"}, {"t": "a", "words": [{}]}]},
                      {"lines": [{"t": float("nan"), "words": [{"w": None}]}], "track": {"genres": 7, "duration": "x"}},
                      {"bpm": "fast", "beats": ["a", None], "track": []},
                      self._score(track={"genres": [None, 5, {"a": 1}], "duration": -1})):
            self.assertIn(looks.auto_look(score), ids, repr(score)[:60])


class EmptyCaptureTest(unittest.TestCase):
    def test_a_capture_without_audio_is_refused_with_a_reason(self):
        import json
        import wave
        from vizengine.audio import load_song
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "score.json").write_text(json.dumps({"tier": "none", "lines": []}))
            with wave.open(str(Path(tmp) / "audio.wav"), "wb") as w:
                w.setnchannels(2)
                w.setsampwidth(2)
                w.setframerate(44100)
            with self.assertRaisesRegex(ValueError, "no audio"):
                load_song(tmp)      # used to load as a song of length zero: ZeroDivisionError on the first frame


if __name__ == "__main__":
    unittest.main()
