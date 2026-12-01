"""Swap a room onto a new encode without a gap in the TV's picture.

The render process is fixed at one size, so a rung change starts a second
engine. The TV keeps reading the same queue. When the new engine has a
keyframe and a moment of clean video, the queue is primed from that engine
and the old process is stopped. The next ``init`` carries a new epoch, which
is the TV's signal to reconfigure its decoder.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from typing import Any, Callable

from .engine import resolve_renditions
from .stream_policy import Rung

log = logging.getLogger("portal.handover")

# A handover that never produces a clean keyframe is given up. Tests patch this.
HANDOVER_TIMEOUT = 15.0
# The incoming engine must already have this much video, and no re-anchor in the last second.
SWITCH_MEDIA_S = 1.5
PCM_WINDOW_S = 15.0
PCM_CAP = 24 * 1024 * 1024
# Status lines of the incoming engine the session must see before it becomes active.
_PASS_THROUGH = ("hello", "looks", "icons", "settings")


def _codec_arg(rung: Rung) -> str:
    return "hevc_nvenc" if rung.codec == "hevc" else "h264_nvenc"


def apply_rung(engine: Any, rung: Rung) -> None:
    """Point an engine that has not started yet at this rung."""
    engine.width = rung.width
    engine.height = rung.height
    codec = _codec_arg(rung)
    engine.codec_name = codec
    if hasattr(engine, "codec_allowed"):
        engine.codec_allowed = codec
    spec = f"{rung.width}x{rung.height}@{rung.bitrate_k}"
    engine.configured_specs = resolve_renditions(spec, rung.width, rung.height)
    engine.rendition_specs = list(engine.configured_specs)
    engine._build_streams()


def _same(a: Rung | None, b: Rung | None) -> bool:
    if a is None or b is None:
        return False
    return (a.name, a.codec, a.width, a.height, a.bitrate_k) == (
        b.name, b.codec, b.width, b.height, b.bitrate_k)


class SwitchingEngine:
    """The engine object a TV room's session holds.

    Attributes this class does not keep itself are the active engine's, so
    ``send``, ``look``, ``attach``, ``sync``, ``epoch`` and the rest keep
    working. ``send`` also reaches the incoming engine during a handover, and
    only the incoming engine while its start callback is replaying state.
    """

    def __init__(self, factory: Callable[[Rung], Any], rung: Rung, *,
                 on_failed: Callable[[], None] | None = None,
                 on_switched: Callable[[dict[str, Any]], None] | None = None) -> None:
        object.__setattr__(self, "_factory", factory)
        object.__setattr__(self, "_on_failed", on_failed)
        object.__setattr__(self, "_on_switched", on_switched)
        engine = factory(rung)
        object.__setattr__(self, "_active", engine)
        object.__setattr__(self, "_incoming", None)
        object.__setattr__(self, "_pending", None)
        object.__setattr__(self, "_reason", "")
        object.__setattr__(self, "_step_up", False)
        object.__setattr__(self, "_from", None)
        object.__setattr__(self, "_started_mono", 0.0)
        object.__setattr__(self, "_switches", 0)
        object.__setattr__(self, "_last_switch", None)
        object.__setattr__(self, "_pcm", deque())
        object.__setattr__(self, "_pcm_bytes", 0)
        object.__setattr__(self, "_replay_only", None)
        object.__setattr__(self, "_stopped", False)
        object.__setattr__(self, "_driving", False)
        object.__setattr__(self, "_deadline", None)
        object.__setattr__(self, "_tasks", {})
        object.__setattr__(self, "_frags", 0)
        object.__setattr__(self, "_reanchor_at", [])
        object.__setattr__(self, "_in_reanchors", None)
        object.__setattr__(self, "_saved_status", None)
        object.__setattr__(self, "_saved_change", None)
        object.__setattr__(self, "_saved_fragment", None)
        object.__setattr__(self, "rung", rung)

    def __getattr__(self, name: str) -> Any:
        return getattr(object.__getattribute__(self, "_active"), name)

    @property
    def handover(self) -> str | None:
        pending = self._pending
        return pending.name if pending is not None else None

    @property
    def switches(self) -> int:
        return self._switches

    def __setattr__(self, name: str, value: Any) -> None:
        if name.startswith("_") or name == "rung":
            object.__setattr__(self, name, value)
            return
        setattr(object.__getattribute__(self, "_active"), name, value)

    # -- handover -----------------------------------------------------------
    def retarget(self, rung: Rung, reason: str, *, step_up: bool = False) -> None:
        """Move to ``rung``. Before the first start this only stores the size."""
        active = self._active
        if self._incoming is None and not self._driving and not active.running and active.epoch == 0:
            if not _same(self.rung, rung):
                apply_rung(active, rung)
            self.rung = rung
            self._reason = reason
            return
        if _same(self.rung, rung) and self._incoming is None:
            self._reason = reason
            return
        if self._incoming is not None:
            # A newer target replaces one that has not switched yet.
            self._abandon(self._incoming, failed=False)
        if _same(self.rung, rung):
            self._reason = reason
            return
        incoming = self._factory(rung)
        # The process adds one when it starts, so its first epoch is the active one plus one.
        incoming.epoch = active.epoch
        self._pending = rung
        self._reason = reason
        self._step_up = step_up
        self._from = self.rung
        self._started_mono = time.monotonic()
        self._frags = 0
        self._reanchor_at = []
        self._in_reanchors = None
        self._saved_status = incoming.on_status
        self._saved_change = incoming.on_change
        self._saved_fragment = incoming._on_fragment
        saved_start = incoming.on_start
        incoming.on_status = lambda msg, eng=incoming: self._watch(eng, msg)
        incoming.on_change = lambda: None
        incoming.on_start = lambda start=saved_start, eng=incoming: self._started(eng, start)
        incoming._on_fragment = lambda index, frag, eng=incoming: self._fragment(eng, index, frag)
        self._incoming = incoming
        loop = asyncio.get_running_loop()
        self._deadline = loop.call_later(HANDOVER_TIMEOUT, self._expire, incoming)
        task = loop.create_task(incoming.run(), name="handover")
        self._tasks[id(incoming)] = task
        log.info("handover started toward %s (%s)", rung.name, reason)

    def _started(self, engine: Any, start: Callable[[], Any] | None) -> Any:
        """Replay control, then the recent audio, and only into this process."""
        self._replay_only = engine
        result = start() if start is not None else None
        if asyncio.iscoroutine(result):
            async def go() -> None:
                try:
                    await result
                    self._replay_pcm(engine)
                finally:
                    self._replay_only = None
            return go()
        try:
            self._replay_pcm(engine)
        finally:
            self._replay_only = None
        return None

    def _watch(self, engine: Any, msg: Any) -> None:
        if engine is not self._incoming or not isinstance(msg, dict):
            return
        if msg.get("type") in _PASS_THROUGH:
            # The session learns what this process understands (settings, catalogue) from these;
            # _engine_started has just forgotten it for the incoming process.
            saved = self._saved_status
            if saved is not None:
                try:
                    saved(msg)
                except Exception:
                    log.exception("incoming engine status")
            return
        if msg.get("type") != "stats":
            return
        try:
            reanchors = int(msg.get("reanchors") or 0)
        except (TypeError, ValueError):
            return
        if self._in_reanchors is not None and reanchors > self._in_reanchors:
            self._reanchor_at.append(time.monotonic())
        self._in_reanchors = reanchors

    def _fragment(self, engine: Any, index: int, frag: Any) -> None:
        saved = self._saved_fragment
        if saved is not None and engine is self._incoming:
            saved(index, frag)
        elif engine is self._active:
            engine_fragment = getattr(type(engine), "_on_fragment", None)
            if engine_fragment is not None:
                engine_fragment(engine, index, frag)
            return
        else:
            return
        if engine is not self._incoming or index != 0:
            return
        self._frags += 1
        if not getattr(frag, "keyframe", False):
            return
        if engine.init is None or engine.sync is None:
            return
        if self._frags / max(1, int(engine.fps or 30)) < SWITCH_MEDIA_S:
            return
        now = time.monotonic()
        self._reanchor_at = [stamp for stamp in self._reanchor_at if now - stamp <= 1.0]
        if self._reanchor_at:
            return
        self._commit(engine)

    def _commit(self, incoming: Any) -> None:
        if self._incoming is not incoming:
            return
        old = self._active
        pending = self._pending
        for client in list(old.clients):
            old.clients.discard(client)
            count, freed, media = client.queue.drop_binary()
            client.bytes = max(0, client.bytes - freed)
            client.media_queued = max(0.0, client.media_queued - media)
            client._oldest = None
            client.dropped_frames += count
            client.primed = False
            client.skip_until_key = False
            # The TV socket sees a new epoch on the same timeline: not a discontinuity.
            client.handover_epoch = incoming.epoch
            incoming.clients.add(client)
            incoming._prime(client, 0)
        if self._saved_fragment is not None:
            incoming._on_fragment = self._saved_fragment
        incoming.on_status = self._saved_status
        incoming.on_change = self._saved_change
        self._active = incoming
        self._incoming = None
        self._pending = None
        self._cancel_deadline()
        ms = int(round((time.monotonic() - self._started_mono) * 1000))
        info = {
            "from": self._from.name if self._from is not None else None,
            "to": pending.name if pending is not None else None,
            "reason": self._reason,
            "at": time.time(),
            "ms": ms,
        }
        self._switches += 1
        self._last_switch = info
        if pending is not None:
            self.rung = pending
        log.info("stream handover %s -> %s in %d ms (%s)", info["from"], info["to"], ms, info["reason"])
        change = self._saved_change
        if change is not None:
            try:
                change()
            except Exception:
                log.exception("handover change callback failed")
        switched = self._on_switched
        if switched is not None:
            try:
                switched(info)
            except Exception:
                log.exception("handover switch callback failed")
        # stopping() would end the viewers. They have already moved.
        try:
            asyncio.get_running_loop().create_task(self._halt(old))
        except RuntimeError:
            pass

    def _expire(self, incoming: Any) -> None:
        if self._incoming is not incoming:
            return
        log.warning("handover to %s abandoned after %.0fs",
                    getattr(self._pending, "name", "?"), HANDOVER_TIMEOUT)
        step_up = self._step_up
        self._abandon(incoming, failed=False)
        if step_up:
            failed = self._on_failed
            if failed is not None:
                try:
                    failed()
                except Exception:
                    log.exception("failed-climb callback failed")

    def _abandon(self, incoming: Any, *, failed: bool) -> None:
        if self._incoming is incoming:
            self._incoming = None
            self._pending = None
        self._cancel_deadline()
        try:
            asyncio.get_running_loop().create_task(self._halt(incoming))
        except RuntimeError:
            pass
        if failed and self._step_up:
            callback = self._on_failed
            if callback is not None:
                callback()

    async def _halt(self, engine: Any) -> None:
        try:
            await engine.stop()
        except Exception:
            log.exception("stopping an engine after handover")

    def _cancel_deadline(self) -> None:
        handle = self._deadline
        self._deadline = None
        if handle is not None:
            handle.cancel()

    # -- audio the new process has to catch up on --------------------------
    def _remember(self, msg: dict[str, Any]) -> None:
        raw = json.dumps(msg, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        now = time.monotonic()
        self._pcm.append((now, msg, len(raw)))
        self._pcm_bytes += len(raw)
        self._trim_pcm(now)

    def _trim_pcm(self, now: float) -> None:
        while self._pcm and now - self._pcm[0][0] > PCM_WINDOW_S:
            self._pcm_bytes -= self._pcm.popleft()[2]
        while len(self._pcm) > 1 and self._pcm_bytes > PCM_CAP:
            self._pcm_bytes -= self._pcm.popleft()[2]

    def _replay_pcm(self, engine: Any) -> None:
        now = time.monotonic()
        self._trim_pcm(now)
        for _stamp, msg, _size in list(self._pcm):
            engine.send(msg)

    # -- the session already calls these -----------------------------------
    def send(self, msg: dict[str, Any]) -> bool:
        if isinstance(msg, dict) and msg.get("type") == "pcm" and self._replay_only is None:
            self._remember(msg)
        only = self._replay_only
        if only is not None:
            return bool(only.send(msg))
        ok = bool(self._active.send(msg))
        incoming = self._incoming
        if incoming is not None:
            try:
                incoming.send(msg)
            except Exception:
                log.debug("incoming engine rejected a message", exc_info=True)
        return ok

    async def run(self) -> None:
        """Run whichever engine is active, including the one a handover just promoted."""
        self._driving = True
        try:
            while not self._stopped:
                engine = self._active
                if engine._stop and self._incoming is None:
                    return
                task = self._tasks.get(id(engine))
                if task is None:
                    await engine.run()
                else:
                    await task
                if self._stopped or self._active is engine:
                    return
        finally:
            self._driving = False

    def stopping(self) -> None:
        """The room is going away. Viewers may be cut loose; a handover must not do this."""
        self._stopped = True
        self._cancel_deadline()
        self._active.stopping()
        incoming = self._incoming
        if incoming is not None:
            incoming.stopping()

    async def stop(self) -> None:
        self._stopped = True
        self._cancel_deadline()
        await self._active.stop()
        incoming = self._incoming
        if incoming is not None:
            await incoming.stop()

    def describe(self) -> dict[str, Any]:
        base = dict(self._active.describe())
        base["rung"] = self.rung.name if self.rung is not None else None
        base["handover"] = self._pending.name if self._pending is not None else None
        base["switches"] = self._switches
        base["last_switch"] = dict(self._last_switch) if self._last_switch else None
        return base
