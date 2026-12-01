"""GPU BT.709 NV12 conversion: known colours land within ±2 code values of the reference.

The reference is ITU-R BT.709 studio swing (Y 16..235, Cb/Cr 16..240) with chroma equal to the
average of the 2x2 block's Cb and Cr. Rows are top-down, matching what ffmpeg reads as nv12.
"""

import unittest

import numpy as np

from vizengine import gl as G


def bt709_codes(rgb):
    """rgb in 0..255 -> Y, Cb, Cr code values (floats, not yet rounded)."""
    rgb = np.asarray(rgb, np.float64) / 255.0
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    yp = 0.2126 * r + 0.7152 * g + 0.0722 * b
    cb = (b - yp) / 1.8556
    cr = (r - yp) / 1.5748
    return np.stack([16.0 + 219.0 * yp, 128.0 + 224.0 * cb, 128.0 + 224.0 * cr], axis=-1)


class NV12ConversionTest(unittest.TestCase):
    def setUp(self):
        try:
            self.ctx = G.create_context()
        except Exception as exc:
            self.skipTest(f"no GL context: {exc!r}")
        self.addCleanup(self.ctx.release)

    def _convert(self, picture):
        """picture: top-down uint8 (h, w, 3) or (h, w, 4). Returns Y (h, w) and UV (h/2, w/2, 2)."""
        img = np.asarray(picture, np.uint8)
        h, w = img.shape[:2]
        if img.shape[2] == 3:
            rgba = np.concatenate([img, np.full((h, w, 1), 255, np.uint8)], axis=2)
        else:
            rgba = img
        tex = self.ctx.texture((w, h), 4, data=np.flipud(rgba).tobytes())
        tex.filter = (self.ctx.NEAREST, self.ctx.NEAREST)
        conv = G.NV12Convert(self.ctx, (w, h))
        conv.convert(tex)
        self.ctx.finish()
        rb = G.NV12Readback(self.ctx, (w, h), depth=1)
        buf = rb.read_now(conv.y.fbo, conv.uv.fbo)
        y = np.frombuffer(buf[:w * h], np.uint8).reshape(h, w).copy()
        uv = np.frombuffer(buf[w * h:], np.uint8).reshape(h // 2, w // 2, 2).copy()
        rb.release()
        conv.release()
        tex.release()
        return y, uv

    def test_solid_colours_match_bt709(self):
        colours = {
            "red": (255, 0, 0),
            "green": (0, 255, 0),
            "blue": (0, 0, 255),
            "white": (255, 255, 255),
            "black": (0, 0, 0),
            "gray": (128, 128, 128),
            "yellow": (255, 255, 0),
            "cyan": (0, 255, 255),
        }
        h = w = 8
        for name, rgb in colours.items():
            img = np.zeros((h, w, 3), np.uint8)
            img[..., 0], img[..., 1], img[..., 2] = rgb
            y, uv = self._convert(img)
            exp = np.round(bt709_codes(rgb)).astype(int)
            self.assertLessEqual(abs(int(y[0, 0]) - int(exp[0])), 2, name)
            self.assertLessEqual(abs(int(uv[0, 0, 0]) - int(exp[1])), 2, name)
            self.assertLessEqual(abs(int(uv[0, 0, 1]) - int(exp[2])), 2, name)
            # the whole frame is that colour, top and bottom rows included
            self.assertLessEqual(abs(int(y[-1, -1]) - int(exp[0])), 2, name + " bottom")

    def test_chroma_is_the_average_of_the_2x2_block(self):
        h = w = 8
        img = np.full((h, w, 3), 128, np.uint8)
        block = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0)]
        img[0, 0], img[0, 1], img[1, 0], img[1, 1] = block
        y, uv = self._convert(img)
        codes = bt709_codes(np.stack([np.array(c, np.float64) for c in block]))
        exp_y = np.round(codes[:, 0]).astype(int)
        self.assertEqual([int(y[0, 0]), int(y[0, 1]), int(y[1, 0]), int(y[1, 1])], list(exp_y))
        avg = codes[:, 1:].mean(axis=0)
        got = uv[0, 0].astype(int)
        self.assertLessEqual(abs(int(got[0]) - int(round(avg[0]))), 2)
        self.assertLessEqual(abs(int(got[1]) - int(round(avg[1]))), 2)
        # a different block must not leak into this chroma sample
        self.assertNotEqual(tuple(int(x) for x in uv[1, 1]), tuple(int(x) for x in got))

    def test_rows_are_top_down(self):
        h = w = 4
        img = np.zeros((h, w, 3), np.uint8)
        img[0, :, 0] = 255          # top row red
        img[-1, :, 2] = 255         # bottom row blue
        y, _uv = self._convert(img)
        red_y = int(round(bt709_codes((255, 0, 0))[0]))
        blue_y = int(round(bt709_codes((0, 0, 255))[0]))
        self.assertLessEqual(abs(int(y[0, 0]) - red_y), 2)
        self.assertLessEqual(abs(int(y[-1, 0]) - blue_y), 2)
