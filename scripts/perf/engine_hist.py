"""Per-stage frame-time histogram for the visualizer engine.

Runs ``python -m vizengine.render`` in real time (demo or a captured song) and
summarises the ``--frame-log`` columns: prep, preset, pm_a, pm_b, stage,
convert, readback, encoder wait, and the total. Also reports re-anchors, the
smallest lead margin, and the worst frames with the cause the engine named.

    .venv/bin/python scripts/perf/engine_hist.py --seconds 12 --sizes 1920x1080 \
        --looks pressure-drop,drift --overlays lyrics

``--summarize PATH`` prints a histogram for an existing frame log (the older
four-column logs are accepted too).
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PY = ROOT / ".venv" / "bin" / "python"
COLS = ("prep", "preset", "pm_a", "pm_b", "stage", "convert", "readback", "enc_wait", "gap", "work")


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    xs = sorted(values)
    if len(xs) == 1:
        return xs[0]
    k = (len(xs) - 1) * p / 100.0
    lo = int(k)
    hi = min(lo + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def parse_log(path: Path) -> list[dict]:
    rows = []
    text = path.read_text().splitlines()
    header = []
    for line in text:
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if parts[0] == "media_t":
            header = parts
            continue
        if len(parts) < 4:
            continue
        if not header:
            # the pre-change log: media_t, work_ms, late_ms, song_t
            row = {
                "media_t": float(parts[0]), "work": float(parts[1]), "late": float(parts[2]),
                "song_t": float(parts[3]), "cause": "",
            }
        else:
            idx = {name: i for i, name in enumerate(header)}

            def f(name, default=0.0):
                i = idx.get(name)
                if i is None or i >= len(parts) or parts[i] == "":
                    return default
                try:
                    return float(parts[i])
                except ValueError:
                    return parts[i]

            row = {
                "media_t": f("media_t"), "work": f("work_ms"), "late": f("late_ms"),
                "song_t": f("song_t"),
                "prep": f("prep_ms"), "preset": f("preset_ms"), "pm_a": f("pm_a_ms"),
                "pm_b": f("pm_b_ms"), "stage": f("stage_ms"), "convert": f("convert_ms"),
                "readback": f("readback_ms"), "enc_wait": f("enc_wait_ms"),
                "lead": f("lead_ms"), "gap": f("gap_ms"),
                "cause": parts[idx["cause"]] if "cause" in idx and idx["cause"] < len(parts) else "",
            }
        rows.append(row)
    return rows


def summarise(rows: list[dict], reanchors: int | None = None) -> dict:
    def series(key):
        return [float(r[key]) for r in rows if key in r and isinstance(r[key], (int, float))]

    out: dict = {"frames": len(rows)}
    for key in COLS:
        xs = series(key)
        if not xs:
            continue
        out[key] = {
            "p50": round(pct(xs, 50), 3),
            "p95": round(pct(xs, 95), 3),
            "p99": round(pct(xs, 99), 3),
            "max": round(max(xs), 3),
            "mean": round(statistics.fmean(xs), 3),
        }
    leads = series("lead")
    out["lead_margin_min_ms"] = round(min(leads), 1) if leads else None
    lates = series("late")
    out["late_max_ms"] = round(max(lates), 1) if lates else None
    if reanchors is None:
        reanchors = 0
    out["reanchors"] = reanchors
    ranked = sorted(rows, key=lambda r: float(r.get("work", 0)) + float(r.get("gap") or 0), reverse=True)
    worst = []
    for r in ranked[:8]:
        worst.append({
            "media_t": r.get("media_t"),
            "work_ms": r.get("work"),
            "gap_ms": r.get("gap", 0),
            "late_ms": r.get("late"),
            "cause": r.get("cause") or _cause(r),
        })
    out["worst"] = worst
    causes: dict[str, int] = {}
    for r in rows:
        c = r.get("cause") or ""
        if c:
            causes[c] = causes.get(c, 0) + 1
    out["causes"] = causes
    return out


def _cause(r: dict) -> str:
    if float(r.get("gap") or 0) >= 8 or float(r.get("preset") or 0) >= 8:
        return "preset"
    keys = ("readback", "convert", "stage", "pm_a", "pm_b", "prep", "enc_wait")
    present = [k for k in keys if k in r]
    if not present:
        return "work"
    return max(present, key=lambda k: float(r.get(k) or 0))


def _reanchors(stderr: str) -> int:
    n = 0
    for line in stderr.splitlines():
        if "re-anchored" in line:
            n += 1
    return n


def run_one(size: str, seconds: float, look: str, overlay: str, song: str | None,
            bench: bool, log_path: Path) -> dict:
    w, h = size.lower().split("x")
    cmd = [str(PY), "-m", "vizengine.render", "--width", w, "--height", h, "--fps", "30",
           "--look", look, "--seconds", str(seconds), "--seed", "1", "--frame-log", str(log_path)]
    if song:
        cmd += ["--song", song]
    else:
        cmd += ["--demo"]
    if bench:
        cmd.append("--bench")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    # overlay is a control message; keep stdin open and do not pass --no-control
    proc = subprocess.Popen(cmd, cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE)
    assert proc.stdin is not None and proc.stderr is not None
    if overlay and overlay != "lyrics":
        mode = {"icons": "icons", "off": "off"}.get(overlay, overlay)
        proc.stdin.write((json.dumps({"type": "overlay", "mode": mode}) + "\n").encode())
        proc.stdin.flush()
    err = proc.stderr.read().decode("utf-8", "replace")
    proc.wait()
    rows = parse_log(log_path) if log_path.exists() else []
    # drop the first second: preset compile and the first projectM preroll
    if rows:
        t0 = rows[0]["media_t"]
        steady = [r for r in rows if r["media_t"] >= t0 + 1.0]
        if len(steady) >= 10:
            rows_s = steady
        else:
            rows_s = rows
    else:
        rows_s = rows
    summary = summarise(rows_s, _reanchors(err))
    summary.update({"size": size, "look": look, "overlay": overlay or "lyrics",
                    "song": song or "demo", "bench": bench, "exit": proc.returncode,
                    "log": str(log_path)})
    return summary


def markdown(runs: list[dict]) -> str:
    lines = ["# Engine frame histogram", ""]
    if not runs:
        return "# Engine frame histogram\n\nno runs\n"
    header = "| size | look | overlay | source | bench | frames | work p50 | p95 | p99 | max | readback p50 | stage p50 | pm_a p50 | convert p50 | enc p50 | reanchors | lead min | worst cause |"
    sep = "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"
    lines += [header, sep]
    for r in runs:
        def g(key, stat):
            cell = r.get(key) or {}
            if isinstance(cell, dict):
                return cell.get(stat, "")
            return ""
        worst = (r.get("worst") or [{}])[0]
        lines.append(
            f"| {r.get('size','')} | {r.get('look','')} | {r.get('overlay','')} | {r.get('song','')} "
            f"| {r.get('bench','')} | {r.get('frames','')} | {g('work','p50')} | {g('work','p95')} "
            f"| {g('work','p99')} | {g('work','max')} | {g('readback','p50')} | {g('stage','p50')} "
            f"| {g('pm_a','p50')} | {g('convert','p50')} | {g('enc_wait','p50')} | {r.get('reanchors')} "
            f"| {r.get('lead_margin_min_ms')} | {worst.get('cause','')} {worst.get('work_ms','')} |"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--summarize", help="frame log to summarise instead of running the engine")
    ap.add_argument("--seconds", type=float, default=12)
    ap.add_argument("--sizes", default="1920x1080")
    ap.add_argument("--looks", default="pressure-drop")
    ap.add_argument("--overlays", default="lyrics")
    ap.add_argument("--songs", default="demo", help="demo or comma-separated out/livecache directories")
    ap.add_argument("--bench", action="store_true", help="glFinish between stages")
    ap.add_argument("--out", default="out/bench/perf_engine.json")
    args = ap.parse_args(argv)
    if args.summarize:
        rows = parse_log(Path(args.summarize))
        print(json.dumps(summarise(rows), indent=2))
        return 0
    looks = [s.strip() for s in args.looks.split(",") if s.strip()]
    overlays = [s.strip() for s in args.overlays.split(",") if s.strip()]
    sizes = [s.strip() for s in args.sizes.split(",") if s.strip()]
    songs = [None if s.strip() == "demo" else s.strip() for s in args.songs.split(",") if s.strip()]
    out = ROOT / args.out
    runs = []
    for size in sizes:
        for song in songs:
            for look in looks:
                for overlay in overlays:
                    tag = f"{size}_{look}_{overlay}_{'song' if song else 'demo'}_{'bench' if args.bench else 'live'}"
                    log_path = out.parent / f"frames_{tag}.log"
                    print(f"run {tag}", flush=True)
                    runs.append(run_one(size, args.seconds, look, overlay, song, args.bench, log_path))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(runs, indent=2) + "\n")
    md = out.with_suffix(".md")
    md.write_text(markdown(runs))
    print(md.read_text())
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
