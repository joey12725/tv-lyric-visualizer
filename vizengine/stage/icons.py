"""Bouncing icons: an overlay used instead of lyrics.

An icon is a shape with transparency (a built-in drawn here, or a PNG/SVG from config/icons/)
turned into a signed distance field and stored in the same atlas the letters use. Each bouncing
icon is then one more instance in the field pass, so Deflect, the wake and burn-in, the rim,
polarity and Window treat it exactly as they treat a letter, in the character of the current look.

Motion is the old screensaver's: straight lines and wall bounces, sized to the icon. Speed follows
the tempo, beats give a small squash, a wall hit sends a ripple into the picture and changes the
icon's colour, and a corner hit (both walls inside a short window) is the rare big event (visual B
floods the screen, or a shockwave, or a sweep of the icon's colour). Nothing here is per song.

Two distance fields are kept for an icon. The coarse one goes in the glyph atlas and through the
half-resolution field pass, which is all Deflect, the wake and burn-in need. The fine one (HI_EM
px per em, a narrow band round the outline) is sampled by the composite at full resolution, so the
outline itself is as sharp as the output, whatever the size of the field.

The built-in shapes are original and deliberately plain. No logo or trademark is shipped; a
personal copy of one goes in config/icons/.
"""
from __future__ import annotations

import colorsys
import io
import math
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np

from .fonts import ATLAS_SIZE, SPREAD_EM
from .planner import Rng
from . import spring

ICON_EM = 144                       # raster px per em (the icon's larger side is 1 em)
_SS = 2                             # supersampling of the mask before the distance transform
_SPREAD = int(round(SPREAD_EM * ICON_EM))
BITMAP = ICON_EM + 2 * _SPREAD      # side of the stored SDF bitmap
QUAD_EM = BITMAP / ICON_EM          # side of the instance quad, in em
MAX_ICONS = 6
MAX_RIPPLES = 6
CORNER_WINDOW = 0.16                # s between the two wall hits that still counts as a corner
HI_EM = 512                         # fine field: px per em ...
HI_SPREAD_EM = 0.125                # ... and the distance kept each side of the outline
_HI_PAD = int(round(HI_SPREAD_EM * HI_EM))
HI_SIDE = HI_EM + 2 * _HI_PAD       # side of the fine field
HI_QUAD_EM = HI_SIDE / HI_EM
CORNER_EFFECTS = ("flood", "shockwave", "burst", "off")
COLOR_MODES = ("random", "cycle", "room", "off")
SHOCK_SECONDS = 1.9                 # a corner shockwave crosses the picture in this long
BURST_SECONDS = 3.4                 # a corner colour sweep: across in about 1.5 s, then it fades
BUILTIN_DIR = Path(__file__).resolve().parent.parent / "data" / "icons"
USER_DIR = Path(__file__).resolve().parents[2] / "config" / "icons"
_EXTS = (".png", ".svg", ".webp")


# --------------------------------------------------------------------------- shapes
def _poly(draw, pts, n, fill=255):
    draw.polygon([((x + 0.5) * n, (y + 0.5) * n) for x, y in pts], fill=fill)


def _ell(draw, cx, cy, rx, ry, n, fill=255):
    draw.ellipse([(cx - rx + 0.5) * n, (cy - ry + 0.5) * n, (cx + rx + 0.5) * n, (cy + ry + 0.5) * n], fill=fill)


def _rect(draw, x0, y0, x1, y1, n, fill=255):
    draw.rectangle([(x0 + 0.5) * n, (y0 + 0.5) * n, (x1 + 0.5) * n, (y1 + 0.5) * n], fill=fill)


def _draw_badge(d, n):
    """A rounded disc-style badge reading TV (the letters are cut out of it)."""
    _ell(d, 0.0, 0.0, 0.50, 0.30, n)
    _rect(d, -0.305, -0.150, -0.045, -0.062, n, 0)                      # T: bar
    _rect(d, -0.219, -0.150, -0.131, 0.160, n, 0)                       # T: stem
    _poly(d, [(0.015, -0.150), (0.112, -0.150), (0.170, 0.040), (0.228, -0.150), (0.325, -0.150),
              (0.218, 0.160), (0.122, 0.160)], n, 0)                    # V


def _draw_star(d, n):
    pts = []
    for i in range(10):
        r = 0.52 if i % 2 == 0 else 0.225
        a = -math.pi / 2 + i * math.pi / 5
        pts.append((r * math.cos(a), r * math.sin(a) + 0.03))
    _poly(d, pts, n)


def _draw_heart(d, n):
    pts = []
    for i in range(96):
        t = 2 * math.pi * i / 96
        x = 16 * math.sin(t) ** 3
        y = -(13 * math.cos(t) - 5 * math.cos(2 * t) - 2 * math.cos(3 * t) - math.cos(4 * t))
        pts.append((x / 34.0, y / 34.0 - 0.04))
    _poly(d, pts, n)


def _draw_note(d, n):
    _ell(d, -0.13, 0.33, 0.20, 0.145, n)                                 # head
    _rect(d, -0.005, -0.47, 0.072, 0.33, n)                              # stem
    _poly(d, [(0.072, -0.47), (0.20, -0.36), (0.33, -0.19), (0.33, 0.03), (0.25, 0.10),
              (0.27, -0.07), (0.19, -0.18), (0.072, -0.24)], n)          # flag


def _draw_ghost(d, n):
    _ell(d, 0.0, -0.10, 0.37, 0.37, n)                                   # dome
    _rect(d, -0.37, -0.10, 0.37, 0.33, n)                                # body
    for cx in (-0.247, 0.0, 0.247):                                      # scalloped hem
        _ell(d, cx, 0.33, 0.1235, 0.13, n)
    for cx in (-0.14, 0.14):                                             # eyes
        _ell(d, cx, -0.12, 0.068, 0.092, n, 0)


