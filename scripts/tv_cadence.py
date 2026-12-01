"""Measure what a TV actually puts on the glass: the present cadence of the visualizer's video layer.

Reads SurfaceFlinger's per-layer frame record (``dumpsys SurfaceFlinger --latency <layer>``,
the last ~127 presented buffers with their actual present times) over ADB every couple of
seconds, joins the windows, and reports how evenly frames reached the panel:

    ADB=/usr/bin/adb .venv/bin/python scripts/tv_cadence.py --serial <tv-ip>:5555 --seconds 60
    ... --json out.json        # machine-readable result

At 30 fps content every interval should be exactly two vsyncs (33.3 ms on 60 Hz). An interval of
one vsync (16.7 ms) or three (50 ms) is a visible judder; a longer one is a hitch (repeated frame).
Read-only on the TV: nothing is installed, started or changed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter

ADB = os.environ.get("ADB", "adb")
PKG = "io.github.tvlyricviz"
INF = 2 ** 62


def sh(serial: str, cmd: str, timeout: float = 10.0) -> str:
    return subprocess.run([ADB, "-s", serial, "shell", cmd], capture_output=True, text=True,
                          timeout=timeout).stdout


def find_layer(serial: str) -> str | None:
    """The SurfaceView buffer layer of the visualizer (BLAST layer on API 31+)."""
    names = [l.strip() for l in sh(serial, "dumpsys SurfaceFlinger --list").splitlines()]
    cands = [n for n in names if n.startswith("SurfaceView") and PKG in n and "Background" not in n]
    cands = [n for n in cands if "Bounds" not in n]
    blast = [n for n in cands if "BLAST" in n]
    if blast:
        return blast[-1]
    return cands[-1] if cands else None


def display_info(serial: str) -> dict:
    out = sh(serial, "dumpsys display")
    info: dict = {}
    m = re.search(r"mActiveModeId=(\d+)", out)
    active = int(m.group(1)) if m else None
    modes = {}
    for mid, w, h, fps in re.findall(r"\{id=(\d+), width=(\d+), height=(\d+), fps=([\d.]+)", out):
        modes[int(mid)] = (int(w), int(h), float(fps))
    if not modes:   # API 25-28 format
        for mid, w, h, fps in re.findall(r"id=(\d+), width=(\d+), height=(\d+), fps=([\d.]+)", out):
            modes[int(mid)] = (int(w), int(h), float(fps))
    if active is None:
        m = re.search(r"modeId (\d+)", out)
        active = int(m.group(1)) if m else None
    info["active_mode"] = modes.get(active) if active is not None else None
    m = re.search(r"renderFrameRate ([\d.]+)", out) or re.search(r", ([\d.]+) fps,", out)
    if m:
        info["refresh_hz"] = float(m.group(1))
    elif info["active_mode"]:
        info["refresh_hz"] = info["active_mode"][2]
    info["modes"] = sorted(set(modes.values()))
    return info


def sample(serial: str, layer: str) -> tuple[int, list[tuple[int, int, int]]]:
    out = sh(serial, f"dumpsys SurfaceFlinger --latency '{layer}'")
    lines = [l.split() for l in out.splitlines() if l.strip()]
    if not lines:
        return 0, []
    period = int(lines[0][0]) if len(lines[0]) == 1 else 0
    rows = []
    for parts in lines[1:]:
        if len(parts) != 3:
            continue
        a, b, c = (int(x) for x in parts)
        if b <= 0 or b >= INF or a <= 0:
            continue
        rows.append((a, b, c))
    return period, rows


def analyse(presents: list[int], vsync_ns: int, content_fps: float) -> dict:
    iv = [(b - a) for a, b in zip(presents, presents[1:])]
    if not iv or vsync_ns <= 0:
        return {"frames": len(presents)}
    want = round((1e9 / content_fps) / vsync_ns) or 1
    hist = Counter(max(0, round(x / vsync_ns)) for x in iv)
    short = sum(n for k, n in hist.items() if k < want)
    long_ = sum(n for k, n in hist.items() if k > want)
    hitch = sum(n for k, n in hist.items() if k > want + 1)
    span_s = (presents[-1] - presents[0]) / 1e9
    ms = sorted(x / 1e6 for x in iv)

    def pct(p):
        return round(ms[min(len(ms) - 1, int(p * (len(ms) - 1)))], 2)

    return {
        "frames": len(presents), "span_s": round(span_s, 1),
        "fps": round(len(iv) / span_s, 2) if span_s else None,
        "vsync_ms": round(vsync_ns / 1e6, 3), "vsyncs_per_frame": want,
        "hist_vsyncs": {str(k): v for k, v in sorted(hist.items())},
        "uneven": short + long_, "uneven_per_min": round((short + long_) / span_s * 60, 1) if span_s else None,
        "hitches": hitch, "even_pct": round(100.0 * hist.get(want, 0) / len(iv), 2),
        "interval_ms": {"p1": pct(0.01), "p50": pct(0.5), "p99": pct(0.99), "max": round(ms[-1], 2)},
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--serial", required=True)
    ap.add_argument("--seconds", type=float, default=60.0)
    ap.add_argument("--fps", type=float, default=30.0, help="content frame rate")
    ap.add_argument("--every", type=float, default=2.0, help="seconds between reads (the record holds ~127 frames)")
    ap.add_argument("--json", help="write the result here")
    ap.add_argument("--label", default="")
    args = ap.parse_args(argv)

    layer = find_layer(args.serial)
    if not layer:
        print("no visualizer SurfaceView layer: is the visualizer on screen?", file=sys.stderr)
        return 2
    disp = display_info(args.serial)
    seen: dict[int, int] = {}
    period = 0
    t_end = time.time() + args.seconds
    gaps = 0
    last_max = None
    while time.time() < t_end:
        p, rows = sample(args.serial, layer)
        period = p or period
        if rows and last_max is not None and rows[0][1] > last_max + 3 * (p or 16_666_667):
            gaps += 1          # the window overflowed between reads: the join has a hole
        for a, b, c in rows:
            seen[b] = a
        if rows:
            last_max = max(r[1] for r in rows)
        time.sleep(args.every)
    presents = sorted(seen)
    # cut at holes so a missing stretch is not counted as one long interval
    res = analyse(presents, period, args.fps)
    res.update({"serial": args.serial, "layer": layer, "display": disp, "join_holes": gaps,
                "label": args.label, "at": time.strftime("%Y-%m-%d %H:%M:%S")})
    print(json.dumps(res, indent=1))
    if args.json:
        with open(args.json, "w") as fh:
            json.dump(res, fh, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
