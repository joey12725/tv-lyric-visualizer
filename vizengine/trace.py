"""Optional timing trace, for checking lyric timing against the audio the engine was given.

Off unless the environment has ``VIZ_TRACE=<directory>``. Then the engine writes there:

``events.jsonl``   one JSON object a line:
    {"k":"f", "m":media_t, "s":song_t, "w":show_wall, "a":has_audio, "p":playing, "g":glyphs, "tr":track_id,
     "drive":real|gap|meta|paused|idle, "cov":real-PCM coverage 0..1, "rms":level fed to projectM,
     "onset":stage onset, "bass":stage bass}
                    every rendered frame
    {"k":"start"|"land", "s":song_t, "ph":phrase index, "i":word index, "t":the word's time in the
     score, "on":the time the stage aimed at, "unit":"word"|"line", "role":..., "tr":track_id}
                    a word begins to appear / has arrived
``pcm_<n>.npz``     the audio that was stored for a track, written when the store is cleared (track
                    change, source switch) and at exit: ``pcm`` (int16 mono, 44.1 kHz, first sample at
                    song time ``t0``), ``valid`` (packed bits, one per sample), ``track_id``.

No lyric text is written, only indices and times. The audio is the listener's music: point VIZ_TRACE
below ``out/livecache/`` (git-ignored) and nowhere else.
"""

from __future__ import annotations

import json
import os
import threading

def _switch_dir() -> str | None:
    """``cache/viz_trace`` (first line: a directory) turns tracing on for engines started while it
    exists, so a live engine can be traced by restarting the engine alone, not the portal."""
    try:
        from pathlib import Path
        f = Path(__file__).resolve().parent.parent / "cache" / "viz_trace"
        if f.is_file():
            line = f.read_text("utf-8").strip().splitlines()
            return line[0].strip() if line and line[0].strip() else None
    except OSError:
        return None
    return None


DIR = os.environ.get("VIZ_TRACE") or _switch_dir() or None
ON = bool(DIR)
PID = os.getpid()
track_id: str | None = None      # set by the render loop; stamped on every event
_fh = None
_lock = threading.Lock()
_seq = 0


def _file():
    global _fh
    if _fh is None:
        os.makedirs(DIR, exist_ok=True)
        _fh = open(os.path.join(DIR, "events.jsonl"), "a", buffering=1 << 16)
    return _fh


def event(kind: str, **fields) -> None:
    if not ON:
        return
    fields["k"] = kind
    fields.setdefault("tr", track_id)
    fields.setdefault("pid", PID)
    try:
        with _lock:
            _file().write(json.dumps(fields, separators=(",", ":"), default=float) + "\n")
    except (OSError, TypeError, ValueError):
        pass


def flush() -> None:
    if _fh is not None:
        try:
            with _lock:
                _fh.flush()
        except OSError:
            pass


def dump_pcm(blocks: dict, tid, block_len: int, rate: int, wait: bool = False) -> None:
    """Write a PCM store's blocks ({index: (float32 (n, 2), bool (n,))}) on a background thread.

    The caller must not write to these arrays again (PCMStore.clear drops them)."""
    global _seq
    if not ON or not blocks or tid in (None, "demo"):
        return
    _seq += 1
    seq = _seq
    blocks = dict(blocks)

    def work() -> None:
        try:
            import numpy as np
            lo, hi = min(blocks), max(blocks)
            pcm = np.zeros((hi - lo + 1) * block_len, np.int16)
            valid = np.zeros((hi - lo + 1) * block_len, bool)
            for b, (x, v) in blocks.items():
                a = (b - lo) * block_len
                pcm[a:a + block_len] = np.clip(x.mean(axis=1) * 32767.0, -32768, 32767).astype(np.int16)
                valid[a:a + block_len] = v
            os.makedirs(DIR, exist_ok=True)
            np.savez_compressed(os.path.join(DIR, f"pcm_{os.getpid()}_{seq:03d}.npz"), pcm=pcm,
                                valid=np.packbits(valid), t0=lo * block_len / rate, rate=rate, track_id=str(tid))
            event("pcm_dump", n=seq, tr=str(tid), t0=lo * block_len / rate, seconds=float(valid.sum()) / rate)
            flush()
        except Exception as exc:       # a trace must never hurt the stream
            event("pcm_dump_failed", error=repr(exc))

    th = threading.Thread(target=work, name="trace-pcm", daemon=not wait)
    th.start()
    if wait:
        th.join(20)