def _draw_bolt(d, n):
    _poly(d, [(0.10, -0.50), (-0.30, 0.06), (-0.04, 0.06), (-0.16, 0.50), (0.30, -0.10),
              (0.03, -0.10), (0.22, -0.50)], n)


def _draw_moon(d, n):
    _ell(d, 0.0, 0.0, 0.48, 0.48, n)
    _ell(d, 0.20, -0.12, 0.40, 0.40, n, 0)


BUILTINS = [
    ("badge", "TV badge", _draw_badge),
    ("star", "Star", _draw_star),
    ("heart", "Heart", _draw_heart),
    ("note", "Note", _draw_note),
    ("ghost", "Ghost", _draw_ghost),
    ("bolt", "Bolt", _draw_bolt),
    ("moon", "Moon", _draw_moon),
]
DEFAULT_ICON = "badge"              # the built-in fallback
PREFERRED_ICON = "default"             # a file of this name in the user folder is the default icon


# --------------------------------------------------------------------------- mask -> SDF
def _edt_sq(mask, radius):
    """Squared distance from every pixel to the nearest True pixel, exact up to ``radius``."""
    big = float(radius + 1)
    g = np.where(mask, 0.0, big).astype(np.float32)
    w = g.shape[1]
    for x in range(1, w):
        np.minimum(g[:, x], g[:, x - 1] + 1.0, out=g[:, x])
    for x in range(w - 2, -1, -1):
        np.minimum(g[:, x], g[:, x + 1] + 1.0, out=g[:, x])
    np.minimum(g, big, out=g)
    g2 = g * g
    out = g2.copy()
    for dy in range(1, radius + 1):
        dd = float(dy * dy)
        np.minimum(out[dy:], g2[:-dy] + dd, out=out[dy:])
        np.minimum(out[:-dy], g2[dy:] + dd, out=out[:-dy])
    return out


def mask_to_sdf(mask):
    """Boolean mask (content box, ICON_EM * _SS square, already fitted and centred) -> the uint8
    SDF bitmap in the atlas encoding (128 = outline, brighter inside, SPREAD_EM each way)."""
    n = ICON_EM * _SS
    pad = _SPREAD * _SS
    full = np.zeros((n + 2 * pad, n + 2 * pad), dtype=bool)
    full[pad:pad + n, pad:pad + n] = mask
    r = pad
    d_out = np.sqrt(_edt_sq(full, r))            # outside pixels: distance to the shape
    d_in = np.sqrt(_edt_sq(~full, r))            # inside pixels: distance to the outside
    sd = np.where(full, d_in - 0.5, 0.5 - d_out)
    s = sd.reshape(BITMAP, _SS, BITMAP, _SS).mean(axis=(1, 3)) / (_SS * ICON_EM)     # em
    return np.clip(np.round(128.0 + s / SPREAD_EM * 127.5), 0, 255).astype(np.uint8)


def fit_mask(alpha, n=ICON_EM * _SS):
    """Any 2-D coverage array (0..1) -> (mask, half_w_em, half_h_em): the shape cropped to its
    bounding box, scaled so its larger side is one em (n px), centred in the content box."""
    from PIL import Image
    a = np.asarray(alpha, dtype=np.float32)
    ys, xs = np.nonzero(a > 0.5)
    if len(xs) < 4:
        return None
    x0, x1, y0, y1 = xs.min(), xs.max() + 1, ys.min(), ys.max() + 1
    crop = a[y0:y1, x0:x1]
    cw, ch = x1 - x0, y1 - y0
    f = n / float(max(cw, ch))
    tw, th = max(2, int(round(cw * f))), max(2, int(round(ch * f)))
    img = Image.fromarray(np.clip(crop * 255.0, 0, 255).astype(np.uint8), "L").resize((tw, th), Image.LANCZOS)
    mask = np.zeros((n, n), dtype=bool)
    ox, oy = (n - tw) // 2, (n - th) // 2
    mask[oy:oy + th, ox:ox + tw] = np.asarray(img) > 127
    return mask, 0.5 * tw / n, 0.5 * th / n


def hi_sdf(alpha):
    """Any 2-D coverage array -> the fine field: float16 (HI_SIDE, HI_SIDE), signed distance in em
    (+ inside), kept to HI_SPREAD_EM each side of the outline. None when there is no shape."""
    fitted = fit_mask(alpha, HI_EM)
    if fitted is None:
        return None
    full = np.zeros((HI_SIDE, HI_SIDE), dtype=bool)
    full[_HI_PAD:_HI_PAD + HI_EM, _HI_PAD:_HI_PAD + HI_EM] = fitted[0]
    d_out = np.sqrt(_edt_sq(full, _HI_PAD))
    d_in = np.sqrt(_edt_sq(~full, _HI_PAD))
    sd = np.where(full, d_in - 0.5, 0.5 - d_out)
    # the mask is one bit a texel: a small blur takes the stair-steps out of slanted edges
    p = np.pad(sd, 1, mode="edge")
    sd = (4.0 * sd + 2.0 * (p[:-2, 1:-1] + p[2:, 1:-1] + p[1:-1, :-2] + p[1:-1, 2:])
          + p[:-2, :-2] + p[:-2, 2:] + p[2:, :-2] + p[2:, 2:]) / 16.0
    return np.clip(sd / HI_EM, -HI_SPREAD_EM, HI_SPREAD_EM).astype(np.float16)


