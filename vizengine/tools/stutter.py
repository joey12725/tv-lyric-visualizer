"""Stutter bench: per-preset, per-rung, per-session-count frame timing of the real engine.

Starts N real-time engines at once (``vizengine.render --demo``, the TV encoder settings of the
rung), walks every preset of the catalogue with each overlay through the ``settings`` control
message (the same message the hub sends), and reads three things:

- the engine's per-frame log (``--frame-log``: work time per stage, lateness, lead left, GC time,
  the song time drawn, the preset on screen);
- the encoder's output (fMP4 on stdout): the moment each frame came out, its timestamp, size and
  whether it is a keyframe;
- the engine's log (re-anchors: the timeline slipped, which is a visible jump).

    .venv/bin/python -m vizengine.tools.stutter --rungs 2160p,1080p --sessions 1,3 --dwell 4
    .venv/bin/python -m vizengine.tools.stutter --quick                 # 6 presets, 1080p, 1 session
    .venv/bin/python -m vizengine.tools.stutter --report research/stutter/engine.json   # table only

What counts as visible. The engine draws 0.6 s ahead of the screen, so one slow frame is not a
stutter by itself: the content of every frame is computed for its exact song time. It becomes
visible when (a) the engine falls more than 0.35 s behind and re-anchors (the picture jumps),
(b) the lead left when a frame reaches the encoder drops below what transport and decoding need
(``lead_min``; under ~150 ms the TV starts dropping frames as late), (c) the song time between
two frames is not one frame period (``clock_steps``: a timebase step, seen as a jerk in the
lyrics and the audio response), or (d) the encoder output stalls (``out_gap_max``). The per-frame
work percentiles are reported for budgeting.

The GPU is shared with the viz-preview service and anything else running; the script records
nvidia-smi alongside and does not touch the service.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PY = str(ROOT / ".venv" / "bin" / "python")
sys.path.insert(0, str(ROOT))

RUNGS = {   # name -> (w, h, codec, kbit/s): the hub's TV rungs (portal/stream_policy.py)
    "2160p": (3840, 2160, "hevc_nvenc", 25000),
    "1440p": (2560, 1440, "hevc_nvenc", 16000),
    "1080p": (1920, 1080, "hevc_nvenc", 9000),
    "720p": (1280, 720, "hevc_nvenc", 4000),
    "1080p-h264": (1920, 1080, "h264_nvenc", 10000),
}
OVERLAYS = ("lyrics", "icon", "none")


def pct(xs: list[float], p: float) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    k = (len(s) - 1) * p
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def smi() -> dict:
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=utilization.gpu,utilization.encoder",
             "--format=csv,noheader,nounits"], text=True, timeout=5).strip()
        g, e = [float(x) for x in out.split(",")]
        return {"gpu": g, "enc": e}
    except Exception:
        return {}


# ------------------------------------------------------------------ one engine

class EngineRun:
    def __init__(self, idx: int, rung: str, fps: int, workdir: Path, extra: list[str]) -> None:
        w, h, codec, kbps = RUNGS[rung]
        self.idx = idx
        self.rung = rung
        self.fps = fps
        self.log_path = workdir / f"frames_{rung}_{idx}.tsv"
        self.err_path = workdir / f"stderr_{rung}_{idx}.log"
        cmd = [PY, "-u", "-m", "vizengine.render", "--width", str(w), "--height", str(h),
               "--fps", str(fps), "--demo", "--codec", codec, "--renditions", f"{w}x{h}@{kbps}",
               "--frame-log", str(self.log_path), *extra]
        self.err = open(self.err_path, "w")
        self.proc = subprocess.Popen(cmd, cwd=str(ROOT), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=self.err, bufsize=0)
        self.frags: list[tuple[float, float | None, int, bool]] = []   # arrival, pts, bytes, key
        self.marks: list[tuple[float, str, str]] = []                    # wall time, preset, overlay
        self._t = threading.Thread(target=self._read, daemon=True)
        self._t.start()

    def _read(self) -> None:
        from portal.mp4 import BoxSplitter, FragmentAssembler
        split, asm = BoxSplitter(), FragmentAssembler()
        out = self.proc.stdout
        while True:
            chunk = out.read(1 << 16)
            if not chunk:
                break
            now = time.time()
            for kind, box in split.feed(chunk):
                frag = asm.push(kind, box)
                if frag is not None:
                    self.frags.append((now, frag.media_time, len(frag.data), frag.keyframe))

    def send(self, msg: dict) -> None:
        try:
            self.proc.stdin.write((json.dumps(msg) + "\n").encode())
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError):
            pass

    def settings(self, preset: str, overlay: str) -> None:
        self.marks.append((time.time(), preset, overlay))
        self.send({"type": "settings", "preset": preset, "overlay": overlay})

    def stop(self) -> None:
        self.send({"type": "quit"})
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(15)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(5)
        self._t.join(5)
        self.err.close()


def read_frame_log(path: Path) -> list[dict]:
    rows = []
    header: list[str] = []
    for line in path.read_text().splitlines():
        parts = line.split("\t")
        if parts[0] == "media_t":
            header = parts
            continue
        if not header or len(parts) < len(header) - 2:
            continue
        row = {}
        for name, val in zip(header, parts):
            try:
                row[name] = float(val)
            except ValueError:
                row[name] = val
        rows.append(row)
    return rows


def reanchor_times(err_path: Path) -> int:
    try:
        return sum(1 for l in err_path.read_text().splitlines() if "timeline re-anchored" in l)
    except OSError:
        return 0


# ------------------------------------------------------------------ analysis

def summarise_frames(rows: list[dict], fps: int) -> dict:
    period_ms = 1000.0 / fps
    work = [r["work_ms"] for r in rows]
    if not work:
        return {"frames": 0}
    steps = []
    for a, b in zip(rows, rows[1:]):
        d = (b["song_t"] - a["song_t"]) * 1000.0
        if -1000.0 < d < 1000.0:           # the demo song wraps; ignore that
            steps.append(d - period_ms)
    clock_steps = sum(1 for s in steps if abs(s) > 1.0)
    switch = [r["work_ms"] + r.get("gap_ms", 0.0) for r in rows
              if r.get("preset_ms", 0.0) > 3.0 or r.get("gap_ms", 0.0) > 0.0]
    return {
        "frames": len(work),
        "work_p50": round(pct(work, 0.5), 2), "work_p95": round(pct(work, 0.95), 2),
        "work_p99": round(pct(work, 0.99), 2), "work_max": round(max(work), 1),
        "over_budget": sum(1 for w in work if w > period_ms),
        "late_frames": sum(1 for r in rows if r.get("late_ms", 0.0) > 0.5),
        "late_max": round(max(r.get("late_ms", 0.0) for r in rows), 1),
        "lead_min": round(min(r.get("lead_ms", 0.0) for r in rows), 1),
        "gc_max": round(max(r.get("gc_ms", 0.0) for r in rows), 2),
        "switch_max": round(max(switch), 1) if switch else 0.0,
        "clock_steps": clock_steps,
        "clock_step_max": round(max((abs(s) for s in steps), default=0.0), 2),
        "stage_p99": {k[:-3]: round(pct([r.get(k, 0.0) for r in rows], 0.99), 2)
                      for k in ("prep_ms", "preset_ms", "pm_a_ms", "pm_b_ms", "stage_ms", "convert_ms",
                                "readback_ms", "enc_wait_ms") if any(k in r for r in rows)},
        "causes_over_budget": _causes([r for r in rows if r["work_ms"] > period_ms]),
    }


def _causes(rows: list[dict]) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in rows:
        c = str(r.get("cause") or "?")
        out[c] = out.get(c, 0) + 1
    return out


def summarise_output(frags: list[tuple[float, float | None, int, bool]], fps: int, kbps: int) -> dict:
    if len(frags) < 10:
        return {"out_frames": len(frags)}
    frags = frags[int(fps * 2):] or frags        # skip start-up
    period = 1.0 / fps
    gaps = [(b[0] - a[0]) * 1000.0 for a, b in zip(frags, frags[1:])]
    pts = [f[1] for f in frags if f[1] is not None]
    pts_bad = sum(1 for a, b in zip(pts, pts[1:]) if abs((b - a) - period) > 1e-4)
    keys = [f[2] for f in frags if f[3]]
    deltas = [f[2] for f in frags if not f[3]]
    # bits per second over sliding 1 s and 0.2 s windows of output frames
    sizes = [f[2] * 8 for f in frags]
    n1, n02 = fps, max(1, round(fps * 0.2))
    win1 = [sum(sizes[i:i + n1]) / 1e6 for i in range(0, max(1, len(sizes) - n1))]
    win02 = [sum(sizes[i:i + n02]) / 1e6 / 0.2 for i in range(0, max(1, len(sizes) - n02))]
    return {
        "out_frames": len(frags),
        "out_gap_p99": round(pct(gaps, 0.99), 1), "out_gap_max": round(max(gaps), 1),
        "out_gaps_over_2f": sum(1 for g in gaps if g > 2 * period * 1000.0),
        "pts_irregular": pts_bad,
        "key_kb": round(statistics.mean(keys) / 1024, 1) if keys else None,
        "delta_kb": round(statistics.mean(deltas) / 1024, 1) if deltas else None,
        "mbps_1s_max": round(max(win1), 2), "mbps_200ms_max": round(max(win02), 2),
        "cap_mbps": kbps / 1000.0,
    }


def split_by_mark(rows: list[dict], marks: list[tuple[float, str, str]], t0_wall: float) -> dict[tuple[str, str], list[dict]]:
    """Rows grouped by the (preset, overlay) they were drawn with. A frame is drawn at about
    ``t0_wall + media_t`` (t0 = when frame 0 came out of the encoder); the settings in force then
    apply. Rows whose logged look is not the marked preset (the hand-over frames) are skipped."""
    out: dict[tuple[str, str], list[dict]] = {}
    for r in rows:
        drawn = t0_wall + r["media_t"]
        key = None
        for (t, p, o) in marks:
            if drawn >= t:
                key = (p, o)
        if key is None:
            continue
        if r.get("look") not in (None, "", key[0]):
            continue
        out.setdefault(key, []).append(r)
    return out


# ------------------------------------------------------------------ driver

def run_config(rung: str, sessions: int, presets: list[str], overlays: list[str], dwell: float,
               fps: int, workdir: Path, extra: list[str], lead: float,
               mix: list[tuple[str, int]] | None = None) -> dict:
    """``mix`` (rung, fps) per engine replaces ``sessions`` copies of ``rung`` at ``fps``."""
    plan = mix or [(rung, fps)] * sessions
    sessions = len(plan)
    engines = [EngineRun(i, r, f, workdir, extra) for i, (r, f) in enumerate(plan)]
    t_start = time.time()
    time.sleep(4.0)                       # GL, encoder probe, demo synthesis
    combos = [(p, o) for p in presets for o in overlays]
    smis = []
    for step in range(len(combos)):
        for e in engines:                 # stagger: engine k shows a different preset
            p, o = combos[(step + e.idx * max(1, len(combos) // max(1, sessions))) % len(combos)]
            e.settings(p, o)
        t_end = time.time() + dwell
        while time.time() < t_end:
            time.sleep(min(1.0, max(0.0, t_end - time.time())))
            smis.append(smi())
    for e in engines:
        e.stop()
    per_combo: dict[tuple[str, str], list[dict]] = {}
    totals = []
    for e in engines:
        _, _, _, kbps = RUNGS[e.rung]
        fps = e.fps
        rows = read_frame_log(e.log_path)
        t0 = e.frags[0][0] if e.frags else t_start + 4.0
        groups = split_by_mark(rows, e.marks, t0)
        for key, rs in groups.items():
            per_combo.setdefault(key, []).extend(rs)
        tot = summarise_frames(rows[int(fps * 2):], fps)
        tot.update(summarise_output(e.frags, fps, kbps))
        tot["reanchors"] = reanchor_times(e.err_path)
        tot["engine"] = e.idx
        tot["rung"] = e.rung
        tot["fps"] = e.fps
        totals.append(tot)
    combos_out = []
    for (p, o), rs in sorted(per_combo.items()):
        s = summarise_frames(rs, fps)
        s.update({"preset": p, "overlay": o})
        combos_out.append(s)
    gpu = [s.get("gpu", 0.0) for s in smis if s]
    enc = [s.get("enc", 0.0) for s in smis if s]
    label = "+".join(f"{r}@{f}" for r, f in plan) if mix else rung
    return {
        "rung": label, "sessions": sessions, "fps": plan[0][1], "dwell": dwell,
        "engines": totals, "combos": combos_out,
        "gpu_util_max": max(gpu) if gpu else None, "enc_util_max": max(enc) if enc else None,
        "enc_util_mean": round(statistics.mean(enc), 1) if enc else None,
        "preview_running": preview_running(),
    }


def preview_running() -> bool:
    try:
        out = subprocess.check_output(["pgrep", "-f", "vizengine.render --width 1920 --height 1080 --fps 30 --look"],
                                      text=True)
        return bool(out.strip())
    except subprocess.CalledProcessError:
        return False


class _Keep:
    """Context manager standing in for a temporary directory that is kept (STUTTER_KEEP)."""

    def __init__(self, path: str) -> None:
        self.path = path

    def __enter__(self) -> str:
        return self.path

    def __exit__(self, *exc) -> None:
        return None


def catalogue_ids() -> list[str]:
    from vizengine import presets as pm
    return [p["id"] for p in pm.public_catalogue() if p["id"] != "auto"]


# ------------------------------------------------------------------ report

def table(results: list[dict]) -> str:
    lines = []
    lines.append("| rung | sessions | fps | frames | work p50/p95/p99/max ms | over budget | re-anchors | lead min ms | "
                 "clock steps | out gap max ms | pts irregular | enc % max |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for r in results:
        for e in r["engines"]:
            lines.append(
                f"| {e.get('rung', r['rung'])} | {r['sessions']} (#{e['engine']}) | {e.get('fps', r['fps'])} | {e.get('frames')} | "
                f"{e.get('work_p50')}/{e.get('work_p95')}/{e.get('work_p99')}/{e.get('work_max')} | "
                f"{e.get('over_budget')} | {e.get('reanchors')} | {e.get('lead_min')} | {e.get('clock_steps')} | "
                f"{e.get('out_gap_max')} | {e.get('pts_irregular')} | {r.get('enc_util_max')} |")
    return "\n".join(lines)


def preset_table(results: list[dict], fps_budget_ms: float | None = None) -> str:
    """Rows: preset/overlay. Columns: p99 work and worst switch per rung x sessions."""
    cols = [(r["rung"], r["sessions"], r["fps"]) for r in results]
    combos = sorted({(c["preset"], c["overlay"]) for r in results for c in r["combos"]})
    idx = {(r["rung"], r["sessions"], r["fps"]): {(c["preset"], c["overlay"]): c for c in r["combos"]} for r in results}
    head = "| preset | overlay | " + " | ".join(f"{a} x{b}{'' if f == 30 else f' @{f}'} p99 / max / over" for a, b, f in cols) + " |"
    lines = [head, "|---|---|" + "---|" * len(cols)]
    for p, o in combos:
        cells = []
        for col in cols:
            c = idx[col].get((p, o))
            if not c or not c.get("frames"):
                cells.append("-")
                continue
            budget = 1000.0 / col[2]
            flag = " **!**" if c["work_p99"] > budget else ""
            cells.append(f"{c['work_p99']} / {c['work_max']} / {c['over_budget']}{flag}")
        lines.append(f"| {p} | {o} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rungs", default="2160p,1440p,1080p,720p")
    ap.add_argument("--sessions", default="1,2,3")
    ap.add_argument("--overlays", default="lyrics,icon,none")
    ap.add_argument("--presets", default="all", help="comma list of preset ids, or all")
    ap.add_argument("--dwell", type=float, default=4.0, help="seconds per preset x overlay")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--lead", type=float, default=0.6)
    ap.add_argument("--quick", action="store_true", help="6 presets, 1080p, 1 session, lyrics")
    ap.add_argument("--out", default=str(ROOT / "out" / "stutter" / "engine.json"))
    ap.add_argument("--report", help="print the tables of an existing result file and exit")
    ap.add_argument("--engine-arg", action="append", default=[], help="extra argument for vizengine.render")
    ap.add_argument("--mix", action="append", default=[],
                    help="one config of mixed engines, e.g. 2160p@30,1080p@60 (repeatable)")
    args = ap.parse_args(argv)
    args.rungs_given = any(a.startswith("--rungs") for a in (argv if argv is not None else sys.argv[1:]))

    if args.report:
        res = json.loads(Path(args.report).read_text())
        print(table(res["results"]))
        print()
        print(preset_table(res["results"]))
        return 0
    presets = catalogue_ids() if args.presets == "all" else [p for p in args.presets.split(",") if p]
    rungs = [r for r in args.rungs.split(",") if r]
    sessions = [int(s) for s in args.sessions.split(",") if s]
    overlays = [o for o in args.overlays.split(",") if o]
    if args.quick:
        presets, rungs, sessions, overlays = presets[:6], ["1080p"], [1], ["lyrics"]
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    results = []
    keep = os.environ.get("STUTTER_KEEP")
    if keep:
        Path(keep).mkdir(parents=True, exist_ok=True)
    with (tempfile.TemporaryDirectory(prefix="stutter-") if not keep else _Keep(keep)) as tmp:
        for spec in args.mix:
            plan = [(p.split("@")[0], int(p.split("@")[1]) if "@" in p else args.fps) for p in spec.split(",") if p]
            t = time.time()
            print(f"[stutter] mix {spec}: {len(presets)} presets x {len(overlays)} overlays", file=sys.stderr, flush=True)
            res = run_config(plan[0][0], len(plan), presets, overlays, args.dwell, plan[0][1], Path(tmp),
                             args.engine_arg, args.lead, mix=plan)
            results.append(res)
            out.write_text(json.dumps({"at": time.strftime("%Y-%m-%d %H:%M"), "results": results}, indent=1))
            print(f"[stutter]   done in {time.time() - t:.0f} s", file=sys.stderr, flush=True)
        if args.mix and not args.rungs_given:
            rungs = []
        for rung in rungs:
            for n in sessions:
                t = time.time()
                print(f"[stutter] {rung} x{n} @{args.fps}: {len(presets)} presets x {len(overlays)} overlays "
                      f"x {args.dwell:.0f} s", file=sys.stderr, flush=True)
                res = run_config(rung, n, presets, overlays, args.dwell, args.fps, Path(tmp), args.engine_arg,
                                 args.lead)
                results.append(res)
                out.write_text(json.dumps({"at": time.strftime("%Y-%m-%d %H:%M"), "results": results}, indent=1))
                print(f"[stutter]   done in {time.time() - t:.0f} s", file=sys.stderr, flush=True)
    print(table(results))
    print()
    print(preset_table(results))
    return 0


if __name__ == "__main__":
    sys.exit(main())
