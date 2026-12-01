"""Flash and liveliness meter for the presets, judged on the finished picture.

    .venv/bin/python -m vizengine.tools.flashmeter [--only id,id] [--jobs 6] [--audio real|meta|idle]
        [--song SLUG --start S --seconds 10] [--json out/audit/flash.json]

Renders each preset exactly as the settings message would set it (its own colours, the icon off,
lyrics off, its own flash limiter) and measures, with a counter that shares no code with the
limiter (luminance in 9 x 16 cells, a flash is a swing of 0.10 in linear light with hysteresis):

    area    the worst share of the picture flashing more than three times in one second
    cell    the most flashes any cell shows in one second
    whole   the most whole-frame flashes in one second
    mean    mean linear luminance (a dark, dead frame is near 0)
    change  mean per-pixel change between frames (0..1, how much the picture moves)
    beat    change in the 0.12 s after a beat over change elsewhere (>1: it moves with the beat)
    react   how much the picture follows the music: the larger of the correlation of frame
            luminance with the bass level and of frame change with the onset strength (0 = none)
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent.parent
W, H = 640, 360


def _lin(c):
    return np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)


def _turns(y, swing=0.10, dark=0.8):
    out, d, lo, hi, ext = [], 0, y[0], y[0], y[0]
    for i, v in enumerate(y):
        if d == 0:
            lo, hi = min(lo, v), max(hi, v)
            if v - lo >= swing and lo < dark:
                d, ext = 1, v
                out.append(i)
            elif hi - v >= swing and v < dark:
                d, ext = -1, v
                out.append(i)
        elif (v - ext) * d > 0:
            ext = v
        elif abs(v - ext) >= swing and min(v, ext) < dark:
            d, ext = -d, v
            out.append(i)
    return out


def judge(cells, fps=30):
    F, n = cells.shape
    tt = np.zeros((F, n), np.int32)
    for j in range(n):
        for i in _turns(cells[:, j]):
            tt[i, j] = 1
    cs = np.concatenate([np.zeros((1, n), np.int32), tt.cumsum(axis=0)])
    win = cs[fps:] - cs[:-fps]
    return float((win > 6).mean(axis=1).max()), float(win.max() / 2.0)


def measure(pid, song, start, seconds, audio, milk=""):
    os.environ["VIZ_SETTINGS"] = json.dumps({"preset": pid, "overlay": "none", "colors": [], "brightness": 0.5})
    sys.path.insert(0, str(ROOT))
    from vizengine import presets
    from vizengine.render import Engine, parse_args
    args = ["--look", presets.get_preset(pid)["look"], "--width", str(W), "--height", str(H),
            "--stills", str(ROOT / "out" / "audit" / "_tmp"), "--no-control", "--no-lyrics"]
    if audio != "idle":
        args += ["--demo"] if song == "demo" else ["--song", str(ROOT / "out" / "livecache" / song)]
    if milk:
        args += ["--preset", milk]
    e = Engine(parse_args(args))
    if audio == "meta":
        e.feed.store.clear(e.feed.store.track_id)
    fps, period = e.fps, e.period
    seen = []
    step0 = e.feed.analyzer.step

    def step(*aa, **kw):
        r = step0(*aa, **kw)
        seen.append((r.get("bass", 0.0), r.get("onset", 0.0)))
        return r
    e.feed.analyzer.step = step
    f0 = int(round(start * fps))
    first = max(0, f0 - int(6 * fps))
    n = int(round(seconds * fps))
    buf = bytearray(W * H * 4)
    cells, means, diffs, beats, bass, onset = [], [], [], [], [], []
    prev = None
    grid = e.feed.grid
    for f in range(first, f0 + n):
        t = f * period
        e.render_frame((f - first) * period, t, audio != "idle", {})
        if f < f0:
            continue
        e.readback.read_now(e.out.fbo, buf)
        a = np.frombuffer(bytes(buf), np.uint8).reshape(H, W, 4)[..., :3].astype(np.float32) / 255
        y = _lin(a) @ np.array([0.2126, 0.7152, 0.0722], np.float32)
        cells.append(y.reshape(9, 40, 16, 40).mean(axis=(1, 3)).ravel())
        means.append(float(y.mean()))
        bass.append(seen[-1][0] if seen else 0.0)
        onset.append(seen[-1][1] if seen else 0.0)
        if prev is not None:
            diffs.append(float(np.abs(a - prev).mean()))
            ph, _ = grid.beat(t) if grid.has_beats else (0.5, 0)
            per = grid.period or 0.5
            beats.append(grid.has_beats and audio != "idle" and ph * per < 0.12)
        prev = a
    st = (e.stage.status() or {}).get("limiter") or {}
    e.close()
    cells = np.array(cells)
    area, cell = judge(cells)
    whole = judge(np.array(means)[:, None])[1]
    d = np.array(diffs)
    b = np.array(beats, bool)
    beat = float(d[b].mean() / max(d[~b].mean(), 1e-6)) if b.any() and (~b).any() else None
    def corr(x, y):
        x, y = np.asarray(x, float), np.asarray(y, float)
        if len(x) < 3 or x.std() < 1e-6 or y.std() < 1e-6:
            return 0.0
        return float(np.corrcoef(x, y)[0, 1])
    react = max(corr(bass, means), corr(onset[1:], diffs))
    return {"id": pid, "react": round(react, 2), "area": round(area, 3), "cell": cell, "whole": whole, "mean": round(float(np.mean(means)), 4),
            "change": round(float(d.mean()), 4), "beat": None if beat is None else round(beat, 2),
            "limited": st.get("limited"), "limiter": st.get("level")}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    ap.add_argument("--jobs", type=int, default=6)
    ap.add_argument("--audio", default="real", choices=("real", "meta", "idle"))
    ap.add_argument("--song", default="pop-fast")
    ap.add_argument("--start", type=float, default=27.0)
    ap.add_argument("--seconds", type=float, default=10.0)
    ap.add_argument("--json", default="")
    ap.add_argument("--one", default="", help=argparse.SUPPRESS)
    ap.add_argument("--milk", default="", help="lock visual A to this .milk file")
    a = ap.parse_args(argv)
    if a.one:
        print("@@" + json.dumps(measure(a.one, a.song, a.start, a.seconds, a.audio, a.milk)))
        return 0
    sys.path.insert(0, str(ROOT))
    from concurrent.futures import ThreadPoolExecutor
    from vizengine import presets
    ids = [s.strip() for s in a.only.split(",") if s.strip()] or [p["id"] for p in presets.PRESETS]

    def run(pid):
        r = subprocess.run([sys.executable, "-m", "vizengine.tools.flashmeter", "--one", pid, "--audio", a.audio,
                            "--song", a.song, "--start", str(a.start), "--seconds", str(a.seconds)]
                           + (["--milk", a.milk] if a.milk else []),
                           cwd=ROOT, capture_output=True, text=True, timeout=900)
        for line in r.stdout.splitlines():
            if line.startswith("@@"):
                return json.loads(line[2:])
        return {"id": pid, "error": r.stderr[-400:]}
    with ThreadPoolExecutor(a.jobs) as ex:
        res = list(ex.map(run, ids))
    print(f"{'id':16} {'flash':6} {'area':>5} {'cell':>5} {'whole':>5} {'mean':>6} {'change':>6} {'beat':>5} {'react':>5} lim")
    for r in res:
        if "error" in r:
            print(f"{r['id']:16} ERROR {r['error']}")
            continue
        fl = presets.get_preset(r["id"])["flash"]
        print(f"{r['id']:16} {fl:6} {r['area']:5.2f} {r['cell']:5.1f} {r['whole']:5.1f} {r['mean']:6.3f} "
              f"{r['change']:6.4f} {r['beat'] if r['beat'] is not None else '-':>5} {r['react']:5.2f} {r['limiter']}:{r['limited']}")
    if a.json:
        Path(a.json).write_text(json.dumps(res, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