def _builtin_alpha(draw_fn, n=ICON_EM * _SS * 2):
    from PIL import Image, ImageDraw
    img = Image.new("L", (n, n), 0)               # drawn larger than needed, then fitted
    draw_fn(ImageDraw.Draw(img), n)
    return np.asarray(img, dtype=np.float32) / 255.0


def _builtin_mask(draw_fn):
    return fit_mask(_builtin_alpha(draw_fn))


MAX_FILE_BYTES = 8 * 1024 * 1024    # an icon file larger than this is not opened
MAX_PIXELS = 16_000_000             # nor decoded when it holds more pixels (4000 x 4000)
SVG_TIMEOUT = 3.0                   # s; the conversion runs on the render thread


def _svg_to_png(path):
    """SVG -> PNG bytes with librsvg, which runs no scripts and loads nothing from outside the
    file's own folder (no network). There is deliberately no ImageMagick fallback: its SVG reader
    can follow references to other local files and to URLs."""
    exe = shutil.which("rsvg-convert")
    if not exe:
        raise RuntimeError("no SVG converter (install librsvg for rsvg-convert)")
    cmd = [exe, "-w", "768", "-h", "768", "-a", "-f", "png", str(path)]
    return subprocess.run(cmd, capture_output=True, timeout=SVG_TIMEOUT, check=True,
                          stdin=subprocess.DEVNULL).stdout


def _file_alpha(path):
    """Coverage of an image file: its alpha channel, or (opaque images) its difference from the
    colour of its corners."""
    from PIL import Image
    if os.path.getsize(path) > MAX_FILE_BYTES:
        raise ValueError("file too large")
    if str(path).lower().endswith(".svg"):
        img = Image.open(io.BytesIO(_svg_to_png(path)))
    else:
        img = Image.open(path)
    if img.size[0] * img.size[1] > MAX_PIXELS:      # checked before any pixel is decoded
        raise ValueError(f"image too large ({img.size[0]} x {img.size[1]})")
    img = img.convert("RGBA")
    if max(img.size) > 1024:
        img.thumbnail((1024, 1024), Image.LANCZOS)
    px = np.asarray(img, dtype=np.float32) / 255.0
    a = px[..., 3]
    if a.min() > 0.98:                            # no transparency: key out the background colour
        rgb = px[..., :3]
        bg = np.median(np.stack([rgb[0, 0], rgb[0, -1], rgb[-1, 0], rgb[-1, -1]]), axis=0)
        a = (np.abs(rgb - bg).max(axis=2) > 0.14).astype(np.float32)
    return a


class Icon:
    __slots__ = ("id", "name", "builtin", "sdf", "hw", "hh", "uv", "gen", "src", "_hi")

    def __init__(self, icon_id, name, builtin, sdf, hw, hh, src=None):
        self.id, self.name, self.builtin = icon_id, name, builtin
        self.sdf, self.hw, self.hh = sdf, hw, hh
        self.uv = None
        self.gen = -1
        self.src = src                  # a callable giving the coverage again, for the fine field
        self._hi = None

    def hi(self):
        """The fine field (see hi_sdf), made on first use; None if it cannot be made."""
        if self._hi is None and self.src is not None:
            try:
                self._hi = hi_sdf(self.src())
            except Exception as exc:
                print(f"icons: fine outline of {self.id!r} failed ({type(exc).__name__})", file=sys.stderr)
            self.src = None
        return self._hi


def _slug(stem):
    return re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-") or "icon"


class IconLibrary:
    """The built-in shapes plus whatever is in the user folder; SDFs are made on first use."""

    def __init__(self, book, user_dir=None):
        self.book = book
        self.user_dir = Path(os.environ.get("VIZ_ICONS_DIR") or user_dir or USER_DIR)
        self._icons: dict[str, Icon] = {}
        self._failed: set[str] = set()
        self._files: dict[str, Path] = {}
        self._scanned = None
        self.scan()

    def scan(self):
        files = {}
        for root, prefix in ((BUILTIN_DIR, ""), (self.user_dir, "")):
            try:
                names = sorted(os.listdir(root))
            except OSError:
                continue
            for f in names:
                if f.lower().endswith(_EXTS) and not f.startswith("."):
                    slug = prefix + _slug(os.path.splitext(f)[0])
                    if slug in {b[0] for b in BUILTINS}:
                        slug += "-file"
                    files.setdefault(slug, Path(root) / f)
        self._files = files

    def catalog(self):
        """[{"id", "name", "builtin"}]: built-ins first, then files by name."""
        self.scan()
        out = [{"id": i, "name": n, "builtin": True} for i, n, _ in BUILTINS]
        out += [{"id": s, "name": p.stem, "builtin": False} for s, p in sorted(self._files.items())]
        return out

    def default_id(self):
        """The icon used until one is chosen: a user file named "default" when it is there, else the
        built-in badge."""
        self.scan()
        return PREFERRED_ICON if PREFERRED_ICON in self._files else DEFAULT_ICON

    def _load(self, icon_id):
        for i, n, fn in BUILTINS:
            if i == icon_id:
                mask, hw, hh = _builtin_mask(fn)
                return Icon(i, n, True, mask_to_sdf(mask), hw, hh, src=lambda fn=fn: _builtin_alpha(fn, 1280))
        path = self._files.get(icon_id)
        if path is None:
            self.scan()
            path = self._files.get(icon_id)
        if path is None:
            return None
        alpha = _file_alpha(path)
        fitted = fit_mask(alpha)
        if fitted is None:
            raise ValueError("no visible shape")
        mask, hw, hh = fitted
        return Icon(icon_id, path.stem, False, mask_to_sdf(mask), hw, hh, src=lambda: alpha)

    def get(self, icon_id):
        """The icon, present in the atlas for the current generation. Unknown or broken icons
        fall back to the default shape."""
        ic = self._icons.get(icon_id)
        if ic is None and icon_id not in self._failed:
            try:
                ic = self._load(icon_id)
            except Exception as exc:
                print(f"icons: {icon_id!r} could not be loaded ({type(exc).__name__}: {str(exc)[:160]})",
                      file=sys.stderr)
                ic = None
            if ic is None:
                if len(self._failed) >= 256:         # ids come from the page: do not remember without end
                    self._failed.clear()
                self._failed.add(icon_id)
            else:
                self._icons[icon_id] = ic
        if ic is None:
            if icon_id == DEFAULT_ICON:
                raise RuntimeError("built-in icon failed to load")
            return self.get(DEFAULT_ICON)
        if ic.gen != self.book.generation or ic.uv is None:
            g = self.book.store_bitmap(ic.sdf)
            ic.gen = self.book.generation            # read after storing: storing may have wiped
            ic.uv = (g.u / ATLAS_SIZE, g.v / ATLAS_SIZE, (g.u + g.w) / ATLAS_SIZE, (g.v + g.h) / ATLAS_SIZE)
        return ic


