"""Per-room smoothness: how evenly the picture reached the screen over the last minute.

Fed once a second with the room's delivery sample (``RoomSession.delivery_sample``): the
engine's re-anchors (the timeline slipped: a visible jump), the hub's dropped frames for the
room's TVs, and each TV's own report (protocol 3.9 ``stats``: frames dropped late, and since the
smoothness client the ``present`` cadence counts measured from the frame-rendered callback:
intervals of the expected length, short or long by a vsync, hitches).

``blob()`` is the detail for ``/api/state`` (``rooms.<room>.stream.smoothness``). ``text()`` is a
short banded sentence for the Home Assistant status sensor: it only changes when the band
changes, so the Pi does not record a new state every second.
"""

from __future__ import annotations

import time
from collections import deque
from typing import Any

WINDOW_S = 60.0


def _num(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out else None


class Smoothness:
    def __init__(self, window_s: float = WINDOW_S, clock=time.monotonic) -> None:
        self.window_s = window_s
        self._clock = clock
        self._samples: deque[tuple[float, dict[str, Any]]] = deque()

    def reset(self) -> None:
        self._samples.clear()

    def feed(self, sample: dict[str, Any], now: float | None = None) -> None:
        now = self._clock() if now is None else now
        tvs = {}
        for viewer, row in sample.get("tvs") or []:
            if not isinstance(row, dict):
                continue
            present = row.get("present") if isinstance(row.get("present"), dict) else {}
            tvs[str(viewer)] = {
                "dropped_late": _num(row.get("dropped_late")),
                "shown": _num(row.get("shown")),
                "present_n": _num(present.get("total_n")),
                "present_uneven": _num(present.get("total_uneven")),
                "hitch": _num(present.get("hitch")),
                "per_frame": present.get("per_frame"),
                "display_hz": _num(row.get("display_hz")),
                "jitter_ms_p95": _num(row.get("jitter_ms_p95")),
                "buffer_ms": _num(row.get("buffer_ms")),
                "clock_steps": _num(row.get("clock_steps")),
                "mode_switched": row.get("mode_switched"),
            }
        hub_drops = 0.0
        for client in sample.get("clients") or []:
            if isinstance(client, dict):
                hub_drops += _num(client.get("dropped_frames")) or 0.0
        self._samples.append((now, {
            "reanchors": _num(sample.get("reanchors")),
            "fps": _num(sample.get("fps")),
            "hub_drops": hub_drops,
            "tvs": tvs,
        }))
        while self._samples and now - self._samples[0][0] > self.window_s:
            self._samples.popleft()

    @staticmethod
    def _delta(first: float | None, last: float | None) -> float:
        if first is None or last is None:
            return 0.0
        d = last - first
        return d if d >= 0 else last          # a counter that restarted (reconnect, new engine)

    def blob(self) -> dict[str, Any] | None:
        if len(self._samples) < 2:
            return None
        (t0, a), (t1, b) = self._samples[0], self._samples[-1]
        span = max(1e-6, t1 - t0)
        per_min = 60.0 / span
        fps_values = [s["fps"] for _, s in self._samples if s["fps"] is not None]
        tvs = []
        for viewer, last in b["tvs"].items():
            first = None
            for _, s in self._samples:      # the oldest sample that already knew this TV
                if viewer in s["tvs"]:
                    first = s["tvs"][viewer]
                    break
            first = first or last
            row = {
                "viewer": viewer[:8],
                "late_drops_per_min": round(self._delta(first["dropped_late"], last["dropped_late"]) * per_min, 1),
            }
            if last["present_n"] is not None:
                n = self._delta(first["present_n"], last["present_n"])
                uneven = self._delta(first["present_uneven"], last["present_uneven"])
                row["uneven_per_min"] = round(uneven * per_min, 1)
                row["even_pct"] = round(100.0 * (1 - uneven / n), 2) if n > 0 else None
            for key in ("display_hz", "jitter_ms_p95", "buffer_ms", "clock_steps", "mode_switched", "per_frame"):
                if last.get(key) is not None:
                    row[key] = last[key]
            tvs.append(row)
        out = {
            "window_s": round(span),
            "engine_reanchors_per_min": round(self._delta(a["reanchors"], b["reanchors"]) * per_min, 1),
            "engine_fps_min": round(min(fps_values), 2) if fps_values else None,
            "hub_drops_per_min": round(self._delta(a["hub_drops"], b["hub_drops"]) * per_min, 1),
            "tvs": tvs,
        }
        out["verdict"] = self.verdict(out)
        return out

    @staticmethod
    def verdict(blob: dict[str, Any]) -> str:
        """smooth / slight judder / stutters. Visible events per minute decide it."""
        events = (blob.get("engine_reanchors_per_min") or 0.0) + (blob.get("hub_drops_per_min") or 0.0)
        worst_tv = 0.0
        for tv in blob.get("tvs") or []:
            worst_tv = max(worst_tv, (tv.get("uneven_per_min") or 0.0) + (tv.get("late_drops_per_min") or 0.0))
        total = events + worst_tv
        if total < 1.0:
            return "smooth"
        if total < 10.0:
            return "slight judder"
        return "stutters"

    def text(self) -> str | None:
        blob = self.blob()
        if not blob or (blob.get("window_s") or 0) < 20:
            return None
        return blob["verdict"]
