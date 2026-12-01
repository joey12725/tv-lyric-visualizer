"""Compare a TV decoder's thumbnail with the picture the hub sent.

Protocol section 3.14. The TV detours the decoder onto a texture for a moment,
scales a few frames and returns JPEG thumbnails labelled with the same
``epoch`` and ``media_us`` the hub put on the access unit. The hub decodes
that access unit from the proof ring (``portal.proof``), scales it the same
way, and decides whether the TV's decoder rendered the frame.

Scaling (same function for the reference and for any client that builds a
thumbnail):

* Same width and height: the pixels are kept as they are.
* Both sides shrinking (every real check: 3840x2160 or 1920x1080 down to
  960x540): Pillow ``BOX``, which area-averages source pixels. That is the
  same idea as ffmpeg ``scale=W:H:flags=area``.
* Anything else (an upscale, or shrinking only one side): Pillow ``BILINEAR``,
  ffmpeg ``scale=flags=bilinear``.

A clean frame that has only been through JPEG quality 92 must pass with
margin. Green or magenta blocks and lines are a failed decode. A frame that
is the picture shifted by motion (the TV grabbed the next frame) is flagged
and is not treated as a broken decoder. Swapped chroma, or chroma that the
fit has to throw away, is a failed decode.

The TV's GPU converts YUV to RGB with its own matrix and range. That shift is
global (the bedroom 2160p captures were the same picture, about a BT.601
map, and the old block test called it green). :func:`compare_frames` fits one
affine colour map for the whole frame, ``captured ≈ M · reference + offset``,
then scores the residual. A near-singular or channel-swapping map is a
conclusive chroma failure even when the residual is small.

Thresholds are the module constants below. Residual after the fit, measured
on the synthetic scene in ``portal/tests/test_decode_check.py`` and on the
bedroom captures:

* JPEG quality 92 of the scene: 46.04 dB, worst block 0.99, mean absolute
  difference 1.39, 0 bad blocks.
* The same scene decoded as BT.601 limited / BT.601 full / BT.709 full:
  58.91 / 42.25 / 42.24 dB, worst block 0.39 / 9.70 / 9.74, all clean.
* Bedroom Fire TV captures (``out/decoder_lab/bedroom``, left/right halves):
  29.54, 29.47 and 29.15 dB, mean absolute difference at most 6.94, worst
  block 16.10, 0 bad blocks.
* Two-pixel green lines: 21.30 dB, 60 bad blocks, worst distance 29.66.
  The same lines on a BT.601-limited picture: 21.29 dB, 60 blocks, 30.21.
* Four solid green blocks: 23.51 dB, 5 bad blocks, worst distance 232.88.
* One frame of motion: 20.35 dB, inconclusive. The same after a BT.601
  decode of the next frame: 20.30 dB, still inconclusive.
* Cb/Cr swapped: residual 58.79 dB (the map absorbs it) but the matrix
  determinant is -1.0 and it swaps channels, so it is a conclusive chroma
  failure. 175 unfitted blocks are far off (worst 104).

The pass line is residual PSNR 25 dB, mean absolute difference 8, and no
16x16 block whose residual mean is 18 or more away. 25 dB sits under a sharp
testsrc2 JPEG (27.01 dB, no far block) and the bedroom captures, and above a
two-pixel green line.
"""

from __future__ import annotations

import base64
import binascii
import io
import json
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from .hub_api import PREVIEW_ROOM, canonical_room
from .proof import FrameRing

ROOT = Path(__file__).resolve().parents[1]
CHECK_ROOT = ROOT / "out" / "decode_check"
CHECK_KEEP = 50
BLOCK = 16

