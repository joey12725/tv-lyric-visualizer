"""Per-room stream ladder, pixel budget and link health.

Pure logic: no sockets, no asyncio. The hub feeds one sample a second and asks
for a rung. Bitrates are VBR caps (the encoder sets ``-b:v`` equal to
``-maxrate``), so a calm picture uses less than the number on the rung.
Device decoder verdicts are the exception: they persist in
``cache/device_rules.json``.

A rung list is highest first. Index 0 is the best picture the room may use.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable

# Nominal pictures. tv_rungs in the hub config replaces a bitrate by name.
_HEVC: tuple[tuple[str, int, int, int], ...] = (
    ("2160p-hevc", 3840, 2160, 25000),
    ("1440p-hevc", 2560, 1440, 16000),
    ("1080p-hevc", 1920, 1080, 9000),
    ("720p-hevc", 1280, 720, 4000),
)
_H264: tuple[tuple[str, int, int, int], ...] = (
    ("1080p-h264", 1920, 1080, 10000),
    ("720p-h264", 1280, 720, 5000),
)
_MIME = {"hevc": "video/hevc", "h264": "video/avc"}

# Long enough to cover two TV stats reports (every 5 s): the frames a switch itself drops land in one.
IGNORE_S = 12.0
STEP_GAP_S = 6.0
# A rung change freezes the TV picture for a moment (measured on the living room TV 2026-11-30:
# 41-278 ms in the client, 250-320 ms gaps on the glass), so a room climbs back only after three
# quiet minutes, not one: fewer climbs that a passing load would undo (stutter lead).
UP_AFTER_S = 180.0
UP_AFTER_MAX_S = 1800.0
CLIMB_FAIL_S = 30.0
QUEUE_TROUBLE_S = 0.5
QUEUE_HOLD_S = 2.0
GPU_FPS = 28.5
GPU_BUDGET = 0.85
GPU_RECOVER_S = 120.0
GPU_RECOVER_STEP = 1.25
# A TV that drops 2 % of its frames late shows a hitch every 1.7 s: that is stutter, so two
# reports in a row at that rate step the room down (it was 10 frames and 5 %, which let the bedroom
# Fire TV's 2160p texture path drop ~2.4 % for good; stutter lead). The client's own present-cadence
# counts (stats.present, uneven intervals on the glass) are judged the same way.
TV_DROP_FRAMES = 4
TV_DROP_FRACTION = 0.02
# One TV report over this fraction is trouble by itself; a milder one needs the next report too.
TV_DROP_SEVERE = 0.25
# A lone stall makes every engine on the GPU re-anchor in the same second (another program on
# the GPU, a preset compile). Only a second stall within this window counts as GPU trouble.
STALL_REPEAT_S = 60.0
# Late frames on the TV and hub drops in the seconds after a stall are the stall's, not the link's.
STALL_SHADOW_S = 8.0
HEVC_RESETS = 2
HEVC_RESET_WINDOW_S = 30.0
# Megapixels of TV-room video this desktop encodes at once (RTX 3080, one NVENC; the always-on
# preview is not counted). Measured on that card: 2160p+1080p,
# 2160p+1080p+1080p (12.4), 2160p+1440p (12.0) and 3x1440p held 30 fps; 2160p+1440p+1440p (15.7)
# fell behind; 2x2160p (16.6) held for 45 s with the encoder pinned at 100 %, too close to the edge.
DEFAULT_BUDGET_MP = 12.5


@dataclass(frozen=True)
class Rung:
    name: str
    codec: str  # "hevc" or "h264"
    width: int
    height: int
    bitrate_k: int
    fps: int = 30          # a 60 fps room's rungs (rooms.json "fps": 60) count double in the budget

    @property
    def pixels(self) -> int:
        """Encoder load in 30 fps-equivalent pixels: NVENC cost scales with pixels per second."""
        return self.width * self.height * max(1, int(self.fps or 30)) // 30


@dataclass
class Offer:
    """One active TV room handed to :func:`allocate`."""

    room: str
    ladder: list[Rung]
    health_cap: int = 0
    started_at: float = 0.0


class Allocation(dict):
    """``room -> Rung``, plus ``reasons`` (one short line per room)."""

    def __init__(self, choices: dict[str, Rung], reasons: dict[str, str]) -> None:
        super().__init__(choices)
        self.reasons = reasons


def _override(name: str, bitrate_k: int, tv_rungs: dict[str, Any] | None) -> int:
    if not isinstance(tv_rungs, dict) or name not in tv_rungs:
        return bitrate_k
    try:
        rate = int(tv_rungs[name])
    except (TypeError, ValueError):
        return bitrate_k
    return rate if rate > 0 else bitrate_k


def _clamp(bitrate_k: int, max_bitrate_k: int | None) -> int:
    if max_bitrate_k is None:
        return bitrate_k
    try:
        cap = int(max_bitrate_k)
    except (TypeError, ValueError):
        return bitrate_k
    if cap <= 0:
        return bitrate_k
    return min(bitrate_k, cap)


def _build(table: tuple[tuple[str, int, int, int], ...], tv_rungs: dict[str, Any] | None,
           max_bitrate_k: int | None) -> list[Rung]:
    out: list[Rung] = []
    for name, width, height, bitrate_k in table:
        rate = _clamp(_override(name, bitrate_k, tv_rungs), max_bitrate_k)
        out.append(Rung(name, "hevc" if name.endswith("hevc") else "h264", width, height, rate))
    return out


def _cfg(room_cfg: Any, key: str, default: Any) -> Any:
    if room_cfg is None:
        return default
    if isinstance(room_cfg, dict):
        return room_cfg[key] if key in room_cfg and room_cfg[key] is not None else default
    value = getattr(room_cfg, key, default)
    return default if value is None else value


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = int(value)
    return number if number > 0 else None


def panel_height(caps: Any) -> int:
    """Physical panel height, else the tallest reported mode, else 1080."""
    display = caps.get("display") if isinstance(caps, dict) else None
    if not isinstance(display, dict):
        return 1080
    height = _positive_int(display.get("height"))
    if height is not None:
        return height
    tallest = 0
    modes = display.get("modes")
    if isinstance(modes, (list, tuple)):
        for mode in modes:
            if isinstance(mode, (list, tuple)) and len(mode) >= 2:
                side = _positive_int(mode[1])
                if side is not None:
                    tallest = max(tallest, side)
    return tallest or 1080


def _has_caps(caps: Any) -> bool:
    if not isinstance(caps, dict):
        return False
    decoders = caps.get("decoders")
    display = caps.get("display")
    return (isinstance(decoders, (list, tuple)) and len(decoders) > 0) or isinstance(display, dict)


def _hw_preferred(decoders: list[Any]) -> list[dict[str, Any]]:
    rows = [d for d in decoders if isinstance(d, dict)]
    if any(d.get("hw") is True for d in rows):
        return [d for d in rows if d.get("hw") is True]
    return rows


def _covers(dec: dict[str, Any], rung: Rung) -> bool:
    mime = str(dec.get("mime") or "").strip().lower()
    if mime != _MIME[rung.codec]:
        return False
    width = _positive_int(dec.get("max_width"))
    height = _positive_int(dec.get("max_height"))
    if width is None or height is None:
        return False
    if max(rung.width, rung.height) > max(width, height):
        return False
    if min(rung.width, rung.height) > min(width, height):
        return False
    if "max_fps" in dec and dec.get("max_fps") is not None:
        try:
            if float(dec["max_fps"]) < 30:
                return False
        except (TypeError, ValueError):
            pass
    if rung.codec == "hevc" and dec.get("profiles") is not None:
        profiles = dec.get("profiles")
        if not isinstance(profiles, (list, tuple)):
            return False
        if not any(str(item).strip().lower() == "main" for item in profiles):
            return False
    return True


def _eligible(ladder: list[Rung], decoders: list[dict[str, Any]], limit: int) -> list[Rung]:
    kept = [rung for rung in ladder if rung.height <= limit and any(_covers(dec, rung) for dec in decoders)]
    return kept


def ceiling(caps: Any, room_cfg: Any = None, *, hevc_failed: bool = False,
            tv_rungs: dict[str, Any] | None = None) -> list[Rung]:
    """Eligible ladder, highest first.

    No caps (a v1 client or a browser) is the H.264 ladder stopped at 1080.
    ``hevc_failed`` forces that same H.264 ladder. ``codec`` of ``hevc`` or
    ``h264`` forces that ladder when the client can decode it.
    """
    max_height = _positive_int(_cfg(room_cfg, "max_height", 2160)) or 2160
    max_bitrate = _cfg(room_cfg, "max_bitrate_k", None)
    codec = str(_cfg(room_cfg, "codec", "auto") or "auto").strip().lower()
    if codec not in ("auto", "hevc", "h264"):
        codec = "auto"
    hevc = _build(_HEVC, tv_rungs, max_bitrate)
    h264 = _build(_H264, tv_rungs, max_bitrate)

    def h264_capped(limit: int) -> list[Rung]:
        kept = [rung for rung in h264 if rung.height <= limit]
        return kept or [h264[-1]]

    if not _has_caps(caps):
        # A v1 client or a browser: H.264, and nothing above 1080.
        return h264_capped(min(1080, max_height))
    if hevc_failed:
        # This viewer already failed HEVC. Stay on H.264 within the panel.
        return h264_capped(min(max_height, panel_height(caps)))

    assert isinstance(caps, dict)
    decoders = _hw_preferred(list(caps.get("decoders") or []))
    limit = min(panel_height(caps), max_height)
    hevc_ok = _eligible(hevc, decoders, limit)
    h264_ok = _eligible(h264, decoders, limit)
    if codec == "h264" or not hevc_ok:
        return h264_ok or h264_capped(min(limit, 1080))
    if codec == "hevc":
        return hevc_ok
    return hevc_ok


def decodable(caps: Any, *, tv_rungs: dict[str, Any] | None = None) -> list[Rung]:
    """Every rung this client's decoders can take, ignoring panel, room limits and load.

    Only for a forced test pin (measuring a TV at a rung the policy would not pick for it).
    """
    hevc = _build(_HEVC, tv_rungs, None)
    h264 = _build(_H264, tv_rungs, None)
    if not _has_caps(caps):
        return [rung for rung in h264 if rung.height <= 1080]
    assert isinstance(caps, dict)
    decoders = _hw_preferred(list(caps.get("decoders") or []))
    return _eligible(hevc, decoders, 2160) + _eligible(h264, decoders, 2160)


def common_ladder(ladders: Iterable[list[Rung]]) -> list[Rung]:
    """Rungs every viewer can take, in ladder order. Empty input is not used."""
    rows = [list(ladder) for ladder in ladders if ladder]
    if not rows:
        return _build(_H264, None, None)
    order = [name for name, *_rest in _HEVC + _H264]
    shared: set[str] = set.intersection(*({rung.name for rung in ladder} for ladder in rows))
    by_name: dict[str, Rung] = {}
    for ladder in rows:
        for rung in ladder:
            by_name.setdefault(rung.name, rung)
    kept = [by_name[name] for name in order if name in shared]
    if kept:
        return kept
    # No name in common (HEVC against H.264): the more limited ladder.
    return min(rows, key=len)


def _mbit(bitrate_k: int) -> str:
    return f"{bitrate_k / 1000:g}"


def allocate(rooms: Iterable[Any], budget_mp: float = DEFAULT_BUDGET_MP) -> Allocation:
    """Highest rung each room can have without the pixel sum passing the budget.

    Each room starts at its health cap (an index; 0 is best). While the sum is
    over the budget, the room with the most pixels steps down one rung. A tie
    goes to the room that started most recently. Stops when the sum fits or
    every room is on its lowest rung.
    """
    offers = [_offer(item) for item in rooms if _offer(item).ladder]
    reasons: dict[str, str] = {}
    if not offers:
        return Allocation({}, reasons)
    try:
        budget_px = float(budget_mp) * 1_000_000
    except (TypeError, ValueError):
        budget_px = DEFAULT_BUDGET_MP * 1_000_000
    if budget_px <= 0:
        budget_px = DEFAULT_BUDGET_MP * 1_000_000
    index = {}
    for offer in offers:
        last = len(offer.ladder) - 1
        index[offer.room] = min(last, max(0, int(offer.health_cap)))
    start = dict(index)
    guard = 0
    while guard < 64:
        guard += 1
        total = sum(offer.ladder[index[offer.room]].pixels for offer in offers)
        if total <= budget_px:
            break
        movable = [offer for offer in offers if index[offer.room] < len(offer.ladder) - 1]
        if not movable:
            break
        victim = max(movable, key=lambda offer: (
            offer.ladder[index[offer.room]].pixels, offer.started_at,
        ))
        index[victim.room] += 1
    n = len(offers)
    choices: dict[str, Rung] = {}
    pushed = any(index[offer.room] > start[offer.room] for offer in offers)
    for offer in offers:
        rung = offer.ladder[index[offer.room]]
        choices[offer.room] = rung
        if index[offer.room] > start[offer.room]:
            reasons[offer.room] = "engine fell behind" if n == 1 else f"{n} rooms share the GPU"
        elif pushed and n > 1 and index[offer.room] > 0:
            reasons[offer.room] = f"{n} rooms share the GPU"
        elif index[offer.room] == 0 and n == 1:
            reasons[offer.room] = "one room: best for this TV"
        elif index[offer.room] == 0:
            reasons[offer.room] = f"{n} rooms: best that fits"
        else:
            reasons[offer.room] = f"{n} rooms share the GPU" if n > 1 else "engine fell behind"
    return Allocation(choices, reasons)


def _offer(item: Any) -> Offer:
    if isinstance(item, Offer):
        return item
    if isinstance(item, dict):
        return Offer(
            str(item["room"]), list(item["ladder"]),
            int(item.get("health_cap") or 0), float(item.get("started_at") or 0),
        )
    return Offer(
        str(item.room), list(item.ladder),
        int(getattr(item, "health_cap", 0) or 0), float(getattr(item, "started_at", 0) or 0),
    )


@dataclass
class _Client:
    dropped_frames: int | None = None
    media_queued: float | None = None
    not_draining: bool = False


@dataclass
class Sample:
    """One second of inputs for one room. Cumulative counters stay cumulative."""

    fps: float | None = None
    reanchors: int | None = None
    late_ms_max: float | None = None
    clients: list[_Client] = field(default_factory=list)
    tvs: list[tuple[str, dict[str, Any]]] = field(default_factory=list)


def _as_sample(sample: Any) -> Sample:
    if isinstance(sample, Sample):
        return sample
    if isinstance(sample, dict):
        clients = []
        for row in sample.get("clients") or []:
            if isinstance(row, _Client):
                clients.append(row)
            elif isinstance(row, dict):
                clients.append(_Client(
                    dropped_frames=_opt_int(row.get("dropped_frames")),
                    media_queued=_opt_float(row.get("media_queued")),
                    not_draining=bool(row.get("not_draining")),
                ))
        tvs = []
        for item in sample.get("tvs") or []:
            if isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], dict):
                tvs.append((str(item[0]), item[1]))
        return Sample(
            fps=_opt_float(sample.get("fps")),
            reanchors=_opt_int(sample.get("reanchors")),
            late_ms_max=_opt_float(sample.get("late_ms_max")),
            clients=clients, tvs=tvs,
        )
    return Sample()


def _opt_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _opt_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:
        return None
    return number


@dataclass
class _Room:
    room: str
    ladder: list[Rung]
    started_at: float
    cap: int = 0
    up_after: float = UP_AFTER_S
    trouble_last: str | None = None
    clear_since: float | None = None
    ignore_until: float = 0.0
    last_down_at: float = -1e9
    climbed_at: float | None = None
    applied: int | None = None
    reason: str = ""
    left_k: int | None = None
    failed_climbs: int = 0
    gpu_now: bool = False
    reanchors: int | None = None
    fps: list[float] = field(default_factory=list)
    dropped: int | None = None
    queue_since: float | None = None
    tv_shown: dict[str, int] = field(default_factory=dict)
    tv_dropped: dict[str, int] = field(default_factory=dict)
    tv_resets: dict[str, int] = field(default_factory=dict)
    reset_marks: dict[str, list[tuple[float, int]]] = field(default_factory=dict)
    tv_streak: dict[str, int] = field(default_factory=dict)
    seen: bool = False
    hevc_gave_up: bool = False   # a TV of this room reported HEVC decoder failures


class Health:
    """Link and GPU health for every active TV room. Time is passed in.

    GPU trouble is not a room's fault: it shrinks the shared pixel budget to
    85% of whatever is allocated right then. The budget climbs back, a quarter
    at a time, after two quiet minutes. Network or TV trouble lowers that
    room's health cap by one rung, at most once every six seconds, and a climb
    waits ``up_after`` seconds (a minute the first time; doubled, and kept
    doubled, when a climb falls over within 30 s).
    """

    def __init__(self, budget_mp: float = DEFAULT_BUDGET_MP) -> None:
        try:
            configured = float(budget_mp)
        except (TypeError, ValueError):
            configured = DEFAULT_BUDGET_MP
        if configured <= 0:
            configured = DEFAULT_BUDGET_MP
        self.configured_budget_mp = configured
        self.budget_mp = configured
        self.rooms: dict[str, _Room] = {}
        self.hevc_failed: set[str] = set()
        self._gpu = False
        self._gpu_clear_at: float | None = None
        self._allocated_px = 0
        self._stalls: list[float] = []      # one entry per stall event (all engines, deduplicated)

    def ensure(self, room: str, ladder: list[Rung], started_at: float) -> bool:
        """Register the room or replace its ladder. True when the room is new."""
        current = self.rooms.get(room)
        if current is None:
            self.rooms[room] = _Room(room=room, ladder=list(ladder), started_at=started_at)
            return True
        names = [rung.name for rung in current.ladder]
        new_names = [rung.name for rung in ladder]
        current.ladder = list(ladder)
        current.started_at = started_at
        if names != new_names:
            # A different ladder (HEVC gave up, a viewer left). The old index
            # points at a different picture, so start from the top of the new one.
            current.cap = 0
            current.applied = None
            current.climbed_at = None
            current.clear_since = None
        current.cap = min(current.cap, max(0, len(current.ladder) - 1))
        return False

    def drop(self, room: str) -> None:
        self.rooms.pop(room, None)

    def note_switch(self, room: str, now: float) -> None:
        """A rung change or an engine start. The next six seconds are noise."""
        room_state = self.rooms.get(room)
        if room_state is None:
            return
        room_state.ignore_until = now + IGNORE_S
        room_state.fps.clear()
        room_state.queue_since = None

    def note_failed_climb(self, room: str, now: float) -> None:
        """The handover we started upward never landed."""
        room_state = self.rooms.get(room)
        if room_state is None:
            return
        room_state.up_after = min(UP_AFTER_MAX_S, room_state.up_after * 2)
        if room_state.cap + 1 < len(room_state.ladder):
            room_state.cap += 1
        room_state.climbed_at = None
        room_state.clear_since = None
        room_state.applied = None
        room_state.failed_climbs += 1
        room_state.trouble_last = "handover"
        room_state.ignore_until = now + IGNORE_S

    def room_state(self, room: str) -> dict[str, Any]:
        room_state = self.rooms.get(room)
        if room_state is None:
            return {"cap": 0, "up_after": UP_AFTER_S, "trouble_last": None}
        return {
            "cap": room_state.cap,
            "up_after": room_state.up_after,
            "trouble_last": room_state.trouble_last,
        }

    def feed(self, room: str, now: float, sample: Any) -> str | None:
        """Fold one second of stats. Returns the trouble kind, or None."""
        room_state = self.rooms.get(room)
        if room_state is None or not room_state.ladder:
            return None
        sample = _as_sample(sample)
        if now < room_state.ignore_until:
            self._baseline(room_state, sample)
            return None
        gpu = self._gpu_sample(room_state, sample, now)
        room_state.gpu_now = gpu
        kind = self._room_trouble(room_state, now, sample)
        if kind is not None and self._stalls and now - self._stalls[-1] <= STALL_SHADOW_S:
            kind = None   # the frames a stall made late are not the link's or the TV's fault
        if gpu and kind is None:
            # Not this room's fault, but it is not a quiet stretch either.
            room_state.clear_since = None
            room_state.trouble_last = room_state.trouble_last or "gpu"
            return "gpu"
        if kind is None:
            if room_state.clear_since is None:
                room_state.clear_since = now
            return None
        self._step_down(room_state, now, kind)
        return kind

    def finish(self, now: float) -> None:
        """Apply the shared GPU budget once every room has been fed."""
        gpu = any(room_state.gpu_now for room_state in self.rooms.values())
        try:
            if gpu:
                self._gpu_clear_at = None
                if not self._gpu:
                    self._gpu = True
                    base = self._allocated_px
                    if base <= 0:
                        base = sum(
                            room_state.ladder[min(room_state.cap, len(room_state.ladder) - 1)].pixels
                            for room_state in self.rooms.values() if room_state.ladder
                        )
                    self.budget_mp = min(self.budget_mp, (base * GPU_BUDGET) / 1_000_000)
                for room_state in self.rooms.values():
                    room_state.clear_since = None
                return
            if self._gpu:
                self._gpu = False
                self._gpu_clear_at = now
            self._recover(now)
        finally:
            for room_state in self.rooms.values():
                room_state.gpu_now = False

    def decide(self, now: float) -> Allocation:
        """Step a quiet room up, then share the pixel budget."""
        for room_state in self.rooms.values():
            if not room_state.ladder:
                continue
            if (room_state.clear_since is not None and not self._gpu
                    and now - room_state.clear_since >= room_state.up_after
                    and room_state.cap > 0 and now >= room_state.ignore_until):
                room_state.cap -= 1
                room_state.clear_since = now
        offers = [
            Offer(room_state.room, room_state.ladder, room_state.cap, room_state.started_at)
            for room_state in self.rooms.values() if room_state.ladder
        ]
        plan = allocate(offers, self.budget_mp)
        for room, rung in plan.items():
            room_state = self.rooms[room]
            chosen = room_state.ladder.index(rung) if rung in room_state.ladder else 0
            # Match by name in case bitrate clamping made a new Rung object.
            if rung not in room_state.ladder:
                for i, item in enumerate(room_state.ladder):
                    if item.name == rung.name:
                        chosen = i
                        break
            previous = room_state.applied
            if previous is not None and chosen < previous:
                room_state.climbed_at = now
            elif previous is not None and chosen > previous:
                room_state.climbed_at = None
            room_state.applied = chosen
            reason = self._reason(room_state, plan.reasons.get(room, ""), chosen, len(offers))
            room_state.reason = reason
            plan.reasons[room] = reason
        self._allocated_px = sum(rung.pixels for rung in plan.values())
        return plan

    def _reason(self, room_state: _Room, budget_reason: str, chosen: int, n: int) -> str:
        if room_state.hevc_gave_up and room_state.ladder and room_state.ladder[0].codec == "h264":
            return "HEVC decoder failed; using H.264"
        if room_state.cap > 0 and chosen == room_state.cap:
            if room_state.trouble_last == "tv":
                return "TV dropped frames"
            if room_state.trouble_last == "network" and room_state.left_k:
                return f"link could not carry {_mbit(room_state.left_k)} Mbit/s"
        if chosen > room_state.cap or (chosen > 0 and "share the GPU" in budget_reason):
            return budget_reason
        if chosen == 0 and n == 1:
            return "one room: best for this TV"
        if chosen == 0:
            return f"{n} rooms: best that fits"
        return budget_reason or room_state.reason

    def _step_down(self, room_state: _Room, now: float, kind: str) -> None:
        if room_state.climbed_at is not None and now - room_state.climbed_at <= CLIMB_FAIL_S:
            room_state.up_after = min(UP_AFTER_MAX_S, room_state.up_after * 2)
            room_state.failed_climbs += 1
            room_state.climbed_at = None
        room_state.clear_since = None
        room_state.trouble_last = kind
        if now - room_state.last_down_at < STEP_GAP_S:
            return
        if room_state.cap + 1 >= len(room_state.ladder):
            room_state.last_down_at = now
            return
        room_state.left_k = room_state.ladder[room_state.cap].bitrate_k
        room_state.cap += 1
        room_state.last_down_at = now

    def _baseline(self, room_state: _Room, sample: Sample) -> None:
        if sample.reanchors is not None:
            room_state.reanchors = sample.reanchors
        dropped = _sum_dropped(sample)
        if dropped is not None:
            room_state.dropped = dropped
        for viewer, stats in sample.tvs:
            shown = _opt_int(stats.get("shown"))
            late = _opt_int(stats.get("dropped_late"))
            resets = _opt_int(stats.get("resets"))
            if shown is not None:
                room_state.tv_shown[viewer] = shown
            if late is not None:
                room_state.tv_dropped[viewer] = late
            if resets is not None:
                room_state.tv_resets[viewer] = resets
        room_state.seen = True

    def _gpu_sample(self, room_state: _Room, sample: Sample, now: float = 0.0) -> bool:
        trouble = False
        if sample.reanchors is not None:
            if room_state.reanchors is not None and sample.reanchors > room_state.reanchors:
                if self._note_stall(now):
                    trouble = True
            room_state.reanchors = sample.reanchors
        if sample.fps is not None:
            room_state.fps.append(sample.fps)
            if len(room_state.fps) > 5:
                room_state.fps.pop(0)
            want = int(getattr(room_state.ladder[0], "fps", 30) or 30) if room_state.ladder else 30
            lows = sum(1 for fps in room_state.fps if fps < GPU_FPS * want / 30.0)
            if lows >= 2:
                trouble = True
        return trouble

    def _note_stall(self, now: float) -> bool:
        """Record a re-anchor. True when it repeats an earlier stall within STALL_REPEAT_S."""
        if self._stalls and now - self._stalls[-1] < 2.0:
            # the same stall, seen by another engine (or reported a second later)
            return len(self._stalls) >= 2 and now - self._stalls[-2] <= STALL_REPEAT_S
        self._stalls = [t for t in self._stalls if now - t <= STALL_REPEAT_S]
        self._stalls.append(now)
        return len(self._stalls) >= 2

    def _room_trouble(self, room_state: _Room, now: float, sample: Sample) -> str | None:
        kind: str | None = None
        dropped = _sum_dropped(sample)
        if dropped is not None:
            if room_state.dropped is not None and dropped > room_state.dropped:
                kind = "network"
            room_state.dropped = dropped
        high = any((c.media_queued or 0) >= QUEUE_TROUBLE_S for c in sample.clients)
        if high:
            if room_state.queue_since is None:
                room_state.queue_since = now
            elif now - room_state.queue_since >= QUEUE_HOLD_S:
                kind = "network"
        else:
            room_state.queue_since = None
        if any(c.not_draining for c in sample.clients):
            kind = "network"
        if self._tv_trouble(room_state, now, sample):
            kind = "tv"
        return kind

    def _tv_trouble(self, room_state: _Room, now: float, sample: Sample) -> bool:
        trouble = False
        rung = None
        if room_state.applied is not None and room_state.ladder:
            rung = room_state.ladder[min(room_state.applied, len(room_state.ladder) - 1)]
        for viewer, stats in sample.tvs:
            if stats.get("decoder_failed") is True:
                if rung is not None and rung.codec == "hevc":
                    self.hevc_failed.add(viewer)
                    room_state.hevc_gave_up = True
                trouble = True
            shown = _opt_int(stats.get("shown"))
            late = _opt_int(stats.get("dropped_late"))
            fresh = shown is not None and shown != room_state.tv_shown.get(viewer)
            if fresh and late is not None and viewer in room_state.tv_dropped:
                # one new TV report (every 5 s)
                d_late = late - room_state.tv_dropped[viewer]
                d_shown = shown - room_state.tv_shown.get(viewer, shown)
                interval = d_shown + d_late
                share = d_late / interval if interval > 0 else 0.0
                bad = d_late >= TV_DROP_FRAMES and share > TV_DROP_FRACTION
                present = stats.get("present") if isinstance(stats.get("present"), dict) else None
                if present is not None and not bad:
                    n = _opt_int(present.get("n")) or 0
                    uneven = sum(_opt_int(present.get(k)) or 0 for k in ("short", "long", "hitch"))
                    bad = n >= 60 and uneven >= TV_DROP_FRAMES and uneven / n > TV_DROP_FRACTION
                streak = room_state.tv_streak.get(viewer, 0) + 1 if bad else 0
                room_state.tv_streak[viewer] = streak
                if bad and (streak >= 2 or share > TV_DROP_SEVERE):
                    trouble = True
            if shown is not None:
                room_state.tv_shown[viewer] = shown
            if late is not None:
                room_state.tv_dropped[viewer] = late
            resets = _opt_int(stats.get("resets"))
            if resets is not None:
                prev = room_state.tv_resets.get(viewer)
                if prev is not None and resets > prev:
                    delta = resets - prev
                    trouble = True
                    marks = room_state.reset_marks.setdefault(viewer, [])
                    marks.append((now, delta))
                    room_state.reset_marks[viewer] = [(t, n) for t, n in marks if now - t <= HEVC_RESET_WINDOW_S]
                    if (rung is not None and rung.codec == "hevc"
                            and sum(n for _, n in room_state.reset_marks[viewer]) >= HEVC_RESETS):
                        self.hevc_failed.add(viewer)
                        room_state.hevc_gave_up = True
                room_state.tv_resets[viewer] = resets
        return trouble

    def _recover(self, now: float) -> None:
        if self.budget_mp >= self.configured_budget_mp - 1e-9:
            self.budget_mp = self.configured_budget_mp
            return
        if self._gpu_clear_at is None:
            return
        if now - self._gpu_clear_at < GPU_RECOVER_S:
            return
        self.budget_mp = min(self.configured_budget_mp, self.budget_mp * GPU_RECOVER_STEP)
        self._gpu_clear_at = now


def _sum_dropped(sample: Sample) -> int | None:
    numbers = [c.dropped_frames for c in sample.clients if c.dropped_frames is not None]
    if not numbers:
        return None
    return sum(numbers)


FPS60_BITRATE = 1.4    # a 60 fps rung's bitrate against the same rung at 30 fps


def at_fps(ladder: list[Rung], fps: int) -> list[Rung]:
    """The ladder for a room that runs at ``fps`` (30 leaves it alone)."""
    if int(fps or 30) == 30:
        return list(ladder)
    scale = FPS60_BITRATE if int(fps) >= 60 else 1.0
    return [replace(r, fps=int(fps), bitrate_k=int(round(r.bitrate_k * scale))) for r in ladder]


def stream_line(rung: Rung, reason: str, fps: int = 30) -> str:
    """One stable line for the Home Assistant status sensor."""
    codec = "HEVC" if rung.codec == "hevc" else "H.264"
    return f"{rung.width}x{rung.height} {codec} {_mbit(rung.bitrate_k)} Mbit/s {int(fps)} fps - {reason}"


# --- per-device decoder verdicts ------------------------------------------
#
# A device is (client.model, the decoder it actually used, sdk). A failed
# rung is never offered again. An unknown rung is offered once, and the hub
# must ask for a decode check within the first few seconds. ``now`` is
# ``time.time()`` so the 24 h clock survives a restart.

PROBE_WITHIN_S = 10.0
SAMPLE_EVERY_S = 15.0 * 60.0
REVERIFY_S = 24.0 * 3600.0
PENDING_S = 12.0
PROVISIONAL_AFTER = 2
PROVISIONAL_RECHECK_S = 15.0 * 60.0
_RULES_PATH = Path(__file__).resolve().parents[1] / "cache" / "device_rules.json"

_RUNG_SHAPE: dict[str, tuple[int, int, str]] = {
    "2160p-hevc": (3840, 2160, "hevc"),
    "1440p-hevc": (2560, 1440, "hevc"),
    "1080p-hevc": (1920, 1080, "hevc"),
    "720p-hevc": (1280, 720, "hevc"),
    "1080p-h264": (1920, 1080, "h264"),
    "720p-h264": (1280, 720, "h264"),
}

_CONCLUSIVE_FAIL = {"corrupt", "green blocks", "magenta blocks", "chroma"}
_PASS_REASONS = {"clean"}


@dataclass(frozen=True)
class BuiltinRule:
    """A lab-proven denial. Matched before the store. An empty field matches any."""

    reason: str
    model: str | None = None
    decoder: str | None = None
    sdk: int | None = None
    deny: tuple[str, ...] = ()
    force_codec: str | None = None


# Nothing is listed until a decoder-lab run on a real TV proves it.
BUILTIN_RULES: tuple[BuiltinRule, ...] = ()


@dataclass(frozen=True)
class DecoderRule:
    """Decoder knobs (protocol 3.2 ``config.decoder``) for one kind of TV. Empty fields match any."""

    reason: str
    model: str | None = None
    decoder: str | None = None
    sdk: int | None = None
    codec: str | None = None
    min_height: int = 0
    options: tuple[tuple[str, Any], ...] = ()


# Decoder lab, 2026-11-30, bedroom Fire TV (AFTKMST12, Fire OS 6, OMX.MS.HEVC.Decoder), real engine
# footage at 30 fps (scripts/decoder_lab.py): read back through a SurfaceTexture the
# decoder's 2160p and 1440p HEVC output is clean, also across in-place 2160p<->1440p switches
# (15 checks, 0 bad blocks), with ~57 ms decode and ~29 fps shown. Through the video plane
# (SurfaceView) the same stream takes ~250 ms per frame and drops or late-renders many frames, and
# that path is where the owner saw green lines and flicker. HEVC therefore goes through the GPU
# texture path on this model; the hub can also read that path back for its periodic check.
BUILTIN_DECODER_RULES: tuple[DecoderRule, ...] = (
    DecoderRule(
        reason="lab: video-plane path glitches and runs 250 ms late at 4K; the texture path is clean",
        model="AFTKMST12", sdk=25, codec="hevc", options=(("view", "texture"),),
    ),
)


def decoder_options(device: Any, codec: str, height: int,
                    rules: tuple[DecoderRule, ...] | None = None) -> tuple[dict[str, Any], str | None]:
    """``config.decoder`` knobs for this TV at this stream, and why (None when there are none)."""
    model, decoder, sdk = device_parts(device)
    out: dict[str, Any] = {}
    why: str | None = None
    for rule in (BUILTIN_DECODER_RULES if rules is None else rules):
        if rule.model and rule.model != model:
            continue
        if rule.decoder and rule.decoder != decoder:
            continue
        if rule.sdk is not None and rule.sdk != sdk:
            continue
        if rule.codec and rule.codec != codec:
            continue
        if int(height or 0) < rule.min_height:
            continue
        out.update(dict(rule.options))
        why = why or rule.reason
    return out, why


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _sdk(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def device_parts(device: Any) -> tuple[str, str, int | None]:
    """``(model, decoder, sdk)`` from a hello, a stats blob, or a flat dict."""
    if not isinstance(device, dict):
        return ("unknown", "", None)
    client = device.get("client") if isinstance(device.get("client"), dict) else device
    model = _text(client.get("model") or device.get("model")) or "unknown"
    decoder = _text(device.get("decoder") or client.get("decoder"))
    sdk = _sdk(client.get("sdk") if "sdk" in client else device.get("sdk"))
    return (model, decoder, sdk)


def device_key(device: Any) -> str:
    model, decoder, sdk = device_parts(device)
    return f"{model}|{decoder}|{'-' if sdk is None else sdk}"


def _rung_name(rung: Any) -> str:
    if isinstance(rung, str):
        return rung
    name = getattr(rung, "name", None)
    return str(name if name is not None else rung)


def _rung_shape(rung: Any) -> tuple[int, int, str]:
    if not isinstance(rung, str):
        width = getattr(rung, "width", None)
        height = getattr(rung, "height", None)
        codec = getattr(rung, "codec", None)
        if isinstance(width, int) and isinstance(height, int) and codec in ("hevc", "h264"):
            return width, height, codec
    return _RUNG_SHAPE.get(_rung_name(rung), (0, 0, "h264"))


def _codec_word(codec: str) -> str:
    return "HEVC" if codec == "hevc" else "H.264"


class DeviceRules:
    """Verdicts per device and rung. Writes are atomic (temp file, then replace)."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else _RULES_PATH
        self._lock = threading.Lock()
        self._doc: dict[str, Any] = {"version": 1, "devices": {}}
        self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(raw, dict) and isinstance(raw.get("devices"), dict):
            self._doc = {"version": 1, "devices": raw["devices"]}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self._doc, indent=2, sort_keys=True).encode("utf-8")
        tmp = self.path.with_name(self.path.name + ".tmp")
        with tmp.open("wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.path)

    @property
    def devices(self) -> dict[str, Any]:
        return self._doc["devices"]

    def _device_row(self, device: Any) -> dict[str, Any]:
        key = device_key(device)
        model, decoder, sdk = device_parts(device)
        row = self.devices.get(key)
        if not isinstance(row, dict):
            row = {"model": model, "decoder": decoder, "sdk": sdk, "rungs": {}}
            self.devices[key] = row
        row.setdefault("rungs", {})
        return row

    def rung_entry(self, device: Any, rung: Any) -> dict[str, Any] | None:
        key = device_key(device)
        row = self.devices.get(key)
        if not isinstance(row, dict):
            return None
        entry = (row.get("rungs") or {}).get(_rung_name(rung))
        return entry if isinstance(entry, dict) else None

    def failed_reason(self, device: Any, rung: Any) -> str | None:
        """Why this rung is banned, or None when it may be offered."""
        model, decoder, sdk = device_parts(device)
        names = [_rung_name(rung)]
        keys: list[str]
        if decoder:
            keys = [device_key(device)]
        else:
            keys = [
                key for key, row in self.devices.items()
                if isinstance(row, dict) and row.get("model") == model and row.get("sdk") == sdk
            ]
        seen: set[str] = set()
        for key in keys:
            if key in seen:
                continue
            seen.add(key)
            row = self.devices.get(key)
            if not isinstance(row, dict):
                continue
            entry = (row.get("rungs") or {}).get(names[0])
            if isinstance(entry, dict) and entry.get("status") == "failed":
                return str(entry.get("reason") or "failed")
        return None

    def record(self, device: Any, rung: Any, verdict: dict[str, Any], now: float,
               check_kind: str | None = None) -> dict[str, Any]:
        with self._lock:
            row = self._device_row(device)
            name = _rung_name(rung)
            entry = row["rungs"].get(name)
            if not isinstance(entry, dict):
                entry = {
                    "status": "unknown", "reason": "", "count": 0,
                    "verified_at": None, "last_at": None, "last_sample_at": None,
                    "inconclusive": 0, "psnr": None, "bad_blocks": 0, "pending_at": None,
                }
            previous = str(entry.get("status") or "unknown")
            kind = _verdict_kind(verdict)
            entry["last_at"] = float(now)
            entry["pending_at"] = None
            entry["psnr"] = verdict.get("psnr") if isinstance(verdict, dict) else None
            entry["bad_blocks"] = int((verdict or {}).get("bad_blocks") or 0) if isinstance(verdict, dict) else 0
            if kind == "pass":
                entry["status"] = "verified_ok"
                entry["reason"] = "clean"
                entry["last_sample_at"] = float(now)
                entry["inconclusive"] = 0
                # A 15-minute sample must not push the 24 h re-check out forever.
                if check_kind != "sample" or entry.get("verified_at") is None:
                    entry["verified_at"] = float(now)
            elif kind == "fail":
                entry["status"] = "failed"
                entry["reason"] = str((verdict or {}).get("reason") or "corrupt")
                entry["count"] = int(entry.get("count") or 0) + 1
                entry["inconclusive"] = 0
            elif previous == "verified_ok":
                # A timing miss does not un-verify a rung that already decoded cleanly.
                entry["inconclusive"] = int(entry.get("inconclusive") or 0) + 1
            elif previous == "failed":
                entry["inconclusive"] = int(entry.get("inconclusive") or 0) + 1
            else:
                entry["inconclusive"] = int(entry.get("inconclusive") or 0) + 1
                entry["reason"] = str((verdict or {}).get("reason") or "inconclusive")
                if entry["inconclusive"] >= PROVISIONAL_AFTER:
                    entry["status"] = "provisional"
                else:
                    entry["status"] = "unknown"
            # A TV whose read-back keeps coming back blank or empty cannot take part in the
            # check (its capture path does not work); stop detouring its picture for nothing.
            reason = str((verdict or {}).get("reason") or "") if isinstance(verdict, dict) else ""
            if reason in CAPTURE_FAILURES:
                row["capture_failures"] = int(row.get("capture_failures") or 0) + 1
            elif kind in ("pass", "fail"):
                row["capture_failures"] = 0
            row["rungs"][name] = entry
            self._save()
            return dict(entry)

    def capture_unusable(self, device: Any) -> bool:
        with self._lock:
            row = self._device_row(device)
            return int(row.get("capture_failures") or 0) >= CAPTURE_GIVE_UP

    def mark_pending(self, device: Any, rung: Any, now: float) -> None:
        with self._lock:
            row = self._device_row(device)
            name = _rung_name(rung)
            entry = row["rungs"].get(name)
            if not isinstance(entry, dict):
                entry = {
                    "status": "unknown", "reason": "", "count": 0,
                    "verified_at": None, "last_at": None, "last_sample_at": None,
                    "inconclusive": 0, "psnr": None, "bad_blocks": 0, "pending_at": None,
                }
            entry["pending_at"] = float(now)
            row["rungs"][name] = entry
            self._save()


_default_rules: DeviceRules | None = None
_default_lock = threading.Lock()


def device_rules(path: Path | None = None) -> DeviceRules:
    """The process-wide store, or a private one when ``path`` is set."""
    if path is not None:
        return DeviceRules(path)
    global _default_rules
    with _default_lock:
        if _default_rules is None:
            _default_rules = DeviceRules(_RULES_PATH)
        return _default_rules


def _store(store: DeviceRules | None) -> DeviceRules:
    return store if store is not None else device_rules()


def _verdict_kind(verdict: Any) -> str:
    """``pass``, ``fail``, or ``inconclusive``."""
    if not isinstance(verdict, dict):
        return "inconclusive"
    reason = str(verdict.get("reason") or "")
    if "conclusive" in verdict and verdict.get("ok") is True and verdict.get("conclusive"):
        return "pass"
    if verdict.get("conclusive") is True and verdict.get("ok") is False:
        return "fail"
    if verdict.get("conclusive") is False:
        return "inconclusive"
    if verdict.get("ok") is True or reason in _PASS_REASONS:
        return "pass"
    if reason in _CONCLUSIVE_FAIL:
        return "fail"
    return "inconclusive"


def _builtin_reason(device: Any, rung: Any, rules: tuple[BuiltinRule, ...]) -> str | None:
    model, decoder, sdk = device_parts(device)
    _width, _height, codec = _rung_shape(rung)
    name = _rung_name(rung)
    for rule in rules:
        if rule.model is not None and rule.model != model:
            continue
        if rule.sdk is not None and rule.sdk != sdk:
            continue
        if rule.decoder is not None and decoder and rule.decoder != decoder:
            continue
        if rule.force_codec and codec != rule.force_codec:
            return rule.reason
        if name in rule.deny:
            return rule.reason
    return None


def _pending(entry: dict[str, Any] | None, now: float) -> bool:
    if not isinstance(entry, dict):
        return False
    pending = entry.get("pending_at")
    if not isinstance(pending, (int, float)):
        return False
    return float(now) - float(pending) < PENDING_S


def _spec(kind: str) -> dict[str, Any]:
    full = kind in ("probe", "recheck")
    return {
        "kind": kind,
        "count": 3 if full else 1,
        "spacing_ms": 700,
        "width": 960,
        "height": 540,
        "hold_ms": 3000 if full else 1000,
        "within_s": PROBE_WITHIN_S,
    }


def ladder_filter(device: Any, ladder: list[Rung], *,
                  store: DeviceRules | None = None,
                  builtin: tuple[BuiltinRule, ...] | None = None) -> list[Rung]:
    """Drop rungs this device renders wrongly. Unknown rungs stay, to be probed.

    Built-in rules apply first. A stored ``failed`` verdict removes the rung.
    When ``device`` has no decoder name yet, a failure recorded for any decoder
    of this model and sdk removes the rung.
    """
    rules = BUILTIN_RULES if builtin is None else builtin
    kept: list[Rung] = []
    book = _store(store)
    for rung in ladder:
        if _builtin_reason(device, rung, rules):
            continue
        if book.failed_reason(device, rung):
            continue
        kept.append(rung)
    return kept


def needs_check(device: Any, rung: Any, now: float, *, playing: bool = True,
                store: DeviceRules | None = None) -> dict[str, Any] | None:
    """What the hub should ask the TV, or None.

    Unknown: a probe (3 frames) immediately, which the hub should send within
    ``PROBE_WITHIN_S`` of starting the rung. Verified: a one-frame sample every
    15 minutes while playing, and a full re-check at most once per 24 h.
    Two inconclusive probes become provisional (still offered) and are
    re-checked later. A request already in flight is not repeated for
    ``PENDING_S``.
    """
    book = _store(store)
    if book.capture_unusable(device):
        return None
    entry = book.rung_entry(device, rung)
    if _pending(entry, now):
        return None
    status = str(entry.get("status") or "unknown") if isinstance(entry, dict) else "unknown"
    if status == "failed":
        return None
    if status == "provisional":
        last = float(entry.get("last_at") or 0) if isinstance(entry, dict) else 0.0
        if float(now) - last >= PROVISIONAL_RECHECK_S:
            return _spec("recheck")
        return None
    if status != "verified_ok":
        return _spec("probe")
    verified_at = float(entry.get("verified_at") or 0) if isinstance(entry, dict) else 0.0
    if float(now) - verified_at >= REVERIFY_S:
        return _spec("recheck")
    if not playing:
        return None
    sampled = entry.get("last_sample_at") if isinstance(entry, dict) else None
    if not isinstance(sampled, (int, float)):
        sampled = verified_at
    if float(now) - float(sampled) >= SAMPLE_EVERY_S:
        return _spec("sample")
    return None


def mark_requested(device: Any, rung: Any, now: float, *, store: DeviceRules | None = None) -> None:
    """The hub has sent a decode-check request. Suppress a second one for a few seconds."""
    _store(store).mark_pending(device, rung, now)


CAPTURE_FAILURES = frozenset({"capture_blank", "no_frames", "unsupported"})
CAPTURE_GIVE_UP = 3   # blank or empty read-backs in a row before a TV is no longer asked


def record_check(device: Any, rung: Any, verdict: dict[str, Any], now: float, *,
                 store: DeviceRules | None = None, kind: str | None = None) -> dict[str, Any]:
    """Store one decode-check verdict. Returns the rung's entry.

    ``kind`` is ``"probe"``, ``"sample"`` or ``"recheck"`` (what ``needs_check``
    asked for). A passing sample updates the 15-minute clock only.
    """
    return _store(store).record(device, rung, verdict, now, check_kind=kind)


def _phrase(rung: Any, *, failed: bool) -> str:
    width, height, codec = _rung_shape(rung)
    word = _codec_word(codec)
    if failed:
        return f"{word} {height}p" if height else _rung_name(rung)
    if width and height:
        return f"{width}x{height} {word}"
    return _rung_name(rung)


def _using(fallback: Any) -> str:
    if fallback is None:
        return ""
    _width, height, codec = _rung_shape(fallback)
    if not height:
        return ""
    return f"; using {height}p {_codec_word(codec)}"


def describe(device: Any, rung: Any = None, fallback: Any = None, *,
             store: DeviceRules | None = None) -> str:
    """One sentence for ``/api/state`` and the Home Assistant stream text."""
    book = _store(store)
    if rung is None:
        model, decoder, sdk = device_parts(device)
        rows: list[tuple[str, dict[str, Any]]] = []
        for key, body in book.devices.items():
            if not isinstance(body, dict):
                continue
            if body.get("model") != model or body.get("sdk") != sdk:
                continue
            if decoder and body.get("decoder") not in (decoder, "", None):
                continue
            rungs = body.get("rungs") or {}
            if isinstance(rungs, dict):
                for name, entry in rungs.items():
                    if isinstance(entry, dict):
                        rows.append((str(name), entry))
        failed = [(name, entry) for name, entry in rows if entry.get("status") == "failed"]
        if failed:
            name, entry = failed[0]
            why = entry.get("reason") or "corrupt"
            return f"{_phrase(name, failed=True)} failed the decoder check ({why}){_using(fallback)}"
        verified = [(name, entry) for name, entry in rows if entry.get("status") == "verified_ok"]
        if verified:
            return f"{_phrase(verified[0][0], failed=False)}: verified clean on this TV"
        if any(entry.get("status") == "provisional" for _name, entry in rows):
            return "two inconclusive checks; treating as ok on this TV until a later recheck"
        return "no decoder check yet for this TV"
    entry = book.rung_entry(device, rung)
    # A failure stored under another decoder of this model still describes the ban
    # when this device dict has no decoder name yet.
    failed_reason = None if (isinstance(entry, dict) and entry.get("status")) else book.failed_reason(device, rung)
    status = str(entry.get("status") or "") if isinstance(entry, dict) else ""
    if status == "failed" or (not status and failed_reason):
        why = (entry or {}).get("reason") if isinstance(entry, dict) and status == "failed" else failed_reason
        return f"{_phrase(rung, failed=True)} failed the decoder check ({why or 'corrupt'}){_using(fallback)}"
    if status == "verified_ok":
        return f"{_phrase(rung, failed=False)}: verified clean on this TV"
    if status == "provisional":
        return (
            f"{_phrase(rung, failed=False)}: two inconclusive checks; "
            "treating as ok on this TV until a later recheck"
        )
    return f"{_phrase(rung, failed=False)}: not checked on this TV yet"
