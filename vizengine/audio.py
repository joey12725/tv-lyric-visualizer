"""Audio addressed by SONG TIME.

``PCMStore``   float32 stereo at 44.1 kHz, written in chunks at any song time, read back for any
               [t0, t1). Missing stretches read as silence with a coverage figure.
``Fallback``   older synthetic pattern, kept for callers that build one directly. The feed no
               longer uses it: silence, pause and gaps get a calm bed, and a metadata-only
               track gets a kick only on a lyric-aligned grid.
``Analyzer``   per-frame features for the lyric stage (bass, mid, treb, energy, onset).
``BeatTracker`` period and phase from real PCM when the score has no beat times.
``AudioFeed``  drive state per frame (real / gap / meta / paused / idle) and the PCM for projectM.

Nothing here plays sound. The music plays on the TV; this is only what the visuals listen to.
"""

from __future__ import annotations

import base64
import bisect
import math

import numpy as np

from . import SAMPLE_RATE, trace

SR = SAMPLE_RATE
_BLOCK = SR  # one second per block


# --------------------------------------------------------------------------- store


class PCMStore:
    """Sparse PCM keyed by song time. One-second blocks, each with a per-sample validity mask."""

    def __init__(self, max_seconds: float = 900.0) -> None:
        self._blocks: dict[int, tuple[np.ndarray, np.ndarray]] = {}
        self.max_blocks = int(max_seconds)
        self.track_id: str | None = None
        self.version = 0  # bumps on every write/clear

    def clear(self, track_id: str | None = None) -> None:
        if trace.ON:
            trace.dump_pcm(self._blocks, self.track_id, _BLOCK, SR)
            self._blocks = {}
        self._blocks.clear()
        self.track_id = track_id
        self.version += 1

    @property
    def seconds_stored(self) -> float:
        return float(sum(int(v.sum()) for _, v in self._blocks.values())) / SR

    def span(self) -> tuple[float, float] | None:
        if not self._blocks:
            return None
        return min(self._blocks) * _BLOCK / SR, (max(self._blocks) + 1) * _BLOCK / SR

    def write(self, t: float, samples: np.ndarray) -> None:
        """Store ``samples`` (n,) mono or (n, 2) stereo float32 with first sample at song time t."""
        x = np.asarray(samples, dtype=np.float32)
        if x.ndim == 1:
            x = np.stack([x, x], axis=1)
        elif x.shape[1] == 1:
            x = np.repeat(x, 2, axis=1)
        elif x.shape[1] > 2:
            x = x[:, :2]
        start = int(round(t * SR))
        if start < 0:  # audio before the start of the song is dropped
            x = x[-start:]
            start = 0
        n = len(x)
        pos = 0
        while pos < n:
            b, off = divmod(start + pos, _BLOCK)
            take = min(_BLOCK - off, n - pos)
            blk = self._blocks.get(b)
            if blk is None:
                blk = (np.zeros((_BLOCK, 2), np.float32), np.zeros(_BLOCK, bool))
                self._blocks[b] = blk
            blk[0][off:off + take] = x[pos:pos + take]
            blk[1][off:off + take] = True
            pos += take
        self.version += 1
        if len(self._blocks) > self.max_blocks:
            for key in sorted(self._blocks)[: len(self._blocks) - self.max_blocks]:
                del self._blocks[key]

    def write_message(self, msg: dict) -> None:
        """Handle a control-channel {"type":"pcm", t, rate, channels, format, b64} message."""
        raw = base64.b64decode(msg.get("b64", ""))
        fmt = msg.get("format", "s16")
        ch = int(msg.get("channels", 1)) or 1
        rate = int(msg.get("rate", SR)) or SR
        if fmt == "u8":
            x = (np.frombuffer(raw, np.uint8).astype(np.float32) - 128.0) / 128.0
        elif fmt == "s16":
            x = np.frombuffer(raw[: len(raw) // 2 * 2], "<i2").astype(np.float32) / 32768.0
        elif fmt == "f32":
            x = np.frombuffer(raw[: len(raw) // 4 * 4], "<f4").astype(np.float32)
        else:
            raise ValueError(f"unknown pcm format {fmt!r}")
        x = x[: len(x) // ch * ch].reshape(-1, ch)
        if rate != SR and len(x) > 1:
            n_out = max(1, int(round(len(x) * SR / rate)))
            src = np.linspace(0.0, len(x) - 1, n_out)
            idx = np.arange(len(x))
            x = np.stack([np.interp(src, idx, x[:, c]) for c in range(x.shape[1])], axis=1).astype(np.float32)
        tid = msg.get("track_id")
        if tid is not None and tid != self.track_id:
            self.clear(tid)
        self.write(float(msg.get("t", 0.0)), x)

    def read(self, t0: float, t1: float) -> tuple[np.ndarray, float]:
        """Samples for [t0, t1) as (n, 2) float32 and the fraction of them that is real audio."""
        s0 = int(round(t0 * SR))
        n = max(0, int(round(t1 * SR)) - s0)
        return self.read_samples(s0, n)

    def read_samples(self, s0: int, n: int, out: np.ndarray | None = None) -> tuple[np.ndarray, float]:
        if out is None or out.shape != (n, 2) or out.dtype != np.float32:
            out = np.zeros((n, 2), np.float32)
        else:
            out.fill(0.0)
        if n == 0:
            return out, 0.0
        have = 0
        pos = 0
        while pos < n:
            s = s0 + pos
            if s < 0:
                step = min(-s, n - pos)
                pos += step
                continue
            b, off = divmod(s, _BLOCK)
            take = min(_BLOCK - off, n - pos)
            blk = self._blocks.get(b)
            if blk is not None:
                valid = blk[1][off:off + take]
                cnt = int(valid.sum())
                if cnt == take:
                    out[pos:pos + take] = blk[0][off:off + take]
                elif cnt:
                    out[pos:pos + take][valid] = blk[0][off:off + take][valid]
                have += cnt
            pos += take
        return out, have / n


# --------------------------------------------------------------------------- beat grid


class BeatGrid:
    """Beat and bar phase from whatever the score has: beats, downbeats, bpm, or nothing."""

    def __init__(self, score: dict | None = None) -> None:
        score = score or {}
        self.beats = self._grid(score.get("beats"))
        self.downbeats = self._grid(score.get("downbeats"))
        bpm = score.get("bpm")
        self.bpm = float(bpm) if bpm else None
        if self.bpm is None and len(self.beats) >= 4:
            d = np.diff(self.beats)
            med = float(np.median(d))
            if med > 0.05:
                self.bpm = 60.0 / med
        self.period = 60.0 / self.bpm if self.bpm else None
        self.has_beats = bool(self.beats) or self.period is not None

    @staticmethod
    def _grid(values) -> list[float]:
        """Sorted finite times at least 1 ms apart (a repeated beat would make a zero-length beat)."""
        out: list[float] = []
        for b in sorted(float(v) for v in (values or [])):
            if math.isfinite(b) and (not out or b - out[-1] > 1e-3):
                out.append(b)
        return out

    @staticmethod
    def _phase(grid: list[float], t: float, period: float | None) -> tuple[float, int] | None:
        if len(grid) < 2:
            return None
        i = bisect.bisect_right(grid, t) - 1
        if i < 0:
            p = period or (grid[1] - grid[0])
            k = math.floor((t - grid[0]) / p)
            return ((t - grid[0]) / p - k), k
        if i >= len(grid) - 1:
            p = period or (grid[-1] - grid[-2])
            x = (t - grid[-1]) / p
            return x - math.floor(x), len(grid) - 1 + int(math.floor(x))
        span = grid[i + 1] - grid[i]
        return ((t - grid[i]) / span if span > 1e-6 else 0.0), i

    def beat(self, t: float) -> tuple[float, int]:
        """(phase 0..1 within the current beat, beat index). (0, 0) when nothing is known."""
        r = self._phase(self.beats, t, self.period)
        if r is not None:
            return r
        if self.period:
            x = t / self.period
            return x - math.floor(x), int(math.floor(x))
        return 0.0, 0

    def bar(self, t: float) -> float:
        r = self._phase(self.downbeats, t, self.period * 4 if self.period else None)
        if r is not None:
            return r[0]
        ph, idx = self.beat(t)
        if not self.has_beats:
            return 0.0
        return ((idx % 4) + ph) / 4.0

    def beat_times(self, t0: float, t1: float) -> list[tuple[float, int]]:
        """(time, index) of beats in [t0, t1)."""
        out: list[tuple[float, int]] = []
        if self.beats:
            lo = bisect.bisect_left(self.beats, t0)
            hi = bisect.bisect_left(self.beats, t1)
            out = [(self.beats[i], i) for i in range(lo, hi)]
            # extend past either end of the list on the bpm grid
            if self.period:
                if t0 < self.beats[0]:
                    k = math.ceil((t0 - self.beats[0]) / self.period)
                    while self.beats[0] + k * self.period < min(t1, self.beats[0]) - 1e-9:
                        out.append((self.beats[0] + k * self.period, k))
                        k += 1
                if t1 > self.beats[-1]:
                    k = max(1, math.ceil((t0 - self.beats[-1]) / self.period))
                    while self.beats[-1] + k * self.period < t1:
                        out.append((self.beats[-1] + k * self.period, len(self.beats) - 1 + k))
                        k += 1
            return sorted(out)
        if self.period:
            k = math.ceil(t0 / self.period - 1e-9)
            while k * self.period < t1:
                out.append((k * self.period, k))
                k += 1
        return out


# --------------------------------------------------------------------------- fallback synth

_NOISE_LEN = SR * 8
_rng = np.random.default_rng(20261128)
_NOISE = _rng.uniform(-1.0, 1.0, _NOISE_LEN).astype(np.float32)
# a duller copy for the "gentle" bed (low-passed once at import)
_SOFT = np.convolve(_NOISE, np.hanning(64) / np.hanning(64).sum(), mode="same").astype(np.float32)


class Fallback:
    """Synthetic stand-in audio so the visual keeps moving when the real PCM is missing.

    A pure function of song time (and the beat grid), so offline renders are repeatable. Level is
    deliberately modest: it should read as "idling", not as a fake drop.
    """

    def __init__(self, grid: BeatGrid | None = None) -> None:
        self.grid = grid or BeatGrid()

    def render(self, s0: int, n: int) -> np.ndarray:
        idx = (s0 + np.arange(n)) % _NOISE_LEN
        t = (s0 + np.arange(n)) / SR
        if not self.grid.has_beats:
            # gentle: slowly breathing filtered noise plus a low hum that wanders
            breath = 0.55 + 0.45 * np.sin(2 * math.pi * 0.11 * t) * np.sin(2 * math.pi * 0.037 * t + 1.3)
            bed = _SOFT[idx] * 0.9 * breath
            hum = 0.18 * np.sin(2 * math.pi * (58.0 + 6.0 * np.sin(2 * math.pi * 0.05 * t)) * t) * (0.6 + 0.4 * np.sin(2 * math.pi * 0.23 * t))
            air = _NOISE[idx] * 0.03 * (0.5 + 0.5 * np.sin(2 * math.pi * 0.31 * t + 0.7))
            left = bed + hum + air
            right = bed * 0.8 + hum - air
            return np.stack([left, right], axis=1).astype(np.float32)

        t0, t1 = s0 / SR, (s0 + n) / SR
        period = self.grid.period or 0.5
        out = _SOFT[idx] * 0.25 * (0.6 + 0.4 * np.sin(2 * math.pi * t / (period * 8)))
        hat = np.zeros(n, np.float32)
        for bt, bi in self.grid.beat_times(t0 - 0.6, t1):
            d = t - bt
            m = (d >= 0) & (d < 0.5)
            if m.any():
                dd = d[m]
                accent = 1.0 if bi % 4 == 0 else 0.75
                out[m] += accent * 0.8 * np.exp(-dd * 16.0) * np.sin(2 * math.pi * (48.0 + 70.0 * np.exp(-dd * 30.0)) * dd)
            d2 = t - (bt + period * 0.5)  # off-beat hat
            m2 = (d2 >= 0) & (d2 < 0.08)
            if m2.any():
                hat[m2] += 0.22 * np.exp(-d2[m2] * 70.0)
        hats = hat * _NOISE[idx]
        left = out + hats
        right = out - hats * 0.7
        return np.stack([left, right], axis=1).astype(np.float32)


# --------------------------------------------------------------------------- analysis

_NFFT = 2048
_WINDOW = np.hanning(_NFFT).astype(np.float32)
_FREQS = np.fft.rfftfreq(_NFFT, 1.0 / SR)
_BANDS = {
    "bass": (_FREQS >= 30) & (_FREQS < 250),
    "mid": (_FREQS >= 250) & (_FREQS < 2500),
    "treb": (_FREQS >= 2500) & (_FREQS < 12000),
}


def _squash(x: float) -> float:
    """Map a ratio-to-average (1.0 = typical) to 0..1: 0 -> 0, 1 -> 0.5, large -> 1."""
    return x / (1.0 + x) if x > 0 else 0.0


class Analyzer:
    """Stateful per-frame features. Call ``step`` once per rendered frame, in time order.

    Band levels are instantaneous band amplitude divided by a slow running average of the same
    band (so they adapt to quiet and loud tracks alike), squashed to 0..1 with 0.5 meaning
    "typical for this song". ``onset`` is positive spectral flux relative to its own running
    average, with a fast decay so one hit reads as a spike of a few frames. ``energy`` is a
    ~0.4 s smoothed loudness on an absolute scale (0 = silence, about 0.75 = a loud, dense mix).
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._avg = {k: 0.0 for k in _BANDS}
        self._env = {k: 0.0 for k in _BANDS}
        self._prev_mag: np.ndarray | None = None
        self._flux_avg = 0.0
        self._onset = 0.0
        self._energy = 0.0
        self._last_t: float | None = None
        self._primed = False

    def step(self, window: np.ndarray, song_t: float, dt: float) -> dict:
        """``window``: (>=2048, 2) float32 ending at the frame's song time."""
        if self._last_t is not None and abs(song_t - self._last_t - dt) > max(0.25, 4 * dt):
            # seek / loop / track change: keep the slow averages, forget the frame-to-frame state
            self._prev_mag = None
        self._last_t = song_t
        dt = max(dt, 1e-3)

        mono = window[-_NFFT:].mean(axis=1) if len(window) >= _NFFT else np.zeros(_NFFT, np.float32)
        mag = np.abs(np.fft.rfft(mono * _WINDOW)) / (_NFFT / 4)
        rms = float(np.sqrt(np.mean(mono * mono)))

        feats: dict = {}
        k_slow = 1.0 - math.exp(-dt / 6.0)
        for name, mask in _BANDS.items():
            amp = float(np.sqrt(np.mean(mag[mask] ** 2)))
            if not self._primed:
                self._avg[name] = amp
            self._avg[name] += (amp - self._avg[name]) * k_slow
            ratio = amp / (self._avg[name] + 1e-5)
            target = _squash(ratio) if amp > 1e-5 else 0.0
            # fast attack, ~120 ms release
            env = self._env[name]
            k = 1.0 - math.exp(-dt / (0.012 if target > env else 0.12))
            env += (target - env) * k
            self._env[name] = env
            feats[name] = float(min(1.0, max(0.0, env)))

        if self._prev_mag is not None:
            flux = float(np.maximum(mag - self._prev_mag, 0.0)[4:600].sum())
        else:
            flux = 0.0
        self._prev_mag = mag
        if not self._primed:
            self._flux_avg = flux
        self._flux_avg += (flux - self._flux_avg) * (1.0 - math.exp(-dt / 3.0))
        hit = max(0.0, flux / (self._flux_avg + 1e-4) - 1.5) / 2.5
        self._onset = max(min(1.0, hit), self._onset * math.exp(-dt / 0.09))
        feats["onset"] = float(min(1.0, self._onset))

        loud = 1.0 - math.exp(-rms * 4.5)
        self._energy += (loud - self._energy) * (1.0 - math.exp(-dt / 0.4))
        feats["energy"] = float(self._energy)
        feats["rms"] = rms
        self._primed = True
        return feats

    def seed(self, window: np.ndarray) -> None:
        """Make the next ``step`` compare against this window, so a source change is not a flux spike."""
        mono = window[-_NFFT:].mean(axis=1) if len(window) >= _NFFT else np.zeros(_NFFT, np.float32)
        self._prev_mag = np.abs(np.fft.rfft(mono * _WINDOW)) / (_NFFT / 4)
        self._onset = 0.0

    def sync_level(self, feats: dict) -> None:
        """Hold the smoothed levels at what the feed is actually publishing (calm states skip ``step``)."""
        for name in _BANDS:
            if name in feats:
                self._env[name] = float(feats[name])
        if "energy" in feats:
            self._energy = float(feats["energy"])
        self._onset = 0.0


# --------------------------------------------------------------------------- calm bed
#
# Integer-Hz partials locked to the 30 fps hop (1470 samples): every frame sees the same
# waveform, so projectM's bass/mid/treb do not jitter. Slow swells and a soft detuned band
# sit on periods that divide 210 s, and the sample clock is folded into that same 210 s, so
# a multi-hour idle cannot drift or overflow.

_FOLD_S = 210.0
_FOLD_N = 210 * SR
_BED_GAIN = 1.32
# freq, amplitude, swell period (s), swell phase. Every freq is a multiple of 30 Hz.
_BED = (
    (60.0, 0.034, 14.0, 0.2),
    (90.0, 0.022, 14.0, 1.1),
    (150.0, 0.012, 21.0, 0.4),
    (240.0, 0.008, 21.0, 1.7),
    (420.0, 0.006, 30.0, 0.6),
    (720.0, 0.0045, 30.0, 2.2),
    (1200.0, 0.0035, 15.0, 1.3),
    (1800.0, 0.0028, 15.0, 0.5),
    (2700.0, 0.0022, 10.0, 2.4),
    (4200.0, 0.0030, 35.0, 0.8),
    (6300.0, 0.0022, 35.0, 1.9),
    (8400.0, 0.0018, 14.0, 0.3),
    (10200.0, 0.0014, 21.0, 1.5),
)
# freq, amplitude, detune (cycles per 210 s, so the fold is exact), swell period, phase.
_BED_DETUNE = (
    (330.0, 0.0016, 10.0 / _FOLD_S, 15.0, 0.4),
    (990.0, 0.0011, 14.0 / _FOLD_S, 21.0, 1.6),
    (2100.0, 0.0008, 15.0 / _FOLD_S, 30.0, 2.1),
    (5100.0, 0.0007, 21.0 / _FOLD_S, 14.0, 0.9),
    (9000.0, 0.0005, 10.0 / _FOLD_S, 35.0, 1.4),
)
_BED_RMS = 0.042  # about -27.5 dBFS; stage energy then sits near 0.16


def _sample_index(t: float) -> int:
    if not math.isfinite(t):
        return 0
    return int(round(float(t) * SR))


def _calm_bed(sample_end: int, n: int) -> np.ndarray:
    """Stereo bed for the ``n`` samples ending at absolute sample ``sample_end`` (any epoch)."""
    if n <= 0:
        return np.zeros((0, 2), np.float32)
    idx = (int(sample_end) - n + np.arange(n, dtype=np.int64)) % _FOLD_N
    t = idx.astype(np.float64) / SR
    left = np.zeros(n, np.float64)
    right = np.zeros(n, np.float64)
    two_pi = 2.0 * math.pi
    for freq, amp, per, ph in _BED:
        sw = 1.0 + 0.06 * np.sin(two_pi * t / per + ph)
        phase = freq * t
        s = np.sin(two_pi * phase)
        left += amp * sw * s
        right += amp * sw * np.sin(two_pi * phase + 0.35)
    for freq, amp, df, per, ph in _BED_DETUNE:
        sw = 1.0 + 0.10 * np.sin(two_pi * t / per + ph)
        left += amp * sw * np.sin(two_pi * (freq + df) * t)
        right += amp * sw * np.sin(two_pi * (freq - df) * t + 0.2)
    left *= _BED_GAIN
    right *= _BED_GAIN
    return np.ascontiguousarray(np.stack([left, right], axis=1).astype(np.float32))


def _calm_features(clock: float) -> dict:
    """Stage levels for the bed: moderate, slow, onset exactly zero. Clock is folded."""
    c = math.fmod(clock, _FOLD_S) if math.isfinite(clock) else 0.0
    if c < 0.0:
        c += _FOLD_S
    return {
        "bass": 0.44 + 0.04 * math.sin(2 * math.pi * c / 17.0),
        "mid": 0.42 + 0.035 * math.sin(2 * math.pi * c / 23.0 + 1.2),
        "treb": 0.40 + 0.03 * math.sin(2 * math.pi * c / 29.0 + 0.4),
        "energy": 0.155 + 0.02 * math.sin(2 * math.pi * c / 21.0 + 0.8),
        "onset": 0.0,
    }


def _fold_bpm(bpm, lo: float, hi: float) -> float | None:
    """Halve or double until ``bpm`` sits in [lo, hi]. None when it is not a usable tempo."""
    try:
        bpm = float(bpm)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(bpm) or bpm <= 0:
        return None
    for _ in range(8):
        if bpm > hi:
            bpm *= 0.5
        elif bpm < lo:
            bpm *= 2.0
        else:
            return bpm
    return None


_SECTION_GAIN = {
    "chorus": 1.0, "drop": 1.0, "verse": 0.62, "intro": 0.38, "outro": 0.34,
    "bridge": 0.42, "breakdown": 0.40, "pre-chorus": 0.72, "prechorus": 0.72,
    "build": 0.70, "buildup": 0.70,
}

# one kick, reused at every beat. No hats, no fills: a metadata grid is not a drummer.
_KICK_N = int(0.28 * SR)
_d = np.arange(_KICK_N, dtype=np.float64) / SR
_KICK = (np.exp(-_d * 9.5) * np.sin(2 * math.pi * np.cumsum(46.0 + 80.0 * np.exp(-_d * 26.0)) / SR)).astype(np.float32)
del _d


def _lyric_onsets(score: dict | None) -> list[tuple[float, float]]:
    """(time, weight) of lyric onsets. A line start weighs more than a word."""
    out: list[tuple[float, float]] = []
    for line in (score or {}).get("lines") or []:
        if not isinstance(line, dict):
            continue
        lt = line.get("t")
        if isinstance(lt, (int, float)) and math.isfinite(float(lt)):
            out.append((float(lt), 3.0))
        for word in line.get("words") or []:
            if not isinstance(word, dict):
                continue
            wt = word.get("t")
            if isinstance(wt, (int, float)) and math.isfinite(float(wt)):
                out.append((float(wt), 1.0))
    return out


def _align_phase(onsets: list[tuple[float, float]], period: float) -> float:
    """Beat offset maximising sum of weight * cos(2π (t - φ) / period)."""
    ang = 2.0 * math.pi / period
    a = 0.0
    b = 0.0
    for t, w in onsets:
        a += w * math.cos(ang * t)
        b += w * math.sin(ang * t)
    if a == 0.0 and b == 0.0:
        return 0.0
    phi = math.atan2(b, a) / ang
    phi = math.fmod(phi, period)
    if phi < 0.0:
        phi += period
    return phi


def _phase_confidence(onsets: list[tuple[float, float]], period: float) -> float:
    """How well the lyric onsets agree on one beat phase: the weighted resultant length, 0..1.

    Word-timed lyrics on the beat give 0.3 and more; line-timed lyrics (a line's timestamp is a
    few tenths off the singing) or rubato land near 0.1, where a phase would be a guess."""
    if not onsets or period <= 0.0:
        return 0.0
    ang = 2.0 * math.pi / period
    a = sum(w * math.cos(ang * t) for t, w in onsets)
    b = sum(w * math.sin(ang * t) for t, w in onsets)
    tot = sum(w for _, w in onsets)
    return math.hypot(a, b) / tot if tot > 0 else 0.0


def _place_swell(win: np.ndarray, song_t: float, offset: float, period: float, depth: float) -> None:
    """Breathe the bed at the tempo: a smooth gain swell, no transient (phase is a guess)."""
    n = len(win)
    if period <= 0.0 or depth <= 0.0 or n == 0:
        return
    t = (int(round(song_t * SR)) - n + np.arange(n)) / SR
    g = 1.0 + depth * np.cos(2.0 * math.pi * (t - offset) / period)
    win *= g[:, None].astype(np.float32)


_PHASE_SURE = 0.25


def _section_gain(score: dict | None, t: float) -> float:
    best_t = -1e18
    gain = 0.6
    for sec in (score or {}).get("sections") or []:
        if not isinstance(sec, dict):
            continue
        st = sec.get("t")
        if not isinstance(st, (int, float)) or not math.isfinite(float(st)):
            continue
        st = float(st)
        if st <= t and st >= best_t:
            best_t = st
            gain = _SECTION_GAIN.get(str(sec.get("type") or "").lower(), 0.6)
    return gain


def _place_kicks(win: np.ndarray, song_t: float, offset: float, period: float, amp: float) -> None:
    """Add the same kick at every beat inside ``win`` (the samples ending at ``song_t``)."""
    if period <= 0.0 or amp <= 0.0 or len(win) == 0:
        return
    n = len(win)
    end = int(round(song_t * SR))
    s0 = end - n
    t1 = end / SR
    k = math.floor((s0 / SR - 0.30 - offset) / period) - 1
    last = k + int(math.ceil((t1 - (s0 / SR - 0.30)) / period)) + 3
    m = len(_KICK)
    while k <= last:
        bt = offset + k * period
        k += 1
        if bt >= t1:
            break
        i0 = int(round(bt * SR)) - s0
        if i0 >= n or i0 + m <= 0:
            continue
        lo = max(0, i0)
        hi = min(n, i0 + m)
        seg = _KICK[lo - i0:hi - i0] * np.float32(amp)
        win[lo:hi, 0] += seg
        win[lo:hi, 1] += seg * np.float32(0.96)


# --------------------------------------------------------------------------- beat tracker

_BT_HOP = 512          # 11.61 ms at 44.1 kHz
_BT_NFFT = 1024
_BT_HOP_S = _BT_HOP / SR
_BT_WIN = np.hanning(_BT_NFFT).astype(np.float32)
_BT_FREQS = np.fft.rfftfreq(_BT_NFFT, 1.0 / SR).astype(np.float32)
_BT_W = np.clip(
    np.exp(-((_BT_FREQS - 70.0) / 110.0) ** 2) + 0.25 * np.exp(-((_BT_FREQS - 250.0) / 220.0) ** 2),
    0.015, None,
).astype(np.float32)
_BT_W[_BT_FREQS > 5000] *= np.float32(0.05)
_BT_MIN_CONF = 0.35


class BeatTracker:
    """Period and phase from stored PCM, updated about once a second of song time.

    The score's bpm is a prior: a doubled or halved value is folded back onto the
    autocorrelation peak inside 0.3-1.0 s. Phase moves at most ~20 ms per update unless
    the same large error shows up twice.
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._mag_cache: dict[int, np.ndarray] = {}
        self.period: float | None = None
        self.anchor = 0.0          # song time of one beat
        self.conf = 0.0
        self._last_t: float | None = None
        self._pending: float | None = None

    def nudge(self) -> None:
        """A seek: remeasure soon, but keep the lock (song time is still absolute)."""
        self._last_t = None
        self._pending = None

    @property
    def confident(self) -> bool:
        return self.period is not None and self.conf >= _BT_MIN_CONF

    def phase(self, t: float) -> tuple[float, int]:
        """(phase 0..1, beat index) at song time ``t``."""
        if not self.period:
            return 0.0, 0
        x = (t - self.anchor) / self.period
        i = math.floor(x)
        return x - i, int(i)

    def maybe(self, store: PCMStore, song_t: float, bpm) -> None:
        if self._last_t is not None and 0.0 <= song_t - self._last_t < 0.95:
            return
        self._last_t = song_t
        try:
            measured = self._measure(store, song_t, bpm)
        except Exception:
            measured = None
        if measured is None:
            self.conf *= 0.8
            return
        period, beat_time, _ = measured
        if period <= 0.0:
            return
        if self.period is None:
            self.period, self.anchor, self._pending, self.conf = period, beat_time, None, 0.25
            return
        p = period
        while p > self.period * 1.6 and p * 0.5 >= 0.30:
            p *= 0.5
        while p < self.period * 0.6 and p * 2.0 <= 1.00:
            p *= 2.0
        k = round((beat_time - self.anchor) / self.period)
        err = beat_time - (self.anchor + k * self.period)
        half = self.period * 0.5
        err = (err + half) % self.period - half
        # confidence is agreement over time: the same tempo and phase measured again and again
        agree = abs(p / self.period - 1.0) < 0.03 and abs(err) < 0.045
        self.conf = 0.75 * self.conf + 0.25 * (1.0 if agree else 0.0)
        if not agree and self.conf < 0.15:
            # lost: start again from this measurement (a tempo change, or a wrong first lock)
            self.period, self.anchor, self._pending, self.conf = period, beat_time, None, 0.25
            return
        if abs(p / self.period - 1.0) < 0.06:
            self.period = 0.85 * self.period + 0.15 * p
        if abs(err) <= 0.020:
            self.anchor += err
            self._pending = None
        elif self._pending is not None and abs(err - self._pending) < 0.030:
            self.anchor += err
            self._pending = None
        else:
            self._pending = err
            self.anchor += math.copysign(0.020, err)

    def _mags(self, store: PCMStore, t0: float, t1: float, song_t: float):
        """Log spectra of the frames (hop 512, window 1024) covering [t0, t1), first at t0.

        Frames that end before ``song_t`` are final and cached (a second's worth is new at each
        update); the look-ahead part is computed fresh, since live audio may still be arriving."""
        h0 = int(math.ceil(t0 * SR / _BT_HOP))
        h1 = int((t1 * SR - _BT_NFFT) // _BT_HOP)
        if h1 - h0 < 64:
            return None, 0.0
        cache = self._mag_cache
        for k in [k for k in cache if k < h0 - 4]:
            del cache[k]
        final = int((song_t * SR - _BT_NFFT) // _BT_HOP)
        missing = [h for h in range(h0, h1 + 1) if h not in cache]
        cov_all = 1.0
        if missing:
            a, b = missing[0], missing[-1]
            pcm, cov_all = store.read_samples(a * _BT_HOP, (b - a) * _BT_HOP + _BT_NFFT)
            mono = np.ascontiguousarray(pcm.mean(axis=1).astype(np.float32))
            from numpy.lib.stride_tricks import sliding_window_view
            fr = sliding_window_view(mono, _BT_NFFT)[::_BT_HOP]
            want = np.array(missing) - a
            mags = np.log1p(6.0 * np.abs(np.fft.rfft(fr[want] * _BT_WIN, axis=1))).astype(np.float32)
            fresh = {}
            for h, m in zip(missing, mags):
                if h <= final:
                    cache[h] = m
                else:
                    fresh[h] = m
        else:
            fresh = {}
        mag = np.stack([cache[h] if h in cache else fresh[h] for h in range(h0, h1 + 1)])
        if not missing or len(missing) < (h1 - h0) // 2:
            # mostly cached: the coverage of what was read is not the window's; check the window
            _, cov_all = store.read(t0, t1) if cov_all < 0.55 else (None, cov_all)
        return mag, cov_all

    def _measure(self, store: PCMStore, song_t: float, bpm) -> tuple[float, float, float] | None:
        """(period, a beat time, confidence) from the real PCM around ``song_t``, or None.

        Onset envelope: log-magnitude spectral flux (kick band weighted) at a 512-sample hop.
        Candidate periods: autocorrelation peaks in 0.30-1.0 s and their halves/doubles inside the
        tapped range (70-160 bpm). Each candidate's phase and strength come from a comb over the
        envelope (mean onset strength on the grid / mean overall); the strongest wins, nudged by
        a broad prior around 120 bpm and by Music Assistant's bpm when it agrees.
        """
        t0 = max(0.0, song_t - 9.0)
        t1 = song_t + 3.0
        if t1 - t0 < 5.0:
            return None
        mag, cov = self._mags(store, t0, t1, song_t)
        if mag is None or cov < 0.55:
            return None
        env = (np.maximum(mag[1:] - mag[:-1], 0.0) * _BT_W).sum(axis=1)
        if len(env) < 64:
            return None
        x = np.maximum(env - np.median(env), 0.0).astype(np.float64)
        if x.max() <= 0.0:
            return None
        # env[i] is the flux into frame i + 1, centred at t0 + ((i + 1) * hop + nfft / 2) / SR
        tz = (math.ceil(t0 * SR / _BT_HOP) * _BT_HOP + _BT_HOP + _BT_NFFT / 2) / SR
        nfft = 1 << int(math.ceil(math.log2(len(x) * 2)))
        ac = np.fft.irfft(np.abs(np.fft.rfft(x - x.mean(), nfft)) ** 2)[:len(x)]
        ac = ac / (ac[0] + 1e-9)
        lo, hi = int(0.30 / _BT_HOP_S), min(len(ac) - 2, int(1.00 / _BT_HOP_S))
        peaks = [i for i in range(lo + 1, hi) if ac[i] >= ac[i - 1] and ac[i] >= ac[i + 1] and ac[i] > 0.0]
        peaks = sorted(peaks, key=lambda i: -ac[i])[:4]
        cands: set[float] = set()
        for i in peaks:
            y0, y1, y2 = ac[i - 1], ac[i], ac[i + 1]
            den = y0 - 2.0 * y1 + y2
            lag = i + (0.5 * (y0 - y2) / den if den != 0.0 else 0.0)
            for mul in (0.5, 1.0, 2.0, 2.0 / 3.0, 1.5):
                per = lag * mul * _BT_HOP_S
                if 0.375 <= per <= 0.857:
                    cands.add(round(per, 4))
        prior_bpm = _fold_bpm(bpm, 70.0, 160.0)
        if prior_bpm:
            cands.add(round(60.0 / prior_bpm, 4))
        if not cands:
            return None
        n = len(x)
        base = x.mean() + 1e-9
        best = None
        for per in sorted(cands):
            ph = np.arange(0.0, per, _BT_HOP_S * 0.5)
            k = np.arange(0.0, (n * _BT_HOP_S) / per + 1.0)
            idx = (ph[:, None] + k[None, :] * per) / _BT_HOP_S
            ok = idx <= n - 1.001
            i0 = np.clip(np.floor(idx).astype(int), 0, n - 2)
            fr = idx - i0
            # the onset may land a hop either side of the grid: take the stronger neighbour
            v = np.maximum(x[i0] * (1 - fr) + x[i0 + 1] * fr, np.maximum(x[i0], x[np.minimum(i0 + 1, n - 1)]) * 0.85)
            comb = (v * ok).sum(axis=1) / np.maximum(ok.sum(axis=1), 1)
            j = int(np.argmax(comb))
            lift = float(comb[j] / base)
            # off-beat check: a grid shifted by half a beat should be clearly weaker
            half = int(round((j * _BT_HOP_S * 0.5 + per / 2.0) % per / (_BT_HOP_S * 0.5))) % len(comb)
            contrast = float(comb[j] / (comb[half] + 1e-9))
            bpmv = 60.0 / per
            w = math.exp(-0.5 * (math.log2(bpmv / 120.0) / 0.9) ** 2)
            if prior_bpm and abs(bpmv / prior_bpm - 1.0) < 0.04:
                w *= 1.15
            sc = lift * w * min(contrast, 2.5) ** 0.5
            if best is None or sc > best[0]:
                best = (sc, per, tz + float(ph[j]), lift, contrast)
        _, per, beat, lift, contrast = best
        conf = float(np.clip((lift - 1.3) / 1.2, 0.0, 1.0) * np.clip((contrast - 1.05) / 0.6, 0.0, 1.0))
        conf *= float(np.clip(cov, 0.0, 1.0))
        return per, beat, conf


# --------------------------------------------------------------------------- feed


class SongLevel:
    """Loudness relative to the song itself: 0 = its quiet passages, 1 = its loudest.

    projectM's bass/mid/treb are divided by a ~4 s running average, so a preset cannot tell a quiet
    verse from a loud chorus once either has lasted a few seconds. This measures absolute loudness
    (a ~0.5 s RMS) and places it between the 10th and 90th percentile of the one-second loudness of
    the stored song around it (60 s back, up to 10 s ahead: live audio arrives that far early),
    smoothed over about a second. The stage turns it into the picture's brightness.
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._db: dict[int, float] = {}
        self._track = None
        self._ms = 0.0
        self.value = 0.5
        self._lo, self._hi = -30.0, -12.0
        self._range_t: float | None = None

    def _block_db(self, store: "PCMStore", k: int) -> float | None:
        v = self._db.get(k)
        if v is not None:
            return v
        blk = store._blocks.get(k)
        if blk is None or not bool(blk[1].all()):
            return None
        x = blk[0]
        v = 10.0 * math.log10(float(np.mean(x.astype(np.float64) ** 2)) + 1e-10)
        self._db[k] = v
        return v

    def step(self, store: "PCMStore", window: np.ndarray, song_t: float, dt: float) -> float:
        if store.track_id != self._track:
            self.reset()
            self._track = store.track_id
        tail = window[-int(SR * 0.05):]
        ms = float(np.mean(tail.astype(np.float64) ** 2))
        self._ms += (ms - self._ms) * (1.0 - math.exp(-dt / 0.5))
        if self._range_t is None or abs(song_t - self._range_t) >= 1.0:
            self._range_t = song_t
            k0 = int(song_t)
            vals = [v for k in range(max(0, k0 - 60), k0 + 11) if (v := self._block_db(store, k)) is not None]
            if len(vals) >= 4:
                lo, hi = float(np.percentile(vals, 10)), float(np.percentile(vals, 90))
                self._lo, self._hi = lo, max(hi, lo + 4.0)    # a flat song still spans 4 dB
        db = 10.0 * math.log10(self._ms + 1e-10)
        target = min(1.0, max(0.0, (db - self._lo) / (self._hi - self._lo)))
        self.value += (target - self.value) * (1.0 - math.exp(-dt / 0.6))
        return self.value


_EASE_S = 1.5
_XFADE_S = 0.25
_ONSET_HOLD_S = 0.20
_EXPECT_S = 60.0
_GRACE_S = 2.0
_META_FADE_S = 2.0
_CALM = ("idle", "paused", "gap")


class AudioFeed:
    """Everything the render loop needs from audio for one frame.

    ``frame`` decides a drive state:

    real     real PCM covers at least half the frame
    gap      playing, real audio is expected, but this frame does not have it
    meta     playing, and real audio is not expected (no PCM for a while)
    paused   a track is loaded and the transport is stopped
    idle     nothing is loaded

    Real audio is expected when PCM has arrived within the last minute, and for the first
    two seconds of a playing span before any PCM has arrived (start, seek, resume, track
    change). ``has_audio`` is true only in ``real``.
    """

    def __init__(self, store: PCMStore | None = None) -> None:
        self.store = store or PCMStore()
        self.grid = BeatGrid()
        self.fallback = Fallback(self.grid)
        self.analyzer = Analyzer()
        self.tracker = BeatTracker()
        self.level = SongLevel()
        self.has_audio = False
        self.score: dict | None = None
        self._win: np.ndarray | None = None
        self._clock = 0.0
        self._drive: str | None = None
        self._was_playing = False
        self._prev_song: float | None = None
        self._span_clock = 0.0
        self._span_heard = False
        self._last_pcm_clock: float | None = None
        self._obs_track = None
        self._obs_ver = -1
        self._ease = 0.0
        self._ease_from: dict | None = None
        self._ease_rms = 0.0
        self._xfade = 0.0
        self._onset_hold = 0.0
        self._meta_run = 0.0
        self._meta_level = 1.0
        self._meta_period: float | None = None
        self._meta_offset = 0.0
        self._meta_conf = 0.0
        self._onsets: list[tuple[float, float]] = []
        self._onset_times: list[float] = []
        self._last_real: dict | None = None
        self._last_rms = _BED_RMS

    def set_score(self, score: dict | None) -> None:
        self.score = score if isinstance(score, dict) else None
        self.grid = BeatGrid(self.score)
        self.fallback = Fallback(self.grid)
        self._onsets = _lyric_onsets(self.score)
        self._onset_times = sorted(t for t, _ in self._onsets)
        folded = _fold_bpm(self.grid.bpm, 70.0, 160.0) if self.score else None
        self._meta_conf = 0.0
        if folded and self._onsets:
            self._meta_period = 60.0 / folded
            self._meta_offset = _align_phase(self._onsets, self._meta_period)
            self._meta_conf = _phase_confidence(self._onsets, self._meta_period)
        elif folded:
            self._meta_period = 60.0 / folded
            self._meta_offset = 0.0
        else:
            self._meta_period = None
            self._meta_offset = 0.0

    def note_pcm(self, clock: float | None = None) -> None:
        """PCM just arrived (a control message, or a bulk write). ``clock`` is media/wall time."""
        if self.store.track_id != self._obs_track:
            self.tracker.reset()
        c = self._clock if clock is None else float(clock)
        if not math.isfinite(c):
            c = self._clock
        self._last_pcm_clock = c
        self._span_heard = True
        self._obs_track = self.store.track_id
        self._obs_ver = self.store.version

    def on_track_change(self) -> None:
        """The loaded track changed: forget recent PCM, the beat lock and the meta fade."""
        self._last_pcm_clock = None
        self._span_heard = False
        self._span_clock = self._clock
        self._meta_run = 0.0
        self._meta_level = 1.0
        self._ease = 0.0
        self._xfade = 0.0
        self.tracker.reset()
        self._obs_track = self.store.track_id
        self._obs_ver = self.store.version

    def window(self, t_end: float, n: int) -> tuple[np.ndarray, float]:
        """The n samples ending at song time ``t_end``. The calm bed fills what is not real."""
        s0 = int(round(t_end * SR)) - n
        pcm, cov = self.store.read_samples(s0, n)
        if cov < 0.5:
            return _calm_bed(_sample_index(t_end), n), cov
        return pcm, cov

    def _guess_track(self) -> bool:
        if self.score:
            return True
        if self.store.track_id:
            return True
        return self.store.seconds_stored > 0.05

    def _observe_store(self) -> None:
        """A clear() that did not come through ``on_track_change`` still drops the PCM expectation."""
        tid, ver = self.store.track_id, self.store.version
        if tid != self._obs_track or (ver != self._obs_ver and self.store.seconds_stored <= 0.0):
            self._last_pcm_clock = None
            self._span_heard = False
            self.tracker.reset()
        self._obs_track = tid
        self._obs_ver = ver

    def _expected(self, clock: float, playing: bool) -> bool:
        recent = False
        if self._last_pcm_clock is not None:
            age = clock - self._last_pcm_clock
            recent = 0.0 <= age <= _EXPECT_S
        grace = playing and (not self._span_heard) and (clock - self._span_clock) <= _GRACE_S
        return recent or grace

    def _density(self, song_t: float) -> float:
        if not self._onset_times:
            return 0.0
        lo = bisect.bisect_left(self._onset_times, song_t - 2.0)
        hi = bisect.bisect_right(self._onset_times, song_t + 2.0)
        return (hi - lo) / 4.0

    def _beats_of(self, song_t: float, drive: str) -> tuple[float, float, int, bool]:
        if drive == "meta" and len(self.grid.beats) < 2 and self._meta_period:
            x = (song_t - self._meta_offset) / self._meta_period
            i = math.floor(x)
            ph = x - i
            return ph, ((i % 4) + ph) / 4.0, int(i), True
        # beat times in the score win; otherwise a confident tracker; otherwise the bpm grid
        if len(self.grid.beats) < 2 and self.tracker.confident:
            ph, i = self.tracker.phase(song_t)
            return ph, ((i % 4) + ph) / 4.0, i, True
        ph, i = self.grid.beat(song_t)
        return ph, self.grid.bar(song_t), i, self.grid.has_beats

    def frame(self, song_t: float, dt: float, free_t: float | None = None, *,
              playing: bool | None = None, clock: float | None = None,
              track_loaded: bool | None = None) -> tuple[np.ndarray, dict]:
        """PCM for projectM (samples ending at ``song_t``) and the stage features.

        ``playing`` false and a loaded track is paused; with no track it is idle. ``clock`` is
        the free-running media clock (the bed is a function of it). ``free_t`` is the older
        way to say "not playing, clock is free_t".
        """
        dt = float(dt) if dt and float(dt) > 0 else 1.0 / 30.0
        song_t = float(song_t) if math.isfinite(float(song_t)) else 0.0
        if playing is None:
            playing = free_t is None
        if clock is None:
            clock = float(free_t) if free_t is not None else song_t
        if not math.isfinite(clock):
            clock = 0.0
        self._clock = clock
        if track_loaded is None:
            track_loaded = self._guess_track()
        self._observe_store()

        n_feed = max(576, int(round(dt * SR)))
        n = max(n_feed, _NFFT)
        if self._win is None or self._win.shape != (n, 2):
            self._win = np.zeros((n, 2), np.float32)

        seek = False
        if playing:
            if self._prev_song is not None and abs(song_t - self._prev_song - dt) > max(0.35, 4 * dt):
                seek = True
            if (not self._was_playing) or seek:
                self._span_clock = clock
                self._span_heard = False
                self.tracker.nudge()
        self._was_playing = bool(playing)

        cov = 0.0
        real = None
        if track_loaded or self.store.seconds_stored > 0.0:
            real, cov = self.store.read_samples(int(round(song_t * SR)) - n, n, out=self._win)
        expected = self._expected(clock, bool(playing))
        if not track_loaded:
            drive = "idle"
        elif not playing:
            drive = "paused"
        elif cov >= 0.5 and real is not None:
            drive = "real"
            self._span_heard = True
        elif expected:
            drive = "gap"
        else:
            drive = "meta"

        prev = self._drive
        if drive == "meta":
            self._meta_run = 0.0 if prev != "meta" else self._meta_run + dt
        else:
            self._meta_run = 0.0

        bed_end = _sample_index(clock)
        entering_calm = drive in _CALM and prev == "real"
        entering_real = drive == "real" and prev in (*_CALM, "meta")
        if entering_calm:
            self._ease = _EASE_S
            self._ease_from = dict(self._last_real) if self._last_real else None
            self._ease_rms = self._last_rms
            self._xfade = 0.0
        if entering_real and real is not None:
            self._xfade = _XFADE_S
            self._onset_hold = _ONSET_HOLD_S
            self._ease = 0.0
            self.analyzer.seed(real)
            self.analyzer._last_t = song_t - dt

        if drive == "real" and real is not None:
            win = real
            feats = self.analyzer.step(win, song_t, dt)
            feats["level"] = self.level.step(self.store, win, song_t, dt)
            if self._onset_hold > 0.0:
                feats["onset"] = 0.0
                self.analyzer._onset = 0.0
                self._onset_hold = max(0.0, self._onset_hold - dt)
            if len(self.grid.beats) < 2:
                self.tracker.maybe(self.store, song_t, self.grid.bpm)
        elif drive == "meta":
            target = 0.55 + 0.80 * _section_gain(self.score, song_t) * (
                0.75 + 0.35 * min(self._density(song_t) / 3.0, 1.0))
            self._meta_level += (target - self._meta_level) * (1.0 - math.exp(-dt / 2.0))
            win = _calm_bed(bed_end, n) * np.float32(self._meta_level)
            fade = min(1.0, self._meta_run / _META_FADE_S)
            swelling = self._meta_period is None and len(self.grid.beats) < 2   # no tempo: the bed only
            if fade > 0.0 and (self._meta_period or len(self.grid.beats) >= 2):
                offset = self._meta_offset
                period = self._meta_period or self.grid.period or 0.5
                if len(self.grid.beats) >= 2 and self.grid.period:
                    # a known beat grid: the first beat is the downbeat, not lyric phase
                    offset = self.grid.beats[0]
                    period = self.grid.period
                if len(self.grid.beats) >= 2 or self._meta_conf >= _PHASE_SURE:
                    _place_kicks(win, song_t, offset, period, 0.40 * self._meta_level * fade)
                else:
                    # the phase is a guess: breathe at the song's tempo, do not pretend to hit beats
                    _place_swell(win, song_t, offset, period, 0.35 * fade)
                    swelling = True
            if prev != "meta":
                self.analyzer.seed(win)
                self.analyzer._last_t = song_t - dt
            feats = self.analyzer.step(win, song_t, dt)
            if swelling:
                feats["onset"] = 0.0          # nothing is known to hit: no onsets to show
                self.analyzer._onset = 0.0
            # metadata only: the synthetic level (sections, lyric density) stands in for loudness
            feats["level"] = min(1.0, max(0.0, (self._meta_level - 0.80) / 0.55))
        else:
            win = _calm_bed(bed_end, n)
            feats = _calm_features(clock)
            if self._ease > 0.0 and self._ease_from:
                p = 1.0 - self._ease / _EASE_S
                for key in ("bass", "mid", "treb", "energy"):
                    feats[key] = self._ease_from[key] * (1.0 - p) + feats[key] * p
                self._ease = max(0.0, self._ease - dt)
            feats["onset"] = 0.0
            feats["rms"] = _BED_RMS
            self.analyzer.sync_level(feats)
            # calm states settle to a mid-low level from wherever the music left it
            self.level.value += (0.35 - self.level.value) * (1.0 - math.exp(-dt / 1.5))
            feats["level"] = self.level.value

        phase, bar, index, has_beats = self._beats_of(song_t, drive)
        feats["beat_phase"] = float(phase)
        feats["bar_phase"] = float(bar)
        feats["beat_index"] = int(index)
        feats["has_beats"] = bool(has_beats)
        feats["drive"] = drive
        feats["coverage"] = float(cov)
        feats["has_audio"] = drive == "real"
        feats["synthetic"] = drive == "meta"
        if self.tracker.period:
            feats["beat"] = float(self.tracker.period)
        elif self._meta_period and drive == "meta":
            feats["beat"] = float(self._meta_period)
        elif self.grid.period:
            feats["beat"] = float(self.grid.period)
        self.has_audio = drive == "real"

        out = np.array(win[-n_feed:], dtype=np.float32, copy=True)
        if drive == "real" and self._xfade > 0.0:
            a = 1.0 - self._xfade / _XFADE_S
            bed = _calm_bed(bed_end, n_feed)
            out = bed * np.float32(1.0 - a) + out * np.float32(a)
            self._xfade = max(0.0, self._xfade - dt)
        elif drive in _CALM and self._ease > 0.0 and self._ease_rms > 0.0:
            p = 1.0 - self._ease / _EASE_S
            target = self._ease_rms * (1.0 - p) + _BED_RMS * p
            cur = float(np.sqrt(np.mean(out.astype(np.float64) ** 2))) + 1e-8
            scale = float(np.clip(target / cur, 0.05, 8.0))
            out *= np.float32(scale)

        if drive == "real":
            self._last_real = {k: float(feats[k]) for k in ("bass", "mid", "treb", "energy")}
            tail = win[-n_feed:]
            self._last_rms = float(np.sqrt(np.mean(tail.astype(np.float64) ** 2))) + 1e-8
        if playing:
            self._prev_song = song_t
        self._drive = drive
        return np.ascontiguousarray(out), feats


# --------------------------------------------------------------------------- captured songs


class Song:
    """A captured real song in the shape of ``demo.Demo``: score, PCM from song time zero, length."""

    def __init__(self, score: dict, pcm: np.ndarray, duration: float) -> None:
        self.score = score
        self.pcm = pcm
        self.duration = duration


def load_song(path) -> Song:
    """Load ``audio.wav`` (16-bit, first sample at song time zero) and ``score.json`` from a directory.

    The length is that of the audio, so a capture of the first part of a track loops over that part.
    """
    import json
    import wave
    from pathlib import Path

    folder = Path(path)
    score = json.loads((folder / "score.json").read_text("utf-8"))
    with wave.open(str(folder / "audio.wav"), "rb") as w:
        if w.getsampwidth() != 2:
            raise ValueError("audio.wav must be 16-bit PCM")
        channels, rate, raw = w.getnchannels(), w.getframerate(), w.readframes(w.getnframes())
    if channels < 1 or len(raw) < 2 * channels:
        raise ValueError("audio.wav holds no audio (the capture recorded nothing)")   # a zero-length song cannot loop
    pcm = np.frombuffer(raw[: len(raw) // (2 * channels) * 2 * channels], "<i2").astype(np.float32).reshape(-1, channels) / 32768.0
    if rate != SR and len(pcm) > 1:
        src = np.linspace(0.0, len(pcm) - 1, max(1, int(round(len(pcm) * SR / rate))))
        pcm = np.stack([np.interp(src, np.arange(len(pcm)), pcm[:, c]) for c in range(channels)], axis=1).astype(np.float32)
    if pcm.shape[1] == 1:
        pcm = np.repeat(pcm, 2, axis=1)
    return Song(score, np.ascontiguousarray(pcm[:, :2]), len(pcm) / SR)
