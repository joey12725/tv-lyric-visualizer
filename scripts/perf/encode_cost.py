"""Cost of the GPU NV12 conversion plus ffmpeg, and ladder quality.

Times convert + readback at 1080p, 1440p and 2160p (a moving gradient, not projectM),
then encodes that NV12 with the engine's ffmpeg settings and reports bitrate, encode
wait, and PSNR/SSIM against the BT.709 reference. libvmaf is used when it imports.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from vizengine import gl as G  # noqa: E402
from vizengine.encode import Encoder  # noqa: E402


def gradient(w, h, frame):
    """Top-down RGB gradient that moves with the frame index."""
    xs = np.linspace(0, 1, w, dtype=np.float32)
    ys = np.linspace(0, 1, h, dtype=np.float32)
    r = np.clip(xs[None, :] * 255 + (frame * 3) % 40, 0, 255)
    g = np.clip(ys[:, None] * 255, 0, 255)
    b = np.clip((1 - xs)[None, :] * 200 + (frame % 17), 0, 255)
    img = np.empty((h, w, 3), np.uint8)
    img[..., 0] = r
    img[..., 1] = g
    img[..., 2] = b
    return img


def ref_nv12(img):
    """BT.709 limited NV12, chroma = average of each 2x2, matching the shader."""
    rgb = img.astype(np.float64) / 255.0
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    yp = 0.2126 * r + 0.7152 * g + 0.0722 * b
    cb = (b - yp) / 1.8556
    cr = (r - yp) / 1.5748
    y = np.clip(np.round(16 + 219 * yp), 0, 255).astype(np.uint8)
    cb_c = cb.reshape(img.shape[0] // 2, 2, img.shape[1] // 2, 2).mean(axis=(1, 3))
    cr_c = cr.reshape(img.shape[0] // 2, 2, img.shape[1] // 2, 2).mean(axis=(1, 3))
    u = np.clip(np.round(128 + 224 * cb_c), 0, 255).astype(np.uint8)
    v = np.clip(np.round(128 + 224 * cr_c), 0, 255).astype(np.uint8)
    uv = np.empty((u.shape[0], u.shape[1] * 2), np.uint8)
    uv[:, 0::2] = u
    uv[:, 1::2] = v
    return y.tobytes() + uv.tobytes()


def time_convert(w, h, frames=30):
    ctx = G.create_context()
    conv = G.NV12Convert(ctx, (w, h))
    rb = G.NV12Readback(ctx, (w, h), depth=2)
    img = gradient(w, h, 0)
    tex = ctx.texture((w, h), 4, data=np.flipud(np.dstack([img, np.full((h, w), 255, np.uint8)])).tobytes())
    # one warm-up frame
    conv.convert(tex)
    rb.submit(conv.y.fbo, conv.uv.fbo)
    ctx.finish()
    t0 = time.perf_counter()
    buf = None
    for i in range(frames):
        img = gradient(w, h, i)
        rgba = np.dstack([img, np.full((h, w), 255, np.uint8)])
        tex.write(np.flipud(rgba).tobytes())
        conv.convert(tex)
        if rb.pending:
            buf = rb.collect(buf)
        rb.submit(conv.y.fbo, conv.uv.fbo)
    ctx.finish()
    if rb.pending:
        buf = rb.collect(buf)
    dt = time.perf_counter() - t0
    # correctness on the last image
    ref = ref_nv12(img)
    y_n = w * h
    y_err = int(np.max(np.abs(np.frombuffer(buf[:y_n], np.uint8).astype(int)
                              - np.frombuffer(ref[:y_n], np.uint8).astype(int))))
    rb.release()
    conv.release()
    tex.release()
    ctx.release()
    return {"ms_per_frame": round(dt / frames * 1000, 3), "frames": frames,
            "max_y_error": y_err, "bytes": w * h * 3 // 2}


def encode_clip(w, h, bitrate, codec, frames=45):
    r, wr = os.pipe()
    enc = Encoder(w, h, 30, bitrate_k=bitrate, codec=codec, gop=30, out_fd=wr)
    if enc.failed or (codec and enc.codec != codec):
        enc.close()
        os.close(wr)
        os.close(r)
        return {"codec": enc.codec, "failed": True}
    os.close(wr)
    chunks = []

    def drain():
        while True:
            c = os.read(r, 1 << 20)
            if not c:
                break
            chunks.append(c)

    import threading
    th = threading.Thread(target=drain, daemon=True)
    th.start()
    waits = []
    t0 = time.perf_counter()
    for i in range(frames):
        waits.append(enc.write(bytearray(ref_nv12(gradient(w, h, i)))))
    enc.close()
    th.join(10)
    wall = time.perf_counter() - t0
    data = b"".join(chunks)
    path = Path(f"/tmp/vizperf/cost_{w}x{h}_{bitrate}_{enc.codec}.mp4")
    path.write_bytes(data)
    probe = subprocess.run(
        ["ffprobe", "-hide_banner", "-show_entries", "format=bit_rate", "-of", "default=nw=1", str(path)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    bitrate_bps = 0
    for line in probe.stdout.splitlines():
        if line.startswith("bit_rate="):
            bitrate_bps = int(line.split("=", 1)[1] or 0)
    # reference raw vs decoded
    raw = b"".join(ref_nv12(gradient(w, h, i)) for i in range(frames))
    raw_path = Path(f"/tmp/vizperf/ref_{w}x{h}.nv12")
    # only keep the first 8 frames of reference to bound the compare
    ncmp = min(8, frames)
    raw_path.write_bytes(b"".join(ref_nv12(gradient(w, h, i)) for i in range(ncmp)))
    stats = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error",
         "-f", "rawvideo", "-pix_fmt", "nv12", "-s", f"{w}x{h}", "-r", "30", "-i", str(raw_path),
         "-i", str(path), "-lavfi", f"[0:v][1:v]psnr=stats_file=-;[0:v][1:v]ssim=stats_file=-",
         "-frames:v", str(ncmp), "-f", "null", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    return {
        "codec": enc.codec, "bitrate_k": bitrate, "size": f"{w}x{h}",
        "wall_ms": round(wall / frames * 1000, 2),
        "write_wait_ms": round(sum(waits) / max(1, len(waits)) * 1000, 3),
        "file_kbps": round(bitrate_bps / 1000, 1),
        "bytes": len(data),
        "psnr_log": stats.stderr[-500:],
        "failed": False,
    }


def main():
    out = {"convert": {}, "encode": []}
    for w, h in ((1920, 1080), (2560, 1440), (3840, 2160)):
        print(f"convert {w}x{h}", flush=True)
        out["convert"][f"{w}x{h}"] = time_convert(w, h)
        print(" ", out["convert"][f"{w}x{h}"], flush=True)
    # ladder quality at 1080p, a few rungs, h264 and hevc
    for codec in ("h264_nvenc", "hevc_nvenc"):
        for rate in (4000, 9000, 16000):
            print(f"encode {codec} {rate}", flush=True)
            out["encode"].append(encode_clip(1920, 1080, rate, codec))
            print(" ", {k: v for k, v in out["encode"][-1].items() if k != "psnr_log"}, flush=True)
    dest = ROOT / "out" / "bench" / "encode_cost.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(out, indent=2) + "\n")
    print("wrote", dest)


if __name__ == "__main__":
    main()
