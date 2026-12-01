"""How smoothly the browser preview plays: frame cadence, rate nudges, seeks and drops.

Opens the preview page in headless Chromium (a viewer like any other; it changes nothing) and
records, for every frame the browser composites (requestVideoFrameCallback), the media time and
the expected display time. Reports:

- ``uneven``: frames whose media time did not advance by exactly one frame period over the
  previous composited frame (a repeated or skipped frame: visible judder);
- ``rate_changes`` and the share of time spent off playbackRate 1.0 (a rate other than 1 makes a
  30 fps video drift against the display and repeat or skip a frame now and then);
- ``seeks``, stalls, and dropped frames from ``getVideoPlaybackQuality``.

    .venv/bin/python scripts/preview_cadence.py --url http://127.0.0.1:8787/ --seconds 60 --json out.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "perf"))
import stream_bench  # noqa: E402

PROBE = r"""
(() => {
  if (window.__cad) return;
  const c = window.__cad = { frames: [], rates: [], seeks: 0, t0: performance.now() };
  const hook = () => {
    const v = document.querySelector('#video');
    if (!v) { setTimeout(hook, 50); return; }
    let lastRate = v.playbackRate;
    v.addEventListener('seeking', () => { c.seeks++; });
    v.addEventListener('ratechange', () => { c.rates.push([performance.now(), v.playbackRate]); lastRate = v.playbackRate; });
    const cb = (now, md) => {
      c.frames.push([now, md.expectedDisplayTime, md.mediaTime, md.presentedFrames, v.playbackRate]);
      if (c.frames.length > 20000) c.frames.splice(0, 5000);
      v.requestVideoFrameCallback(cb);
    };
    v.requestVideoFrameCallback(cb);
  };
  hook();
})();
"""


def analyse(raw: dict, fps: float) -> dict:
    frames = raw["frames"]
    period = 1.0 / fps
    steps = [b[2] - a[2] for a, b in zip(frames, frames[1:])]
    uneven = sum(1 for s in steps if abs(s - period) > period * 0.25)
    skipped = sum(1 for s in steps if s > period * 1.5)
    repeated_presented = sum(1 for a, b in zip(frames, frames[1:]) if b[3] - a[3] > 1)
    disp = [b[1] - a[1] for a, b in zip(frames, frames[1:])]
    span_s = (frames[-1][0] - frames[0][0]) / 1000.0 if len(frames) > 1 else 0.0
    off_rate = 0.0
    for a, b in zip(frames, frames[1:]):
        if abs(a[4] - 1.0) > 1e-4:
            off_rate += (b[0] - a[0]) / 1000.0
    disp_sorted = sorted(disp) or [0.0]
    return {
        "frames": len(frames), "span_s": round(span_s, 1),
        "fps_composited": round(len(frames) / span_s, 2) if span_s else None,
        "uneven": uneven, "uneven_per_min": round(uneven / span_s * 60, 1) if span_s else None,
        "skipped_media_frames": skipped, "presented_gaps": repeated_presented,
        "display_interval_ms_p50": round(disp_sorted[len(disp_sorted) // 2], 2),
        "display_interval_ms_max": round(disp_sorted[-1], 2),
        "rate_changes": len(raw["rates"]), "time_off_rate_1_pct": round(100 * off_rate / span_s, 1) if span_s else None,
        "seeks": raw["seeks"],
        "dropped": raw.get("quality", {}).get("dropped"), "decoded": raw.get("quality", {}).get("total"),
        "stalls": raw.get("stats", {}).get("stalls"),
    }


async def main_async(args) -> dict:
    cdp = stream_bench.Cdp(args.debug_port)
    await cdp.start()
    try:
        await cdp._page("Page.addScriptToEvaluateOnNewDocument", {"source": PROBE})
        await cdp.goto(args.url)
        await asyncio.sleep(args.warmup)
        await cdp.eval("(window.__cad.frames = [], window.__cad.rates = [], window.__cad.seeks = 0, 1)")
        await asyncio.sleep(args.seconds)
        raw = await cdp.eval("""(() => { const v = document.querySelector('#video');
            const q = v.getVideoPlaybackQuality ? v.getVideoPlaybackQuality() : {};
            return { frames: window.__cad.frames, rates: window.__cad.rates, seeks: window.__cad.seeks,
                     quality: { dropped: q.droppedVideoFrames, total: q.totalVideoFrames },
                     stats: window.vizStats ? { stalls: window.vizStats.stalls } : {} }; })()""")
    finally:
        await cdp.close()
    return analyse(raw, args.fps)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default="http://127.0.0.1:8787/")
    ap.add_argument("--seconds", type=float, default=60.0)
    ap.add_argument("--warmup", type=float, default=8.0)
    ap.add_argument("--fps", type=float, default=30.0)
    ap.add_argument("--debug-port", type=int, default=9361)
    ap.add_argument("--json")
    ap.add_argument("--label", default="")
    args = ap.parse_args()
    res = asyncio.run(main_async(args))
    res["label"] = args.label
    print(json.dumps(res, indent=1))
    if args.json:
        Path(args.json).write_text(json.dumps(res, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