# --------------------------------------------------------------------------- colours
def _luma3(c):
    return 0.2126 * float(c[0]) + 0.7152 * float(c[1]) + 0.0722 * float(c[2])


def contrast_index(palette, current, env):
    """Index of the palette colour that steps off the picture.

    env is (luma, hue 0..1) or None. Prefers a hue gap of at least a sixth of a turn and a luma
    gap of 0.12; otherwise the largest gap there is. Never returns ``current`` when another
    colour exists."""
    el = eh = None
    if env is not None:
        el, eh = float(env[0]), float(env[1])
    n = len(palette)
    cur = current % n if n else 0
    best_i, best = cur, -1e9
    for i, c in enumerate(palette):
        if n > 1 and i == cur:
            continue
        r, g, b = (min(max(float(x), 0.0), 1.0) for x in c[:3])
        h, _s, _v = colorsys.rgb_to_hsv(r, g, b)
        luma = _luma3((r, g, b))
        if eh is None:
            dh = 0.5
        else:
            dh = abs(h - eh) % 1.0
            dh = min(dh, 1.0 - dh)
        dl = 0.5 if el is None else abs(luma - el)
        score = dh * 3.0 + dl
        if dh >= 1.0 / 6.0 and dl >= 0.12:
            score += 2.0
        if score > best:
            best, best_i = score, i
    return best_i


# A wall hit stays inside this much of a turn of the family's own hue. Near-white stops
# have no hue of their own; they used to be spun from h = 0 and the logo went orange on a
# blue picture, or stayed grey because the source saturation was ~0.
_FAMILY = 0.20
# spaced so a hit moves at least a tenth of the wheel, and light/dark alternates
_ICON_TURNS = (-0.20, 0.10, -0.10, 0.20, 0.00, 0.16)
_ICON_SATS = (0.90, 0.84, 0.92, 0.78, 0.88, 0.80)
_ICON_VALS = (1.00, 0.74, 0.98, 0.72, 0.90, 0.80)


def family_anchor(look_pal):
    """Hue of the ramp stop that actually has a colour. Near-black and near-white are skipped:
    their hue is noise. Returns 0 when the whole ramp is grey."""
    best_s, best_h = -1.0, 0.0
    for row in look_pal:
        r, g, b = (min(max(float(x), 0.0), 1.0) for x in row[:3])
        h, s, v = colorsys.rgb_to_hsv(r, g, b)
        if v < 0.15:
            continue
        score = s * min(v, 0.85)
        if score > best_s:
            best_s, best_h = score, h
    return best_h


def icon_palette(look_pal, seed):
    """Six bright colours in the look's family, in a fixed order that starts at a seeded place.

    look_pal: (5, 3) dark -> light. Every colour is saturated and within ``_FAMILY`` of the
    ramp's own hue, so a hit on a near-white line-art palette still changes the logo and still
    belongs to that picture. A warm family does not wrap backwards through red into magenta.
    """
    anchor = family_anchor(look_pal)
    warm = anchor < 0.16
    base = []
    for turn, s, v in zip(_ICON_TURNS, _ICON_SATS, _ICON_VALS):
        step = max(-_FAMILY, min(_FAMILY, turn))
        h = anchor + step
        # a warm family bounces back into itself instead of wrapping into magenta,
        # and instead of several turns stacking on pure red
        if warm and h < 0.0:
            h = -h
        elif h >= 1.0:
            h -= 1.0
        elif h < 0.0:
            h += 1.0
        base.append(np.array(colorsys.hsv_to_rgb(h, s, v)))
    k = int(Rng(seed).next() * len(base)) % len(base)
    return base[k:] + base[:k]


def _hue_gap(a, b):
    """Shortest hue distance, 0..0.5. Grey has no hue and counts as a full step."""
    def hue(c):
        r, g, b = (min(max(float(x), 0.0), 1.0) for x in c[:3])
        h, s, _v = colorsys.rgb_to_hsv(r, g, b)
        return h, s
    ha, sa = hue(a)
    hb, sb = hue(b)
    if sa < 0.15 or sb < 0.15:
        return 0.5
    d = abs(ha - hb) % 1.0
    return min(d, 1.0 - d)


def pick_hit_color(palette, current, mode, rng_next):
    """Index to switch to on a wall hit. Never the current one, and at least a tenth
    of the wheel away when the palette has such a colour, so the change reads."""
    n = len(palette)
    cur_i = int(current) % n if n else 0
    if n < 2:
        return cur_i
    far = [i for i in range(n) if i != cur_i and _hue_gap(palette[cur_i], palette[i]) >= 0.10]
    pool = far or [i for i in range(n) if i != cur_i]
    if mode == "random":
        return pool[int(rng_next() * len(pool)) % len(pool)]
    nxt = (cur_i + 1) % n
    if nxt not in pool:
        nxt = pool[0]
    return nxt


