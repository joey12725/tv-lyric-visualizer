"""Runs the render engine as a subprocess and relays its video to browsers.

* stdout: fragmented MP4, split into an init segment and one fragment per frame.
  Extra renditions, when the engine was started with ``--renditions``, use the
  same framing on inherited pipes. The relay keeps each rendition's init
  segment and the fragments since its latest keyframe, so a new viewer starts
  on a keyframe without waiting for the next one.
* stderr: log text, and status JSON on lines starting with "@@ ".
* stdin: JSON control lines.

A viewer that falls behind is not disconnected. Queued non-keyframes are
dropped and the viewer resumes at the next keyframe. The socket is closed
only when a viewer makes no progress at all for many seconds.

If the engine exits it is restarted, viewers are told to reset, and the
``on_start`` callback re-sends the whole control state.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import signal
import sys
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from .mp4 import BoxSplitter, Fragment, FragmentAssembler, Mp4Error

log = logging.getLogger("portal.engine")

ROOT = Path(__file__).resolve().parent.parent
# A viewer may sit about a second behind. Past that, or as soon as the socket
# has stopped draining, non-keyframes are discarded and the next keyframe resumes.
MAX_MEDIA_S = 1.0
HARD_MEDIA_S = 1.5
HARD_BYTES = 3 * 1024 * 1024
STALL_S = 8.0
# Down quickly once a backlog has held; climb one rung only after this much headroom.
ABR_BACKLOG_S = 0.40
ABR_PROBE_S = 8.0
ABR_UP_MARGIN = 1.35
ABR_DOWN_FIT = 0.90
# 1080p preview ladder, matching vizengine.encode.ladder_bitrate (9 / 4 / 1.6 Mbit/s).
DEFAULT_LADDER = "1920x1080@9000,1280x720@4000,854x480@1600"
# Control bytes that may wait for the engine before audio is shed. When a stream starts, Music
# Assistant sends its whole 12 s of look-ahead at once: about 2.8 MB as base64 JSON, written faster
# than the engine reads it. With a 1 MiB limit the tail of that burst was dropped, which left a
# hole of about a second in the audio some five seconds into every freshly started track.
PCM_BACKLOG_LIMIT = 12 * 1024 * 1024

QUALITY_MODES = ("auto", "high", "medium", "low")


@dataclass(frozen=True)
class RenditionSpec:
    width: int
    height: int
    bitrate_k: int


def parse_rendition_spec(text: str) -> list[RenditionSpec]:
    specs: list[RenditionSpec] = []
    for part in str(text).split(","):
        part = part.strip()
        if not part:
            continue
        try:
            size, kbps = part.split("@")
            width, height = size.lower().split("x")
            spec = RenditionSpec(int(width), int(height), int(kbps))
        except (TypeError, ValueError):
            raise ValueError(f"rendition {part!r} is not WxH@KBPS") from None
        if spec.width < 16 or spec.height < 16 or spec.bitrate_k < 50:
            raise ValueError(f"rendition {part!r} is out of range")
        specs.append(spec)
    if not specs:
        raise ValueError("empty rendition list")
    return specs


def resolve_renditions(value: Any, width: int, height: int) -> list[RenditionSpec]:
    """``None`` selects the preview ladder at 1920x1080 and one stream otherwise."""
    if value is None or value == "":
        if (int(width), int(height)) == (1920, 1080):
            return parse_rendition_spec(DEFAULT_LADDER)
        return [RenditionSpec(int(width), int(height), 16000)]
    if isinstance(value, (list, tuple)):
        return parse_rendition_spec(",".join(str(v) for v in value))
    return parse_rendition_spec(str(value))


def quality_index(mode: str, count: int) -> int | None:
    """Manual rung. ``None`` means the throughput chooser is in charge."""
    if count <= 0 or mode == "auto":
        return None
    if count == 1 or mode == "high":
        return 0
    if mode == "low":
        return count - 1
    # medium: the middle rung, or the lower of two
    return count // 2 if count > 2 else count - 1


def abr_decision(*, current: int, count: int, locked: int | None, throughput_bps: float | None,
                 bitrates_bps: list[float], queue_delay_s: float, backlog_for_s: float,
                 headroom_for_s: float, since_switch_s: float) -> int:
    """Pick a rendition index. 0 is the highest bitrate.

    A sustained backlog steps down at once, to the highest rung that still fits
    in the measured throughput. A climb waits out a probe and a margin, and
    moves only one rung.
    """
    if count <= 1:
        return 0
    current = max(0, min(count - 1, int(current)))
    if locked is not None:
        return max(0, min(count - 1, int(locked)))
    congested = backlog_for_s >= ABR_BACKLOG_S or queue_delay_s >= 0.9
    if congested and current + 1 < count:
        if not throughput_bps or throughput_bps <= 0 or queue_delay_s >= 0.9:
            return current + 1
        fit = throughput_bps * ABR_DOWN_FIT
        if bitrates_bps[current] <= fit:
            # throughput still covers this rung; the backlog is the reason to move, by one
            return current + 1
        target = count - 1
        for i in range(current + 1, count):
            if bitrates_bps[i] <= fit:
                target = i
                break
        return target
    if current == 0:
        return 0
    # Headroom means the queue stayed empty while this rung was being delivered.
    # Bytes sent cannot exceed this rung, so spare link capacity is not visible
    # until we try the next one. The caller withholds headroom after a failed climb.
    if headroom_for_s < ABR_PROBE_S or since_switch_s < ABR_PROBE_S or queue_delay_s >= 0.4:
        return current
    if throughput_bps and bitrates_bps[current] > 0 and throughput_bps < bitrates_bps[current] * 0.75:
        return current  # not even keeping up with the rung we are on
    return current - 1


def renditions_supported() -> bool:
    """True once the render engine accepts ``--renditions`` (another worker adds it)."""
    root = ROOT / "vizengine"
    if not root.is_dir():
        return False
    try:
        paths = list(root.rglob("*.py"))
    except OSError:
        return False
    for path in paths:
        try:
            if "--renditions" in path.read_text("utf-8", errors="ignore"):
                return True
        except OSError:
            continue
    return False


class _Item:
    __slots__ = ("payload", "kind", "keyframe", "media_time", "duration", "nbytes")

    def __init__(self, payload: Any, kind: str, *, keyframe: bool = False,
                 media_time: float | None = None, duration: float = 0.0) -> None:
        self.payload = payload
        self.kind = kind  # text | bin | end
        self.keyframe = keyframe
        self.media_time = media_time
        self.duration = duration
        self.nbytes = len(payload) if isinstance(payload, (bytes, bytearray)) else 0


class ClientQueue:
    """The slice of ``asyncio.Queue`` the relay and the tests use, plus removal."""

    def __init__(self) -> None:
        self._items: deque[_Item] = deque()
        self._waiters: list[asyncio.Future] = []
        self.on_take: Callable[[_Item], None] | None = None

    def put_item(self, item: _Item) -> None:
        self._items.append(item)
        self._wake()

    def put_nowait(self, payload: Any) -> None:
        if payload is None:
            self.put_item(_Item(None, "end"))
        elif isinstance(payload, str):
            self.put_item(_Item(payload, "text"))
        else:
            self.put_item(_Item(payload, "bin", keyframe=True, duration=0.0))

    def _pop(self) -> Any:
        item = self._items.popleft()
        if self.on_take is not None:
            self.on_take(item)
        return item.payload

    def get_nowait(self) -> Any:
        if not self._items:
            raise asyncio.QueueEmpty
        return self._pop()

    def empty(self) -> bool:
        return not self._items

    def qsize(self) -> int:
        return len(self._items)

    def _wake(self) -> None:
        while self._waiters and self._items:
            fut = self._waiters.pop(0)
            if not fut.done():
                fut.set_result(None)

    async def get(self) -> Any:
        while not self._items:
            fut = asyncio.get_running_loop().create_future()
            self._waiters.append(fut)
            try:
                await fut
            except asyncio.CancelledError:
                if fut in self._waiters:
                    self._waiters.remove(fut)
                # a shed may have queued something between the cancel and now
                raise
        return self._pop()

    def drop_deltas(self) -> tuple[int, int, float]:
        """Remove queued non-keyframe fragments. Returns count, bytes, media seconds."""
        return self._drop(lambda it: it.kind == "bin" and it.duration > 0 and not it.keyframe)

    def drop_binary(self) -> tuple[int, int, float]:
        return self._drop(lambda it: it.kind == "bin")

    def drop_oldest_media(self) -> _Item | None:
        for index, it in enumerate(self._items):
            if it.kind == "bin" and it.duration > 0:
                del self._items[index]
                return it
        return None

    def _drop(self, pred) -> tuple[int, int, float]:
        kept: deque[_Item] = deque()
        count = freed = 0
        media = 0.0
        for it in self._items:
            if pred(it):
                count += 1
                freed += it.nbytes
                media += it.duration
            else:
                kept.append(it)
        self._items = kept
        return count, freed, media


class VideoClient:
    """One /video viewer. The queue is bounded by media time, not by disconnecting."""

    def __init__(self, fps: float = 30.0, *, clock: Callable[[], float] | None = None) -> None:
        self.fps = fps or 30.0
        self._now = clock or time.monotonic
        self.queue = ClientQueue()
        self.queue.on_take = self._on_take
        self.bytes = 0
        self.media_queued = 0.0
        self.dropped = False  # the socket is being closed
        self.sent = 0
        self.sent_bytes = 0
        self.dropped_frames = 0
        self.switches = 0
        self.on_drop: Callable[[], None] | None = None
        self.quality = "auto"
        self.rendition = 0
        self.want = 0
        self.primed = False
        self.hidden = False
        self.skip_until_key = False
        self.last_media: float | None = None
        self.remote: str | None = None
        self.throughput = 0.0
        self.client_buffer: float | None = None
        self.client_waiting = False
        self.client_started = False
        self._oldest: float | None = None
        self._skip_run = 0
        self._handed = 0
        self._acked = 0
        self._samples: deque[tuple[float, int]] = deque()
        self._blocked_since: float | None = None
        self._backlog_since: float | None = None
        self._headroom_since: float | None = None
        self._switched_at = self._now()
        self._no_up_until = 0.0
        self.last_progress = self._now()
        self._net_at = 0.0

    # -- queue --------------------------------------------------------------
    def push(self, item: Any, *, keyframe: bool = False, media_time: float | None = None,
             duration: float | None = None, init: bool = False) -> None:
        if self.dropped:
            return
        if item is None:
            self.cut()
            return
        if isinstance(item, str):
            self.queue.put_item(_Item(item, "text"))
            return
        if init:
            self._put_bin(item, keyframe=True, media_time=None, duration=0.0)
            return
        dur = (1.0 / self.fps) if duration is None else max(0.0, float(duration))
        self._enqueue_fragment(bytes(item), keyframe=keyframe, media_time=media_time, duration=dur)

    def _put_bin(self, data: bytes, *, keyframe: bool, media_time: float | None, duration: float) -> None:
        self.queue.put_item(_Item(data, "bin", keyframe=keyframe, media_time=media_time, duration=duration))
        self.bytes += len(data)
        if duration > 0:
            self.media_queued += duration
            if self._oldest is None:
                self._oldest = self._now()
            if media_time is not None:
                self.last_media = media_time

    def _enqueue_fragment(self, data: bytes, *, keyframe: bool, media_time: float | None, duration: float) -> None:
        now = self._now()
        if self.hidden:
            self.skip_until_key = True
            self.dropped_frames += 1
            self._skip_run += 1
            return
        if self.skip_until_key and not keyframe:
            self.dropped_frames += 1
            self._skip_run += 1
            return
        if self.skip_until_key and keyframe:
            self.skip_until_key = False
            self._announce()
        if self._over(now, duration, len(data)):
            self._shed()
            if not keyframe:
                self.skip_until_key = True
                self.dropped_frames += 1
                self._skip_run += 1
                return
            while self._over(now, duration, len(data)):
                old = self.queue.drop_oldest_media()
                if old is None:
                    break
                self.bytes = max(0, self.bytes - old.nbytes)
                self.media_queued = max(0.0, self.media_queued - old.duration)
                self.dropped_frames += 1
                self._skip_run += 1
            self._announce()
        self._put_bin(data, keyframe=keyframe, media_time=media_time, duration=duration)

    def _over(self, now: float, extra_dur: float, extra_bytes: int) -> bool:
        media = self.media_queued + extra_dur
        if media > HARD_MEDIA_S or self.bytes + extra_bytes > HARD_BYTES:
            return True
        if media > MAX_MEDIA_S and self._oldest is not None and (now - self._oldest) > 0.30:
            return True
        if self.socket_not_draining() and media > 0.30:
            return True
        return False

    def _shed(self) -> None:
        count, freed, media = self.queue.drop_deltas()
        self.bytes = max(0, self.bytes - freed)
        self.media_queued = max(0.0, self.media_queued - media)
        if count:
            self.dropped_frames += count
            self._skip_run += count
        if self.media_queued <= 0.001:
            self._oldest = None

    def _announce(self) -> None:
        count = self._skip_run
        self._skip_run = 0
        if count <= 0:
            return
        # One notice per episode. Later sheds update it, so a run of keyframes
        # does not queue a message per frame (the keyframe itself sits behind it).
        for older in reversed(self.queue._items):
            if older.kind != "text":
                continue
            try:
                prev = json.loads(older.payload)
            except ValueError:
                break
            if isinstance(prev, dict) and prev.get("type") == "drop":
                prev["count"] = int(prev.get("count") or 0) + count
                older.payload = json.dumps(prev)
                return
            break
        log.info("video viewer catching up: dropped %d fragments (%s)", count, self.remote)
        self.queue.put_item(_Item(json.dumps({"type": "drop", "count": count}), "text"))

    def _on_take(self, item: _Item) -> None:
        if item.kind != "bin":
            return
        self.bytes = max(0, self.bytes - item.nbytes)
        if item.duration > 0:
            self.media_queued = max(0.0, self.media_queued - item.duration)
        if self.media_queued <= 0.001:
            self.media_queued = 0.0
            self._oldest = None

    def cut(self) -> None:
        if self.dropped:
            return
        self.dropped = True
        self.queue.put_item(_Item(None, "end"))
        if self.on_drop is not None:
            self.on_drop()

    def stalled(self) -> bool:
        """No bytes have left the socket for a long time while this viewer still owes data.

        A hidden tab and a viewer we are already thinning to keyframes are not
        disconnected: thinning is the progress. Only a socket that stays wedged
        with data still queued is closed.
        """
        if self.hidden:
            return False
        pending = self.media_queued > 0.2 or self.socket_not_draining()
        if not pending:
            return False
        return (self._now() - self.last_progress) > STALL_S

    def socket_not_draining(self) -> bool:
        if self._blocked_since is None:
            return False
        return (self._now() - self._blocked_since) > 0.35

    def note_socket(self, write_buffer: int, wrote: int) -> None:
        now = self._now()
        self.sent_bytes += max(0, wrote)
        self._handed += max(0, wrote)
        acked = self._handed - max(0, write_buffer)
        delta = acked - self._acked
        if delta > 0:
            self._samples.append((now, delta))
            self._acked = acked
            self.last_progress = now
        elif write_buffer < 32 * 1024:
            self.last_progress = now
        while self._samples and now - self._samples[0][0] > 2.0:
            self._samples.popleft()
        if len(self._samples) >= 2:
            span = now - self._samples[0][0]
            if span >= 0.4:
                self.throughput = sum(n for _, n in self._samples) * 8 / span
        if write_buffer > 256 * 1024:
            if self._blocked_since is None:
                self._blocked_since = now
        else:
            self._blocked_since = None

    def note_client(self, msg: dict[str, Any]) -> None:
        now = self._now()
        if now - self._net_at < 0.2:
            return
        self._net_at = now
        try:
            if msg.get("bufferAhead") is not None:
                self.client_buffer = max(0.0, float(msg["bufferAhead"]))
        except (TypeError, ValueError):
            pass
        self.client_waiting = bool(msg.get("waiting"))
        self.client_started = bool(msg.get("started"))

    def set_hidden(self, hidden: bool) -> None:
        self.hidden = bool(hidden)
        if self.hidden:
            count, freed, media = self.queue.drop_binary()
            self.bytes = max(0, self.bytes - freed)
            self.media_queued = max(0.0, self.media_queued - media)
            self._oldest = None
            if count:
                self.dropped_frames += count
                self._skip_run += count
            self.skip_until_key = True

    def set_quality(self, mode: str) -> None:
        self.quality = mode if mode in QUALITY_MODES else "auto"

    def update_want(self, bitrates_bps: list[float]) -> int:
        now = self._now()
        count = len(bitrates_bps)
        if count == 0:
            return 0
        delay = self.media_queued
        # The server queue can look empty while the player's own buffer is starving
        # (the network queue is outside our socket). A thin client buffer is the signal.
        # Ignore the first moments after a switch, which always dip.
        thin = (self.client_started and self.client_buffer is not None and self.client_buffer < 0.25
                and now - self._switched_at > 2.5)
        if thin or (self.client_waiting and thin):
            delay = max(delay, 0.5)
        slow = self.socket_not_draining() or delay >= 0.45
        if slow:
            if self._backlog_since is None:
                self._backlog_since = now
            self._headroom_since = None
        else:
            self._backlog_since = None
            # An empty queue means this rung fits. Spare capacity shows up only when we try the next one.
            if self.rendition > 0 and now >= self._no_up_until:
                if self._headroom_since is None:
                    self._headroom_since = now
            else:
                self._headroom_since = None
        backlog_for = (now - self._backlog_since) if self._backlog_since else 0.0
        if self.media_queued > MAX_MEDIA_S or self.socket_not_draining():
            backlog_for = max(backlog_for, ABR_BACKLOG_S)
        self.want = abr_decision(
            current=self.rendition, count=count, locked=quality_index(self.quality, count),
            throughput_bps=self.throughput if self.throughput > 0 else None, bitrates_bps=bitrates_bps,
            queue_delay_s=delay, backlog_for_s=backlog_for,
            headroom_for_s=(now - self._headroom_since) if self._headroom_since else 0.0,
            since_switch_s=now - self._switched_at,
        )
        return self.want


class _Stream:
    def __init__(self, index: int, spec: RenditionSpec) -> None:
        self.index = index
        self.width = spec.width
        self.height = spec.height
        self.bitrate_k = spec.bitrate_k
        self.codec: str | None = None
        self.encoder: str | None = None
        self.init: bytes | None = None
        self.gop: deque[Fragment] = deque()
        self.splitter = BoxSplitter()
        self.assembler = FragmentAssembler()

    def reset(self) -> None:
        self.codec = None
        self.init = None
        self.gop.clear()
        self.splitter = BoxSplitter()
        self.assembler = FragmentAssembler()


class EngineManager:
    def __init__(self, *, mode: str, width: int, height: int, fps: int, look: str, demo: bool,
                 on_status: Callable[[dict[str, Any]], None],
                 on_start: Callable[[], Awaitable[None] | None],
                 on_change: Callable[[], None],
                 renditions: Any = None, codec: str | None = None) -> None:
        self.requested = mode  # "real" | "fake"
        self.kind = mode  # what is actually running
        self.width, self.height, self.fps = width, height, fps
        self.look = look
        self.demo = demo
        self.on_status = on_status
        self.on_start = on_start
        self.on_change = on_change
        self.codec_name = codec or None
        self.configured_specs = resolve_renditions(renditions, width, height)
        self.rendition_specs = list(self.configured_specs)
        self.streams: list[_Stream] = []
        self.gop: deque[Fragment] = deque()
        self._build_streams()
        self.proc: asyncio.subprocess.Process | None = None
        self.epoch = 0  # increments on every engine start; viewers reset when it changes
        self.init: bytes | None = None
        self.codec: str | None = None
        self.clients: set[VideoClient] = set()
        self.running = False
        self.fallback_reason: str | None = None
        self.restarts = 0
        self.last_error_lines: deque[str] = deque(maxlen=12)
        self.sync: dict[str, float] | None = None
        self.fragments = 0
        self.margin: float | None = None  # seconds between a fragment's arrival and its show time
        self.bitrate = 0.0
        self._bytes_window: deque[tuple[float, int]] = deque()
        self._stop = False
        self._failed_starts = 0
        self._stdin_backlog = 0
        self.dropped_pcm = 0
        self.gop_frames = fps
        self._read_fds: list[int] = []
        self._warned_ladder = False
        self.quality_pref: dict[str, str] = {}

    def _build_streams(self) -> None:
        self.streams = [_Stream(i, spec) for i, spec in enumerate(self.rendition_specs)]
        self.gop = self.streams[0].gop

    # -- process ------------------------------------------------------------
    def _active_specs(self) -> list[RenditionSpec]:
        if len(self.configured_specs) > 1 and self.kind == "real" and not renditions_supported():
            if not self._warned_ladder:
                log.warning("render engine has no --renditions yet; one stream until it does")
                self._warned_ladder = True
            return [self.configured_specs[0]]
        return list(self.configured_specs)

    def _command(self, extra_fds: list[int] | None = None) -> list[str]:
        extra_fds = list(extra_fds or [])
        first = self.rendition_specs[0]
        module = "vizengine.render" if self.kind == "real" else "portal.fake_engine"
        cmd = [sys.executable, "-u", "-m", module, "--width", str(first.width), "--height", str(first.height),
               "--fps", str(self.fps), "--look", self.look]
        if self.demo:
            cmd.append("--demo")
        if len(self.rendition_specs) > 1:
            spec = ",".join(f"{s.width}x{s.height}@{s.bitrate_k}" for s in self.rendition_specs)
            cmd += ["--renditions", spec, "--rendition-fds", ",".join(str(fd) for fd in extra_fds)]
        if self.codec_name:
            cmd += ["--codec", self.codec_name]
        return cmd

    @staticmethod
    def real_available() -> bool:
        try:
            return importlib.util.find_spec("vizengine.render") is not None
        except (ImportError, ValueError):
            return False

    async def run(self) -> None:
        if self.requested == "real" and not self.real_available():
            self._fall_back("vizengine.render is not present yet")
        while not self._stop:
            started = time.monotonic()
            got_video = await self._run_once()
            if self._stop:
                break
            lifetime = time.monotonic() - started
            self.restarts += 1
            if self.kind == "real" and not got_video:
                self._failed_starts += 1
                if self._failed_starts >= 2:
                    tail = self.last_error_lines[-1] if self.last_error_lines else "no output"
                    self._fall_back(f"vizengine.render did not start ({tail[:160]})")
            elif got_video:
                self._failed_starts = 0
            log.warning("engine (%s) exited after %.1f s; restarting", self.kind, lifetime)
            await asyncio.sleep(0.5 if lifetime > 5 else 2.0)

    def _fall_back(self, reason: str) -> None:
        log.warning("falling back to the fake engine: %s", reason)
        self.kind = "fake"
        self.fallback_reason = reason
        self.on_change()

    def use(self, mode: str) -> None:
        """Switch engine kind (e.g. retry the real engine) by restarting the process."""
        self.requested = mode
        self.kind = mode
        self.fallback_reason = None
        self._failed_starts = 0
        if mode == "real" and not self.real_available():
            self._fall_back("vizengine.render is not present yet")
        self.restart()

    def _signal(self, sig: int) -> None:
        """Signal the engine's whole process group (it owns an ffmpeg child)."""
        if self.proc and self.proc.returncode is None:
            try:
                os.killpg(self.proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                pass

    def restart(self) -> None:
        self._signal(signal.SIGTERM)

    async def _run_once(self) -> bool:
        self._reset_stream()
        self.rendition_specs = self._active_specs()
        self._build_streams()
        write_fds: list[int] = []
        read_fds: list[int] = []
        try:
            for _ in self.rendition_specs[1:]:
                read_fd, write_fd = os.pipe()
                os.set_inheritable(write_fd, True)
                write_fds.append(write_fd)
                read_fds.append(read_fd)
            # No extra fds: call _command() with nothing, so a subclass that overrides
            # the no-argument form (the test double) keeps working.
            cmd = self._command(write_fds) if write_fds else self._command()
            self.proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=str(ROOT),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                limit=4 * 1024 * 1024, start_new_session=True, pass_fds=tuple(write_fds),
            )
        except OSError as err:
            self.last_error_lines.append(str(err))
            for fd in read_fds + write_fds:
                os.close(fd)
            return False
        finally:
            for fd in write_fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self._read_fds = read_fds
        self.running = True
        self.epoch += 1
        self._stdin_backlog = 0
        log.info("engine started: %s (pid %s, epoch %d, %d rendition%s)", self.kind, self.proc.pid, self.epoch,
                 len(self.rendition_specs), "" if len(self.rendition_specs) == 1 else "s")
        self.on_change()
        stderr_task = asyncio.create_task(self._read_stderr(self.proc))
        try:
            result = self.on_start()
            if asyncio.iscoroutine(result):
                await result
            got_video = await self._read_stdout(self.proc)
        finally:
            self.running = False
            if self.proc.returncode is None:
                self._signal(signal.SIGTERM)
                try:
                    await asyncio.wait_for(self.proc.wait(), 3)
                except asyncio.TimeoutError:
                    self._signal(signal.SIGKILL)
            await self.proc.wait()
            self._signal_group_cleanup()
            await asyncio.wait([stderr_task], timeout=1)
            stderr_task.cancel()
            self._broadcast_reset()
            self.on_change()
        return got_video

    def _signal_group_cleanup(self) -> None:
        """Make sure no ffmpeg child outlives its engine."""
        if self.proc is not None:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

    def _reset_stream(self) -> None:
        for stream in self.streams:
            stream.reset()
        self.init = None
        self.codec = None
        self.sync = None
        self.margin = None

    def _broadcast_reset(self) -> None:
        self._reset_stream()
        msg = json.dumps({"type": "reset"})
        for client in list(self.clients):
            client.primed = False
            client.skip_until_key = False
            client.last_media = None
            client.rendition = 0
            client.want = 0
            count, freed, media = client.queue.drop_binary()
            client.bytes = max(0, client.bytes - freed)
            client.media_queued = max(0.0, client.media_queued - media)
            client._oldest = None
            client.dropped_frames += count
            client.push(msg)

    async def _read_stdout(self, proc: asyncio.subprocess.Process) -> bool:
        tasks: list[asyncio.Task] = []
        transports = []
        try:
            assert proc.stdout is not None
            tasks.append(asyncio.create_task(self._read_one(0, proc.stdout)))
            loop = asyncio.get_running_loop()
            owned = list(self._read_fds)
            self._read_fds = []
            for offset, fd in enumerate(owned):
                reader = asyncio.StreamReader(limit=4 * 1024 * 1024)
                protocol = asyncio.StreamReaderProtocol(reader)
                fileobj = os.fdopen(fd, "rb", buffering=0)
                transport, _ = await loop.connect_read_pipe(lambda p=protocol: p, fileobj)
                transports.append(transport)
                tasks.append(asyncio.create_task(self._read_one(offset + 1, reader)))
            done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            got = False
            if tasks[0] in done:
                try:
                    got = bool(tasks[0].result())
                except Exception as err:
                    log.error("rendition reader failed: %s", err)
                    got = self.init is not None
            else:
                log.error("a rendition pipe closed; restarting the engine")
                got = self.init is not None
            return got
        finally:
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            for transport in transports:
                try:
                    transport.close()
                except Exception:
                    pass
            for fd in self._read_fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
            self._read_fds = []

    async def _read_one(self, index: int, stream: asyncio.StreamReader) -> bool:
        st = self.streams[index]
        got = False
        while True:
            chunk = await stream.read(256 * 1024)
            if not chunk:
                return got
            try:
                for kind, box in st.splitter.feed(chunk):
                    had_init = st.assembler.init is not None
                    frag = st.assembler.push(kind, box)
                    if not had_init and st.assembler.init is not None:
                        st.init = st.assembler.init
                        st.codec = st.assembler.info.codec
                        if index == 0:
                            self.init = st.init
                            self.codec = st.codec
                            log.info("init segment: %d bytes, codec %s, %dx%d", len(self.init), self.codec,
                                     st.assembler.info.width, st.assembler.info.height)
                            self.on_change()
                        else:
                            log.info("rendition %d init: %d bytes, %dx%d @ %d kbit/s", index, len(st.init),
                                     st.width, st.height, st.bitrate_k)
                        for client in list(self.clients):
                            self._prime_if_possible(client)
                    if frag is not None:
                        got = True
                        self._on_fragment(index, frag)
            except Mp4Error as err:
                log.error("lost MP4 framing on rendition %d (%s); restarting engine", index, err)
                self.last_error_lines.append(f"mp4: {err}")
                return got

    def _on_fragment(self, index: int, frag: Fragment) -> None:
        st = self.streams[index]
        if frag.keyframe:
            st.gop.clear()
        st.gop.append(frag)
        while len(st.gop) > max(self.fps * 4, 60):
            st.gop.popleft()
        if index == 0:
            now = time.time()
            self.fragments += 1
            if self.sync and frag.media_time is not None:
                show = self.sync["show_wall"] + (frag.media_time - self.sync["media_time"])
                margin = show - now
                self.margin = margin if self.margin is None else 0.9 * self.margin + 0.1 * margin
            self._bytes_window.append((now, len(frag.data)))
            while self._bytes_window and now - self._bytes_window[0][0] > 2.0:
                self._bytes_window.popleft()
            self.bitrate = sum(n for _, n in self._bytes_window) * 8 / 2.0
        for client in list(self.clients):
            self._offer(client, index, frag)

    def _offer(self, client: VideoClient, index: int, frag: Fragment) -> None:
        if client.dropped or not client.primed:
            return
        if client.hidden:
            client.skip_until_key = True
            return
        client.update_want(self._bitrates())
        if client.want != client.rendition and index == client.want and frag.keyframe and self.streams[index].init:
            # The rung we want can be a frame or two behind the one we are sending.
            # A keyframe from the previous GOP (about a second back) is too old to splice in.
            if (client.last_media is not None and frag.media_time is not None
                    and frag.media_time + 0.25 < client.last_media):
                return
            self._switch(client, index, frag)
            return
        if index != client.rendition:
            return
        client.push(frag.data, keyframe=frag.keyframe, media_time=frag.media_time, duration=1.0 / self.fps)

    def _switch(self, client: VideoClient, index: int, frag: Fragment) -> None:
        st = self.streams[index]
        now = client._now()
        # climbed and fell back within a few seconds: don't try that rung again soon
        if index > client.rendition and now - client._switched_at < 6.0:
            client._no_up_until = now + 24.0
        count, freed, media = client.queue.drop_binary()
        client.bytes = max(0, client.bytes - freed)
        client.media_queued = max(0.0, client.media_queued - media)
        client._oldest = None
        client.dropped_frames += count
        client.rendition = index
        client.want = index
        client.switches += 1
        client._switched_at = now
        client._backlog_since = None
        client._headroom_since = None
        client.skip_until_key = False
        client.push(self._init_message(st, switch=True))
        if st.init:
            client.push(st.init, init=True)
        client.push(frag.data, keyframe=True, media_time=frag.media_time, duration=1.0 / self.fps)
        log.info("viewer %s switched to rendition %d (%dx%d @ %d kbit/s)", client.remote, index,
                 st.width, st.height, st.bitrate_k)

    def _bitrates(self) -> list[float]:
        return [s.bitrate_k * 1000.0 for s in self.streams]

    def _init_message(self, st: _Stream, *, switch: bool) -> str:
        return json.dumps({
            "type": "init", "codec": st.codec or self.codec, "epoch": self.epoch,
            "width": st.width, "height": st.height, "fps": self.fps,
            "index": st.index, "bitrate_k": st.bitrate_k, "switch": switch,
            "renditions": len(self.streams),
        })

    def _prime(self, client: VideoClient, index: int) -> None:
        st = self.streams[index]
        if client.dropped or not st.init:
            return
        client.primed = True
        client.rendition = index
        client.want = index
        client.push(self._init_message(st, switch=False))
        client.push(st.init, init=True)
        for frag in st.gop:
            client.push(frag.data, keyframe=frag.keyframe, media_time=frag.media_time, duration=1.0 / self.fps)

    def _start_index(self, client: VideoClient) -> int:
        """Auto begins on the middle rung so a slow link is not flooded with the top one."""
        locked = quality_index(client.quality, len(self.streams))
        if locked is not None:
            return locked
        count = len(self.streams)
        return count // 2 if count >= 3 else 0

    def _prime_if_possible(self, client: VideoClient) -> None:
        if client.primed or client.dropped:
            return
        want = self._start_index(client)
        if self.streams[want].init:
            self._prime(client, want)
        elif want != 0 and self.streams[0].init and client.quality != "auto":
            self._prime(client, 0)

    def _send_init(self, client: VideoClient) -> None:
        """Kept for callers that prime the primary rendition by the old name."""
        self._prime_if_possible(client)

    async def _read_stderr(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr is not None
        while True:
            try:
                line = await proc.stderr.readline()
            except ValueError:  # an over-long line; skip it
                continue
            if not line:
                return
            text = line.decode("utf-8", "replace").rstrip()
            if text.startswith("@@ "):
                try:
                    msg = json.loads(text[3:])
                except ValueError:
                    continue
                if isinstance(msg, dict):
                    if msg.get("type") == "sync":
                        try:
                            self.sync = {"media_time": float(msg["media_time"]), "show_wall": float(msg["show_wall"])}
                        except (KeyError, TypeError, ValueError):
                            continue
                    elif msg.get("type") == "renditions" and isinstance(msg.get("list"), list):
                        self._note_renditions(msg)
                    self.on_status(msg)
            elif text:
                self.last_error_lines.append(text)
                # the engine prefixes its own log lines; do not say it twice
                log.info("[engine] %s", text.removeprefix("[engine] ")[:300])

    def _note_renditions(self, msg: dict[str, Any]) -> None:
        for item in msg["list"]:
            if not isinstance(item, dict):
                continue
            try:
                index = int(item["index"])
            except (KeyError, TypeError, ValueError):
                continue
            if not 0 <= index < len(self.streams):
                continue
            if item.get("bitrate_k"):
                try:
                    self.streams[index].bitrate_k = int(item["bitrate_k"])
                except (TypeError, ValueError):
                    pass
            if item.get("codec"):
                self.streams[index].encoder = str(item["codec"])
        if msg.get("gop"):
            try:
                self.gop_frames = int(msg["gop"])
            except (TypeError, ValueError):
                pass

    # -- viewers ------------------------------------------------------------
    def attach(self, remote: str | None = None) -> VideoClient:
        client = VideoClient(fps=self.fps)
        client.remote = remote
        if remote and remote in self.quality_pref:
            client.quality = self.quality_pref[remote]
        self.clients.add(client)
        self._prime_if_possible(client)
        return client

    def detach(self, client: VideoClient) -> None:
        self.clients.discard(client)

    def set_viewer_quality(self, mode: str, remote: str | None) -> None:
        mode = mode if mode in QUALITY_MODES else "auto"
        if remote:
            self.quality_pref[remote] = mode
            matched = [c for c in self.clients if c.remote == remote]
        else:
            matched = list(self.clients)
        for client in matched:
            client.set_quality(mode)
            client.update_want(self._bitrates())
            if client.last_media is None and not client.hidden:
                # nothing of the old rung has been sent: start on the chosen one
                count, freed, media = client.queue.drop_binary()
                client.bytes = max(0, client.bytes - freed)
                client.media_queued = max(0.0, client.media_queued - media)
                client.primed = False
                self._prime_if_possible(client)

    def set_viewer_hidden(self, client: VideoClient, hidden: bool) -> None:
        was = client.hidden
        client.set_hidden(hidden)
        if was and not hidden:
            client.skip_until_key = False
            client._announce()
            st = self.streams[client.rendition] if self.streams else None
            if st is not None:
                for frag in st.gop:
                    client.push(frag.data, keyframe=frag.keyframe, media_time=frag.media_time,
                                duration=1.0 / self.fps)

    def resume_viewer(self, client: VideoClient) -> None:
        self.set_viewer_hidden(client, False)

    # -- control ------------------------------------------------------------
    def send(self, msg: dict[str, Any]) -> bool:
        proc = self.proc
        if proc is None or proc.returncode is not None or proc.stdin is None or proc.stdin.is_closing():
            return False
        transport = proc.stdin.transport
        backlog = transport.get_write_buffer_size() if transport else 0
        if msg.get("type") == "pcm" and backlog > PCM_BACKLOG_LIMIT:
            self.dropped_pcm += 1  # the engine is not reading; audio is the thing to shed
            return False
        try:
            proc.stdin.write(json.dumps(msg, separators=(",", ":"), ensure_ascii=False).encode("utf-8") + b"\n")
        except (BrokenPipeError, ConnectionResetError, RuntimeError):
            return False
        return True

    def stopping(self) -> None:
        """The portal is shutting down: do not start another engine, and let the viewers go."""
        self._stop = True
        for client in list(self.clients):
            try:
                client.queue.put_nowait(None)      # the viewer's handler closes its socket
            except asyncio.QueueFull:
                if client.on_drop:
                    client.on_drop()

    async def stop(self) -> None:
        self._stop = True
        if self.proc and self.proc.returncode is None:
            self.send({"type": "quit"})
            try:
                await asyncio.wait_for(self.proc.wait(), 2)
            except asyncio.TimeoutError:
                self.restart()
                try:
                    await asyncio.wait_for(self.proc.wait(), 2)
                except asyncio.TimeoutError:
                    self._signal(signal.SIGKILL)
            self._signal_group_cleanup()

    def describe(self) -> dict[str, Any]:
        return {
            "kind": self.kind, "requested": self.requested, "running": self.running, "epoch": self.epoch,
            "fallback_reason": self.fallback_reason, "restarts": self.restarts, "codec": self.codec,
            "width": self.width, "height": self.height, "fps": self.fps, "viewers": len(self.clients),
            "margin_ms": round(self.margin * 1000) if self.margin is not None else None,
            "bitrate_mbps": round(self.bitrate / 1e6, 1),
            "dropped_pcm": self.dropped_pcm,
            "renditions": [
                {"index": s.index, "width": s.width, "height": s.height, "bitrate_k": s.bitrate_k,
                 "codec": s.codec, "encoder": s.encoder}
                for s in self.streams
            ],
            "video_drops": sum(c.dropped_frames for c in self.clients),
            "video_switches": sum(c.switches for c in self.clients),
            "viewers_detail": [
                {"rendition": c.rendition, "quality": c.quality, "throughput_mbps": round(c.throughput / 1e6, 2),
                 "queue_s": round(c.media_queued, 3), "drops": c.dropped_frames, "switches": c.switches,
                 "hidden": c.hidden}
                for c in self.clients
            ],
        }