# Residual PSNR after the affine colour fit. A sharp testsrc2 frame through
# JPEG q92 measures about 27 dB (chroma ringing at the edges, no far block).
# The bedroom captures land at about 29 dB. A two-pixel green line is about
# 21 dB with a worst block near 30. 25 sits under the clean cases and above
# the green line.
PSNR_PASS = 25.0
MAD_PASS = 8.0
BAD_PASS = 0
FAR_DIST = 18.0
# A colour map that collapses a channel, or turns the picture inside out.
SINGULAR_DET = 0.2
SINGULAR_COND = 8.0
# Share of blocks still far off, with luma already agreeing: the fit could
# not explain the colour, and it is not a few local tears.
CHROMA_BLOCK_FRACTION = 0.5
# A line or a painted block pulls the green (or red and blue) mean well clear
# of the other channels. A handful of blocks, or one block that is mostly
# the wrong colour, is enough: JPEG error never does either.
GREEN_DELTA = 12.0
GREEN_LEAD = 8.0
GREEN_COUNT = 3
MAGENTA_COUNT = 3
STRONG_GREEN = 48.0
# Luma of the fitted picture still agrees, but the colour residual does not.
PSNR_CHROMA_LUMA = 32.0
# A one-frame shift of a moving picture lines up at a small offset and gains
# several dB. Corruption does not.
SHIFT_GAIN_DB = 2.0
SHIFT_RADIUS = 8
PSNR_CAP = 99.0

_ROOM_NAME = re.compile(r"^[a-z0-9_-]{1,64}\Z")

# BT.709 full-range luma, matching the RGB thumbnails.
_KR = 0.2126
_KB = 0.0722
_KG = 1.0 - _KR - _KB


def scale_rgb(image: np.ndarray, width: int, height: int) -> np.ndarray:
    """Scale an ``H x W x 3`` uint8 RGB picture to ``width`` x ``height``.

    Area averaging when both dimensions shrink, bilinear otherwise, and the
    original array when the size already matches. See the module docstring.
    """
    frame = np.ascontiguousarray(image)
    if frame.ndim != 3 or frame.shape[2] != 3:
        raise ValueError("expected an RGB picture")
    src_h, src_w = frame.shape[:2]
    width = int(width)
    height = int(height)
    if width < 1 or height < 1:
        raise ValueError("target size must be positive")
    if src_w == width and src_h == height:
        return frame
    shrinking = width <= src_w and height <= src_h
    resample = Image.Resampling.BOX if shrinking else Image.Resampling.BILINEAR
    resized = Image.fromarray(frame, "RGB").resize((width, height), resample)
    return np.asarray(resized, dtype=np.uint8)


