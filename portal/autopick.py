"""What the portal tells the engine's Auto about a song, and what it remembers of Auto's picks.

The engine chooses (``vizengine/auto_select.py``); this side supplies what only the portal
knows, as two fields on the score it sends:

    score["info"]     song facts from ``portal/songinfo.py`` (genres, moods, year, ... no lyrics)
    score["context"]  {"recent": [...], "flash_max": "low|medium|high", "now": ISO time, "room": id}

``recent`` is this room's earlier Auto picks (newest last), from the engine's own reports
(stats ``auto``), so variety holds across a listening session even when an engine restarts.
The room's flash ceiling comes from ``config/rooms.json``: ``{"rooms": {"<room>":
{"auto_flash_max": "medium"}}}`` (default: allow all).
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import json
import logging
from collections import deque
from pathlib import Path
from typing import Any

from vizengine import presets as presets_mod

from . import songinfo

log = logging.getLogger("portal.autopick")

RECENT = 8                 # picks remembered per room (the selector looks at the last 6)
INFO_WAIT = 2.5            # seconds the first score waits for song facts (MA alone is ~0.3 s)
FLASH_LEVELS = ("low", "medium", "high")


def _kind(preset_id: str | None) -> str | None:
    p = presets_mod.PRESETS_BY_ID.get(preset_id or "")
    if p is None:
        return None
    tags = p.get("tags") or {}
    if tags.get("kind") in ("organic", "geometric", "type"):
        return tags["kind"]
    return "geometric" if p.get("geometric") else "organic"


class AutoPick:
    """One per room (portal or hub room session)."""

    def __init__(self, root: Path, room: str | None = None) -> None:
        self.root = Path(root)
        self.room = room
        self.cache_dir = self.root / "cache" / "songinfo"
        self.recent: deque[dict[str, Any]] = deque(maxlen=RECENT)
        self.current: dict[str, Any] | None = None   # {"track_id", "preset", "reason", "refined", "source"}
        self._info: dict[str, asyncio.Task] = {}
        self._rooms_cache: tuple[float, dict[str, Any]] | None = None

    # -- song facts -----------------------------------------------------------------
    def start(self, track: dict[str, Any], ma: Any) -> None:
        """Begin gathering facts for a new track (cached per track; never raises)."""
        tid = str(track.get("id"))
        for key in [k for k in self._info if k != tid]:
            task = self._info.pop(key)
            if not task.done():
                task.cancel()
        if tid in self._info:
            return
        try:
            self._info[tid] = asyncio.get_running_loop().create_task(
                songinfo.gather(track, ma, cache_dir=self.cache_dir))
        except RuntimeError:
            pass

    async def info(self, track: dict[str, Any], wait: float = INFO_WAIT) -> dict[str, Any] | None:
        """The facts for ``track``, waiting at most ``wait`` seconds for them."""
        task = self._info.get(str(track.get("id")))
        if task is None:
            return songinfo.load_cached(track, self.cache_dir)
        if not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=wait)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                return songinfo.load_cached(track, self.cache_dir)
            except Exception:
                return None
        try:
            result = task.result()
        except BaseException:
            return None
        return result if isinstance(result, dict) else None

    def info_now(self, track: dict[str, Any] | None) -> dict[str, Any] | None:
        """The facts if they are already in, without waiting."""
        if not track:
            return None
        task = self._info.get(str(track.get("id")))
        if task is not None and task.done() and not task.cancelled() and task.exception() is None:
            result = task.result()
            return result if isinstance(result, dict) else None
        return None

    # -- context --------------------------------------------------------------------
    def flash_max(self) -> str:
        path = self.root / "config" / "rooms.json"
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return "high"
        if self._rooms_cache is None or self._rooms_cache[0] != mtime:
            try:
                data = json.loads(path.read_text("utf-8"))
            except (OSError, ValueError):
                data = {}
            self._rooms_cache = (mtime, data if isinstance(data, dict) else {})
        rooms = self._rooms_cache[1].get("rooms")
        entry = rooms.get(self.room or "") if isinstance(rooms, dict) else None
        value = entry.get("auto_flash_max") if isinstance(entry, dict) else None
        return value if value in FLASH_LEVELS else "high"

    def context(self, track: dict[str, Any] | None, now: _dt.datetime | None = None) -> dict[str, Any]:
        tid = str((track or {}).get("id"))
        recent = [dict(r) for r in self.recent if r.get("track_id") != tid]
        now = now or _dt.datetime.now()
        return {
            "recent": [{"preset": r["preset"], "album": r.get("album"), "kind": r.get("kind")} for r in recent][-6:],
            "flash_max": self.flash_max(),
            "now": now.isoformat(timespec="minutes"),
            "room": self.room,
        }

    def decorate(self, score: dict[str, Any], track: dict[str, Any], info: dict[str, Any] | None) -> dict[str, Any]:
        """Put ``info`` and ``context`` on a score about to go to the engine (in place)."""
        if info:
            score["info"] = info
        else:
            score.pop("info", None)
        score["context"] = self.context(track)
        return score

    # -- what the engine picked -----------------------------------------------------
    def note_engine(self, stats: dict[str, Any], track: dict[str, Any] | None) -> bool:
        """Record the engine's Auto report (stats ``auto``). True when the pick or reason changed."""
        auto = stats.get("auto") if isinstance(stats, dict) else None
        if not isinstance(auto, dict) or not auto.get("preset") or not track:
            if auto is None and self.current is not None and isinstance(stats, dict) and stats.get("look_mode") == "pinned":
                self.current = None
                return True
            return False
        tid = str(track.get("id"))
        entry = {"track_id": tid, "preset": str(auto["preset"]), "reason": str(auto.get("reason") or ""),
                 "refined": bool(auto.get("refined")), "source": auto.get("source"), "heard": auto.get("heard"),
                 "album": track.get("album"), "kind": _kind(str(auto["preset"]))}
        cur = self.current
        if cur and cur.get("track_id") == tid and all(cur.get(k) == entry[k] for k in ("preset", "reason", "refined", "heard")):
            return False
        self.current = entry
        if self.recent and self.recent[-1].get("track_id") == tid:
            self.recent[-1] = entry           # same song, the pick settled or was refined
        else:
            self.recent.append(entry)
        return True

    def describe(self, track: dict[str, Any] | None) -> dict[str, Any] | None:
        """For /api/state and Home Assistant: the current song's pick, or None."""
        cur = self.current
        if not cur or not track or cur.get("track_id") != str(track.get("id")):
            return None
        p = presets_mod.PRESETS_BY_ID.get(cur["preset"])
        return {"preset": cur["preset"], "name": (p or {}).get("name") or cur["preset"],
                "reason": cur.get("reason") or "", "refined": cur.get("refined", False),
                "source": cur.get("source"), "heard": cur.get("heard")}
