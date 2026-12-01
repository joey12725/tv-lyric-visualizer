"""Bench the aligner on captured songs that have reference word timings (LRCLIB word tier).

    .venv-align/bin/python -m aligner.bench [--device cuda|cpu] [--jitter 0.5] [--no-sep] SLUG...

Each line is given only its text and its LRC start (optionally moved by a random +-jitter, to see
how wrong a stamp may be), as for a line-level song. Reported per song: word-start error against
the reference for the aligner and for the even spread the engine uses without word timing, the
share of lines accepted, and seconds of compute per line.
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
import time
from pathlib import Path

import soundfile as sf

from .core import Aligner, fill_gaps, line_ok, line_window

ROOT = Path(__file__).resolve().parent.parent


def spread(t: float, e: float, words: list[str]) -> list[float]:
    """The planner's line-level spread (planner._clean_lines), word starts only."""
    n = len(words)
    budget = e - t
    if budget > 0.45 * n + 0.8:
        budget = min(budget, 0.42 * n + 0.6)
    wts = [len(w) + 1.5 for w in words]
    tot, acc, out = sum(wts), 0.0, []
    for wt in wts:
        out.append(t + budget * 0.92 * acc / tot)
        acc += wt
    return out


def pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else float("nan")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("slugs", nargs="+")
    ap.add_argument("--device", default="auto")
    ap.add_argument("--jitter", type=float, default=0.0)
    ap.add_argument("--no-sep", action="store_true")
    ap.add_argument("--threads", type=int, default=4)
    a = ap.parse_args()
    al = Aligner(a.device, separate=not a.no_sep, threads=a.threads)
    print(f"device {al.device}, separation {'on' if al.demucs is not None else 'off'}")
    rng = random.Random(7)
    for slug in a.slugs:
        d = ROOT / "out" / "livecache" / slug
        score = json.loads((d / "score.json").read_text())
        audio, rate = sf.read(d / "audio.wav", dtype="float32", always_2d=True)
        audio = audio.T
        dur = audio.shape[1] / rate
        lines = [l for l in score["lines"] if l.get("role") == "lead" and l["words"]]
        err_a, err_b, took, ok, bias = [], [], [], 0, []
        used = 0
        for k, ln in enumerate(lines):
            ref = [w["t"] for w in ln["words"]]
            texts = [w["w"] for w in ln["words"]]
            nxt = lines[k + 1]["t"] if k + 1 < len(lines) else None
            if ln["t"] > dur - 1:
                break
            stamp = ln["t"] + (rng.uniform(-a.jitter, a.jitter) if a.jitter else 0.0)
            a0, a1 = line_window(stamp, nxt, len(texts), dur)
            seg = audio[:, int(a0 * rate):int(a1 * rate)]
            t = time.perf_counter()
            got = al.align_line(seg, rate, a0, texts)
            took.append(time.perf_counter() - t)
            used += 1
            base = spread(stamp, ln["e"], texts)
            err_b += [abs(x - y) for x, y in zip(base, ref)]
            if line_ok(got, stamp):
                ok += 1
                got = fill_gaps(got, a0, a1)
                err_a += [abs(w.t - r) for w, r in zip(got, ref)]
                bias += [w.t - r for w, r in zip(got, ref)]
            else:
                err_a += [abs(x - y) for x, y in zip(base, ref)]
        f = lambda xs: f"median {statistics.median(xs)*1000:4.0f} ms, p90 {pct(xs, .9)*1000:5.0f} ms, <100 ms {sum(x < .1 for x in xs)/len(xs):4.0%}"
        print(f"{slug}: {used} lines, accepted {ok}/{used}, {statistics.mean(took):.2f} s/line")
        print(f"  aligned: {f(err_a)}, signed median of accepted {statistics.median(bias)*1000 if bias else 0:+.0f} ms")
        print(f"  spread : {f(err_b)}")


if __name__ == "__main__":
    main()