def room_palette(colors):
    """The colours of a palette message as icon colours: kept as they are but for brightness
    (an icon colour has to read on a dark picture). None when there are fewer than two."""
    out = []
    for c in colors or []:
        r, g, b = (min(max(float(x), 0.0), 1.0) for x in c[:3])
        h, s, v = colorsys.rgb_to_hsv(r, g, b)
        col = np.array(colorsys.hsv_to_rgb(h, s, max(v, 0.9)))
        if not any(float(np.abs(col - o).max()) < 0.06 for o in out):
            out.append(col)
    return out if len(out) >= 2 else None


# --------------------------------------------------------------------------- the bounce
class Body:
    def __init__(self, p, d, col):
        self.p = np.array(p, dtype=np.float64)
        self.d = np.array(d, dtype=np.float64)       # unit direction of travel
        self.col_i = col
        self.col = None                              # current colour (eased towards the palette entry)
        self.sq = spring.Spring2((1.0, 1.0), w=17.0, z=0.34)     # squash: scale along x and y
        self.pol = 1.0
        self.pol_x = spring.Spring(1.0, w=9.0, z=1.0)
        self.hit_x = -1e9                            # time of the last hit on a left/right wall
        self.hit_y = -1e9
        self.flash = 0.0                             # highlight after a hit, decays
        self.cornered = -1e9
        self.rush = 0.0                              # extra speed (px/s) while a corner test runs


