"""Fonts: discovery, HarfBuzz shaping with fallback, FreeType SDF glyphs in a GL atlas.

All metrics are returned in em units (1.0 = font size), y pointing DOWN, origin on the
baseline at the pen position.
"""
from __future__ import annotations

import ctypes
import collections
import math
import os
import re
import threading
import time
import unicodedata
from dataclasses import dataclass

import freetype
import numpy as np
import uharfbuzz as hb

RASTER_EM = 96          # px per em used to rasterise SDFs
SPREAD_PX = 32          # FreeType's maximum SDF spread
SPREAD_EM = SPREAD_PX / RASTER_EM   # 0.333 em of distance each side of the outline
ATLAS_SIZE = 4096
BITMAP_CACHE_BYTES = 48 << 20       # CPU copies of rasterised glyphs kept for re-upload after a wipe

# family key -> file-name pattern (normalised: lowercase alnum), italic excluded
FAMILIES = {
    "nunito": "nunito",
    "anton": "anton",
    "bigshoulders": "bigshoulders",
    "unbounded": "unbounded",
    "fraunces": "fraunces",
    "caveat": "caveat",
    "archivo": "archivo",
    "robotoflex": "robotoflex",
    "notosans": "notosans",
}
SYSTEM_FALLBACKS = [
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc",       # the looks are all set heavy
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto/NotoSansArabic-Regular.ttf",
    "/usr/share/fonts/noto/NotoSansHebrew-Regular.ttf",
    "/usr/share/fonts/noto/NotoSansThai-Regular.ttf",
    "/usr/share/fonts/noto/NotoSansDevanagari-Regular.ttf",
    "/usr/share/fonts/noto/NotoSansSymbols-Regular.ttf",
    "/usr/share/fonts/noto/NotoSansSymbols2-Regular.ttf",
]

_sdf_configured = False
_ft_lock = threading.RLock()


def _configure_sdf():
    global _sdf_configured
    if _sdf_configured:
        return
    lib = freetype.get_handle()
    val = ctypes.c_int(SPREAD_PX)
    for mod in (b"sdf", b"bsdf"):
        try:
            freetype.FT_Property_Set(lib, mod, b"spread", ctypes.byref(val))
        except Exception:
            pass
    _sdf_configured = True


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


@dataclass
class Glyph:
    # atlas rect in texels (x, y, w, h); quad placement relative to pen, in em, y down
    u: float
    v: float
    w: float
    h: float
    left: float
    top: float      # distance from baseline UP to the bitmap top, em
    ew: float
    eh: float
    empty: bool = False


class Face:
    def __init__(self, path: str, variations: dict | None = None, index: int = 0):
        self.path = path
        self.variations = dict(variations or {})
        self.ft = freetype.Face(path, index)
        self.ft.set_pixel_sizes(0, RASTER_EM)
        with open(path, "rb") as f:
            blob = hb.Blob(f.read())
        self.hb_face = hb.Face(blob, index)
        self.hb = hb.Font(self.hb_face)
        self.upem = self.hb_face.upem
        if self.variations:
            self._apply_variations()
        self.key = (path, index, tuple(sorted(self.variations.items())))
        a = self.ft.ascender / self.ft.units_per_EM
        d = -self.ft.descender / self.ft.units_per_EM
        self.ascender, self.descender = a, d
        self.cap_height = self._glyph_height("H") or 0.7
        self.x_height = self._glyph_height("x") or 0.5
        self.space = self._advance(" ") or 0.25
        self._has: dict[int, bool] = {}

    def _apply_variations(self):
        try:
            info = self.ft.get_variation_info()
            coords = []
            extra_slnt = 0.0
            for ax in info.axes:
                tag = ax.tag if isinstance(ax.tag, str) else ax.tag.decode()
                raw = self.variations.get(tag, ax.default)
                try:
                    raw = float(raw)
                except (TypeError, ValueError):
                    raw = float(ax.default)
                val = min(max(raw, ax.minimum), ax.maximum)
                coords.append(val)
                # Roboto Flex's slant axis stops at -10. A look that asks for more
                # (star-streak wants -14) was clamped, so the extra degrees never showed.
                if tag == "slnt" and raw < float(ax.minimum) - 0.05:
                    extra_slnt = raw - float(ax.minimum)
            self.ft.set_var_design_coords(coords)
            self.hb.set_variations({k: float(v) for k, v in self.variations.items()})
            if extra_slnt:
                # FreeType y grows up. Past the axis, keep leaning the same way the
                # font's own negative slant already leans (top toward the right).
                shear = -math.tan(math.radians(extra_slnt))
                self.ft.set_transform(
                    freetype.Matrix(0x10000, int(shear * 0x10000), 0, 0x10000),
                    freetype.Vector(0, 0))
        except Exception:
            pass

    def _glyph_height(self, ch):
        gid = self.ft.get_char_index(ord(ch))
        if not gid:
            return None
        self.ft.load_glyph(gid, freetype.FT_LOAD_NO_HINTING | freetype.FT_LOAD_NO_BITMAP)
        return self.ft.glyph.metrics.horiBearingY / 64.0 / RASTER_EM

    def _advance(self, ch):
        gid = self.ft.get_char_index(ord(ch))
        if not gid:
            return None
        self.ft.load_glyph(gid, freetype.FT_LOAD_NO_HINTING | freetype.FT_LOAD_NO_BITMAP)
        return self.ft.glyph.metrics.horiAdvance / 64.0 / RASTER_EM

    def has(self, cp: int) -> bool:
        r = self._has.get(cp)
        if r is None:
            r = self._has[cp] = bool(self.ft.get_char_index(cp))
        return r


