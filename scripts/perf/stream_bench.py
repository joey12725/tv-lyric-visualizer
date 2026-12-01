"""Headless preview benchmark on a private portal port.

Never binds 8787 and never enables Sendspin. Network shaping, when asked for,
is a loopback qdisc filtered to the portal port (see netem_lo.py) and is
removed before the process exits.

    .venv/bin/python scripts/perf/stream_bench.py before
    .venv/bin/python scripts/perf/stream_bench.py after
    .venv/bin/python scripts/perf/stream_bench.py memory
    .venv/bin/python scripts/perf/stream_bench.py real

Writes JSON under out/bench/.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from aiohttp import ClientSession, WSMsgType

sys.path.insert(0, str(Path(__file__).resolve().parent))
import netem_lo  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
BENCH = ROOT / "out" / "bench"
PY = ROOT / ".venv" / "bin" / "python"
CHROME = "/usr/bin/chromium"
PORT_BEFORE = 8792
PORT_AFTER = 8793
PORT_MEM = 8794
PORT_REAL = 8795

# Injected before the page runs, so the "before" build (no __vizStats) still
# counts stalls and time to first frame. The "after" build fills __vizStats.
INJECT = r"""
(() => {
  const v = document.querySelector('#video');
  if (!v || window.__bench) return;
  const s = window.__bench = { stalls: 0, stalledMs: 0, t0: performance.now(), ttff: null, _w: 0, seeksAt: 0 };
  v.addEventListener('waiting', () => { s.stalls++; if (!s._w) s._w = performance.now(); });
  v.addEventListener('playing', () => {
    if (s._w) { s.stalledMs += performance.now() - s._w; s._w = 0; }
    if (s.ttff == null && v.videoWidth) s.ttff = performance.now() - s.t0;
  });
  const mark = () => { if (s.ttff == null && v.videoWidth && v.currentTime > 0) s.ttff = performance.now() - s.t0; };
  if (v.requestVideoFrameCallback) v.requestVideoFrameCallback(function f() { mark(); v.requestVideoFrameCallback(f); });
})();
"""

SAMPLE = r"""
(() => {
  const v = document.querySelector('#video');
  if (!v) return {};
  let q = {};
  try { q = (v.getVideoPlaybackQuality && v.getVideoPlaybackQuality()) || {}; } catch (e) { q = {}; }
  const viz = window.viz && window.viz.status ? window.viz.status() : {};
  const s = window.__vizStats || {};
  const b = window.__bench || {};
  let ahead = null;
  if (v.buffered && v.buffered.length) ahead = v.buffered.end(v.buffered.length - 1) - v.currentTime;
  return {
    width: v.videoWidth, height: v.videoHeight, paused: v.paused, ready: v.readyState,
    current: v.currentTime, rate: v.playbackRate,
    aheadMs: ahead == null ? null : ahead * 1000,
    syncErrMs: s.syncErrMs != null ? s.syncErrMs : viz.syncErrMs,
    seeks: s.seeks != null ? s.seeks : viz.seeks,
    stalls: s.stalls != null ? s.stalls : b.stalls,
    stalledMs: s.stalledMs != null ? s.stalledMs : b.stalledMs,
    serverDrops: s.serverDrops || 0,
    switches: s.switches || 0,
    rendition: s.rendition || null,
    throughputBps: s.throughputBps || null,
    ttffMs: s.ttffMs != null ? s.ttffMs : b.ttff,
    restartMs: s.restartMs != null ? s.restartMs : null,
    decoded: s.decoded || q.totalVideoFrames || 0,
    droppedFrames: s.droppedFrames != null ? s.droppedFrames : (q.droppedVideoFrames || 0),
    quality: s.quality || null,
    samples: s.samples || null,
    heap: (performance.memory && performance.memory.usedJSHeapSize) || null,
    bufferedRanges: v.buffered ? v.buffered.length : 0,
    bufferedSpan: (v.buffered && v.buffered.length) ? (v.buffered.end(v.buffered.length - 1) - v.buffered.start(0)) : 0,
  };
})()
"""


def portal_config(path: Path) -> None:
    path.write_text(json.dumps({
        "ma_url": "http://127.0.0.1:1",
        "ma_token_file": str(BENCH / "no-such-ma-token"),
        "default_look": "tidewater",
        "width": 1920,
        "height": 1080,
        "fps": 30,
        "lrclib": False,
        "sendspin": False,
        "sendspin_url": None,
    }, indent=2), encoding="utf-8")


def start_portal(port: int, engine: str, log_path: Path, config: Path) -> subprocess.Popen:
    log_f = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [str(PY), "-u", "-m", "portal", "--host", "127.0.0.1", "--port", str(port),
         "--engine", engine, "--config", str(config)],
        cwd=str(ROOT), stdout=log_f, stderr=subprocess.STDOUT, start_new_session=True,
    )
    proc._log = log_f  # type: ignore[attr-defined]
    deadline = time.time() + 25
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"portal exited {proc.returncode}; see {log_path}")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=0.5) as resp:
                if resp.status == 200:
                    return proc
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            time.sleep(0.2)
    raise RuntimeError(f"portal did not listen on {port}; see {log_path}")


def stop_portal(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=6)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=3)
    log_f = getattr(proc, "_log", None)
    if log_f:
        log_f.close()


def log_count(path: Path, needle: str) -> int:
    if not path.exists():
        return 0
    return path.read_text("utf-8", errors="replace").count(needle)


def rss_kb(pid: int) -> int | None:
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except (OSError, IndexError, ValueError):
        return None
    return None


class Cdp:
    def __init__(self, debug_port: int) -> None:
        self.debug_port = debug_port
        self.proc: subprocess.Popen | None = None
        self.session: ClientSession | None = None
        self.ws = None
        self.sid = None
        self._id = 0

    async def start(self) -> None:
        profile = BENCH / f"chrome-{self.debug_port}"
        profile.mkdir(parents=True, exist_ok=True)
        self.proc = subprocess.Popen(
            [CHROME, "--headless=new", f"--remote-debugging-port={self.debug_port}",
             f"--user-data-dir={profile}", "--autoplay-policy=no-user-gesture-required",
             "--no-first-run", "--disable-sync", "--no-default-browser-check",
             "--disable-extensions", "--mute-audio", "--window-size=1280,720",
             "--enable-precise-memory-info", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )
        version = None
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.debug_port}/json/version", timeout=0.5) as resp:
                    version = json.loads(resp.read().decode())
                    break
            except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError):
                await asyncio.sleep(0.15)
        if not version:
            raise RuntimeError("chromium debugging port did not open")
        self.session = ClientSession()
        self.ws = await self.session.ws_connect(version["webSocketDebuggerUrl"], max_msg_size=16 * 1024 * 1024)
        created = await self._cdp("Target.createTarget", {"url": "about:blank"})
        attached = await self._cdp("Target.attachToTarget", {"targetId": created["targetId"], "flatten": True})
        self.sid = attached["sessionId"]
        await self._page("Page.enable")
        await self._page("Runtime.enable")
        await self._page("Page.addScriptToEvaluateOnNewDocument", {"source": INJECT})

    async def goto(self, url: str) -> None:
        await self._page("Page.navigate", {"url": url})

    async def eval(self, expression: str):
        result = await self._page("Runtime.evaluate", {
            "expression": expression, "returnByValue": True, "awaitPromise": True,
        })
        if result.get("exceptionDetails"):
            raise RuntimeError(str(result["exceptionDetails"])[:400])
        return result.get("result", {}).get("value")

    async def shot(self, path: Path) -> None:
        data = await self._page("Page.captureScreenshot", {"format": "png"})
        path.write_bytes(__import__("base64").b64decode(data["data"]))

    async def close(self) -> None:
        if self.ws is not None:
            await self.ws.close()
        if self.session is not None:
            await self.session.close()
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)

    async def _cdp(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        mid = self._id
        await self.ws.send_json({"id": mid, "method": method, "params": params or {}})
        while True:
            msg = await self.ws.receive(timeout=20)
            if msg.type != WSMsgType.TEXT:
                continue
            data = json.loads(msg.data)
            if data.get("id") == mid:
                if "error" in data:
                    raise RuntimeError(f"{method}: {data['error']}")
                return data.get("result") or {}

    async def _page(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        mid = self._id
        await self.ws.send_json({"id": mid, "sessionId": self.sid, "method": method, "params": params or {}})
        while True:
            msg = await self.ws.receive(timeout=20)
            if msg.type != WSMsgType.TEXT:
                continue
            data = json.loads(msg.data)
            if data.get("id") == mid:
                if "error" in data:
                    raise RuntimeError(f"{method}: {data['error']}")
                return data.get("result") or {}


def _pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(abs(v) for v in values)
    idx = min(len(ordered) - 1, max(0, int(round((p / 100) * (len(ordered) - 1)))))
    return ordered[idx]


def summarise(samples: list[dict], drops_before: int, drops_after: int, disconnects: int, rss: list[int]) -> dict:
    errs = [s["syncErrMs"] for s in samples if isinstance(s.get("syncErrMs"), (int, float))]
    last = samples[-1] if samples else {}
    # prefer the page's own sample list when the new stats object recorded one
    page_samples = last.get("samples") if isinstance(last.get("samples"), list) else None
    if page_samples:
        errs = [x.get("err") for x in page_samples if isinstance(x, dict) and isinstance(x.get("err"), (int, float))] or errs
    return {
        "n": len(samples),
        "ttff_ms": next((s["ttffMs"] for s in samples if s.get("ttffMs")), None),
        "stalls": last.get("stalls") or 0,
        "stalled_ms": last.get("stalledMs") or 0,
        "seeks": last.get("seeks") or 0,
        "server_drops": max(last.get("serverDrops") or 0, drops_after - drops_before),
        "disconnects": disconnects,
        "switches": last.get("switches") or 0,
        "rendition": last.get("rendition"),
        "throughput_bps": last.get("throughputBps"),
        "decoded": last.get("decoded") or 0,
        "dropped_frames": last.get("droppedFrames") or 0,
        "sync_mean_ms": (sum(abs(v) for v in errs) / len(errs)) if errs else None,
        "sync_p95_ms": _pct(errs, 95),
        "rate": last.get("rate"),
        "ahead_ms": last.get("aheadMs"),
        "quality": last.get("quality"),
        "width": last.get("width"),
        "height": last.get("height"),
        "rss_kb_max": max(rss) if rss else None,
    }


async def watch(cdp: Cdp, seconds: float, pid: int) -> tuple[list[dict], list[int]]:
    samples: list[dict] = []
    rss: list[int] = []
    end = time.time() + seconds
    while time.time() < end:
        try:
            samples.append(await cdp.eval(SAMPLE))
        except Exception as err:
            samples.append({"error": str(err)[:200]})
        kb = rss_kb(pid)
        if kb:
            rss.append(kb)
        await asyncio.sleep(0.25)
    return samples, rss


async def wait_frame(cdp: Cdp, timeout: float = 20) -> dict | None:
    end = time.time() + timeout
    last = None
    while time.time() < end:
        last = await cdp.eval(SAMPLE)
        if last and last.get("width") and (last.get("current") or 0) > 0 and not last.get("paused"):
            return last
        await asyncio.sleep(0.2)
    return last


async def run_profile(cdp: Cdp, base: str, log_path: Path, pid: int, name: str, shape, seconds: float,
                      step: tuple | None = None) -> dict:
    """shape is (rate, delay, jitter, loss) or None. step is (after_s, rate) applied once, then back."""
    drops0 = log_count(log_path, "cannot keep up")
    catch0 = log_count(log_path, "catching up")
    if shape:
        netem_lo.apply(int(base.rsplit(":", 1)[1].rstrip("/")), *shape)
    else:
        netem_lo.clear()
    t0 = time.time()
    await cdp.goto(base)
    first = await wait_frame(cdp)
    ttff_wall = (time.time() - t0) * 1000 if first and first.get("width") else None
    if step:
        # sample across a rate change: `seconds` total, change at step[0], restore at step[1]
        change_at, back_at, low, high = step
        async def stepper():
            await asyncio.sleep(change_at)
            netem_lo.change(low)
            await asyncio.sleep(max(0.0, back_at - change_at))
            netem_lo.change(high)
        task = asyncio.create_task(stepper())
        samples, rss = await watch(cdp, seconds, pid)
        await task
    else:
        samples, rss = await watch(cdp, seconds, pid)
    summary = summarise(samples, drops0, log_count(log_path, "cannot keep up"),
                        log_count(log_path, "cannot keep up") - drops0, rss)
    summary["profile"] = name
    summary["ttff_wall_ms"] = ttff_wall
    summary["catchup_events"] = log_count(log_path, "catching up") - catch0
    summary["first"] = {k: first.get(k) for k in ("width", "height", "ttffMs", "paused")} if first else None
    netem_lo.clear()
    return summary


async def restart_timing(cdp: Cdp, port: int, engine: str, config: Path, log_path: Path, proc: subprocess.Popen) -> dict:
    await cdp.goto(f"http://127.0.0.1:{port}/")
    first = await wait_frame(cdp, 25)
    if not first or not first.get("width"):
        return {"restart_ms": None, "error": "no picture before restart", "first": first}
    t0 = time.time()
    stop_portal(proc)
    # wait until the picture actually drops, so a frozen last frame is not "back"
    gone = False
    deadline = time.time() + 8
    while time.time() < deadline:
        sample = await cdp.eval(SAMPLE)
        if not sample or not sample.get("width") or sample.get("paused") or (sample.get("ready") or 0) < 2:
            gone = True
            break
        await asyncio.sleep(0.1)
    proc2 = start_portal(port, engine, log_path, config)
    back = None
    deadline = time.time() + 25
    while time.time() < deadline:
        sample = await cdp.eval(SAMPLE)
        if sample and sample.get("width") and (sample.get("current") or 0) > 0 and not sample.get("paused"):
            if gone or (time.time() - t0) > 0.8:
                back = sample.get("restartMs") or (time.time() - t0) * 1000
                break
        await asyncio.sleep(0.1)
    return {"restart_ms": back, "picture_dropped": gone, "ttff_ms": first.get("ttffMs"),
            "portal_pid": proc2.pid, "proc": proc2}


async def suite(label: str, port: int, engine: str, debug_port: int) -> dict:
    BENCH.mkdir(parents=True, exist_ok=True)
    config = BENCH / f"{label}-portal.json"
    log_path = BENCH / f"{label}-portal.log"
    portal_config(config)
    netem_lo.clear()
    proc = start_portal(port, engine, log_path, config)
    print(f"portal pid {proc.pid} on {port} ({engine})", flush=True)
    cdp = Cdp(debug_port)
    results: dict = {"label": label, "engine": engine, "port": port, "profiles": []}
    try:
        await cdp.start()
        base = f"http://127.0.0.1:{port}/"
        profiles = [
            ("unthrottled", None, 18, None),
            ("20mbit", ("20mbit", 30, 10, 0.7), 20, None),
            ("8mbit", ("8mbit", 30, 10, 0.7), 22, None),
            ("4mbit", ("4mbit", 30, 10, 0.7), 22, None),
            # 12 s at 20, 12 s at 4, then back to 20 for the rest of a 36 s watch
            ("step_20_4_20", ("20mbit", 30, 10, 0.7), 36, (12, 24, "4mbit", "20mbit")),
        ]
        for name, shape, seconds, step in profiles:
            print(f"profile {name}", flush=True)
            try:
                results["profiles"].append(await run_profile(cdp, base, log_path, proc.pid, name, shape, seconds, step))
            except Exception as err:
                netem_lo.clear()
                results["profiles"].append({"profile": name, "error": str(err)[:400]})
            print(json.dumps(results["profiles"][-1], default=str)[:500], flush=True)
        print("restart", flush=True)
        try:
            info = await restart_timing(cdp, port, engine, config, log_path, proc)
            proc = info.pop("proc", proc)
            results["restart"] = info
        except Exception as err:
            results["restart"] = {"error": str(err)[:400]}
        if label == "after":
            try:
                await cdp.goto(base)
                await wait_frame(cdp, 20)
                await cdp.eval("document.dispatchEvent(new KeyboardEvent('keydown', {key: 's'}));")
                await asyncio.sleep(0.8)
                shot = BENCH / "stats-readout.png"
                await cdp.shot(shot)
                results["screenshot"] = str(shot)
            except Exception as err:
                results["screenshot_error"] = str(err)[:300]
    finally:
        netem_lo.clear()
        await cdp.close()
        stop_portal(proc)
        results["lo_qdisc"] = netem_lo.show()
    out = BENCH / f"{label}.json"
    out.write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
    print(f"wrote {out}", flush=True)
    return results


async def memory(seconds: int) -> dict:
    BENCH.mkdir(parents=True, exist_ok=True)
    config = BENCH / "memory-portal.json"
    log_path = BENCH / "memory-portal.log"
    portal_config(config)
    netem_lo.clear()
    proc = start_portal(PORT_MEM, "fake", log_path, config)
    cdp = Cdp(9334)
    rows = []
    try:
        await cdp.start()
        await cdp.goto(f"http://127.0.0.1:{PORT_MEM}/")
        await wait_frame(cdp, 25)
        end = time.time() + seconds
        while time.time() < end:
            sample = await cdp.eval(SAMPLE)
            rows.append({
                "t": round(time.time(), 1),
                "rss_kb": rss_kb(proc.pid),
                "heap": sample.get("heap") if sample else None,
                "bufferedSpan": sample.get("bufferedSpan") if sample else None,
                "bufferedRanges": sample.get("bufferedRanges") if sample else None,
                "aheadMs": sample.get("aheadMs") if sample else None,
            })
            print(rows[-1], flush=True)
            await asyncio.sleep(30)
    finally:
        await cdp.close()
        stop_portal(proc)
        netem_lo.clear()
    out = BENCH / "memory.json"
    payload = {"seconds": seconds, "rows": rows, "lo_qdisc": netem_lo.show()}
    out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"wrote {out}", flush=True)
    return payload


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=("before", "after", "memory", "real"))
    ap.add_argument("--seconds", type=int, default=1800, help="memory-mode duration")
    args = ap.parse_args()
    if args.mode == "before":
        asyncio.run(suite("before", PORT_BEFORE, "fake", 9331))
    elif args.mode == "after":
        asyncio.run(suite("after", PORT_AFTER, "fake", 9332))
    elif args.mode == "real":
        asyncio.run(suite("real", PORT_REAL, "real", 9333))
    else:
        asyncio.run(memory(args.seconds))


if __name__ == "__main__":
    main()
