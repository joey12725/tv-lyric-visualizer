"""The alignment worker: a long-lived process the portal feeds with lyrics and live song audio.

    .venv-align/bin/python -m aligner.worker [--device auto|cuda|cpu] [--threads N]

Protocol: one JSON object per line on stdin and stdout.

In (from the portal)::

    {"op": "track", "key": k, "duration": s, "lines": [{"i": n, "t": s, "words": [str, ...]}, ...]}
    {"op": "pcm", "key": k, "t": s, "rate": hz, "channels": 1|2, "format": "s16"|"u8", "b64": ...}
    {"op": "drop", "key": k}

``t`` of a pcm message is the song time of its first sample; messages may come in any order,
repeat audio already sent (a seek back) or leave holes (a seek forward). Out::

    {"op": "ready", "device": "cuda"}
    {"op": "line", "key": k, "i": n, "words": [[t, e, score], ...] | null}   null: not trustworthy
    {"op": "done", "key": k, "aligned": n, "lines": m}    every line has had its turn
    {"op": "error", "detail": str}                         no lyric text, ever

A line is aligned as soon as all the audio of its window (aligner.core.line_window) is in, earliest
line first. The audio arrives seconds before it is heard, so most lines are timed before they are
sung. Several rooms can play different songs: up to ``MAX_SONGS`` are kept (the oldest goes) and
they take turns, one line each. A ``track`` for a key already held changes nothing.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import queue
import sys
import threading
import time
import traceback

import numpy as np

BLOCK = 0.1                 # coverage is tracked in blocks of this many seconds
MAX_SECONDS = 15 * 60       # longer tracks are aligned for their first fifteen minutes only
COVER = 0.97                # share of a window's blocks that must have audio
MAX_SONGS = 4
SUNG = 11.0                 # a line this far behind the newest audio has been heard already


class Song:
    def __init__(self, key: str, duration: float | None, lines: list[dict]) -> None:
        self.key = key
        self.duration = duration if duration and duration > 0 else None
        self.lines = sorted(lines, key=lambda l: float(l["t"]))
        self.rate: int | None = None
        self.channels = 2
        self.audio: np.ndarray | None = None     # int16 (channels, samples)
        self.cover: np.ndarray | None = None     # bool per BLOCK
        self.pending = list(range(len(self.lines)))
        self.newest = 0.0                        # song time of the end of the newest audio
        self.aligned = 0
        self.windows = []
        from .core import line_window
        for k, ln in enumerate(self.lines):
            nxt = float(self.lines[k + 1]["t"]) if k + 1 < len(self.lines) else None
            self.windows.append(line_window(float(ln["t"]), nxt, len(ln["words"]), self.duration))

    def _ensure(self, rate: int, channels: int) -> None:
        if self.audio is not None and rate == self.rate:
            return
        self.rate = rate
        self.channels = channels
        seconds = min(MAX_SECONDS, (self.duration or 600.0) + 5.0)
        self.audio = np.zeros((channels, int(seconds * rate)), dtype=np.int16)
        self.cover = np.zeros(int(seconds / BLOCK) + 1, dtype=bool)

    def add(self, t: float, rate: int, channels: int, fmt: str, raw: bytes) -> None:
        if rate <= 0 or channels not in (1, 2):
            return
        if fmt == "s16":
            x = np.frombuffer(raw, dtype="<i2")
        elif fmt == "u8":
            x = ((np.frombuffer(raw, dtype=np.uint8).astype(np.int16) - 128) << 8)
        else:
            return
        frames = x.size // channels
        if frames == 0:
            return
        x = x[: frames * channels].reshape(frames, channels).T
        self._ensure(rate, max(channels, self.channels if self.audio is not None else channels))
        if x.shape[0] != self.audio.shape[0]:
            x = np.repeat(x[:1], self.audio.shape[0], axis=0)
        s0 = int(round(t * rate))
        if s0 < 0:
            x, s0 = x[:, -s0:], 0
        s1 = min(s0 + x.shape[1], self.audio.shape[1])
        if s1 <= s0:
            return
        self.audio[:, s0:s1] = x[:, : s1 - s0]
        self.newest = max(self.newest, s1 / rate)
        # a block counts once it is wholly inside audio we have
        b0 = int(np.ceil(s0 / rate / BLOCK - 1e-6))
        b1 = int(np.floor(s1 / rate / BLOCK + 1e-6))
        if b1 > b0:
            self.cover[b0:b1] = True

    def covered(self, a0: float, a1: float) -> bool:
        if self.cover is None:
            return False
        b0, b1 = int(a0 / BLOCK), int(np.ceil(a1 / BLOCK))
        b1 = min(b1, self.cover.size)
        if b1 <= b0:
            return False
        return float(self.cover[b0:b1].mean()) >= COVER

    def window(self, a0: float, a1: float) -> np.ndarray:
        s0, s1 = int(a0 * self.rate), int(a1 * self.rate)
        return self.audio[:, s0:s1].astype(np.float32) / 32768.0


def out(msg: dict) -> None:
    sys.stdout.write(json.dumps(msg, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def reader(q: "queue.Queue[dict | None]") -> None:
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            q.put(json.loads(raw))
        except ValueError:
            continue
    q.put(None)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--device", default="auto")
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--no-sep", action="store_true")
    a = ap.parse_args()
    try:
        os.nice(10)       # the render engines and encoders come first
    except OSError:
        pass
    from .core import Aligner, fill_gaps, line_ok
    al = Aligner(a.device, separate=not a.no_sep, threads=a.threads)
    out({"op": "ready", "device": al.device})
    q: "queue.Queue[dict | None]" = queue.Queue()
    threading.Thread(target=reader, args=(q,), daemon=True).start()
    songs: dict[str, Song] = {}
    turn = 0
    while True:
        # take everything waiting, then do one line of work
        try:
            msg = q.get(timeout=0.25)
        except queue.Empty:
            msg = {}
        batch = [msg]
        while True:
            try:
                batch.append(q.get_nowait())
            except queue.Empty:
                break
        for m in batch:
            if m is None:
                return
            op = m.get("op")
            try:
                if op == "track":
                    key = str(m["key"])
                    if key not in songs:
                        songs[key] = Song(key, m.get("duration"), list(m.get("lines") or []))
                        while len(songs) > MAX_SONGS:
                            songs.pop(next(iter(songs)))
                elif op == "pcm":
                    song = songs.get(str(m.get("key")))
                    if song is not None:
                        song.add(float(m["t"]), int(m["rate"]), int(m.get("channels", 2)),
                                 str(m.get("format", "s16")), base64.b64decode(m["b64"]))
                elif op == "drop":
                    songs.pop(str(m.get("key")), None)
            except Exception as err:      # a bad message must not stop the worker
                out({"op": "error", "detail": f"{op}: {type(err).__name__}"})
        song, k = None, None
        keys = list(songs)
        for n in range(len(keys)):
            cand = songs[keys[(turn + n) % len(keys)]]
            ready = [j for j in cand.pending if cand.covered(*cand.windows[j])]
            if ready:
                # lines still to be sung first, earliest first; when the worker has fallen behind,
                # lines already heard wait (they still count for the cache of the next play)
                ahead = [j for j in ready if float(cand.lines[j]["t"]) > cand.newest - SUNG]
                song, k = cand, min(ahead or ready, key=lambda j: float(cand.lines[j]["t"]))
                turn = (turn + n + 1) % len(keys)
                break
        if song is None:
            continue
        song.pending.remove(k)
        ln = song.lines[k]
        a0, a1 = song.windows[k]
        try:
            words = al.align_line(song.window(a0, a1), song.rate, a0, [str(w) for w in ln["words"]])
        except Exception:
            out({"op": "error", "detail": traceback.format_exc(limit=2).splitlines()[-1][:200]})
            words = None
        if words is not None and line_ok(words, float(ln["t"])):
            words = fill_gaps(words, a0, a1)
            song.aligned += 1
            out({"op": "line", "key": song.key, "i": ln["i"],
                 "words": [[round(w.t, 3), round(w.e, 3), round(w.score, 3)] for w in words]})
        else:
            out({"op": "line", "key": song.key, "i": ln["i"], "words": None})
        if not song.pending:
            out({"op": "done", "key": song.key, "aligned": song.aligned, "lines": len(song.lines)})
        time.sleep(0)


if __name__ == "__main__":
    main()