@dataclass
class ShapedGlyph:
    face: Face
    gid: int
    x: float        # pen-relative position in em (y down)
    y: float
    adv: float
    cluster: int


class FontBook:
    """Loads faces on demand, owns the SDF atlas texture."""

    def __init__(self, ctx, fonts_dir: str):
        _configure_sdf()
        self.ctx = ctx
        self.fonts_dir = fonts_dir
        self._files = self._scan(fonts_dir)
        self._faces: dict = {}
        self._glyphs: dict = {}
        self._shape_cache: dict = {}
        self.atlas = ctx.texture((ATLAS_SIZE, ATLAS_SIZE), 1, dtype="f1")
        self.atlas.filter = (ctx.LINEAR, ctx.LINEAR)
        self.atlas.repeat_x = self.atlas.repeat_y = False
        self.atlas.write(bytes(ATLAS_SIZE * ATLAS_SIZE))
        # the usable part of the texture; tests shrink it to force an overflow quickly. Rectangles
        # are always in texels of the full ATLAS_SIZE texture.
        self.atlas_size = ATLAS_SIZE
        self._px, self._py, self._row_h = 1, 1, 0
        # Bumped every time the atlas is wiped. Anything that cached a rectangle (a live phrase,
        # an icon) compares it with the value it saw and looks its glyphs up again when it changed.
        self.generation = 0
        self.wipes = 0
        self._bitmaps: collections.OrderedDict = collections.OrderedDict()   # key -> raster result (CPU copy)
        self._bitmap_bytes = 0
        self._fallbacks: list[Face] | None = None
        self._queue = collections.deque()
        self._done = collections.deque()
        self._urgent = collections.deque()
        self._started: set = set()
        self._pending: set = set()
        self._worker = None

    @staticmethod
    def _scan(root):
        out = {}
        if not root or not os.path.isdir(root):
            return out
        for dp, _dn, fn in os.walk(root):
            for f in sorted(fn):
                if not f.lower().endswith((".ttf", ".otf")):
                    continue
                n = _norm(os.path.splitext(f)[0].split("[")[0])
                if "italic" in n:
                    continue
                out.setdefault(n, os.path.join(dp, f))
        return out

    def _find(self, family: str):
        pat = FAMILIES.get(family, _norm(family))
        if pat in self._files:
            return self._files[pat]
        cands = sorted((n for n in self._files if n.startswith(pat)), key=len)
        if cands:
            return self._files[cands[0]]
        return None

    def face(self, family: str, **variations) -> Face:
        key = (family, tuple(sorted(variations.items())))
        f = self._faces.get(key)
        if f is None:
            path = self._find(family)
            if path is None:
                # any font at all rather than a crash
                for alt in ("notosans", "nunito", "archivo", "robotoflex"):
                    path = self._find(alt)
                    if path:
                        break
            if path is None and self._files:
                path = next(iter(self._files.values()))
            if path is None:
                for p in ("/usr/share/fonts/noto/NotoSans-Regular.ttf",
                          "/usr/share/fonts/TTF/DejaVuSans.ttf",
                          "/usr/share/fonts/liberation/LiberationSans-Regular.ttf"):
                    if os.path.exists(p):
                        path = p
                        break
            if path is None:
                raise RuntimeError(f"no fonts found in {self.fonts_dir!r}")
            f = self._faces[key] = Face(path, variations)
        return f

    def fallbacks(self):
        if self._fallbacks is None:
            fb = []
            try:
                fb.append(self.face("notosans", wght=600))
            except Exception:
                pass
            for p in SYSTEM_FALLBACKS:
                if os.path.exists(p):
                    try:
                        fb.append(Face(p))
                    except Exception:
                        pass
            self._fallbacks = fb
        return self._fallbacks

    # ---------------------------------------------------------------- shaping
    def shape(self, text: str, face: Face) -> tuple[list[ShapedGlyph], float]:
        """Shape one word. Returns (glyphs, advance_em). Never raises on odd Unicode."""
        ck = (face.key, text)
        r = self._shape_cache.get(ck)
        if r is not None:
            return r
        runs: list[tuple[Face | None, str]] = []
        for ch in text:
            cp = ord(ch)
            cat = unicodedata.category(ch)
            if cat in ("Cc", "Cs", "Co", "Cn") and ch not in "‍":
                continue
            if runs and (cat.startswith("M") or cp in (0x200D, 0xFE0F, 0xFE0E)):
                runs[-1] = (runs[-1][0], runs[-1][1] + ch)
                continue
            f = face if face.has(cp) else next((fb for fb in self.fallbacks() if fb.has(cp)), None)
            if runs and runs[-1][0] is f:
                runs[-1] = (f, runs[-1][1] + ch)
            else:
                runs.append((f, ch))
        out: list[ShapedGlyph] = []
        pen = 0.0
        for f, s in runs:
            if f is None:
                pen += 0.5 * len(s)       # unknown script: leave a gap, draw nothing
                continue
            try:
                buf = hb.Buffer()
                buf.add_str(s)
                buf.guess_segment_properties()
                hb.shape(f.hb, buf, {"kern": True, "liga": True})
                infos, poss = buf.glyph_infos, buf.glyph_positions
            except Exception:
                pen += 0.5 * len(s)
                continue
            up = float(f.upem)
            for gi, gp in zip(infos, poss):
                if gi.codepoint != 0:
                    out.append(ShapedGlyph(f, gi.codepoint, pen + gp.x_offset / up,
                                           -gp.y_offset / up, gp.x_advance / up, gi.cluster))
                pen += gp.x_advance / up
        r = (out, pen)
        if len(self._shape_cache) > 4000:
            self._shape_cache.clear()
        self._shape_cache[ck] = r
        return r

    # ---------------------------------------------------------------- atlas
    def glyph(self, face: Face, gid: int) -> Glyph:
        key = (face.key, gid)
        g = self._glyphs.get(key)
        if g is not None:
            return g
        if key in self._pending:
            # being rasterised off-thread: jump the queue and wait briefly for it rather than
            # fighting the worker for the FreeType lock
            self._urgent.append((face, gid))
            deadline = time.perf_counter() + 0.25
            while time.perf_counter() < deadline:
                self.pump()
                g = self._glyphs.get(key)
                if g is not None:
                    return g
                time.sleep(0.001)
        g = self._raster(face, gid)
        self._glyphs[key] = g
        return g

    def _raster(self, face: Face, gid: int) -> Glyph:
        key = (face.key, gid)
        res = self._bitmaps.get(key, False)
        if res is False:
            with _ft_lock:
                res = _raster_bitmap(face.ft, gid)
            self._remember(key, res)
        else:
            self._bitmaps.move_to_end(key)      # wiped out of the atlas earlier: upload again, no raster
        return self._store(res)

    def _remember(self, key, res):
        """Keep the CPU copy of a rasterised glyph so that an atlas wipe costs an upload, not 5 ms."""
        if key in self._bitmaps:
            return
        self._bitmaps[key] = res
        self._bitmap_bytes += 0 if res is None else res[0].size
        while self._bitmap_bytes > BITMAP_CACHE_BYTES and len(self._bitmaps) > 1:
            _k, old = self._bitmaps.popitem(last=False)
            self._bitmap_bytes -= 0 if old is None else old[0].size

    def store_bitmap(self, arr, left=0.0, top=0.0) -> Glyph:
        """Put a ready-made SDF bitmap (uint8, 128 = the outline) into the atlas. The caller keeps
        the bitmap and stores it again when ``generation`` changes."""
        return self._store((np.ascontiguousarray(arr, dtype=np.uint8), left, top))

    def _wipe(self):
        """Atlas full: start over. Every cached rectangle is now stale, so the generation moves
        on; holders re-resolve their glyphs (cheap: the bitmaps are still in ``_bitmaps``)."""
        self._glyphs.clear()
        self._started.clear()
        self.atlas.write(bytes(ATLAS_SIZE * ATLAS_SIZE))
        self._px, self._py, self._row_h = 1, 1, 0
        self.generation += 1
        self.wipes += 1

    def _store(self, res) -> Glyph:
        if res is None:
            return Glyph(0, 0, 0, 0, 0, 0, 0, 0, True)
        arr, left, top = res
        h, w = arr.shape
        if self._px + w + 1 > self.atlas_size:
            self._px = 1
            self._py += self._row_h + 1
            self._row_h = 0
        if self._py + h + 1 > self.atlas_size:
            self._wipe()
        x, y = self._px, self._py
        self.atlas.write(arr.tobytes(), viewport=(x, y, w, h), alignment=1)
        self._px += w + 1
        self._row_h = max(self._row_h, h)
        return Glyph(x, y, w, h, left / RASTER_EM, top / RASTER_EM, w / RASTER_EM, h / RASTER_EM)

    # ---------------------------------------------------------------- background pre-warm
    def prewarm(self, items):
        """Queue (face, gid) pairs to rasterise off the render thread (about 5 ms each)."""
        todo = [(f, g) for f, g in items if (f.key, g) not in self._glyphs and (f.key, g) not in self._pending]
        if not todo:
            return
        for f, g in todo:
            self._pending.add((f.key, g))
            self._queue.append((f, g))
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(target=self._work, name="sdf-prewarm", daemon=True)
            self._worker.start()

    def _work(self):
        clones = {}
        while True:
            try:
                face, gid = self._urgent.popleft()
                if (face.key, gid) not in self._pending:
                    continue
            except IndexError:
                try:
                    face, gid = self._queue.popleft()
                except IndexError:
                    return
            if (face.key, gid) in self._started:
                continue
            self._started.add((face.key, gid))
            try:
                with _ft_lock:
                    ft = clones.get(face.key)
                    if ft is None:
                        ft = clones[face.key] = Face(face.path, face.variations, face.key[1]).ft
                    res = _raster_bitmap(ft, gid)
            except Exception:
                res = None
            self._done.append((face.key, gid, res))

    def missing(self, items):
        """How many of these (face, gid) pairs are not in the atlas yet (after pumping)."""
        self.pump()
        miss = [(f, g) for f, g in items if (f.key, g) not in self._glyphs]
        for it in miss:
            if (it[0].key, it[1]) in self._pending:
                self._urgent.append(it)
            else:
                self.prewarm([it])
        return len(miss)

    def pump(self):
        """Upload glyphs finished by the worker. Call once per frame on the GL thread."""
        while self._done:
            fkey, gid, res = self._done.popleft()
            self._pending.discard((fkey, gid))
            self._remember((fkey, gid), res)
            if (fkey, gid) not in self._glyphs:
                self._glyphs[(fkey, gid)] = self._store(res)


def _raster_bitmap(ft, gid):
    """Outline -> antialiased bitmap -> SDF (FreeType's fast "bsdf" path, ~5 ms)."""
    try:
        ft.load_glyph(gid, freetype.FT_LOAD_NO_HINTING | freetype.FT_LOAD_NO_BITMAP)
        slot = ft.glyph
        if slot.format != freetype.FT_GLYPH_FORMAT_OUTLINE or slot.outline.n_points == 0:
            return None
        slot.render(freetype.FT_RENDER_MODE_NORMAL)
        if slot.bitmap.width == 0 or slot.bitmap.rows == 0:
            return None
        slot.render(freetype.FT_RENDER_MODE_SDF)
        bm = slot.bitmap
        w, h = bm.width, bm.rows
        if w == 0 or h == 0 or w > 1024 or h > 1024:
            return None
        arr = np.array(bm.buffer, dtype=np.uint8).reshape(h, bm.pitch)[:, :w]
        return np.ascontiguousarray(arr), slot.bitmap_left, slot.bitmap_top
    except Exception:
        return None