def rgb_to_ycbcr(image: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """BT.709 full-range Y, Cb, Cr. Cb and Cr are centred on 128."""
    x = image.astype(np.float64)
    r, g, b = x[..., 0], x[..., 1], x[..., 2]
    y = _KR * r + _KG * g + _KB * b
    cb = (b - y) / (2.0 * (1.0 - _KB)) + 128.0
    cr = (r - y) / (2.0 * (1.0 - _KR)) + 128.0
    return y, cb, cr


def ycbcr_to_rgb(y: np.ndarray, cb: np.ndarray, cr: np.ndarray) -> np.ndarray:
    """Inverse of :func:`rgb_to_ycbcr`, clipped to a uint8 RGB picture."""
    cr_p = cr - 128.0
    cb_p = cb - 128.0
    r = y + cr_p * (2.0 * (1.0 - _KR))
    b = y + cb_p * (2.0 * (1.0 - _KB))
    g = (y - _KR * r - _KB * b) / _KG
    stacked = np.stack((r, g, b), axis=-1)
    return np.clip(np.rint(stacked), 0, 255).astype(np.uint8)


def swap_chroma(image: np.ndarray) -> np.ndarray:
    """The same picture with Cb and Cr exchanged. Luma is unchanged."""
    y, cb, cr = rgb_to_ycbcr(image)
    return ycbcr_to_rgb(y, cr, cb)


def psnr(left: np.ndarray, right: np.ndarray) -> float:
    """Peak signal to noise against a peak of 255. Identical pictures return 99."""
    diff = left.astype(np.float64) - right.astype(np.float64)
    mse = float(np.mean(diff * diff))
    if mse <= 1e-12:
        return PSNR_CAP
    return float(10.0 * np.log10((255.0 * 255.0) / mse))


def _block_means(image: np.ndarray) -> list[tuple[int, int, np.ndarray]]:
    height, width = image.shape[:2]
    rows: list[tuple[int, int, np.ndarray]] = []
    for y in range(0, height, BLOCK):
        for x in range(0, width, BLOCK):
            tile = image[y:y + BLOCK, x:x + BLOCK].astype(np.float64)
            rows.append((x, y, tile.mean(axis=(0, 1))))
    return rows


def _shift_psnr(reference: np.ndarray, captured: np.ndarray, dx: int, dy: int) -> float:
    height, width = reference.shape
    x0 = max(0, dx)
    x1 = min(width, width + dx)
    y0 = max(0, dy)
    y1 = min(height, height + dy)
    if x1 - x0 < width // 2 or y1 - y0 < height // 2:
        return 0.0
    left = reference[y0:y1, x0:x1]
    right = captured[y0 - dy:y1 - dy, x0 - dx:x1 - dx]
    return psnr(left, right)


def apply_color_map(image: np.ndarray, matrix: Any, offset: Any) -> np.ndarray:
    """``M · rgb + offset`` as a float picture. ``matrix`` is 3x3, rows are outputs."""
    linear = np.asarray(matrix, dtype=np.float64).reshape(3, 3)
    shift = np.asarray(offset, dtype=np.float64).reshape(3)
    flat = image.reshape(-1, 3).astype(np.float64) @ linear.T + shift
    return flat.reshape(image.shape[:2] + (3,))


def residual_panel(reference: np.ndarray, captured: np.ndarray, transform: dict[str, Any] | None) -> np.ndarray:
    """``|captured − fitted| × 4``, so a person can see where the fit missed."""
    if isinstance(transform, dict) and transform.get("matrix") is not None and transform.get("offset") is not None:
        fitted = apply_color_map(reference, transform["matrix"], transform["offset"])
    else:
        fitted = reference.astype(np.float64)
    diff = np.abs(captured.astype(np.float64) - fitted) * 4.0
    return np.clip(np.rint(diff), 0, 255).astype(np.uint8)


def fit_color_map(reference: np.ndarray, captured: np.ndarray) -> dict[str, Any]:
    """Affine map from ``reference`` RGB to ``captured`` RGB.

    Least squares on the pixels, then a few reweighted passes so a torn
    block does not drag the matrix. A small ridge toward the identity keeps
    a flat picture from inventing a singular map. The returned matrix is
    3x3 (each row is one output channel) plus an offset of length 3.
    """
    ref = np.ascontiguousarray(reference)
    cap = np.ascontiguousarray(captured)
    if ref.shape[:2] != cap.shape[:2]:
        ref = scale_rgb(ref, cap.shape[1], cap.shape[0])
    pixels_r = ref.reshape(-1, 3).astype(np.float64)
    pixels_c = cap.reshape(-1, 3).astype(np.float64)
    count = pixels_r.shape[0]
    step = int(np.ceil(count / 800_000)) if count > 800_000 else 1
    sample_r = pixels_r[::step]
    sample_c = pixels_c[::step]
    sample_n = sample_r.shape[0]
    design = np.concatenate((sample_r, np.ones((sample_n, 1))), axis=1)
    weights = np.ones(sample_n)
    prior = np.zeros((4, 3))
    prior[0, 0] = prior[1, 1] = prior[2, 2] = 1.0
    beta = prior.copy()
    for _ in range(5):
        scale = np.sqrt(weights)[:, None]
        weighted = design * scale
        normal = weighted.T @ weighted
        lam = 0.05 * sample_n
        normal = normal + lam * np.eye(4)
        moment = weighted.T @ (sample_c * scale) + lam * prior
        try:
            beta = np.linalg.solve(normal, moment)
        except np.linalg.LinAlgError:
            beta = np.linalg.lstsq(normal, moment, rcond=None)[0]
        error = np.linalg.norm(sample_c - design @ beta, axis=1)
        med = float(np.median(error))
        mad = float(np.median(np.abs(error - med)))
        huber = max(mad * 1.4826, 1.5)
        limit = 2.5 * huber
        weights = np.ones(sample_n)
        heavy = error > limit
        weights[heavy] = limit / np.maximum(error[heavy], 1e-6)
    matrix = beta[:3, :].T
    offset = beta[3, :]
    return _describe_map(matrix, offset)


def _describe_map(matrix: np.ndarray, offset: np.ndarray) -> dict[str, Any]:
    try:
        det = float(np.linalg.det(matrix))
    except np.linalg.LinAlgError:
        det = 0.0
    if not np.isfinite(det):
        det = 0.0
    try:
        cond = float(np.linalg.cond(matrix))
    except np.linalg.LinAlgError:
        cond = 1e9
    if not np.isfinite(cond):
        cond = 1e9
    dominant = [int(np.argmax(np.abs(matrix[row]))) for row in range(3)]
    channel_swap = dominant != [0, 1, 2] or len(set(dominant)) < 3 or det < 0
    singular = abs(det) < SINGULAR_DET or cond > SINGULAR_COND
    return {
        "matrix": [[round(float(value), 6) for value in row] for row in matrix],
        "offset": [round(float(value), 4) for value in offset],
        "det": round(det, 4),
        "cond": round(cond, 3),
        "channel_swap": bool(channel_swap),
        "singular": bool(singular),
    }


def _best_shift(reference: np.ndarray, captured: np.ndarray, at_zero: float) -> tuple[float, int, int]:
    """Best luma-PSNR gain from sliding the capture by a few pixels, and that offset."""
    best_gain = 0.0
    best = (0, 0)
    for dy in range(-SHIFT_RADIUS, SHIFT_RADIUS + 1, 2):
        for dx in range(-SHIFT_RADIUS, SHIFT_RADIUS + 1, 2):
            if dx == 0 and dy == 0:
                continue
            gain = _shift_psnr(reference, captured, dx, dy) - at_zero
            if gain > best_gain:
                best_gain = gain
                best = (dx, dy)
    return best_gain, best[0], best[1]


def _empty_verdict(reason: str, *, conclusive: bool = False) -> dict[str, Any]:
    return {
        "ok": False,
        "psnr": None,
        "bad_blocks": 0,
        "worst_block": None,
        "reason": reason,
        "conclusive": conclusive,
        "mad": None,
        "transform": None,
    }


def _paint_flags(delta: np.ndarray) -> tuple[bool, bool, bool, bool]:
    green = (
        float(delta[1]) >= GREEN_DELTA
        and float(delta[1]) >= float(delta[0]) + GREEN_LEAD
        and float(delta[1]) >= float(delta[2]) + GREEN_LEAD
    )
    magenta = (
        float(delta[0]) >= GREEN_DELTA
        and float(delta[2]) >= GREEN_DELTA
        and float(delta[0]) >= float(delta[1]) + GREEN_LEAD
        and float(delta[2]) >= float(delta[1]) + GREEN_LEAD
    )
    return (
        green,
        magenta,
        green and float(delta[1]) >= STRONG_GREEN,
        magenta and float(delta[0]) >= STRONG_GREEN and float(delta[2]) >= STRONG_GREEN,
    )


def _scan_blocks(reference: np.ndarray, captured: np.ndarray, fitted: np.ndarray) -> dict[str, Any]:
    """Residual block distances, and the same count on the unfitted picture."""
    bad = raw_bad = green = magenta = 0
    strong_green = strong_magenta = False
    blocks = 0
    worst: dict[str, Any] | None = None
    raw_worst: dict[str, Any] | None = None
    for (x, y, left), (_, _, right) in zip(_block_means(reference), _block_means(captured)):
        blocks += 1
        raw_delta = right - left
        raw_dist = float(np.linalg.norm(raw_delta))
        if raw_dist >= FAR_DIST:
            raw_bad += 1
        if raw_worst is None or raw_dist > float(raw_worst["dist"]):
            raw_worst = {
                "x": int(x), "y": int(y), "dist": round(raw_dist, 2),
                "ref": [round(float(v), 1) for v in left],
                "got": [round(float(v), 1) for v in right],
            }
        tile = fitted[y:y + BLOCK, x:x + BLOCK]
        expect = tile.reshape(-1, 3).mean(axis=0)
        delta = right - expect
        dist = float(np.linalg.norm(delta))
        is_green, is_magenta, hard_green, hard_magenta = _paint_flags(delta)
        if dist >= FAR_DIST:
            bad += 1
        if is_green:
            green += 1
            strong_green = strong_green or hard_green
        if is_magenta:
            magenta += 1
            strong_magenta = strong_magenta or hard_magenta
        if worst is None or dist > float(worst["dist"]):
            worst = {
                "x": int(x), "y": int(y), "dist": round(dist, 2),
                "ref": [round(float(v), 1) for v in expect],
                "got": [round(float(v), 1) for v in right],
            }
    return {
        "bad": bad, "raw_bad": raw_bad, "blocks": blocks,
        "green": green, "magenta": magenta,
        "strong_green": strong_green, "strong_magenta": strong_magenta,
        "worst": worst, "raw_worst": raw_worst,
    }


FLAT_STD = 4.0   # RGB standard deviation below which a picture counts as one flat colour


def compare_frames(reference: np.ndarray, captured: np.ndarray) -> dict[str, Any]:
    """Verdict for two RGB pictures. The reference is scaled to the capture.

    A single affine colour map is fitted from the reference to the capture
    and the residual is what gets scored. ``ok`` is true only for a clean
    residual under a plausible map. ``conclusive`` is false for motion and
    for anything that is not clearly clean or clearly a bad decode, so a
    policy can avoid banning a rung on a timing miss. ``psnr`` is the
    residual (after the fit). ``transform`` is the fitted map.
    """
    ref = np.ascontiguousarray(reference)
    cap = np.ascontiguousarray(captured)
    if cap.ndim != 3 or cap.shape[2] != 3 or ref.ndim != 3 or ref.shape[2] != 3:
        return _empty_verdict("decode_failed")
    if ref.shape[0] != cap.shape[0] or ref.shape[1] != cap.shape[1]:
        ref = scale_rgb(ref, cap.shape[1], cap.shape[0])
    # A capture that is (nearly) one flat colour while the reference has a picture is a
    # failed capture on the TV (the frame never reached the read-back surface, seen on the
    # Fire OS 6 detour), not a decode. It must never ban a rung. A flat reference (a black
    # frame) proves nothing either.
    ref_spread = float(ref.astype(np.float64).std())
    cap_spread = float(cap.astype(np.float64).std())
    if ref_spread < FLAT_STD:
        return dict(_empty_verdict("flat_reference"), cap_std=round(cap_spread, 2))
    if cap_spread < FLAT_STD:
        return dict(_empty_verdict("capture_blank"), ref_std=round(ref_spread, 2),
                    cap_mean=round(float(cap.mean()), 2))
    transform = fit_color_map(ref, cap)
    fitted = apply_color_map(ref, transform["matrix"], transform["offset"])
    residual = cap.astype(np.float64) - fitted
    mse = float(np.mean(residual * residual))
    value = PSNR_CAP if mse <= 1e-12 else float(10.0 * np.log10((255.0 * 255.0) / mse))
    abs_err = np.abs(residual)
    mad = {
        "r": round(float(abs_err[..., 0].mean()), 3),
        "g": round(float(abs_err[..., 1].mean()), 3),
        "b": round(float(abs_err[..., 2].mean()), 3),
    }
    scanned = _scan_blocks(ref, cap, fitted)
    bad = int(scanned["bad"])
    green = int(scanned["green"])
    magenta = int(scanned["magenta"])
    worst = scanned["worst"]
    map_bad = bool(transform["channel_swap"] or transform["singular"])
    y_fit, _, _ = rgb_to_ycbcr(np.clip(np.rint(fitted), 0, 255).astype(np.uint8))
    y_cap, _, _ = rgb_to_ycbcr(cap)
    y_value = psnr(y_fit, y_cap)
    if map_bad:
        # The map itself is the failure (a swap, or chroma thrown away). The
        # residual can be tiny because the fit absorbed it; count the blocks
        # the unfitted picture gets wrong so the failure is visible.
        reason, ok, conclusive = "chroma", False, True
        bad = max(bad, int(scanned["raw_bad"]))
        if scanned["raw_worst"] is not None:
            worst = scanned["raw_worst"]
    elif green >= GREEN_COUNT or scanned["strong_green"]:
        reason, ok, conclusive = "green blocks", False, True
    elif magenta >= MAGENTA_COUNT or scanned["strong_magenta"]:
        reason, ok, conclusive = "magenta blocks", False, True
    elif value >= PSNR_PASS and max(mad.values()) <= MAD_PASS and bad <= BAD_PASS:
        reason, ok, conclusive = "clean", True, True
    else:
        gain, dx, dy = _best_shift(y_fit, y_cap, y_value)
        fraction = bad / scanned["blocks"] if scanned["blocks"] else 0.0
        if (dx or dy) and gain >= SHIFT_GAIN_DB:
            reason, ok, conclusive = "motion", False, False
        elif y_value >= PSNR_CHROMA_LUMA and fraction >= CHROMA_BLOCK_FRACTION and value < PSNR_PASS:
            # Luma still agrees and the colour is wrong on most of the frame.
            reason, ok, conclusive = "chroma", False, True
        elif bad >= 8 and value < PSNR_PASS:
            reason, ok, conclusive = "corrupt", False, True
        else:
            reason, ok, conclusive = "motion", False, False
    return {
        "ok": ok,
        "psnr": round(float(value), 2),
        "bad_blocks": int(bad),
        "worst_block": worst,
        "reason": reason,
        "conclusive": conclusive,
        "mad": mad,
        "green_blocks": green,
        "magenta_blocks": magenta,
        "transform": transform,
    }


def jpeg_rgb(blob: bytes) -> np.ndarray:
    """Decode a JPEG thumbnail to RGB uint8."""
    with Image.open(io.BytesIO(blob)) as image:
        return np.asarray(image.convert("RGB"), dtype=np.uint8)


def encode_jpeg(image: np.ndarray, quality: int = 92) -> bytes:
    """JPEG quality 92, 4:2:0, the thumbnail the TV sends."""
    buf = io.BytesIO()
    Image.fromarray(np.ascontiguousarray(image), "RGB").save(
        buf, format="JPEG", quality=int(quality), subsampling=2,
    )
    return buf.getvalue()


def decode_last_rgb(blob: bytes, codec: str, width: int, height: int, nframes: int,
                    timeout: float = 15.0) -> np.ndarray:
    """Decode Annex-B and return the last picture as RGB. Runs ffmpeg."""
    fmt = "hevc" if codec == "hevc" else "h264"
    last = max(0, int(nframes) - 1)
    width = int(width)
    height = int(height)
    try:
        proc = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error",
             "-f", fmt, "-i", "pipe:0",
             "-vf", f"select=eq(n\\,{last})",
             "-frames:v", "1",
             "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
            input=blob, capture_output=True, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("ffmpeg timed out") from exc
    except OSError as exc:
        raise RuntimeError(str(exc)) from exc
    need = width * height * 3
    raw = proc.stdout or b""
    if proc.returncode != 0 or len(raw) < need:
        detail = (proc.stderr or b"").decode("utf-8", "replace").strip()
        raise RuntimeError(detail or f"ffmpeg exited {proc.returncode} with {len(raw)} bytes")
    frame = np.frombuffer(raw[-need:], dtype=np.uint8).reshape((height, width, 3))
    return np.array(frame, copy=True)


def _room_dir(room: str, root: Path | None) -> Path | None:
    name = canonical_room(room)
    if name is None and isinstance(room, str) and _ROOM_NAME.match(room.strip().lower()):
        name = room.strip().lower()
    if name is None or name == PREVIEW_ROOM:
        return None
    return (root if root is not None else CHECK_ROOT) / name


def check_filename(when: float, epoch: int, media_us: int) -> str:
    stamp = datetime.fromtimestamp(when, timezone.utc).strftime("%Y-%m-%dT%H-%M-%S.%fZ")
    return f"{stamp}-e{int(epoch)}-{int(media_us)}.png"


def prune_checks(room: str, keep: int = CHECK_KEEP, root: Path | None = None) -> None:
    """Leave the newest ``keep`` side-by-side PNGs and their JSON sidecars."""
    directory = _room_dir(room, root)
    if directory is None or not directory.is_dir():
        return
    pngs = sorted(directory.glob("*.png"), key=lambda item: item.name)
    if len(pngs) <= keep:
        return
    for old in pngs[:len(pngs) - keep]:
        old.unlink(missing_ok=True)
        old.with_suffix(".json").unlink(missing_ok=True)


def _save_pair(room: str, reference: np.ndarray, captured: np.ndarray, verdict: dict[str, Any],
               epoch: int, media_us: int, root: Path | None) -> str | None:
    directory = _room_dir(room, root)
    if directory is None:
        return None
    directory.mkdir(parents=True, exist_ok=True)
    left = np.ascontiguousarray(reference)
    right = np.ascontiguousarray(captured)
    if left.shape[0] != right.shape[0] or left.shape[1] != right.shape[1]:
        left = scale_rgb(left, right.shape[1], right.shape[0])
    panel = residual_panel(left, right, verdict.get("transform") if isinstance(verdict, dict) else None)
    pair = np.concatenate((left, right, panel), axis=1)
    name = check_filename(time.time(), epoch, media_us)
    dest = directory / name
    Image.fromarray(pair, "RGB").save(dest, format="PNG")
    side = {
        "epoch": int(epoch),
        "media_us": int(media_us),
        "verdict": {
            k: verdict.get(k) for k in ("ok", "psnr", "bad_blocks", "worst_block", "reason", "transform")
        },
        "png": name,
    }
    dest.with_suffix(".json").write_text(json.dumps(side, separators=(",", ":")), encoding="utf-8")
    prune_checks(room, root=root)
    return str(dest)


def _combine(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """One verdict for a check that carried several frames. A bad decode wins."""
    if not rows:
        return _empty_verdict("no_frames")
    failures = [row for row in rows if row.get("conclusive") and not row.get("ok")]
    if failures:
        return max(failures, key=lambda row: int(row.get("bad_blocks") or 0))
    if all(row.get("ok") for row in rows):
        return min(rows, key=lambda row: float(row.get("psnr") if row.get("psnr") is not None else 0))
    motions = [row for row in rows if row.get("reason") == "motion"]
    if motions:
        return motions[0]
    return next(row for row in rows if not row.get("ok"))


def check_message(message: dict[str, Any], ring: FrameRing, room: str, *,
                  root: Path | None = None, save: bool = True) -> dict[str, Any]:
    """Compare every thumbnail in a ``decode_check`` message with the ring.

    The returned verdict always has ``ok``, ``psnr``, ``bad_blocks``,
    ``worst_block`` and ``reason``. ``png`` is set when a side-by-side file
    was written. Missing or undecodable frames are inconclusive, not a ban.
    """
    if not isinstance(message, dict):
        return _empty_verdict("no_frames")
    if message.get("error"):
        return _empty_verdict(str(message.get("error") or "no_frames"))
    frames = message.get("frames")
    if not isinstance(frames, list) or not frames:
        return _empty_verdict("no_frames")
    rows: list[dict[str, Any]] = []
    pictures: list[tuple[dict[str, Any], np.ndarray, np.ndarray, int, int]] = []
    for frame in frames:
        if not isinstance(frame, dict):
            rows.append(_empty_verdict("no_frames"))
            continue
        try:
            epoch = int(frame.get("epoch"))
            media_us = int(frame.get("media_us"))
        except (TypeError, ValueError):
            rows.append(_empty_verdict("not_in_ring"))
            continue
        au, gop = ring.lookup(epoch, media_us)
        if au is None or not gop:
            rows.append(_empty_verdict("not_in_ring"))
            continue
        raw_jpeg = frame.get("jpeg")
        if not isinstance(raw_jpeg, str) or not raw_jpeg:
            rows.append(_empty_verdict("no_frames"))
            continue
        try:
            blob = base64.b64decode(raw_jpeg, validate=False)
            captured = jpeg_rgb(blob)
            reference = decode_last_rgb(
                b"".join(item.payload for item in gop), au.codec, au.width, au.height, len(gop),
            )
        except (binascii.Error, OSError, RuntimeError, ValueError):
            rows.append(_empty_verdict("decode_failed"))
            continue
        scaled = scale_rgb(reference, captured.shape[1], captured.shape[0])
        verdict = compare_frames(scaled, captured)
        rows.append(verdict)
        pictures.append((verdict, scaled, captured, epoch, media_us))
    chosen = _combine(rows)
    if save and pictures:
        pick = pictures[0]
        for item in pictures:
            if item[0] is chosen:
                pick = item
                break
        path = _save_pair(room, pick[1], pick[2], chosen, pick[3], pick[4], root)
        if path is not None:
            chosen = dict(chosen)
            chosen["png"] = path
    chosen = dict(chosen)
    chosen["frames"] = len(rows)
    return chosen
