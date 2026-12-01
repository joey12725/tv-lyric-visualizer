"""How many real-time engines this machine sustains, and the NVENC session cap.

Each config is one or more ``vizengine.render`` processes (demo, drift, one rendition)
plus an optional 3-rendition preview. nvidia-smi is sampled while they run. The GPU is
shared with whatever else is already running; the script records that and does not
touch the viz-preview service.

    .venv/bin/python scripts/perf/capacity.py --seconds 12 --repeats 2
"""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PY = str(ROOT / ".venv" / "bin" / "python")


def smi():
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=utilization.gpu,utilization.encoder,memory.used",
             "--format=csv,noheader,nounits"],
            text=True, timeout=5,
        ).strip()
        gpu, enc, mem = [float(p.strip()) for p in out.split(",")]
        return {"gpu": gpu, "enc": enc, "mem_mib": mem}
    except Exception as exc:
        return {"error": str(exc)}


def nvenc_sessions(codec: str, limit: int = 8) -> int:
    """How many simultaneous encoder processes this driver accepts."""
    procs = []
    opened = 0
    for i in range(limit):
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
               "-i", "color=c=black:s=640x360:r=30", "-t", "8",
               "-c:v", codec, "-preset", "p4", "-tune", "ll", "-bf", "0",
               "-f", "null", "-"]
        p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        time.sleep(0.4)
        if p.poll() is not None:
            err = p.stderr.read().decode()[-300:] if p.stderr else ""
            break
        procs.append(p)
        opened += 1
    for p in procs:
        p.kill()
        p.wait(2)
    return opened


def run_config(n: int, w: int, h: int, codec: str, seconds: float, renditions: str | None) -> dict:
    procs = []
    for _ in range(n):
        cmd = [PY, "-m", "vizengine.render", "--width", str(w), "--height", str(h),
               "--fps", "30", "--demo", "--look", "drift", "--no-control",
               "--seconds", str(seconds), "--codec", codec, "--seed", "1"]
        if renditions:
            # extra renditions need fds; open pipes and pass the write ends
            pass
        procs.append(subprocess.Popen(cmd, cwd=ROOT, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.PIPE))
    samples = []
    t0 = time.perf_counter()
    while any(p.poll() is None for p in procs) and time.perf_counter() - t0 < seconds + 30:
        samples.append(smi())
        time.sleep(1.0)
    stats = []
    for p in procs:
        err = p.stderr.read().decode("utf-8", "replace") if p.stderr else ""
        p.wait(5)
        last = None
        reanchors = err.count("re-anchored")
        for line in err.splitlines():
            if '"type": "stats"' in line or '"type":"stats"' in line:
                try:
                    last = json.loads(line.split("@@ ", 1)[1])
                except Exception:
                    pass
        if last:
            stats.append({"fps": last.get("fps"), "frame_ms": last.get("frame_ms"),
                          "frame_ms_max": last.get("frame_ms_max"), "reanchors": reanchors,
                          "codec": last.get("codec")})
        else:
            stats.append({"fps": None, "reanchors": reanchors, "tail": err[-200:]})
    gpu = [s.get("gpu", 0) for s in samples if "gpu" in s]
    enc = [s.get("enc", 0) for s in samples if "enc" in s]
    return {
        "n": n, "size": f"{w}x{h}", "codec": codec, "renditions": renditions,
        "engines": stats,
        "gpu_max": max(gpu) if gpu else None,
        "enc_max": max(enc) if enc else None,
        "samples": len(samples),
    }


def run_renditions(w, h, seconds, spec) -> dict:
    """One engine, several renditions. Extra fds are pipes we drain."""
    import os
    import threading
    reads = []
    writes = []
    n_extra = spec.count(",")  # renditions after the first
    for _ in range(n_extra):
        r, wr = os.pipe()
        reads.append(r)
        writes.append(wr)

    def drain(fd):
        while True:
            try:
                if not os.read(fd, 1 << 20):
                    break
            except OSError:
                break

    threads = [threading.Thread(target=drain, args=(fd,), daemon=True) for fd in reads]
    for t in threads:
        t.start()
    cmd = [PY, "-m", "vizengine.render", "--width", str(w), "--height", str(h),
           "--fps", "30", "--demo", "--look", "drift", "--no-control",
           "--seconds", str(seconds), "--codec", "h264_nvenc", "--seed", "1",
           "--renditions", spec, "--rendition-fds", ",".join(str(fd) for fd in writes)]
    # the child must inherit the write fds. Popen does not close them before exec
    # if they are still open in the parent; close_fds defaults True and CLOSES them
    # unless pass_fds is set.
    p = subprocess.Popen(cmd, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.PIPE, pass_fds=tuple(writes))
    for fd in writes:
        os.close(fd)
    samples = []
    t0 = time.perf_counter()
    while p.poll() is None and time.perf_counter() - t0 < seconds + 30:
        samples.append(smi())
        time.sleep(1.0)
    err = p.stderr.read().decode("utf-8", "replace") if p.stderr else ""
    p.wait(5)
    for fd in reads:
        os.close(fd)
    last = None
    for line in err.splitlines():
        if '"type":"stats"' in line:
            try:
                last = json.loads(line.split("@@ ", 1)[1])
            except Exception:
                pass
    gpu = [s.get("gpu", 0) for s in samples if "gpu" in s]
    encu = [s.get("enc", 0) for s in samples if "enc" in s]
    return {"n": 1, "size": f"{w}x{h}", "codec": "h264_nvenc", "renditions": spec,
            "fps": None if not last else last.get("fps"),
            "frame_ms": None if not last else last.get("frame_ms"),
            "frame_ms_max": None if not last else last.get("frame_ms_max"),
            "reanchors": err.count("re-anchored"),
            "gpu_max": max(gpu) if gpu else None, "enc_max": max(encu) if encu else None,
            "rendition_line": next((ln for ln in err.splitlines() if '"type":"renditions"' in ln), "")}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=12)
    ap.add_argument("--repeats", type=int, default=2)
    args = ap.parse_args()
    report = {"note": "GPU is shared with the live preview and any other engine already running",
              "nvenc_h264_sessions": nvenc_sessions("h264_nvenc"),
              "nvenc_hevc_sessions": nvenc_sessions("hevc_nvenc"),
              "runs": []}
    print("sessions", report["nvenc_h264_sessions"], report["nvenc_hevc_sessions"], flush=True)
    configs = []
    for codec in ("h264_nvenc", "hevc_nvenc"):
        for n in (1, 2, 3):
            configs.append((n, 1920, 1080, codec))
    for rep in range(args.repeats):
        for n, w, h, codec in configs:
            print(f"rep {rep} {n}x {w}x{h} {codec}", flush=True)
            row = run_config(n, w, h, codec, args.seconds, None)
            row["repeat"] = rep
            report["runs"].append(row)
            print(" ", row["engines"], "gpu", row["gpu_max"], "enc", row["enc_max"], flush=True)
        print(f"rep {rep} 3-rendition", flush=True)
        row = run_renditions(1920, 1080, args.seconds, "1920x1080@9000,1280x720@4000,854x480@1600")
        row["repeat"] = rep
        report["runs"].append(row)
        print(" ", row.get("fps"), row.get("frame_ms_max"), flush=True)
    dest = ROOT / "out" / "bench" / "capacity.json"
    dest.write_text(json.dumps(report, indent=2) + "\n")
    print("wrote", dest)


if __name__ == "__main__":
    main()
