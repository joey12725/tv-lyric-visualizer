"""Preset census: measure a seeded sample of projectM presets and build contact sheets.

    .venv/bin/python -m vizengine.tools.census run --count 2400 --jobs 4     # -> vizengine/data/census.json
    .venv/bin/python -m vizengine.tools.census candidates --out /tmp/cand     # stat filters per pool
    .venv/bin/python -m vizengine.tools.census sheet --paths-file list.txt --out out/census/x.jpg
    .venv/bin/python -m vizengine.tools.census pools                          # sheets of vizengine/data/pools.json
    .venv/bin/python -m vizengine.tools.census frames --paths-file list.txt --out out/census/f.jpg
    .venv/bin/python -m vizengine.tools.census geo --jobs 3                   # -> vizengine/data/census_geo.json

Every preset is rendered at 640x360 with the demo song's PCM, from the start of the first chorus
(song time 30 s, drums + bass + vocal), for SECONDS of song time at 30 fps. The first SKIP seconds
are thrown away (the preset builds its feedback image from black) and the rest is measured.

Preset paths in the data files are relative to the preset pack root
(third_party/presets/cream-of-the-crop), with forward slashes.

The master process hands batches to worker subprocesses; a worker announces each preset before
touching it, so a hang (per-preset timeout) or a crash is attributed to the right preset, recorded
and skipped, and the rest of the batch is restarted in a fresh worker.

Measured per preset (all on gamma-encoded 0..1 values; "lum" is Rec.709 luma):

  ok, error, load_ms          load result (a failed load is recorded and not rendered)
  lum_mean, lum_p10, lum_p90  over all pixels of all measured frames (percentiles: mean of
                              per-frame percentiles)
  black_frac, white_frac      share of pixels with lum < 0.04 / lum > 0.90
  sat                         mean HSV saturation over pixels with value > 0.08
  chroma                      mean (max - min) of RGB: colourfulness that does not reward dark noise
  hue_conc, hue_deg           chroma-weighted circular hue concentration (1 = one colour family,
                              0 = every hue) and the dominant hue angle
  hue_drift                   how far the dominant hue moved during the run (0..1 of a half turn)
  busy_fine, busy_coarse      mean gradient magnitude at 640x360 and at 80x45
  tchange                     mean abs luma difference between consecutive frames (640x360)
  tchange_coarse              the same at 80x45 (large-area change, ignores sparkle)
  lum_t_std, lum_t_range      std and range of the per-frame mean luma over time
  flash_max                   largest frame-to-frame jump of mean luma
  flash_area                  mean share of 16x9 cells changing by more than 0.15 between frames
  flash_hz                    reversals per second of big (>0.03) mean-luma swings: large-area
                              flicker rate
  bass_lum, bass_change       best correlation (lag 0..4 frames) of the bass envelope (< 150 Hz)
                              with frame mean luma / with frame change (signed)
  bass_sync                   largest positive correlation of either series with the bass envelope
                              at any lag up to 14 frames (catches smoothed, late responses)
  static                      tchange < 0.0015
  frame_ms, frame_ms_max      projectM render time with glFinish (inflated when --jobs > 1)

Geometry (the `geo` subcommand only; averaged over the measured frames, same 0..1 luma):

  edge_sharp                  share of strong gradients among gradients that exist at all:
                              count of |Δ luma| > 0.10 divided by count of |Δ luma| > 0.015,
                              horizontal and vertical together. Near 1 = hard steps; near 0 = soft
                              ramps and mush
  grad_kurt                   excess kurtosis of the strongest gradient in each row and each
                              column, capped at 80. High = a few sharp edges on a flat field; low =
                              gradient energy in every row. 0 when the frame is flat
  line_frac                   fraction of pixels on a bright structure about 1-3 px wide. A pixel
                              counts when it is a ridge (luma > 0.12, at least as bright as the
                              pixels 1 away, and at least 0.07 brighter than the pixels 2 away on
                              both sides, along the row, the column or either diagonal) or when it
                              sits on a thin step (an isolated |Δ luma| > 0.10 that has fallen below
                              0.045 within 2 px). Speckle is dropped: the pixel must have a neighbour
                              along the line or edge that passes the same test. Crossings are counted
                              once
  flat_frac                   fraction of a 2×2 lattice (every other pixel) whose luma is above 0.06
                              and whose variance against the four lattice pixels 3 steps away (6 px
                              in the frame) is under 2.5e-4. Flat colour, not a steep ramp, not black
  noise                       RMS, on that same lattice, of (luma − mean of the four adjacent lattice
                              pixels) where none of those steps exceeds 0.08. High-frequency energy
                              the edges do not explain; a small median filter leaves the same speckle
  sym_lr, sym_tb, sym_rot     mirror and turn agreement on the 2×2 lattice: 1 minus the mean absolute
                              mismatch of the left/right mirror, the top/bottom mirror, and a 180°
                              turn, each divided by (mean luma + 0.03), clamped at 0
  sym                         the largest of those three. Kaleidoscopes and centred tunnels score high
  geo_score                   rank for clean geometry: saturated edge sharpness, line content, flat
                              colour and symmetry, minus noise and soft busyness (busy_fine that is
                              not sharp). Higher is cleaner. Weights live in `_geo_score`
  flash_level                 low / medium / high from flash_hz, flash_area and flash_max. Recorded
                              for the geo pass and not used to drop a preset; flashy geometry is kept

`geo` renders a seeded sample of at least 3000 presets plus every preset whose path mentions
Geometric, Waveform, Wire, Tunnel, Kaleid, Spiro, Lissajous, Line, Grid, Polygon, Shape or Fractal.
The window is shorter than `run` (default 2.5 s measured after a 1.5 s skip) so the keyword
matches plus a 3000-preset sample finish in about an hour on a shared GPU. It writes
vizengine/data/census_geo.json keyed by pack-relative path, with any
census.json fields merged underneath the new measurement, and contact sheets of the top of each
family under out/census/geo/. Failed loads, static presets and presets that stay near-white are
left out of the sheets; they stay in the json.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import select
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent.parent
PRESETS_DIR = ROOT / "third_party" / "presets" / "cream-of-the-crop"
TEXTURES_DIR = ROOT / "third_party" / "presets" / "textures" / "textures"
DATA_DIR = ROOT / "vizengine" / "data"
OUT_DIR = ROOT / "out" / "census"
THUMBS = OUT_DIR / "thumbs"
CENSUS_JSON = DATA_DIR / "census.json"
GEO_JSON = DATA_DIR / "census_geo.json"
POOLS_JSON = DATA_DIR / "pools.json"

W, H, FPS = 640, 360, 30
SR = 44100
SONG_START = 30.0        # first chorus of the demo song
SECONDS = 8.0
SKIP = 2.0
THUMB_AT = 5.0           # seconds into the run
PRESET_TIMEOUT = 25.0
# geo pass: 2.5 s measured after a 1.5 s skip. Shorter than `run` so the keyword matches plus a
# 3000-preset sample stay under about 75 minutes with 3 workers on a shared GPU.
GEO_SECONDS = 4.0
GEO_SKIP = 1.5
GEO_THUMB_AT = 2.7
GEO_KEYWORDS = ("geometric", "waveform", "wire", "tunnel", "kaleid", "spiro", "lissajous",
                "line", "grid", "polygon", "shape", "fractal")


# --------------------------------------------------------------------------- naming

def rel(path: str | Path) -> str:
    return Path(path).resolve().relative_to(PRESETS_DIR.resolve()).as_posix()


def thumb_name(relpath: str) -> str:
    import hashlib
    return hashlib.sha1(relpath.encode()).hexdigest()[:16] + ".jpg"


def category(relpath: str) -> str:
    return relpath.split("/", 1)[0]


# --------------------------------------------------------------------------- sampling

def sample_presets(count: int, seed: int) -> list[str]:
    """Seeded sample spread over every top-level category and, inside it, every sub-folder."""
    by_cat: dict[str, dict[str, list[str]]] = {}
    for p in sorted(PRESETS_DIR.rglob("*.milk")):
        r = rel(p)
        parts = r.split("/")
        if parts[0].startswith("!"):
            continue
        sub = parts[1] if len(parts) > 2 else ""
        by_cat.setdefault(parts[0], {}).setdefault(sub, []).append(r)
    rng = random.Random(seed)
    cats = sorted(by_cat)
    total = sum(len(v) for c in cats for v in by_cat[c].values())
    floor = min(60, count // (len(cats) * 2))
    picks: list[str] = []
    for c in cats:
        n_cat = sum(len(v) for v in by_cat[c].values())
        quota = min(n_cat, max(floor, round(count * n_cat / total)))
        subs = sorted(by_cat[c])
        for s in subs:
            rng.shuffle(by_cat[c][s])
        # round-robin over sub-folders weighted by sqrt(size) so small sub-styles are represented
        weights = {s: math.sqrt(len(by_cat[c][s])) for s in subs}
        wsum = sum(weights.values())
        got: list[str] = []
        left = {s: list(by_cat[c][s]) for s in subs}
        want = {s: max(1, round(quota * weights[s] / wsum)) for s in subs}
        for s in subs:
            take = min(want[s], len(left[s]))
            got += left[s][:take]
            left[s] = left[s][take:]
        rest = [p for s in subs for p in left[s]]
        rng.shuffle(rest)
        if len(got) < quota:
            got += rest[: quota - len(got)]
        else:
            rng.shuffle(got)
            got = got[:quota]
        picks += got
    rng.shuffle(picks)
    return picks


# --------------------------------------------------------------------------- audio

def load_audio() -> tuple[np.ndarray, str]:
    """Stereo float32 (n, 2) at 44.1 kHz covering at least SONG_START + SECONDS."""
    try:
        from vizengine import demo
        d = demo.load()
        pcm = np.asarray(d.pcm, dtype=np.float32)
        if pcm.ndim == 1:
            pcm = np.stack([pcm, pcm], axis=1)
        if pcm.shape[0] >= int((SONG_START + SECONDS + 1) * SR):
            return pcm, "demo"
    except Exception as exc:  # the engine is being edited by someone else: do not depend on it
        print(f"census: demo song unavailable ({exc!r}); using a synthetic beat", file=sys.stderr)
    n = int((SONG_START + SECONDS + 2) * SR)
    t = np.arange(n) / SR
    beat = (t * 2.0) % 1.0
    kick = np.sin(2 * np.pi * (45 + 90 * np.exp(-beat * 30)) * beat / 2.0) * np.exp(-beat * 9)
    rng = np.random.default_rng(1)
    hat = rng.standard_normal(n) * np.exp(-((t * 4.0) % 1.0) * 30) * 0.15
    bass = 0.25 * np.sin(2 * np.pi * 55 * t) * (0.6 + 0.4 * np.sin(2 * np.pi * 0.25 * t))
    arp = 0.12 * np.sign(np.sin(2 * np.pi * 440 * 2 ** (np.floor(t * 4) % 4 / 4) * t))
    mono = (0.7 * kick + hat + bass + arp).astype(np.float32)
    return np.stack([mono, mono], axis=1), "synthetic"


def bass_envelope(pcm: np.ndarray, frames: int) -> np.ndarray:
    """Energy below 150 Hz in the 2048 samples ending at each frame's song time."""
    mono = pcm.mean(axis=1)
    win = np.hanning(2048).astype(np.float32)
    cut = int(150 * 2048 / SR) + 1
    env = np.zeros(frames, dtype=np.float64)
    for i in range(frames):
        end = int(round((SONG_START + (i + 1) / FPS) * SR))
        seg = mono[end - 2048:end]
        spec = np.abs(np.fft.rfft(seg * win))
        env[i] = math.sqrt(float((spec[1:cut] ** 2).sum()))
    return env


