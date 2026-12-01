"""Decoder-output comparison. Pictures are generated; no TV and no hub."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image

from portal.decode_check import (
    CHECK_KEEP,
    FAR_DIST,
    MAD_PASS,
    PSNR_PASS,
    compare_frames,
    decode_last_rgb,
    encode_jpeg,
    jpeg_rgb,
    prune_checks,
    scale_rgb,
    swap_chroma,
)


def _matrix(standard):
    if standard == "bt709":
        kr, kb = 0.2126, 0.0722
    else:
        kr, kb = 0.299, 0.114
    return kr, 1.0 - kr - kb, kb


def _rgb_to_ycbcr(image, standard, limited):
    kr, kg, kb = _matrix(standard)
    x = image.astype(np.float64)
    red, green, blue = x[..., 0], x[..., 1], x[..., 2]
    y = kr * red + kg * green + kb * blue
    cb = (blue - y) / (2.0 * (1.0 - kb)) + 128.0
    cr = (red - y) / (2.0 * (1.0 - kr)) + 128.0
    if limited:
        y = y * 219.0 / 255.0 + 16.0
        cb = (cb - 128.0) * 224.0 / 255.0 + 128.0
        cr = (cr - 128.0) * 224.0 / 255.0 + 128.0
    return y, cb, cr


def _ycbcr_to_rgb(y, cb, cr, standard, limited):
    kr, kg, kb = _matrix(standard)
    y = np.array(y, dtype=np.float64, copy=True)
    cb = np.array(cb, dtype=np.float64, copy=True)
    cr = np.array(cr, dtype=np.float64, copy=True)
    if limited:
        y = (y - 16.0) * 255.0 / 219.0
        cb = (cb - 128.0) * 255.0 / 224.0 + 128.0
        cr = (cr - 128.0) * 255.0 / 224.0 + 128.0
    cr_p = cr - 128.0
    cb_p = cb - 128.0
    red = y + cr_p * (2.0 * (1.0 - kr))
    blue = y + cb_p * (2.0 * (1.0 - kb))
    green = (y - kr * red - kb * blue) / kg
    stacked = np.stack((red, green, blue), axis=-1)
    return np.clip(np.rint(stacked), 0, 255).astype(np.uint8)


def tv_rgb(image, decode, limited):
    """Bitstream is BT.709 limited. ``decode``/``limited`` is how the TV reads it.

    ``limited=True`` expands studio range. ``limited=False`` treats the codes
    as full range (the TV skipped the expansion).
    """
    y, cb, cr = _rgb_to_ycbcr(image, "bt709", True)
    return _ycbcr_to_rgb(y, cb, cr, decode, limited)


def scene(width=320, height=192, phase=0.0):
    """Slow colour, fine luma. Close to a real 4:2:0 frame, so JPEG q92 is mild."""
    y, x = np.mgrid[0:height, 0:width].astype(np.float64)
    red = 70 + 50 * np.sin(x / 80.0) + 30 * np.sin(y / 50.0)
    green = 90 + 40 * np.cos(y / 70.0) + 25 * np.sin((x + y) / 90.0)
    blue = 80 + 45 * np.sin(y / 60.0 + 1.0) + 20 * np.cos(x / 75.0)
    luma = 18 * np.sin((x + phase) / 3.0) + 14 * np.sin((y - phase) / 5.0)
    luma = luma + np.where(((x + int(phase)) % 8) == 0, 28.0, 0.0)
    stacked = np.stack((red + luma, green + luma, blue + luma * 0.85), axis=-1)
    return np.clip(stacked, 0, 255).astype(np.uint8)


def green_lines(image):
    painted = image.copy()
    for row in (24, 88, 150):
        painted[row:row + 2, :] = (0, 255, 0)
    return painted


def green_blocks(image):
    painted = image.copy()
    for top, left in ((32, 32), (64, 96), (96, 180), (128, 240)):
        painted[top:top + 16, left:left + 16] = (0, 255, 0)
    return painted


class ScaleTest(unittest.TestCase):
    def test_shrinking_area_averages_and_growth_is_bilinear(self):
        # Each 2x2 quadrant is flat, so an area average is that colour.
        image = np.zeros((4, 4, 3), dtype=np.uint8)
        image[0:2, 0:2] = (0, 0, 0)
        image[0:2, 2:4] = (255, 0, 0)
        image[2:4, 0:2] = (0, 255, 0)
        image[2:4, 2:4] = (0, 0, 255)
        small = scale_rgb(image, 2, 2)
        self.assertEqual(tuple(int(v) for v in small[0, 0]), (0, 0, 0))
        self.assertEqual(tuple(int(v) for v in small[0, 1]), (255, 0, 0))
        self.assertEqual(tuple(int(v) for v in small[1, 0]), (0, 255, 0))
        self.assertEqual(tuple(int(v) for v in small[1, 1]), (0, 0, 255))
        # Same size is unchanged. Growing a flat pixel stays that colour (bilinear).
        same = scale_rgb(small, 2, 2)
        self.assertTrue(np.array_equal(same, small))
        grown = scale_rgb(np.full((1, 1, 3), (40, 80, 120), dtype=np.uint8), 3, 2)
        self.assertEqual(grown.shape, (2, 3, 3))
        self.assertTrue(np.all(grown == (40, 80, 120)))


class CompareTest(unittest.TestCase):
    def setUp(self):
        self.picture = scene()

    def test_jpeg_q92_passes_with_margin(self):
        thumb = jpeg_rgb(encode_jpeg(self.picture, 92))
        verdict = compare_frames(self.picture, thumb)
        self.assertTrue(verdict["ok"], verdict)
        self.assertEqual(verdict["reason"], "clean")
        self.assertTrue(verdict["conclusive"])
        self.assertGreaterEqual(verdict["psnr"], PSNR_PASS + 10)
        self.assertLessEqual(max(verdict["mad"].values()), 2.0)
        self.assertLess(max(verdict["mad"].values()), MAD_PASS)
        self.assertEqual(verdict["bad_blocks"], 0)
        self.assertLess(verdict["worst_block"]["dist"], 2.0)
        self.assertLess(verdict["worst_block"]["dist"], FAR_DIST / 4)

    def test_green_lines_fail(self):
        verdict = compare_frames(self.picture, green_lines(self.picture))
        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["reason"], "green blocks")
        self.assertTrue(verdict["conclusive"])
        self.assertGreaterEqual(verdict["bad_blocks"], 3)
        self.assertGreater(verdict["worst_block"]["dist"], FAR_DIST)
        self.assertLess(verdict["psnr"], PSNR_PASS)

    def test_green_blocks_fail(self):
        verdict = compare_frames(self.picture, green_blocks(self.picture))
        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["reason"], "green blocks")
        self.assertTrue(verdict["conclusive"])
        self.assertGreaterEqual(verdict["bad_blocks"], 4)
        self.assertGreater(verdict["worst_block"]["dist"], 100)

    def test_a_one_frame_shift_is_motion_not_a_ban(self):
        late = scene(phase=6.0)
        verdict = compare_frames(self.picture, late)
        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["reason"], "motion")
        self.assertFalse(verdict["conclusive"])
        rolled = np.roll(self.picture, 6, axis=1)
        rolled_verdict = compare_frames(self.picture, rolled)
        self.assertFalse(rolled_verdict["ok"])
        self.assertEqual(rolled_verdict["reason"], "motion")
        self.assertFalse(rolled_verdict["conclusive"])

    def test_chroma_swap_fails(self):
        verdict = compare_frames(self.picture, swap_chroma(self.picture))
        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["reason"], "chroma")
        self.assertTrue(verdict["conclusive"])
        # A swap is a linear map, so the residual PSNR stays high. The map is
        # the failure: it exchanges channels, and the unfitted blocks are far off.
        self.assertGreater(verdict["psnr"], PSNR_PASS)
        self.assertGreater(verdict["bad_blocks"], 0)
        self.assertTrue(verdict["transform"]["channel_swap"])

    def test_magenta_lines_fail(self):
        painted = self.picture.copy()
        painted[30:32, :] = (255, 0, 255)
        painted[100:102, :] = (255, 0, 255)
        verdict = compare_frames(self.picture, painted)
        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["reason"], "magenta blocks")
        self.assertTrue(verdict["conclusive"])
        self.assertGreaterEqual(verdict["bad_blocks"], 3)

    def test_global_colour_matrices_pass_and_local_damage_does_not(self):
        # The TV decodes the same BT.709-limited bitstream with its own matrix.
        cases = (
            ("bt601", True),
            ("bt601", False),
            ("bt709", False),
        )
        for decode, limited in cases:
            converted = tv_rgb(self.picture, decode, limited)
            verdict = compare_frames(self.picture, converted)
            self.assertTrue(verdict["ok"], (decode, limited, verdict))
            self.assertEqual(verdict["reason"], "clean")
            self.assertTrue(verdict["conclusive"])
            self.assertGreaterEqual(verdict["psnr"], PSNR_PASS)
            self.assertEqual(verdict["bad_blocks"], 0)
            transform = verdict["transform"]
            self.assertFalse(transform["channel_swap"], transform)
            self.assertFalse(transform["singular"], transform)
            self.assertGreater(transform["det"], 0.2)
            lines = green_lines(converted)
            broken = compare_frames(self.picture, lines)
            self.assertFalse(broken["ok"], (decode, limited, broken))
            self.assertEqual(broken["reason"], "green blocks")
            self.assertTrue(broken["conclusive"])
            self.assertGreaterEqual(broken["bad_blocks"], 3)
            self.assertLess(broken["psnr"], PSNR_PASS)
            blocks = green_blocks(converted)
            blocked = compare_frames(self.picture, blocks)
            self.assertFalse(blocked["ok"], (decode, limited, blocked))
            self.assertEqual(blocked["reason"], "green blocks")
            self.assertTrue(blocked["conclusive"])
            self.assertGreaterEqual(blocked["bad_blocks"], 4)
        moved = compare_frames(self.picture, tv_rgb(scene(phase=6.0), "bt601", True))
        self.assertFalse(moved["ok"], moved)
        self.assertEqual(moved["reason"], "motion")
        self.assertFalse(moved["conclusive"])

    def test_bedroom_captures_match_after_the_colour_fit(self):
        root = Path(__file__).resolve().parents[2] / "out" / "decoder_lab" / "bedroom"
        pngs = sorted(root.glob("*.png"))
        if not pngs:
            self.skipTest("no bedroom decoder-lab captures on disk")
        checked = 0
        for path in pngs:
            image = np.asarray(Image.open(path).convert("RGB"))
            height, width = image.shape[:2]
            # Two 16:9 panels side by side (the captures from before the residual panel).
            if abs(width / height - 32 / 9) > 0.08:
                continue
            half = width // 2
            verdict = compare_frames(image[:, :half], image[:, half:half * 2])
            self.assertTrue(verdict["ok"], (path.name, verdict))
            self.assertEqual(verdict["reason"], "clean")
            self.assertGreaterEqual(verdict["psnr"], PSNR_PASS)
            self.assertLessEqual(max(verdict["mad"].values()), MAD_PASS)
            self.assertEqual(verdict["bad_blocks"], 0)
            self.assertLess(verdict["worst_block"]["dist"], FAR_DIST)
            checked += 1
        self.assertGreaterEqual(checked, 1)


class StoreTest(unittest.TestCase):
    def test_side_by_side_png_keeps_the_newest(self):
        from portal.decode_check import _save_pair
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            left = np.zeros((8, 8, 3), dtype=np.uint8)
            right = np.full((8, 8, 3), 255, dtype=np.uint8)
            verdict = {"ok": True, "psnr": 40.0, "bad_blocks": 0, "worst_block": None, "reason": "clean"}
            path = _save_pair("bedroom", left, right, verdict, 4, 100, root)
            self.assertIsNotNone(path)
            saved = np.asarray(Image.open(path))
            # Reference, capture, and the amplified residual.
            self.assertEqual(saved.shape, (8, 24, 3))
            self.assertTrue(Path(path).with_suffix(".json").is_file())
            for index in range(CHECK_KEEP + 3):
                _save_pair("bedroom", left, right, verdict, 4, index, root)
            pngs = list((root / "bedroom").glob("*.png"))
            self.assertEqual(len(pngs), CHECK_KEEP)
            prune_checks("bedroom", keep=2, root=root)
            self.assertEqual(len(list((root / "bedroom").glob("*.png"))), 2)
            self.assertEqual(len(list((root / "bedroom").glob("*.json"))), 2)


class FfmpegDecodeTest(unittest.TestCase):
    def test_last_frame_of_a_tiny_stream_round_trips_through_jpeg(self):
        if shutil.which("ffmpeg") is None:
            self.skipTest("ffmpeg is not installed")
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "tiny.h264"
            proc = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                 "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=10",
                 "-frames:v", "5",
                 "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                 "-g", "10", "-bf", "0", "-f", "h264", str(dest)],
                capture_output=True, timeout=20, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace")[-400:])
            blob = dest.read_bytes()
            frame = decode_last_rgb(blob, "h264", 320, 180, 5)
            self.assertEqual(frame.shape, (180, 320, 3))
            verdict = compare_frames(frame, jpeg_rgb(encode_jpeg(frame, 92)))
            self.assertTrue(verdict["ok"], verdict)
            self.assertGreaterEqual(verdict["psnr"], PSNR_PASS)


class BlankCaptureTest(unittest.TestCase):
    """Seen on a Fire TV Stick 4K (Fire OS 6): the read-back of a surface detour came back black.
    That is a capture failure, never a decode failure, so it must not ban a rung."""

    def test_black_capture_is_inconclusive(self):
        ref = scene()
        black = np.zeros_like(ref)
        verdict = compare_frames(ref, black)
        self.assertFalse(verdict["conclusive"])
        self.assertEqual(verdict["reason"], "capture_blank")

    def test_flat_reference_proves_nothing(self):
        flat = np.full((192, 320, 3), 12, dtype=np.uint8)
        verdict = compare_frames(flat, flat)
        self.assertFalse(verdict["conclusive"])
        self.assertEqual(verdict["reason"], "flat_reference")
