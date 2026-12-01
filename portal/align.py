"""Word timing for line-timed lyrics, found from the song's own audio while it plays.

Most lyrics come with a time per line only. The engine then guesses each word's moment (a sweep
over the line), which drifts within the line and snaps back at the next stamp. This module hands
the lyric text and the live audio to the alignment worker (``aligner/worker.py``, its own process
and virtualenv: Demucs for the vocal stem, wav2vec2 MMS_FA for forced alignment) and turns the
word times it sends back into a better score as the song plays.

Where the audio comes from: the same ``pcm`` messages the engine gets, from the room's silent
Sendspin player (16-bit stereo, up to 12 s before it sounds) or Music Assistant's visualizer relay
(8-bit mono, about 5 s ahead). Music Assistant has no way to fetch a whole track that leaves the
queue alone (its preview stops at 30 s), so the audio is collected as it streams. Because it
arrives early, most lines are timed before they are sung; the first line or two of a song are not.

What the rooms see: nothing changes until a line is back. Then the hub re-sends the score with the
same words and new times, at most once a second; the engine plans the rest of the song on them and
leaves what is on screen alone (``Stage.retime``). A line the worker does not trust keeps the line
timing. When every line has had its turn, the result is cached (``cache/aligned``), so the next
play of the song is word-timed from its first line.

Nothing here logs lyric text.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Callable

from .lyrics import LyricLine, Lyrics

log = logging.getLogger("portal.align")

WORD_CONF = 0.8               # confidence given to aligned words (line-level words carry 0.3)
MAX_BACKLOG = 48 << 20        # bytes waiting for the worker; audio beyond this is dropped
RESTART_AFTER = (5.0, 30.0, 120.0, 600.0)


def lyrics_key(track_key: str, lyrics: Lyrics) -> str:
    """Names one alignment: the song and the exact lyric text and stamps it was made for."""
    h = hashlib.sha1(track_key.encode("utf-8"))
    h.update(lyrics.source.encode("utf-8"))
    for line in lyrics.lines:
        h.update(f"{line.t:.3f}\x00{line.text}\x01".encode("utf-8"))
    return h.hexdigest()[:24]


def alignable(lyrics: Lyrics | None) -> bool:
    return (lyrics is not None and lyrics.tier == "line"
            and any(l.text.strip() and not l.words for l in lyrics.lines))


def worker_lines(lyrics: Lyrics) -> list[dict[str, Any]]:
    """The lines to align: index into ``lyrics.lines``, LRC stamp and whitespace-split words (the
    tokens score.build_score uses for a line, so word times map one to one)."""
    out = []
    for i, line in enumerate(lyrics.lines):
        words = line.text.split()
        if words and not line.words:
            out.append({"i": i, "t": float(line.t), "words": words})
    return out


def merge(lyrics: Lyrics, found: dict[int, list[list[float]]]) -> Lyrics:
    """``lyrics`` with word times on the lines in ``found``; other lines keep line timing."""
    lines = []
    for i, line in enumerate(lyrics.lines):
        times = found.get(i)
        tokens = line.text.split()
        if times and len(times) == len(tokens):
            words = [{"w": w, "t": float(t), "e": float(e)} for w, (t, e, *_s) in zip(tokens, times)]
            lines.append(LyricLine(words[0]["t"], line.text, line.e, words))
        else:
            lines.append(LyricLine(line.t, line.text, line.e, None))
    tier = "word" if found else lyrics.tier
    return Lyrics(lyrics.source + "+aligned" if found else lyrics.source, tier, lines,
                  WORD_CONF if found else lyrics.word_conf)


class AlignCache:
    def __init__(self, cache_dir: Path) -> None:
        self.dir = cache_dir

    def _path(self, key: str) -> Path:
        return self.dir / f"{key}.json"

    def get(self, key: str) -> dict[int, list[list[float]]] | None:
        try:
            data = json.loads(self._path(key).read_text())
            return {int(k): v for k, v in data["lines"].items()}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None

    def put(self, key: str, found: dict[int, list[list[float]]]) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            tmp = self._path(key).with_suffix(".tmp")
            tmp.write_text(json.dumps({"made": int(time.time()), "lines": {str(k): v for k, v in found.items()}}))
            tmp.replace(self._path(key))
        except OSError as err:
            log.info("could not store an alignment: %s", type(err).__name__)


Listener = Callable[[str, dict[str, Any]], None]


class AlignService:
    """The worker process, shared by every room. Spawned on first use; restarted with a backoff
    if it dies; never in the way: when it is missing or busy the lyrics just keep line timing."""

    def __init__(self, root: Path, cfg: dict[str, Any]) -> None:
        self.root = root
        self.python = Path(cfg.get("align_python") or root / ".venv-align" / "bin" / "python")
        if not self.python.is_absolute():
            self.python = root / self.python
        # CPU by default: the GPU belongs to the real-time engines and encoders (docs/smoothness.md);
        # 8 threads align a line in about 1.5 s, which keeps ahead of the audio's 12 s lead
        self.device = str(cfg.get("align_device") or "cpu")
        self.threads = int(cfg.get("align_threads") or 8)
        self.enabled = (bool(cfg.get("align", True)) and self.python.exists()
                        and os.environ.get("PORTAL_ALIGN", "1") != "0")
        self.cache = AlignCache(root / "cache" / "aligned")
        self.proc: asyncio.subprocess.Process | None = None
        self.ready = False
        self.worker_device: str | None = None
        self._starting: asyncio.Task | None = None
        self._listeners: dict[str, set[Listener]] = {}
        self._tracks: dict[str, dict[str, Any]] = {}
        self._failures = 0
        self._next_try = 0.0
        self.lines_done = 0
        self.dropped_bytes = 0

    def describe(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "running": self.proc is not None and self.proc.returncode is None,
                "ready": self.ready, "device": self.worker_device, "songs": len(self._tracks),
                "lines_done": self.lines_done}

    # -- process ----------------------------------------------------------------------------
    def _ensure(self) -> None:
        if not self.enabled or self._starting is not None:
            return
        if self.proc is not None and self.proc.returncode is None:
            return
        if time.monotonic() < self._next_try:
            return
        self._starting = asyncio.ensure_future(self._spawn())

    async def _spawn(self) -> None:
        try:
            self.ready = False
            self.proc = await asyncio.create_subprocess_exec(
                str(self.python), "-m", "aligner.worker", "--device", self.device, "--threads", str(self.threads),
                cwd=str(self.root), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=1 << 20)
            log.info("alignment worker started (pid %s)", self.proc.pid)
            for info in self._tracks.values():     # a restart: hand it the songs again
                self._write({"op": "track", **info})
            await self._read(self.proc)
        except (OSError, ValueError) as err:
            log.warning("alignment worker could not start: %s", type(err).__name__)
        finally:
            self.ready = False
            self._failures += 1
            self._next_try = time.monotonic() + RESTART_AFTER[min(self._failures - 1, len(RESTART_AFTER) - 1)]
            self._starting = None

    async def _read(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            op = msg.get("op")
            if op == "ready":
                self.ready = True
                self._failures = 0
                self.worker_device = msg.get("device")
                log.info("alignment worker ready on %s", self.worker_device)
            elif op == "error":
                log.info("alignment worker: %s", msg.get("detail"))
            elif op in ("line", "done"):
                if op == "line":
                    self.lines_done += 1
                for fn in list(self._listeners.get(str(msg.get("key")), ())):
                    try:
                        fn(op, msg)
                    except Exception:
                        log.exception("alignment listener failed")
        code = await proc.wait()
        log.warning("alignment worker exited (%s)", code)

    def _write(self, msg: dict[str, Any]) -> bool:
        proc = self.proc
        if proc is None or proc.returncode is not None or proc.stdin is None or proc.stdin.is_closing():
            return False
        transport = proc.stdin.transport
        if msg.get("op") == "pcm" and transport.get_write_buffer_size() > MAX_BACKLOG:
            self.dropped_bytes += len(msg.get("b64") or "")
            return False
        try:
            proc.stdin.write((json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8"))
        except (ConnectionError, RuntimeError):
            return False
        return True

    async def close(self) -> None:
        proc = self.proc
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), 5)
            except (ProcessLookupError, asyncio.TimeoutError):
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass

    # -- songs ------------------------------------------------------------------------------
    def start(self, key: str, duration: float | None, lyrics: Lyrics, listener: Listener) -> bool:
        if not self.enabled:
            return False
        self._ensure()
        self._listeners.setdefault(key, set()).add(listener)
        if key not in self._tracks:
            self._tracks[key] = {"key": key, "duration": duration, "lines": worker_lines(lyrics)}
            self._write({"op": "track", **self._tracks[key]})
        return True

    def feed(self, key: str, msg: dict[str, Any]) -> None:
        if key not in self._tracks:
            return
        self._ensure()
        self._write({"op": "pcm", "key": key, "t": msg["t"], "rate": msg["rate"],
                     "channels": msg.get("channels", 2), "format": msg.get("format", "s16"), "b64": msg["b64"]})

    def stop(self, key: str, listener: Listener) -> None:
        fns = self._listeners.get(key)
        if fns is not None:
            fns.discard(listener)
            if not fns:
                self._listeners.pop(key, None)
                self._tracks.pop(key, None)
                self._write({"op": "drop", "key": key})


class SongAlignment:
    """One room's alignment of the song it is showing. ``publish(lyrics)`` is called with the
    merged lyrics whenever new lines are in (at most once per ``every`` seconds)."""

    def __init__(self, service: AlignService, track_id: str, key: str, lyrics: Lyrics,
                 duration: float | None, publish: Callable[[Lyrics], None], every: float = 1.0) -> None:
        self.service = service
        self.track_id = track_id
        self.key = key
        self.lyrics = lyrics
        self.publish = publish
        self.every = every
        self.found: dict[int, list[list[float]]] = {}
        self.tried = 0
        self.total = len(worker_lines(lyrics))
        self._handle: asyncio.TimerHandle | None = None
        self._last = 0.0
        self.active = service.start(key, duration, lyrics, self._on_msg)

    def feed(self, msg: dict[str, Any]) -> None:
        if self.active:
            self.service.feed(self.key, msg)

    def close(self) -> None:
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None
        if self.active:
            self.service.stop(self.key, self._on_msg)
            self.active = False

    def _on_msg(self, op: str, msg: dict[str, Any]) -> None:
        if op == "line":
            self.tried += 1
            if msg.get("words"):
                self.found[int(msg["i"])] = msg["words"]
                self._schedule()
        elif op == "done":
            log.info("alignment done: %d of %d lines word-timed", len(self.found), self.total)
            if self.total and len(self.found) >= 0.5 * self.total:
                self.service.cache.put(self.key, self.found)

    def _schedule(self) -> None:
        if self._handle is not None:
            return
        wait = max(0.0, self._last + self.every - time.monotonic())
        self._handle = asyncio.get_running_loop().call_later(wait, self._fire)

    def _fire(self) -> None:
        self._handle = None
        self._last = time.monotonic()
        self.publish(merge(self.lyrics, self.found))
