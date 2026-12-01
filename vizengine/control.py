"""Control input (JSON lines on stdin) and status output ("@@ " JSON lines on stderr).

Messages are parsed on a reader thread and applied by the render thread between frames, so no GL
or stage code ever runs off the main thread.
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time

EOF_MESSAGE = {"type": "_eof"}


class ControlReader:
    """Reads newline-delimited JSON objects from a file descriptor on a daemon thread."""

    def __init__(self, fd: int = 0, max_queue: int = 4096) -> None:
        self._fd = fd
        self._q: queue.Queue = queue.Queue(max_queue)
        self._thread = threading.Thread(target=self._run, name="control-reader", daemon=True)
        self.eof = False

    def start(self) -> "ControlReader":
        self._thread.start()
        return self

    def _run(self) -> None:
        try:
            with os.fdopen(self._fd, "rb", buffering=0, closefd=False) as raw:
                buf = b""
                while True:
                    chunk = raw.read(1 << 16)
                    if not chunk:
                        break
                    buf += chunk
                    *lines, buf = buf.split(b"\n")
                    for line in lines:
                        self._push(line)
                if buf.strip():
                    self._push(buf)
        except Exception as exc:  # pragma: no cover
            log(f"control reader stopped: {exc!r}")
        self.eof = True
        self._q.put(EOF_MESSAGE)

    def _push(self, line: bytes) -> None:
        line = line.strip()
        if not line:
            return
        try:
            msg = json.loads(line)
        except ValueError:
            log(f"control: not JSON: {line[:80]!r}")
            return
        if not isinstance(msg, dict) or "type" not in msg:
            log(f"control: ignored (no type): {line[:80]!r}")
            return
        self._q.put(msg)   # blocks when the render thread is far behind: back-pressure on the pipe

    def drain(self, limit: int = 256) -> list[dict]:
        out = []
        while len(out) < limit:
            try:
                out.append(self._q.get_nowait())
            except queue.Empty:
                break
        return out


SLEW_RATE = 0.05      # a correction of the song clock is eased in at most 5 % faster/slower
SNAP_S = 0.25         # ...unless it is bigger than this (a seek): then it is taken at once


class Transport:
    """Where the song is. ``position`` was true at unix wall time ``at``.

    While a track plays, the song time drawn in a frame is ``wall - anchor`` (plus the user's
    offset). Music Assistant's position reports wobble by a few to a few tens of milliseconds;
    taking each one at once would step the song time between two frames, which shows as a jerk
    in the lyric motion and the audio response. Small corrections (under ``SNAP_S``) of the
    same playing track are therefore eased in: the anchor in use moves toward the reported one
    by at most ``SLEW_RATE`` of the elapsed time, so the song clock runs at most 5 % fast or
    slow until it has caught up. A new track, a pause or resume, and anything larger (a seek)
    are taken at once.
    """

    def __init__(self) -> None:
        self.playing = False
        self.position = 0.0
        self.at = time.time()
        self.track_id: str | None = None
        self.offset = 0.0          # seconds, added to the song time (user lyric/AV offset)
        self._anchor: float | None = None      # anchor in use (song zero, unix wall time)
        self._target: float | None = None      # anchor last reported
        self._last_wall: float | None = None   # wall time of the last song_time() call
        self.snaps = 0                         # corrections taken at once (seeks, new tracks)
        self.slews = 0                         # corrections eased in

    def update(self, msg: dict) -> bool:
        """Apply a transport message. Returns True when the track changed."""
        changed = "track_id" in msg and msg.get("track_id") != self.track_id
        was_playing = self.playing
        if "track_id" in msg:
            self.track_id = msg.get("track_id")
        self.playing = bool(msg.get("playing", self.playing))
        self.position = float(msg.get("position", self.position) or 0.0)
        self.at = float(msg.get("at") or time.time())
        target = self.at - self.position
        if (self.playing and was_playing and not changed and self._anchor is not None
                and abs(target - self._anchor) < SNAP_S):
            if abs(target - self._anchor) > 1e-4:
                self.slews += 1
            self._target = target          # eased in by song_time()
        else:
            if self.playing and (self._anchor is None or abs(target - self._anchor) > 1e-4):
                self.snaps += 1
            self._anchor = self._target = target
            self._last_wall = None
        return changed

    def song_time(self, wall: float) -> float:
        """Song position (seconds) that will be sounding at unix wall time ``wall``."""
        if not self.playing:
            return self.position + self.offset
        if self._anchor is None:
            self._anchor = self._target = self.at - self.position
        if self._target is not None and self._target != self._anchor:
            if self._last_wall is None:
                step = 0.0
            else:
                step = max(0.0, wall - self._last_wall) * SLEW_RATE
            diff = self._target - self._anchor
            self._anchor = self._target if abs(diff) <= step else self._anchor + step * (1 if diff > 0 else -1)
        if self._last_wall is None or wall > self._last_wall:
            self._last_wall = wall
        return wall - self._anchor + self.offset

    @property
    def easing_ms(self) -> float:
        """How far the song clock still is from the last report (ms; positive = behind)."""
        if self._anchor is None or self._target is None:
            return 0.0
        return round((self._anchor - self._target) * 1000.0, 2)


_err_lock = threading.Lock()


def status(obj: dict) -> None:
    """Write one status line: '@@ ' + compact JSON, on stderr."""
    line = "@@ " + json.dumps(obj, separators=(",", ":"), default=_json_default) + "\n"
    with _err_lock:
        try:
            sys.stderr.write(line)
            sys.stderr.flush()
        except (BrokenPipeError, ValueError):
            pass


def log(text: str) -> None:
    """Plain log text on stderr (anything not starting with '@@ ')."""
    with _err_lock:
        try:
            sys.stderr.write(f"[engine] {text}\n")
            sys.stderr.flush()
        except (BrokenPipeError, ValueError):
            pass


def _json_default(o):
    try:
        return float(o)
    except Exception:
        return str(o)