# --------------------------------------------------------------------------- GL / projectM

class Renderer:
    """projectM into an offscreen 640x360 target. Uses vizengine.gl / vizengine.pm when they
    import, else a minimal ctypes + moderngl fallback."""

    def __init__(self) -> None:
        import moderngl
        self.fallback = False
        try:
            from vizengine import gl as G
            from vizengine import pm as PM
            self.G, self.PM = G, PM
            self.ctx = G.create_context()
            self.lib = PM.load_library()
        except Exception as exc:
            print(f"census: vizengine.gl/pm unusable ({exc!r}); using the built-in loader", file=sys.stderr)
            self.fallback = True
            self.ctx = moderngl.create_context(standalone=True, backend="egl", require=330)
            self.lib = self._load_lib()
        self.tex = self.ctx.texture((W, H), 4)
        self.fbo = self.ctx.framebuffer(color_attachments=[self.tex])
        self.pm = None
        self._keep = None

    @staticmethod
    def _load_lib():
        import ctypes
        from ctypes import c_bool, c_char_p, c_double, c_int, c_size_t, c_uint, c_void_p
        L = ctypes.CDLL(str(ROOT / "third_party" / "projectm" / "install" / "lib" / "libprojectM-4.so"))
        for name, res, args in [
            ("projectm_create", c_void_p, []),
            ("projectm_destroy", None, [c_void_p]),
            ("projectm_set_window_size", None, [c_void_p, c_size_t, c_size_t]),
            ("projectm_set_fps", None, [c_void_p, c_int]),
            ("projectm_set_mesh_size", None, [c_void_p, c_size_t, c_size_t]),
            ("projectm_set_preset_locked", None, [c_void_p, c_bool]),
            ("projectm_set_hard_cut_enabled", None, [c_void_p, c_bool]),
            ("projectm_set_preset_duration", None, [c_void_p, c_double]),
            ("projectm_set_aspect_correction", None, [c_void_p, c_bool]),
            ("projectm_set_texture_search_paths", None, [c_void_p, ctypes.POINTER(c_char_p), c_size_t]),
            ("projectm_set_frame_time", None, [c_void_p, c_double]),
            ("projectm_load_preset_file", None, [c_void_p, c_char_p, c_bool]),
            ("projectm_pcm_add_float", None, [c_void_p, c_void_p, c_uint, c_int]),
            ("projectm_opengl_render_frame_fbo", None, [c_void_p, c_uint]),
            ("projectm_set_preset_switch_failed_event_callback", None, [c_void_p, c_void_p, c_void_p]),
        ]:
            fn = getattr(L, name)
            fn.restype, fn.argtypes = res, args
        return L

    # -- one preset ---------------------------------------------------------
    def open(self, path: str) -> tuple[bool, str, float]:
        self.close()
        t0 = time.perf_counter()
        if not self.fallback:
            self.pm = self.PM.ProjectM(W, H, FPS, mesh=(48, 32), texture_paths=[str(TEXTURES_DIR)],
                                       name="census")
            ok, err = self.pm.load_preset(path, smooth=False)
        else:
            import ctypes
            L = self.lib
            h = L.projectm_create()
            self.pm = h
            L.projectm_set_window_size(h, W, H)
            L.projectm_set_fps(h, FPS)
            L.projectm_set_mesh_size(h, 48, 32)
            L.projectm_set_preset_locked(h, True)
            L.projectm_set_hard_cut_enabled(h, False)
            L.projectm_set_preset_duration(h, 1.0e6)
            L.projectm_set_aspect_correction(h, True)
            enc = [str(TEXTURES_DIR).encode()]
            arr = (ctypes.c_char_p * 1)(*enc)
            L.projectm_set_texture_search_paths(h, arr, 1)
            fail: list[str] = []
            CB = ctypes.CFUNCTYPE(None, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p)
            cb = CB(lambda fn, msg, user: fail.append((msg or b"").decode("utf-8", "replace")))
            self._keep = (enc, arr, cb)
            L.projectm_set_preset_switch_failed_event_callback(h, ctypes.cast(cb, ctypes.c_void_p), None)
            L.projectm_load_preset_file(h, path.encode(), False)
            ok, err = (not fail), (fail[0] if fail else "")
        return ok, err, (time.perf_counter() - t0) * 1000.0

    def frame(self, pcm: np.ndarray, media_t: float) -> float:
        """Feed interleaved stereo float PCM, render one frame; returns GPU-finished ms."""
        t0 = time.perf_counter()
        if not self.fallback:
            self.pm.pcm_add_float(pcm)
            self.pm.set_frame_time(media_t)
            self.pm.render(self.fbo.glo)
        else:
            self.lib.projectm_pcm_add_float(self.pm, pcm.ctypes.data, pcm.size // 2, 2)
            self.lib.projectm_set_frame_time(self.pm, media_t)
            self.lib.projectm_opengl_render_frame_fbo(self.pm, self.fbo.glo)
        self.ctx.finish()
        return (time.perf_counter() - t0) * 1000.0

    def read(self) -> np.ndarray:
        """Top-down uint8 RGB (H, W, 3)."""
        if not self.fallback:
            self.G.reclaim(self.ctx)
        data = self.fbo.read(components=3, alignment=1)
        return np.frombuffer(data, dtype=np.uint8).reshape(H, W, 3)[::-1]

    def close(self) -> None:
        if self.pm is None:
            return
        if not self.fallback:
            self.pm.destroy()
            self.G.reclaim(self.ctx)
        else:
            self.lib.projectm_destroy(self.pm)
        self.pm = None


# --------------------------------------------------------------------------- measurement

def _pool(a: np.ndarray, f: int) -> np.ndarray:
    h, w = a.shape[0] // f, a.shape[1] // f
    return a[: h * f, : w * f].reshape(h, f, w, f, *a.shape[2:]).mean(axis=(1, 3))


def _grad(y: np.ndarray) -> float:
    gx = np.abs(np.diff(y, axis=1)).mean()
    gy = np.abs(np.diff(y, axis=0)).mean()
    return float(gx + gy)


def _geometry_frame(y: np.ndarray) -> dict:
    """Per-frame geometry. See the module docstring. `y` is Rec.709 luma in 0..1."""
    gx = y[:, 1:] - y[:, :-1]
    gy = y[1:, :] - y[:-1, :]
    agx = np.abs(gx)
    agy = np.abs(gy)
    ns = float(np.count_nonzero(agx > 0.10) + np.count_nonzero(agy > 0.10))
    nw = float(np.count_nonzero(agx > 0.015) + np.count_nonzero(agy > 0.015))
    edge_sharp = ns / (nw + 1.0)
    sample = np.concatenate((agy.max(axis=1), agx.max(axis=0)))
    mu = float(sample.mean())
    d = sample - mu
    v = float(np.dot(d, d) / d.size)
    if v < 1e-10:
        grad_kurt = 0.0
    else:
        grad_kurt = max(-3.0, min(80.0, float(np.mean(d * d * d * d) / (v * v) - 3.0)))

    h, w = y.shape
    mask = np.zeros((h, w), dtype=bool)

    def _ridge(a, bm1, bp1, bm2, bp2, kind: str) -> np.ndarray:
        ridge = ((a >= bm1 - 0.02) & (a >= bp1 - 0.02) & (a > bm2 + 0.07) & (a > bp2 + 0.07) & (a > 0.12))
        keep = np.zeros(ridge.shape, dtype=bool)
        if kind == "h":
            keep[:, 1:-1] = ridge[:, 1:-1] & (ridge[:, :-2] | ridge[:, 2:])
        elif kind == "v":
            keep[1:-1, :] = ridge[1:-1, :] & (ridge[:-2, :] | ridge[2:, :])
        elif kind == "d":
            keep[1:-1, 1:-1] = ridge[1:-1, 1:-1] & (ridge[:-2, :-2] | ridge[2:, 2:])
        else:
            keep[1:-1, 1:-1] = ridge[1:-1, 1:-1] & (ridge[:-2, 2:] | ridge[2:, :-2])
        return keep

    rh = _ridge(y[2:-2, :], y[1:-3, :], y[3:-1, :], y[:-4, :], y[4:, :], "h")
    rv = _ridge(y[:, 2:-2], y[:, 1:-3], y[:, 3:-1], y[:, :-4], y[:, 4:], "v")
    rd = _ridge(y[2:-2, 2:-2], y[1:-3, 1:-3], y[3:-1, 3:-1], y[:-4, :-4], y[4:, 4:], "d")
    ra = _ridge(y[2:-2, 2:-2], y[1:-3, 3:-1], y[3:-1, 1:-3], y[:-4, 4:], y[4:, :-4], "a")
    mask[2:-2, :] |= rh
    mask[:, 2:-2] |= rv
    mask[2:-2, 2:-2] |= rd
    mask[2:-2, 2:-2] |= ra
    # thin steps: a one-pixel edge that has died out 2 px away, and continues along itself
    thin_x = (agx[:, 2:-2] > 0.10) & (agx[:, :-4] < 0.045) & (agx[:, 4:] < 0.045)
    thin_y = (agy[2:-2, :] > 0.10) & (agy[:-4, :] < 0.045) & (agy[4:, :] < 0.045)
    sx = np.zeros(thin_x.shape, dtype=bool)
    sy = np.zeros(thin_y.shape, dtype=bool)
    sx[1:-1, :] = thin_x[1:-1, :] & (thin_x[:-2, :] | thin_x[2:, :])
    sy[:, 1:-1] = thin_y[:, 1:-1] & (thin_y[:, :-2] | thin_y[:, 2:])
    mask[:, 2:2 + sx.shape[1]] |= sx
    mask[2:2 + sy.shape[0], :] |= sy
    line_frac = float(mask.mean())

    # flat colour, speckle and symmetry are large-scale; a 2×2 lattice matches the full frame
    ys = y[::2, ::2]
    c = ys[3:-3, 3:-3]
    left, right = ys[3:-3, :-6], ys[3:-3, 6:]
    up, down = ys[:-6, 3:-3], ys[6:, 3:-3]
    mean5 = (c + left + right + up + down) * 0.2
    sq = (c * c + left * left + right * right + up * up + down * down) * 0.2
    var = sq - mean5 * mean5
    flat_frac = float(((var < 2.5e-4) & (c > 0.06)).mean())
    ci = ys[1:-1, 1:-1]
    nl, nr = ys[1:-1, :-2], ys[1:-1, 2:]
    nu, nd = ys[:-2, 1:-1], ys[2:, 1:-1]
    edge = ((np.abs(ci - nl) > 0.08) | (np.abs(ci - nr) > 0.08)
            | (np.abs(ci - nu) > 0.08) | (np.abs(ci - nd) > 0.08))
    hp = ci - (nl + nr + nu + nd) * 0.25
    quiet = ~edge
    noise = float(np.sqrt(np.mean(hp[quiet] ** 2))) if quiet.any() else 0.0

    scale = float(ys.mean()) + 0.03
    hw, hh = ys.shape[1] // 2, ys.shape[0] // 2
    dlr = float(np.mean(np.abs(ys[:, :hw] - ys[:, ::-1][:, :hw])))
    dtb = float(np.mean(np.abs(ys[:hh, :] - ys[::-1][:hh, :])))
    d180 = float(np.mean(np.abs(ys - ys[::-1, ::-1])))
    sym_lr = max(0.0, 1.0 - dlr / scale)
    sym_tb = max(0.0, 1.0 - dtb / scale)
    sym_rot = max(0.0, 1.0 - d180 / scale)
    return {
        "edge_sharp": edge_sharp,
        "grad_kurt": grad_kurt,
        "line_frac": line_frac,
        "flat_frac": flat_frac,
        "noise": noise,
        "sym_lr": sym_lr,
        "sym_tb": sym_tb,
        "sym_rot": sym_rot,
        "sym": max(sym_lr, sym_tb, sym_rot),
    }


def _flash_level(p: dict) -> str:
    """low / medium / high. Flashy geometry is kept; this is only a label."""
    hz, area, mx = p.get("flash_hz") or 0.0, p.get("flash_area") or 0.0, p.get("flash_max") or 0.0
    if hz >= 4.0 or area >= 0.12 or mx >= 0.28:
        return "high"
    if hz >= 1.5 or area >= 0.05 or mx >= 0.12:
        return "medium"
    return "low"


def _geo_score(p: dict) -> float:
    """Higher means cleaner lines and flat shapes rather than mush or noise."""
    sharp = min(float(p["edge_sharp"]) / 0.35, 1.0)
    # grain that happens to look like ridges does not count as line content
    lines = min(float(p["line_frac"]) / 0.035, 1.0) * max(0.0, 1.0 - float(p["noise"]) / 0.025)
    # flat colour counts when the edges around it are crisp; a soft wash does not
    flat = min(float(p["flat_frac"]) / 0.40, 1.0) * sharp
    sym = float(p["sym"])
    noise = min(float(p["noise"]) / 0.02, 2.0)
    mush = min(max(0.0, float(p.get("busy_fine") or 0.0) - float(p["edge_sharp"]) * 0.15) / 0.04, 1.5)
    return round(1.5 * sharp + 1.4 * lines + 0.8 * flat + 0.7 * sym - noise - mush, 4)


def _sync_corr(env: np.ndarray, series: np.ndarray, max_lag: int = 14) -> float:
    """Largest positive correlation at any lag up to half a second: a preset that follows the
    bass through a smoothed variable answers late, which the short-lag figure reads as negative."""
    best = 0.0
    for lag in range(max_lag + 1):
        a = env[: len(env) - lag] if lag else env
        b = series[lag:]
        if a.std() < 1e-9 or b.std() < 1e-9:
            continue
        best = max(best, float(np.corrcoef(a, b)[0, 1]))
    return best


def _best_corr(env: np.ndarray, series: np.ndarray, max_lag: int = 4) -> float:
    best = 0.0
    for lag in range(max_lag + 1):
        a = env[: len(env) - lag] if lag else env
        b = series[lag:]
        if a.std() < 1e-9 or b.std() < 1e-9:
            continue
        c = float(np.corrcoef(a, b)[0, 1])
        if abs(c) > abs(best):
            best = c
    return best


def frame_sequence(r: Renderer, path: str, pcm: np.ndarray, seconds: float, on_frame,
                   skip: float = SKIP) -> dict:
    """Load one preset and render it; calls on_frame(i, rgb_uint8) for every frame >= skip.
    Returns {"ok", "error", "load_ms", "frame_ms": [...]}."""
    ok, err, load_ms = r.open(path)
    if not ok:
        return {"ok": False, "error": err or "load failed", "load_ms": round(load_ms, 1)}
    n = int(round(seconds * FPS))
    skip = int(round(skip * FPS))
    nfeed = max(576, SR // FPS)
    times = []
    for i in range(n):
        end = int(round((SONG_START + (i + 1) / FPS) * SR))
        chunk = np.ascontiguousarray(pcm[end - nfeed:end]).reshape(-1)
        ms = r.frame(chunk, i / FPS)
        if i >= skip:
            times.append(ms)
            on_frame(i, r.read())
    return {"ok": True, "error": "", "load_ms": round(load_ms, 1), "frame_ms": times}


def measure(r: Renderer, relpath: str, pcm: np.ndarray, env: np.ndarray, thumbs: Path | None, *,
            seconds: float = SECONDS, skip: float = SKIP, thumb_at: float = THUMB_AT,
            geometry: bool = False) -> dict:
    from PIL import Image

    skip_n = int(round(skip * FPS))
    n_frames = int(round(seconds * FPS))
    thumb_i = int(round(thumb_at * FPS))
    if thumb_i >= n_frames:
        thumb_i = n_frames - 1
    if thumb_i < skip_n:
        thumb_i = skip_n
    acc = {k: [] for k in ("lum", "p10", "p90", "black", "white", "sat", "chroma", "bf", "bc",
                           "tc", "tcc", "area", "hx", "hy")}
    geo_acc = ({k: [] for k in ("edge_sharp", "grad_kurt", "line_frac", "flat_frac", "noise",
                                "sym_lr", "sym_tb", "sym_rot", "sym")} if geometry else None)
    prev = {"y": None, "yc": None, "cells": None}

    def on_frame(i: int, rgb8: np.ndarray) -> None:
        if i == thumb_i and thumbs is not None:
            Image.fromarray(rgb8).resize((320, 180), Image.BILINEAR).save(
                thumbs / thumb_name(relpath), quality=82)
        # luma, fine gradient and frame difference at full size; colour statistics at half size
        f = rgb8.astype(np.float32)
        y = (f[..., 0] * (0.2126 / 255.0) + f[..., 1] * (0.7152 / 255.0) + f[..., 2] * (0.0722 / 255.0))
        rgb = f.reshape(H // 2, 2, W // 2, 2, 3).mean(axis=(1, 3)) * (1.0 / 255.0)
        mx = rgb.max(axis=2)
        mn = rgb.min(axis=2)
        ch = mx - mn
        acc["lum"].append(float(y.mean()))
        p10, p90 = np.percentile(y[::3, ::3], [10, 90])
        acc["p10"].append(float(p10))
        acc["p90"].append(float(p90))
        acc["black"].append(float((y < 0.04).mean()))
        acc["white"].append(float((y > 0.90).mean()))
        lit = mx > 0.08
        acc["sat"].append(float((ch[lit] / mx[lit]).mean()) if lit.any() else 0.0)
        acc["chroma"].append(float(ch.mean()))
        # chroma-weighted hue vector (opponent axes; no trig per pixel)
        hx = rgb[..., 0] - 0.5 * (rgb[..., 1] + rgb[..., 2])
        hy = 0.8660254 * (rgb[..., 1] - rgb[..., 2])
        norm = float(np.hypot(hx, hy).sum()) + 1e-6
        acc["hx"].append((float(hx.sum()), norm))
        acc["hy"].append(float(hy.sum()))
        yc = _pool(y, 8)
        acc["bf"].append(_grad(y))
        acc["bc"].append(_grad(yc))
        cells = _pool(y, 40)  # 16 x 9
        if prev["y"] is not None:
            acc["tc"].append(float(np.abs(y - prev["y"]).mean()))
            acc["tcc"].append(float(np.abs(yc - prev["yc"]).mean()))
            acc["area"].append(float((np.abs(cells - prev["cells"]) > 0.15).mean()))
        prev["y"], prev["yc"], prev["cells"] = y, yc, cells
        if geo_acc is not None:
            for k, v in _geometry_frame(y).items():
                geo_acc[k].append(v)

    res = frame_sequence(r, str(PRESETS_DIR / relpath), pcm, seconds, on_frame, skip)
    out = {"path": relpath, "category": category(relpath), "ok": res["ok"], "error": res["error"],
           "load_ms": res["load_ms"]}
    if not res["ok"]:
        return out
    lum = np.array(acc["lum"])
    tc = np.array(acc["tc"])
    d = np.diff(lum)
    # large-area flicker: count direction reversals between successive big swings of mean luma
    big = [(i, x) for i, x in enumerate(d) if abs(x) > 0.03]
    rev = sum(1 for a, b in zip(big, big[1:]) if a[1] * b[1] < 0 and b[0] - a[0] <= 5)
    dur = len(lum) / FPS
    hx = np.array([a for a, _ in acc["hx"]])
    hn = np.array([b for _, b in acc["hx"]])
    hy = np.array(acc["hy"])
    conc = float(np.hypot(hx.sum(), hy.sum()) / hn.sum())
    hue = math.degrees(math.atan2(hy.sum(), hx.sum())) % 360.0
    k = max(1, len(hx) // 4)
    h0 = math.atan2(hy[:k].sum(), hx[:k].sum())
    h1 = math.atan2(hy[-k:].sum(), hx[-k:].sum())
    drift = abs((h1 - h0 + math.pi) % (2 * math.pi) - math.pi) / math.pi
    e = env[skip_n: skip_n + len(lum)]
    ft = np.array(res["frame_ms"])
    out.update({
        "lum_mean": round(float(lum.mean()), 4),
        "lum_p10": round(float(np.mean(acc["p10"])), 4),
        "lum_p90": round(float(np.mean(acc["p90"])), 4),
        "black_frac": round(float(np.mean(acc["black"])), 4),
        "white_frac": round(float(np.mean(acc["white"])), 4),
        "sat": round(float(np.mean(acc["sat"])), 4),
        "chroma": round(float(np.mean(acc["chroma"])), 4),
        "hue_conc": round(conc, 4),
        "hue_deg": round(hue, 1),
        "hue_drift": round(drift, 4),
        "busy_fine": round(float(np.mean(acc["bf"])), 5),
        "busy_coarse": round(float(np.mean(acc["bc"])), 5),
        "tchange": round(float(tc.mean()), 5),
        "tchange_coarse": round(float(np.mean(acc["tcc"])), 5),
        "lum_t_std": round(float(lum.std()), 4),
        "lum_t_range": round(float(lum.max() - lum.min()), 4),
        "flash_max": round(float(np.abs(d).max()), 4),
        "flash_area": round(float(np.mean(acc["area"])), 4),
        "flash_hz": round(rev / dur, 3),
        "bass_lum": round(_best_corr(e, lum), 3),
        "bass_change": round(_best_corr(e[1:], tc), 3),
        "bass_sync": round(max(_sync_corr(e, lum), _sync_corr(e[1:], tc)), 3),
        "static": bool(tc.mean() < 0.0015),
        "frame_ms": round(float(ft.mean()), 3),
        "frame_ms_max": round(float(ft.max()), 2),
        "thumb": thumb_name(relpath),
    })
    if geo_acc is not None and geo_acc["edge_sharp"]:
        for k, v in geo_acc.items():
            out[k] = round(float(np.mean(v)), 2 if k == "grad_kurt" else 4)
        out["flash_level"] = _flash_level(out)
        out["geo_score"] = _geo_score(out)
    return out


# --------------------------------------------------------------------------- worker / master

def worker_main(args) -> int:
    paths = [l for l in Path(args.list).read_text().splitlines() if l.strip()]
    out = os.fdopen(os.dup(1), "w", buffering=1)
    os.dup2(2, 1)  # anything projectM prints goes to stderr, never into the result stream
    pcm, src = load_audio()
    env = bass_envelope(pcm, int(round(args.seconds * FPS)))
    r = Renderer()
    thumbs = Path(args.thumbs)
    thumbs.mkdir(parents=True, exist_ok=True)
    out.write(json.dumps({"ready": True, "audio": src, "fallback": r.fallback}) + "\n")
    for p in paths:
        out.write(json.dumps({"begin": p}) + "\n")
        try:
            res = measure(r, p, pcm, env, thumbs, seconds=args.seconds, skip=args.skip,
                          thumb_at=args.thumb_at, geometry=args.geometry)
        except Exception as exc:
            res = {"path": p, "category": category(p), "ok": False, "error": f"exception: {exc!r}"}
        out.write(json.dumps({"result": res}) + "\n")
    r.close()
    return 0


class Job:
    """One worker subprocess and the batch it is chewing through."""

    def __init__(self, idx: int, batch: list[str], thumbs: Path, scratch: Path, *,
                 seconds: float = SECONDS, skip: float = SKIP, thumb_at: float = THUMB_AT,
                 geometry: bool = False) -> None:
        self.batch = list(batch)
        self.done: list[dict] = []
        self.current: str | None = None
        self.since = time.time()
        self.buf = b""
        self.audio = None
        lst = scratch / f"census_batch_{os.getpid()}_{idx}.txt"
        lst.write_text("\n".join(batch) + "\n")
        self.listfile = lst
        cmd = [sys.executable, "-m", "vizengine.tools.census", "worker", "--list", str(lst),
               "--thumbs", str(thumbs), "--seconds", str(seconds), "--skip", str(skip),
               "--thumb-at", str(thumb_at)]
        if geometry:
            cmd.append("--geometry")
        self.proc = subprocess.Popen(
            cmd, cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        os.set_blocking(self.proc.stdout.fileno(), False)

    def pump(self) -> None:
        try:
            chunk = self.proc.stdout.read()
        except (BlockingIOError, OSError):
            chunk = None
        if chunk:
            self.buf += chunk
        while b"\n" in self.buf:
            line, self.buf = self.buf.split(b"\n", 1)
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            self.since = time.time()
            if "begin" in msg:
                self.current = msg["begin"]
            elif "result" in msg:
                self.done.append(msg["result"])
                self.current = None
            elif "ready" in msg:
                self.audio = msg

    def remaining(self) -> list[str]:
        seen = {d["path"] for d in self.done}
        return [p for p in self.batch if p not in seen]


def _load_preset_map(path: Path) -> dict[str, dict]:
    data = json.loads(path.read_text())
    presets = data.get("presets", {})
    if isinstance(presets, dict):
        return dict(presets)
    return {p["path"]: p for p in presets}


def _write_census(path: Path, meta: dict, results: dict[str, dict], order: list[str], as_dict: bool) -> None:
    if as_dict:
        body: list | dict = {p: results[p] for p in order if p in results}
    else:
        body = [results[p] for p in order if p in results]
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps({"meta": meta, "presets": body}, indent=0, ensure_ascii=False))
    tmp.replace(path)


def run_main(args) -> int:
    scratch = Path(args.scratch)
    scratch.mkdir(parents=True, exist_ok=True)
    seconds = getattr(args, "seconds", SECONDS)
    skip = getattr(args, "skip", SKIP)
    thumb_at = getattr(args, "thumb_at", THUMB_AT)
    geometry = getattr(args, "geometry", False)
    as_dict = getattr(args, "as_dict", False)
    only_missing = getattr(args, "only_missing", False)
    thumbs = Path(getattr(args, "thumbs_dir", None) or THUMBS)
    out_json = Path(getattr(args, "out", None) or CENSUS_JSON)
    thumbs.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if args.paths_file:
        todo = [l.strip() for l in Path(args.paths_file).read_text().splitlines() if l.strip()]
    else:
        todo = sample_presets(args.count, args.seed)
    results: dict[str, dict] = {}
    resume_path = Path(getattr(args, "resume_path", None) or CENSUS_JSON)
    if args.resume and resume_path.exists():
        results = _load_preset_map(resume_path)
        if not args.paths_file or only_missing:
            todo = [p for p in todo if p not in results]
    order = list(results) + [p for p in todo if p not in results]
    if args.paths_file and not only_missing:
        queue = list(todo)
    else:
        queue = [p for p in todo if p not in results]
    print(f"census: {len(queue)} presets to render, {args.jobs} workers", flush=True)
    jobs: list[Job] = []
    idx = 0
    audio_src = None
    fallback = None
    t_start = time.time()
    n_total = len(queue)
    n_done = 0
    last_print = 0.0

    census_old: dict[str, dict] = {}
    if getattr(args, "merge_census", False) and CENSUS_JSON.exists():
        census_old = _load_preset_map(CENSUS_JSON)

    def store(rec: dict) -> None:
        path = rec["path"]
        if census_old:
            merged = dict(census_old.get(path, {}))
            merged.update(rec)
            rec = merged
        results[path] = rec

    def fail(path: str, why: str) -> None:
        store({"path": path, "category": category(path), "ok": False, "error": why})

    try:
        thumbs_rel = thumbs.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        thumbs_rel = str(thumbs)

    def meta_now() -> dict:
        return {
            "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "pack": "cream-of-the-crop", "paths_relative_to": "third_party/presets/cream-of-the-crop",
            "seed": args.seed, "count": sum(1 for p in order if p in results), "size": [W, H], "fps": FPS,
            "song_start": SONG_START, "seconds": seconds, "skip": skip, "thumb_at": thumb_at,
            "audio": audio_src, "builtin_loader": fallback, "jobs": args.jobs,
            "geometry": geometry,
            "thumbs_dir": thumbs_rel,
            "note": "frame_ms was measured with several workers sharing the GPU when jobs > 1",
        }

    last_ckpt = time.time()

    while queue or jobs:
        while queue and len(jobs) < args.jobs:
            batch, queue = queue[: args.batch], queue[args.batch:]
            jobs.append(Job(idx, batch, thumbs, scratch, seconds=seconds, skip=skip,
                            thumb_at=thumb_at, geometry=geometry))
            idx += 1
        select.select([j.proc.stdout for j in jobs], [], [], 0.25)
        for j in list(jobs):
            j.pump()
            for d in j.done:
                if d["path"] not in results or results[d["path"]] is not d:
                    store(d)
            code = j.proc.poll()
            hung = j.current is not None and time.time() - j.since > args.timeout
            stalled = j.current is None and code is None and time.time() - j.since > 60.0
            if code is None and not hung and not stalled:
                continue
            if code is None:
                j.proc.kill()
                j.proc.wait()
            j.pump()
            rest = j.remaining()
            if j.current is not None:
                fail(j.current, "timeout" if hung else f"crash (exit {j.proc.returncode})")
                rest = [p for p in rest if p != j.current]
            elif rest and (code not in (0, None) or stalled) and not j.done:
                # died before starting anything: do not loop forever on a broken worker
                for p in rest:
                    fail(p, "worker failed to start")
                rest = []
            if j.audio:
                audio_src, fallback = j.audio.get("audio"), j.audio.get("fallback")
            n_done += len(j.batch) - len(rest)
            j.listfile.unlink(missing_ok=True)
            jobs.remove(j)
            if rest:
                queue = rest + queue
                n_done -= 0
        now = time.time()
        if now - last_print > 20:
            last_print = now
            live = sum(len(j.done) for j in jobs)
            print(f"  {n_done + live}/{n_total}  {now - t_start:5.0f} s", flush=True)
        if getattr(args, "checkpoint", False) and now - last_ckpt > 45 and results:
            last_ckpt = now
            _write_census(out_json, meta_now(), results, order, as_dict)

    if geometry:
        for rec in results.values():
            if rec.get("ok") and "edge_sharp" in rec:
                rec["flash_level"] = _flash_level(rec)
                rec["geo_score"] = _geo_score(rec)
    _write_census(out_json, meta_now(), results, order, as_dict)
    n_ok = sum(1 for p in order if p in results and results[p].get("ok"))
    n_all = sum(1 for p in order if p in results)
    print(f"census: {n_all} presets, {n_ok} ok, {n_all - n_ok} failed, "
          f"{time.time() - t_start:.0f} s -> {out_json}")
    return 0


# --------------------------------------------------------------------------- contact sheets

def load_census() -> dict[str, dict]:
    return {p["path"]: p for p in json.loads(CENSUS_JSON.read_text())["presets"]}


def contact_sheet(paths: list[str], out: Path, cols: int = 6, label: str = "", start: int = 0,
                  stats: dict[str, dict] | None = None, thumbs: Path | None = None) -> None:
    from PIL import Image, ImageDraw, ImageFont
    tw, th, pad, cap = 320, 180, 4, 16
    rows = (len(paths) + cols - 1) // cols
    head = 22 if label else 0
    sheet = Image.new("RGB", (cols * (tw + pad) + pad, head + rows * (th + cap + pad) + pad), (24, 24, 24))
    draw = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.truetype("/usr/share/fonts/TTF/DejaVuSans-Bold.ttf", 15)
        small = ImageFont.truetype("/usr/share/fonts/TTF/DejaVuSans.ttf", 11)
    except OSError:
        font = small = ImageFont.load_default()
    if label:
        draw.text((pad, 3), label, fill=(255, 255, 255), font=font)
    for n, p in enumerate(paths):
        x = pad + (n % cols) * (tw + pad)
        y = head + pad + (n // cols) * (th + cap + pad)
        f = (thumbs or THUMBS) / thumb_name(p)
        if f.exists():
            sheet.paste(Image.open(f).convert("RGB"), (x, y))
        tag = str(start + n)
        draw.rectangle((x, y, x + 12 + 9 * len(tag), y + 20), fill=(0, 0, 0))
        draw.text((x + 5, y + 2), tag, fill=(255, 255, 0), font=font)
        s = (stats or {}).get(p)
        text = Path(p).stem[:34]
        if s and s.get("ok") and "geo_score" in s:
            text = (f"g{s['geo_score']:.2f} e{s['edge_sharp']:.2f} L{s['line_frac']:.3f} "
                    f"F{s['flat_frac']:.2f} n{s['noise']:.3f} s{s['sym']:.2f} "
                    f"{s.get('flash_level', '')[:3]} {Path(p).stem[:12]}")
        elif s and s.get("ok"):
            text = (f"L{s['lum_mean']:.2f} c{s['chroma']:.2f} b{s['busy_fine']:.3f} t{s['tchange']:.3f} "
                    f"f{s['flash_hz']:.1f} B{s['bass_change']:+.1f} {Path(p).stem[:14]}")
        draw.text((x + 2, y + th + 1), text, fill=(200, 200, 200), font=small)
    out.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out, quality=85)


def sheet_main(args) -> int:
    paths = [l.strip() for l in Path(args.paths_file).read_text().splitlines() if l.strip()]
    stats = load_census() if CENSUS_JSON.exists() else {}
    per = args.per
    out = Path(args.out)
    for k in range(0, len(paths), per):
        o = out if len(paths) <= per else out.with_name(f"{out.stem}_{k // per}{out.suffix}")
        contact_sheet(paths[k:k + per], o, cols=args.cols, label=f"{args.label} [{k}..]", start=k, stats=stats)
        print(o)
    return 0


def pools_main(args) -> int:
    pools = json.loads(POOLS_JSON.read_text())
    stats = load_census() if CENSUS_JSON.exists() else {}
    for look, ab in pools.items():
        paths = list(ab.get("a", [])) + list(ab.get("b", []))
        na = len(ab.get("a", []))
        label = f"{look}: A = 0..{na - 1}" + (f", B = {na}..{len(paths) - 1}" if len(paths) > na else "")
        o = OUT_DIR / f"pool_{look}.jpg"
        contact_sheet(paths, o, cols=6, label=label, stats=stats)
        print(o)
    return 0


def frames_main(args) -> int:
    """Each preset as one row of N frames spread over the run: shows motion, strobing, stillness."""
    from PIL import Image, ImageDraw
    paths = [l.strip() for l in Path(args.paths_file).read_text().splitlines() if l.strip()]
    pcm, _ = load_audio()
    r = Renderer()
    n = args.n
    skip = int(round(SKIP * FPS))
    total = int(round(args.seconds * FPS))
    if args.consecutive:
        want = [total - n * args.consecutive + k * args.consecutive for k in range(n)]
    else:
        want = [skip + round(k * (total - 1 - skip) / (n - 1)) for k in range(n)]
    tw, th = 240, 135
    sheet = Image.new("RGB", (n * tw, len(paths) * th), (0, 0, 0))
    draw = ImageDraw.Draw(sheet)
    for row, p in enumerate(paths):
        def on_frame(i, rgb8, row=row):
            if i in want:
                im = Image.fromarray(rgb8).resize((tw, th), Image.BILINEAR)
                sheet.paste(im, (want.index(i) * tw, row * th))
        frame_sequence(r, str(PRESETS_DIR / p), pcm, args.seconds, on_frame)
        draw.rectangle((0, row * th, 26, row * th + 16), fill=(0, 0, 0))
        draw.text((3, row * th + 2), str(row + args.start), fill=(255, 255, 0))
    r.close()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out, quality=85)
    print(out)
    return 0


# --------------------------------------------------------------------------- candidates

# First-pass statistical filters per pool: (predicate, sort key, best first). They only produce
# the candidate lists; vizengine/data/pools.json was then chosen by eye from contact sheets of
# those candidates ("sheet") and rows of frames over time ("frames").
# p["react"] = bass_sync, p["range"] = lum_p90 - lum_p10.

def _base(p, slow=False):
    """Everywhere: not black, not static, not mostly white, no large-area flashing, not slow."""
    return (p['lum_mean'] >= 0.02 and p['tchange'] >= (0.0015 if slow else 0.004)
            and p['white_frac'] < 0.25 and p['flash_hz'] <= 1.5 and p['flash_max'] < 0.15
            and p['flash_area'] < 0.05 and p['frame_ms'] < 10)


CANDIDATE_FILTERS = {
 'tidewater': (lambda p: _base(p) and 0.08 <= p['lum_mean'] <= 0.30 and p['busy_fine'] < 0.03 and p['chroma'] > 0.10
               and 0.005 <= p['tchange'] <= 0.05 and p['flash_max'] < 0.05,
               lambda p: p['chroma'] - 4 * p['busy_fine']),
 'pressure-drop.a': (lambda p: _base(p) and 0.04 <= p['lum_mean'] <= 0.25 and p['black_frac'] > 0.3 and p['lum_p90'] > 0.25
               and p['tchange'] > 0.02 and p['react'] >= 0.15,
               lambda p: p['react']),
 'pressure-drop.b': (lambda p: _base(p) and 0.38 <= p['lum_mean'] <= 0.75 and p['sat'] > 0.55 and p['chroma'] > 0.3
               and p['range'] > 0.4 and p['white_frac'] < 0.15,
               lambda p: p['chroma'] + p['range']),
 'rapids': (lambda p: _base(p) and 0.05 <= p['lum_mean'] <= 0.25 and p['range'] > 0.3 and p['busy_fine'] > 0.035
               and p['tchange'] > 0.05 and p['black_frac'] > 0.3,
               lambda p: p['busy_fine'] + p['tchange']),
 'marquee': (lambda p: _base(p) and 0.28 <= p['lum_mean'] <= 0.62 and p['chroma'] > 0.28 and p['sat'] > 0.55
               and p['hue_conc'] < 0.7 and 0.012 <= p['busy_fine'] <= 0.08 and p['black_frac'] < 0.25,
               lambda p: p['chroma'] - p['hue_conc'] * 0.3),
 'glasswork': (lambda p: _base(p) and 0.28 <= p['lum_mean'] <= 0.65 and 0.03 <= p['busy_fine'] <= 0.09 and p['range'] > 0.4
               and p['chroma'] > 0.15 and p['tchange'] < 0.12,
               lambda p: p['range'] + p['chroma']),
 'low-lamp': (lambda p: _base(p, True) and 0.025 <= p['lum_mean'] <= 0.12 and p['tchange'] < 0.012 and p['busy_fine'] < 0.015
               and p['hue_conc'] > 0.8 and p['flash_max'] < 0.02 and p['white_frac'] < 0.01,
               lambda p: -p['tchange']),
 'drift': (lambda p: _base(p, True) and 0.07 <= p['lum_mean'] <= 0.32 and p['tchange'] < 0.02 and p['busy_fine'] < 0.03
               and 0.12 < p['chroma'] < 0.45 and p['sat'] > 0.5 and p['flash_max'] < 0.03 and p['white_frac'] < 0.03,
               lambda p: -p['tchange']),
 'portal.a': (lambda p: _base(p) and 0.05 <= p['lum_mean'] <= 0.25 and p['tchange'] > 0.04 and p['react'] >= 0.12
               and p['black_frac'] > 0.25 and p['chroma'] > 0.05,
               lambda p: p['tchange'] + p['react']),
 'portal.b': (lambda p: _base(p) and 0.45 <= p['lum_mean'] <= 0.8 and p['chroma'] > 0.25 and p['white_frac'] < 0.2
               and p['range'] > 0.3,
               lambda p: p['lum_mean'] + p['chroma']),
}


def candidates_main(args) -> int:
    stats = [p for p in load_census().values() if p["ok"]]
    for p in stats:
        p["react"] = p.get("bass_sync", max(abs(p["bass_lum"]), abs(p["bass_change"])))
        p["range"] = p["lum_p90"] - p["lum_p10"]
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for name, (flt, score) in CANDIDATE_FILTERS.items():
        c = sorted([p for p in stats if flt(p)], key=score, reverse=True)
        (out / f"{name}.txt").write_text("\n".join(p["path"] for p in c[: args.n]) + "\n")
        print(f"{name:18s} {len(c):4d} candidates -> {out / (name + '.txt')}")
    return 0


# --------------------------------------------------------------------------- geometry pass

def geo_todo(count: int, seed: int) -> list[str]:
    """Keyword matches first, then the seeded sample's presets that were not already included."""
    keyword: list[str] = []
    for p in sorted(PRESETS_DIR.rglob("*.milk")):
        r = rel(p)
        if r.split("/", 1)[0].startswith("!"):
            continue
        low = r.lower()
        if any(k in low for k in GEO_KEYWORDS):
            keyword.append(r)
    have = set(keyword)
    extra = [p for p in sample_presets(count, seed) if p not in have]
    return keyword + extra


def _sheet_ok(p: dict) -> bool:
    """Drop failed loads, still pictures and near-white frames. Flashing stays in."""
    if not p.get("ok") or "edge_sharp" not in p:
        return False
    if p.get("static"):
        return False
    if (p.get("white_frac") or 0) >= 0.28 or (p.get("lum_mean") or 0) >= 0.82:
        return False
    return True


def _family_members(presets: dict[str, dict]) -> dict[str, list[dict]]:
    """One ranked list per family. A preset may sit in more than one list."""
    kept = [p for p in presets.values() if _sheet_ok(p)]

    def low(p):
        return p["path"].lower()

    def tunnels(p):
        s = low(p)
        if any(w in s for w in ("grid", "lattice", "spiro", "kaleid", "mandala", "spectrum")):
            return False
        return "tunnel" in s or "wire" in s or "cathedral" in s

    def kaleid(p):
        s = low(p)
        if any(w in s for w in ("kaleid", "mandala", "mirror")):
            return True
        return p["sym"] >= 0.86 and p["edge_sharp"] >= 0.18 and p["line_frac"] >= 0.008 and p["lum_mean"] >= 0.04

    def lines(p):
        s = low(p)
        if any(w in s for w in ("spiro", "lissajous", "spectrum", "oscillo")) or "wire flat" in s:
            return True
        return (p["line_frac"] >= 0.025 and p["flat_frac"] < 0.22 and p["edge_sharp"] >= 0.20
                and p["sym"] < 0.88 and p["lum_mean"] >= 0.03)

    def polygons(p):
        s = low(p)
        hints = ("nested circle", "nested square", "nested ellipse", "nested hexagon",
                 "nested triangle", "nested pyramid", "squares", "cube", "triangle",
                 "circles nested", "honeycomb", "pyramid", "dancer/shapes", "/radial", "concentric")
        if any(h in s for h in hints):
            return True
        return p["flat_frac"] >= 0.38 and p["edge_sharp"] >= 0.22 and p["line_frac"] < 0.025

    def grids(p):
        s = low(p)
        if "grid" in s or "lattice" in s:
            return True
        return (p["line_frac"] >= 0.018 and p["sym_lr"] >= 0.78 and p["sym_tb"] >= 0.78
                and p["flat_frac"] >= 0.22 and p["edge_sharp"] >= 0.16)

    def gscore(p):
        return p["geo_score"]

    specs = {
        "tunnels-wire": (tunnels, lambda p: gscore(p) + 0.35 * p["sym_rot"] + min(p["line_frac"] / 0.035, 1.0)),
        "kaleidoscopes": (kaleid, lambda p: 1.2 * p["sym"] + p["edge_sharp"] + 0.5 * min(p["line_frac"] / 0.03, 1.0)),
        "lines": (lines, lambda p: min(p["line_frac"] / 0.03, 1.5) + p["edge_sharp"] - min(p["noise"] / 0.02, 1.0)),
        "polygons": (polygons, lambda p: min(p["flat_frac"] / 0.40, 1.0) + p["edge_sharp"] + 0.3 * p["sym"]),
        "grids": (grids, lambda p: (0.6 * min(p["line_frac"] / 0.03, 1.0) + 0.5 * min(p["flat_frac"] / 0.40, 1.0)
                                    + 0.2 * (p["sym_lr"] + p["sym_tb"]) + 0.3 * p["edge_sharp"])),
    }
    out = {}
    for name, (pred, score) in specs.items():
        rows = [p for p in kept if pred(p)]
        rows.sort(key=score, reverse=True)
        out[name] = rows
    return out


def geo_write_sheets(per: int = 48) -> dict[str, list[dict]]:
    presets = _load_preset_map(GEO_JSON)
    for rec in presets.values():
        if rec.get("ok") and "edge_sharp" in rec:
            rec["flash_level"] = _flash_level(rec)
            rec["geo_score"] = _geo_score(rec)
    families = _family_members(presets)
    thumbs = OUT_DIR / "geo" / "thumbs"
    titles = {
        "tunnels-wire": "tunnels / wireframes",
        "kaleidoscopes": "kaleidoscopes / symmetry",
        "lines": "lines / oscilloscope",
        "polygons": "polygons / concentric shapes",
        "grids": "grids",
    }
    out_dir = OUT_DIR / "geo"
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, rows in families.items():
        show = rows[:per]
        paths = [p["path"] for p in show]
        (out_dir / f"{name}.txt").write_text("\n".join(paths) + ("\n" if paths else ""))
        if paths:
            contact_sheet(paths, out_dir / f"{name}.jpg", cols=8,
                          label=f"{titles[name]}  top {len(paths)} of {len(rows)}",
                          stats={p["path"]: p for p in show}, thumbs=thumbs)
        print(f"geo family {name:16s} {len(rows):5d} kept, sheet {len(paths)}")
    return families


def geo_main(args) -> int:
    if args.sheets_only:
        if not GEO_JSON.exists():
            print(f"geo: {GEO_JSON} is missing", file=sys.stderr)
            return 1
        geo_write_sheets(args.per)
        return 0
    if args.jobs > 3:
        print("geo: capping --jobs at 3 (shared GPU)", flush=True)
        args.jobs = 3
    scratch = Path(args.scratch)
    scratch.mkdir(parents=True, exist_ok=True)
    todo = geo_todo(args.count, args.seed)
    listfile = scratch / f"census_geo_{os.getpid()}.txt"
    listfile.write_text("\n".join(todo) + "\n")
    print(f"geo: {len(todo)} presets ({args.count} seeded sample plus keyword matches), "
          f"{args.seconds:.1f}s render, skip {args.skip:.1f}s", flush=True)
    args.paths_file = str(listfile)
    args.resume = GEO_JSON.exists()
    args.resume_path = str(GEO_JSON)
    args.only_missing = True
    args.out = str(GEO_JSON)
    args.as_dict = True
    args.geometry = True
    args.checkpoint = True
    args.merge_census = True
    args.thumbs_dir = str(OUT_DIR / "geo" / "thumbs")
    rc = run_main(args)
    listfile.unlink(missing_ok=True)
    if GEO_JSON.exists():
        geo_write_sheets(args.per)
    return rc


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="render the sample and write census.json")
    r.add_argument("--count", type=int, default=2400)
    r.add_argument("--seed", type=int, default=20261128)
    r.add_argument("--jobs", type=int, default=4)
    r.add_argument("--batch", type=int, default=25)
    r.add_argument("--timeout", type=float, default=PRESET_TIMEOUT, help="seconds per preset")
    r.add_argument("--resume", action="store_true", help="keep results already in census.json")
    r.add_argument("--paths-file", help="render exactly these relative paths (with --resume: merge)")
    r.add_argument("--scratch", default=os.environ.get("TMPDIR", "/tmp"))
    w = sub.add_parser("worker")
    w.add_argument("--list", required=True)
    w.add_argument("--thumbs", required=True)
    w.add_argument("--seconds", type=float, default=SECONDS)
    w.add_argument("--skip", type=float, default=SKIP)
    w.add_argument("--thumb-at", type=float, default=THUMB_AT)
    w.add_argument("--geometry", action="store_true")
    g = sub.add_parser("geo", help="geometry metrics, census_geo.json and family contact sheets")
    g.add_argument("--count", type=int, default=3000, help="seeded sample, added on top of keyword matches")
    g.add_argument("--seed", type=int, default=20261130)
    g.add_argument("--jobs", type=int, default=3)
    g.add_argument("--batch", type=int, default=20)
    g.add_argument("--timeout", type=float, default=22.0, help="seconds per preset")
    g.add_argument("--seconds", type=float, default=GEO_SECONDS, help="song seconds rendered, including the skip")
    g.add_argument("--skip", type=float, default=GEO_SKIP)
    g.add_argument("--thumb-at", type=float, default=GEO_THUMB_AT)
    g.add_argument("--per", type=int, default=48, help="tiles per family contact sheet")
    g.add_argument("--scratch", default=os.environ.get("TMPDIR", "/tmp"))
    g.add_argument("--sheets-only", action="store_true", help="rebuild sheets from census_geo.json")
    s = sub.add_parser("sheet", help="contact sheet(s) of thumbnails for a list of relative paths")
    s.add_argument("--paths-file", required=True)
    s.add_argument("--out", required=True)
    s.add_argument("--per", type=int, default=30)
    s.add_argument("--cols", type=int, default=6)
    s.add_argument("--label", default="")
    sub.add_parser("pools", help="contact sheets of every pool in vizengine/data/pools.json")
    f = sub.add_parser("frames", help="rows of frames over time for a list of presets")
    f.add_argument("--paths-file", required=True)
    f.add_argument("--out", required=True)
    f.add_argument("--n", type=int, default=6)
    f.add_argument("--seconds", type=float, default=SECONDS)
    f.add_argument("--consecutive", type=int, default=0,
                   help="take the last N frames, this many frames apart (1 = adjacent frames)")
    f.add_argument("--start", type=int, default=0)
    c = sub.add_parser("candidates", help="write per-pool candidate lists from the stat filters")
    c.add_argument("--out", required=True)
    c.add_argument("--n", type=int, default=60)
    args = ap.parse_args()
    return {"candidates": candidates_main, "run": run_main, "worker": worker_main, "sheet": sheet_main,
            "pools": pools_main, "frames": frames_main, "geo": geo_main}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