class IconLayer:
    """State and physics of the bouncing icons. All coordinates are output pixels, y down."""

    def __init__(self, library: IconLibrary, width, height, seed=0x1C0):
        self.lib = library
        self.W, self.H = float(width), float(height)
        self.icon_id = library.default_id()
        self.count = 1
        self.distort = 0.35
        self.corner_effect = "flood"                 # what a corner hit does: see CORNER_EFFECTS
        self.color_mode = "random"                   # what a side hit does to the colour: COLOR_MODES
        self.shock = None                            # {"c", "t"}: a corner shockwave in flight
        self.burst = None                            # {"c", "t", "col"}: a corner colour sweep
        self._test = None                            # a corner test in progress
        self._test_want = None
        self.seed = seed
        self.bodies: list[Body] = []
        self.ripples: list[dict] = []
        self.speed = spring.Spring(self.W * 0.105, w=1.2, z=1.0)
        self.clock = 0.0
        self.flood_until = -1e9
        self.flood_c = np.array([self.W * 0.5, self.H * 0.5])
        self.corner_hits = 0
        self.wall_hits = 0
        self._last_phase = 0.0
        self._last_onset = 0.0
        self._last_beat = -1e9
        self._rng = Rng(seed)
        self._em = self.H * 0.18
        self.events: list[str] = []                  # "wall" / "corner" / "bump" since the last update

    # ---------------------------------------------------------------- configuration
    def configure(self, icon=None, count=None, distort=None, corner=None, color=None):
        if icon:
            self.icon_id = str(icon)
        if corner in CORNER_EFFECTS:
            self.corner_effect = corner
        if color in COLOR_MODES:
            self.color_mode = color
        if count is not None:
            try:
                self.count = int(min(MAX_ICONS, max(1, int(count))))
            except (TypeError, ValueError):
                pass
        if distort is not None:
            try:
                self.distort = float(min(1.0, max(0.0, float(distort))))
            except (TypeError, ValueError):
                pass

    def reset(self):
        self.bodies = []
        self.ripples = []
        self.flood_until = -1e9
        self.shock = self.burst = self._test = None

    def _spawn(self, k, ncol):
        rng = self._rng
        hw, hh = self._half()
        for _ in range(24):
            p = (rng.range(hw + 2, self.W - hw - 2), rng.range(hh + 2, self.H - hh - 2))
            if all(math.hypot(p[0] - b.p[0], p[1] - b.p[1]) > 2.2 * max(hw, hh) for b in self.bodies):
                break
        a = math.radians(rng.range(28.0, 58.0))      # never nearly parallel to a wall
        d = (math.cos(a) * (1 if rng.next() < 0.5 else -1), math.sin(a) * (1 if rng.next() < 0.5 else -1))
        return Body(p, d, (int(rng.next() * max(ncol, 1)) + k) % max(ncol, 1))

    def _half(self):
        ic = self.lib.get(self.icon_id)
        return ic.hw * self._em, ic.hh * self._em

    def aim(self, what="corner", lead=1.5, body=0):
        """Test aid: put one icon on a course that reaches the bottom-right corner (or the right
        wall) ``lead`` seconds from now at the current speed."""
        if not self.bodies:
            return
        b = self.bodies[min(body, len(self.bodies) - 1)]
        hw, hh = self._half()
        d = np.array([1.0, 1.0 if what == "corner" else 0.35])
        d /= np.linalg.norm(d)
        tx = self.W - hw
        ty = self.H - hh if what == "corner" else self.H * 0.55
        b.d = d
        b.p = np.array([tx, ty]) - d * max(self.speed.x, 1.0) * lead / (1.0 if what == "corner" else d[0])
        if what != "corner":
            b.p[1] = min(max(b.p[1], hh + 2), self.H - hh - 2)

    def corner_test(self, within=3.0):
        """The page's "corner test": turn the first icon, from where it is, towards a corner and
        hurry it so that it arrives within ``within`` seconds. Nothing jumps. Returns the time."""
        if not self.bodies:
            self._test_want = within                 # not on screen yet: done on the first update
            return within
        self._test_want = None
        b = self.bodies[0]
        hw, hh = self._half()
        best = None
        for cx in (hw, self.W - hw):
            for cy in (hh, self.H - hh):
                dx, dy = cx - b.p[0], cy - b.p[1]
                dist = math.hypot(dx, dy)
                if dist < 0.15 * self.H:
                    continue                         # it is in that corner already
                # prefer a diagonal run (a course along a wall shows nothing) and a short one
                score = min(abs(dx), abs(dy)) / max(abs(dx), abs(dy), 1.0) - 0.3 * dist / math.hypot(self.W, self.H)
                if best is None or score > best[0]:
                    best = (score, dx, dy, dist)
        if best is None:
            return 0.0
        _, dx, dy, dist = best
        b.d = np.array([dx, dy]) / dist
        v = max(self.speed.x, 1.0)
        secs = min(dist / v, within)
        b.rush = max(dist / max(secs, 0.2) - v, 0.0)
        self._test = {"body": b, "until": self.clock + secs + 1.0}
        return secs

    # ---------------------------------------------------------------- one frame
    def update(self, dt, feats, beat_s, presence, palette, lum_at, room=None, chroma_at=None, contrast=False):
        """Advance the simulation. feats: audio features; beat_s: seconds per beat (None if unknown);
        palette: the icon colours; room: the colours of the palette message, if any (colour mode "room").

        contrast: a wall hit picks the palette colour that differs most from the picture under the
        icon (user colours). chroma_at(x, y) -> (luma, hue) or None."""
        self._chroma_at = chroma_at
        self._contrast = bool(contrast)
        self.events = []
        self.clock += dt
        now = self.clock
        f = feats or {}
        n = self.count
        if self.color_mode == "room" and room is not None and len(room) >= 2:
            palette = room
        # the larger side of the icon: 14 to 18 % of the width of a 16:9 picture
        self._em = self.H * (0.25 + 0.068 * presence) / (1.0 + 0.14 * (n - 1))
        if len(self.bodies) > n:
            self.bodies = self.bodies[:n]
        while len(self.bodies) < n:
            self.bodies.append(self._spawn(len(self.bodies), len(palette)))
        if self._test_want is not None:
            self.corner_test(self._test_want)
        test = self._test
        if test is not None and (now > test["until"] or test["body"] not in self.bodies):
            self._end_test()
        hw, hh = self._half()
        rad = 0.5 * (hw + hh)

        # --- tempo -> speed; beats (or, without a beat grid, the audio's own onsets) -> squash
        has_audio = bool(f.get("has_audio", True))
        has_beats = bool(f.get("has_beats", False)) and beat_s
        energy = float(f.get("energy", 0.3))
        bpm = 60.0 / beat_s if has_beats else 84.0 + 60.0 * min(max(energy, 0.0), 1.0)
        target = self.W * 0.105 * (min(max(bpm, 50.0), 190.0) / 110.0) ** 0.8
        target = min(max(target, self.W * 0.05), self.W * 0.155)       # at most ~9 px a frame at 30 fps
        v = self.speed.update(dt, g=target)
        phase = float(f.get("beat_phase", 0.0))
        onset = float(f.get("onset", 0.0))
        beat = 0.0
        if has_beats and has_audio:
            if phase < self._last_phase - 0.5:
                beat = 0.6 + 0.5 * float(f.get("bass", 0.0))
        elif has_audio and onset > 0.55 and self._last_onset <= 0.55 and now - self._last_beat > 0.2:
            beat = 0.45 + 0.6 * onset
        self._last_phase, self._last_onset = phase, onset
        if beat > 0.0:
            self._last_beat = now
            for b in self.bodies:
                b.sq.v += np.array([1.1, -1.5]) * beat          # a short, small squash (about 6 %)

        # --- travel and walls
        for b in self.bodies:
            if b.col is None:
                b.col = np.array(palette[b.col_i % len(palette)], dtype=np.float64)
            b.p += b.d * (v + b.rush) * dt
            if self._test is None or self._test["body"] is not b:
                b.rush *= math.exp(-dt / 0.3)
            hit = None
            if b.p[0] < hw and b.d[0] < 0:
                b.p[0], b.d[0], hit = 2 * hw - b.p[0], -b.d[0], ("x", 0.0, b.p[1])
            elif b.p[0] > self.W - hw and b.d[0] > 0:
                b.p[0], b.d[0], hit = 2 * (self.W - hw) - b.p[0], -b.d[0], ("x", self.W, b.p[1])
            if hit:
                self._wall(b, hit, now, palette)
            hit = None
            if b.p[1] < hh and b.d[1] < 0:
                b.p[1], b.d[1], hit = 2 * hh - b.p[1], -b.d[1], ("y", b.p[0], 0.0)
            elif b.p[1] > self.H - hh and b.d[1] > 0:
                b.p[1], b.d[1], hit = 2 * (self.H - hh) - b.p[1], -b.d[1], ("y", b.p[0], self.H)
            if hit:
                self._wall(b, hit, now, palette)
            b.p[0] = min(max(b.p[0], hw), max(hw, self.W - hw))
            b.p[1] = min(max(b.p[1], hh), max(hh, self.H - hh))

        # --- icons bounce off each other (equal masses: they swap the velocity along the contact)
        for i in range(len(self.bodies)):
            for j in range(i + 1, len(self.bodies)):
                a, c = self.bodies[i], self.bodies[j]
                q = c.p - a.p
                dist = float(np.linalg.norm(q))
                if dist < 1e-3 or dist > 1.84 * rad:
                    continue
                nrm = q / dist
                rel = float(np.dot(a.d - c.d, nrm))
                if rel > 0.0:
                    a.d = a.d - rel * nrm
                    c.d = c.d + rel * nrm
                    for b in (a, c):
                        ln = float(np.linalg.norm(b.d))
                        b.d = b.d / ln if ln > 1e-6 else -nrm
                        # keep off the axes so nobody ends up sliding along a wall
                        for ax in (0, 1):
                            if abs(b.d[ax]) < 0.22:
                                b.d[ax] = 0.22 if b.d[ax] >= 0 else -0.22
                                b.d /= np.linalg.norm(b.d)
                        b.sq.v += np.array([-2.0 * abs(nrm[0]) + 1.2 * abs(nrm[1]),
                                            -2.0 * abs(nrm[1]) + 1.2 * abs(nrm[0])])
                        b.flash = max(b.flash, 0.5)
                    self._ripple(a.p + nrm * dist * 0.5, 0.45, now)
                    self.events.append("bump")
                push = 0.5 * (1.84 * rad - dist)
                a.p -= nrm * push
                c.p += nrm * push

        # --- springs, colour, polarity
        ca = 1.0 - math.pow(0.5, dt / 0.07)
        for b in self.bodies:
            b.sq.update(dt, g=(1.0, 1.0))
            b.sq.x = np.clip(b.sq.x, 0.72, 1.3)
            b.col += (np.array(palette[b.col_i % len(palette)]) - b.col) * ca
            b.flash *= math.exp(-dt / 0.28)
            lum = lum_at(b.p[0], b.p[1], 2 * hw, 2 * hh)
            if lum is not None:
                if b.pol > 0.5 and lum > 0.68:
                    b.pol = 0.0
                elif b.pol < 0.5 and lum < 0.46:
                    b.pol = 1.0
            b.pol_x.update(dt, g=b.pol)
        self.ripples = [r for r in self.ripples if now - r["t"] < 2.4][-MAX_RIPPLES:]
        if self.shock is not None and now - self.shock["t"] > SHOCK_SECONDS:
            self.shock = None
        if self.burst is not None and now - self.burst["t"] > BURST_SECONDS:
            self.burst = None

    def _end_test(self):
        """The corner test is over (it arrived, or was knocked off course): leave on a diagonal,
        because the straight run to a corner can lie almost along a wall."""
        b = self._test["body"]
        self._test = None
        a = math.radians(self._rng.range(30.0, 56.0))
        sx = 1.0 if b.p[0] < self.W * 0.5 else -1.0
        sy = 1.0 if b.p[1] < self.H * 0.5 else -1.0
        if abs(b.d[0]) < 0.4 or abs(b.d[1]) < 0.4:
            b.d = np.array([math.cos(a) * sx, math.sin(a) * sy])

    def _wall(self, b, hit, now, palette):
        axis, x, y = hit
        ncol = len(palette)
        self.wall_hits += 1
        self.events.append("wall")
        if axis == "x":
            b.hit_x = now
            b.sq.v += np.array([-4.6, 2.6])           # flattens against the wall, bulges sideways
        else:
            b.hit_y = now
            b.sq.v += np.array([2.6, -4.6])
        b.flash = 1.0
        if ncol > 1 and self.color_mode != "off":
            if getattr(self, "_contrast", False):
                env = self._chroma_at(b.p[0], b.p[1]) if getattr(self, "_chroma_at", None) else None
                b.col_i = contrast_index(palette, b.col_i, env)
            else:
                b.col_i = pick_hit_color(palette, b.col_i, self.color_mode, self._rng.next)
        self._ripple((x, y), 1.0, now)
        if abs(b.hit_x - b.hit_y) <= CORNER_WINDOW and now - b.cornered > 1.0:
            b.cornered = now
            self.corner_hits += 1
            self.events.append("corner")
            self.flood_c = np.array([0.0 if b.p[0] < self.W * 0.5 else self.W,
                                     0.0 if b.p[1] < self.H * 0.5 else self.H])
            self.flood_until = now + 1e-6             # the stage sets the real length (bars)
            c = (float(self.flood_c[0]), float(self.flood_c[1]))
            if self.corner_effect == "shockwave":
                self.shock = {"c": c, "t": now}
            else:
                self._ripple(self.flood_c, 1.6, now)
            if self.corner_effect == "burst":
                self.burst = {"c": c, "t": now, "col": np.array(palette[b.col_i % ncol], dtype=np.float64)}
            if self._test is not None and self._test["body"] is b:
                self._end_test()

    def _ripple(self, c, amp, now):
        self.ripples.append({"c": (float(c[0]), float(c[1])), "t": now, "amp": float(amp)})

    def corner_soon(self, horizon=6.0):
        """Seconds until an icon is due in a corner (straight-line look-ahead), else None. Lets the
        host start visual B before the flood needs it."""
        v = max(self.speed.x, 1.0)
        hw, hh = self._half()
        best = None
        for b in self.bodies:
            tx = ((self.W - hw - b.p[0]) if b.d[0] > 0 else (b.p[0] - hw)) / max(abs(b.d[0]) * v, 1e-3)
            ty = ((self.H - hh - b.p[1]) if b.d[1] > 0 else (b.p[1] - hh)) / max(abs(b.d[1]) * v, 1e-3)
            if abs(tx - ty) <= CORNER_WINDOW * 1.5 and min(tx, ty) < horizon:
                best = min(tx, ty) if best is None else min(best, min(tx, ty))
        return best

    # ---------------------------------------------------------------- output
    def instances(self, look, dials, n_floats):
        """One field instance per icon, styled as the look styles its letters."""
        ic = self.lib.get(self.icon_id)
        rows = np.zeros((len(self.bodies), n_floats), np.float32)
        style = look["style"]
        liquid = dials.get("liquid", 0.5)
        bleed = dials.get("bleed", 0.5)
        k = 22.0 - 12.0 * liquid
        q = QUAD_EM * self._em
        for j, b in enumerate(self.bodies):
            sx, sy = float(b.sq.x[0]), float(b.sq.x[1])
            w, h = q * sx, q * sy
            rows[j, 0:6] = (b.p[0] - 0.5 * w, b.p[1] - 0.5 * h, w, 0.0, 0.0, h)
            rows[j, 6:10] = ic.uv
            rows[j, 10] = 0.012 * b.flash
            rows[j, 11] = k
            rows[j, 12] = self._em * min(sx, sy)
            rows[j, 13] = b.flash
            rows[j, 14] = 0.5
            if style == "stroke":
                pass                                   # hollow: the composite draws the outline
            elif style in ("window", "portal"):
                rows[j, 15] = 1.0
            elif style == "glass":
                rows[j, 31] = 1.0
            else:
                rows[j, 16] = 1.0
                rows[j, 30] = 1.0                      # tinted: the fill is the icon's own colour
            rows[j, 17] = 0.25 + 0.5 * max(bleed, 0.3) + 0.5 * b.flash     # the wake it leaves
            rows[j, 18:21] = b.col
            rows[j, 21] = min(max(b.pol_x.x, 0.0), 1.0)
        return rows

    def lens_uniforms(self):
        """Per icon, for the composite (all px, y down):
        place (cx, cy, radius, distortion 0..1), motion (dir x, dir y, drag px, hit flash 0..1),
        quad (half width and half height of the fine field's quad, em, 0) and
        colour (r, g, b, polarity: 1 = a bright icon for a dark picture)."""
        ic = self.lib.get(self.icon_id)
        hw, hh = ic.hw * self._em, ic.hh * self._em
        rad = max(hw, hh)
        a = np.zeros((MAX_ICONS, 4), np.float32)
        v = np.zeros((MAX_ICONS, 4), np.float32)
        q = np.zeros((MAX_ICONS, 4), np.float32)
        c = np.zeros((MAX_ICONS, 4), np.float32)
        hq = 0.5 * HI_QUAD_EM * self._em
        for j, b in enumerate(self.bodies[:MAX_ICONS]):
            sx, sy = float(b.sq.x[0]), float(b.sq.x[1])
            a[j] = (b.p[0], b.p[1], rad, self.distort)
            v[j] = (b.d[0], b.d[1], rad * (0.25 + 0.75 * self.distort) * self.distort ** 0.5, min(b.flash, 1.0))
            q[j] = (hq * sx, hq * sy, self._em * min(sx, sy), 0.012 * b.flash)
            col = b.col if b.col is not None else np.ones(3)
            c[j] = (col[0], col[1], col[2], min(max(b.pol_x.x, 0.0), 1.0))
        return a, v, q, c

    def shape_uniform(self):
        """Half extents of the shape as a share of its radius (x, y): the flow parts round an
        ellipse of this proportion, not round a circle."""
        ic = self.lib.get(self.icon_id)
        m = max(ic.hw, ic.hh, 1e-6)
        return (max(ic.hw / m, 0.3), max(ic.hh / m, 0.3))

    def ripple_uniforms(self):
        """Up to MAX_RIPPLES rings: (cx, cy, radius px, displacement px)."""
        out = np.zeros((MAX_RIPPLES, 4), np.float32)
        now = self.clock
        reach = 1.05 * self.H                         # far enough to cross a mostly empty picture
        for j, r in enumerate(self.ripples[-MAX_RIPPLES:]):
            age = now - r["t"]
            radius = reach * (1.0 - math.exp(-age / 0.9)) * (0.85 + 0.15 * r["amp"])
            # strong enough that a wireframe actually moves, and a black field still shows a ring
            amp = r["amp"] * (self.H / 1080.0) * (28.0 + 32.0 * self.distort) * math.exp(-age / 1.05) \
                * min(1.0, age / 0.04)
            out[j] = (r["c"][0], r["c"][1], radius, amp if age < 2.4 else 0.0)
        return out

    def fx_uniforms(self):
        """The corner effects in flight: shock (cx, cy, ring radius px, displacement px),
        burst (cx, cy, front radius px, amount 0..1) and its colour (r, g, b, soft width px)."""
        now = self.clock
        diag = math.hypot(self.W, self.H)
        shock = (0.0, 0.0, 0.0, 0.0)
        burst = (0.0, 0.0, 0.0, 0.0)
        bcol = (1.0, 1.0, 1.0, 1.0)
        if self.shock is not None:
            x = min(max((now - self.shock["t"]) / SHOCK_SECONDS, 0.0), 1.0)
            amp = (self.H / 1080.0) * (84.0 + 46.0 * self.distort) * min(1.0, x / 0.04) * (1.0 - x) ** 0.7
            shock = (self.shock["c"][0], self.shock["c"][1], diag * 1.12 * x ** 0.9, amp)
        if self.burst is not None:
            age = now - self.burst["t"]
            front = diag * 1.25 * (1.0 - math.exp(-age / 0.75)) / (1.0 - math.exp(-2.0))
            fade = 1.0 - min(max((age - 1.7) / (BURST_SECONDS - 1.75), 0.0), 1.0)
            amount = min(1.0, age / 0.25) * fade * fade * (3.0 - 2.0 * fade)
            burst = (self.burst["c"][0], self.burst["c"][1], front, amount)
            col = self.burst["col"]
            bcol = (float(col[0]), float(col[1]), float(col[2]), 0.16 * diag)
        return shock, burst, bcol
