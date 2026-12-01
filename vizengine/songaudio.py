"""Whole-window audio features from raw PCM. NumPy only.

``features`` downmixes to mono, low-passes with a box filter and strides to about
11 kHz, then measures tempo, loudness, brightness and a few rough band shares.
It is what Auto listens to: nothing here plays audio.

30 s of 44.1 kHz stereo is meant to finish in well under 150 ms on a desktop CPU.
Input shorter than 5 s returns only ``{"seconds": ...}``.
"""
from __future__ import annotations

import math

import numpy as np

_TARGET_SR = 11025.0
_MIN_SECONDS = 5.0
# Onset envelope hop at the decimated rate. 128 samples at 11 kHz is ~11.6 ms,
# fine enough that a 120 bpm grid lands within a couple of bpm of an integer lag.
_HOP = 128
_N_FFT = 512
_VOCAL_CONF = 0.25  # the vocal estimate is a band share, not a detector


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    if x < lo:
        return lo
    if x > hi:
        return hi
    return float(x)


def _mono(pcm: np.ndarray) -> np.ndarray:
    x = np.asarray(pcm, dtype=np.float32)
    if x.ndim == 2:
        x = x.mean(axis=1, dtype=np.float32)
    elif x.ndim != 1:
        x = x.reshape(-1).astype(np.float32, copy=False)
    if x.size and not np.isfinite(x).all():
        x = np.nan_to_num(x, copy=False, nan=0.0, posinf=0.0, neginf=0.0)
    return np.ascontiguousarray(x, dtype=np.float32)


def _decimate(mono: np.ndarray, sr: float) -> tuple[np.ndarray, float]:
    """Box low-pass, then stride. Factor 4 takes 44.1 kHz to 11.025 kHz."""
    factor = max(1, int(round(float(sr) / _TARGET_SR)))
    if factor == 1:
        return mono, float(sr)
    n = (len(mono) // factor) * factor
    if n <= 0:
        return mono[:1].copy(), float(sr) / factor
    dec = mono[:n].reshape(-1, factor).mean(axis=1, dtype=np.float32)
    return np.ascontiguousarray(dec), float(sr) / factor


def _blocks_db(x: np.ndarray, sr: float) -> np.ndarray:
    """RMS of each 0.5 s block, in dBFS (full scale = 1). A trailing stub is kept
    only when it is at least a quarter second, so a short tail cannot dominate."""
    n = max(1, int(round(0.5 * sr)))
    full = len(x) // n
    chunks = []
    if full:
        body = x[: full * n].reshape(full, n)
        chunks.append(np.sqrt(np.mean(body * body, axis=1) + 1e-20))
    rem = len(x) - full * n
    if rem >= int(0.25 * sr):
        tail = x[full * n:]
        chunks.append(np.array([math.sqrt(float(np.dot(tail, tail)) / rem + 1e-20)], np.float32))
    if not chunks:
        rms = math.sqrt(float(np.dot(x, x)) / max(len(x), 1) + 1e-20)
        chunks.append(np.array([rms], np.float32))
    rms = np.concatenate(chunks)
    return (20.0 * np.log10(np.maximum(rms, 1e-8))).astype(np.float32)


def _energy_from_loudness(loudness_db: float, onset_rate: float) -> float:
    """-30 dBFS -> 0.1, -10 dBFS -> 0.85, then a small onset-density lift."""
    base = 0.1 + (loudness_db + 30.0) * (0.75 / 20.0)
    extra = _clamp(onset_rate / 6.0) * 0.12
    return _clamp(base + extra)


def _spectrum(x: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Magnitude spectrogram, positive spectral-flux onset envelope, and bin frequencies.

    Returns (spec[frame, bin], flux[frame-1], freqs[bin]). ``spec`` is empty when the
    buffer is too short to fill one window.
    """
    if len(x) < _N_FFT:
        pad = np.zeros(_N_FFT, np.float32)
        pad[: len(x)] = x
        x = pad
    n = 1 + (len(x) - _N_FFT) // _HOP
    if n < 1:
        n = 1
        x = np.pad(x, (0, _N_FFT - len(x)))
    frames = np.lib.stride_tricks.as_strided(
        x, shape=(n, _N_FFT), strides=(x.strides[0] * _HOP, x.strides[0]), writeable=False)
    window = np.hanning(_N_FFT).astype(np.float32)
    spec = np.abs(np.fft.rfft(frames * window, axis=1)).astype(np.float32)
    if len(spec) >= 2:
        flux = np.maximum(np.diff(spec, axis=0), 0.0).sum(axis=1)
    else:
        flux = np.zeros(1, np.float32)
    freqs = np.fft.rfftfreq(_N_FFT, d=1.0).astype(np.float32)  # cycles per sample; scaled by sr later
    return spec, flux.astype(np.float32), freqs


def _band_shares(spec: np.ndarray, freqs_hz: np.ndarray) -> tuple[float, float, float]:
    """Bass share (<150 Hz), vocal-band share (300–3400 Hz), spectral centroid in Hz."""
    power = spec * spec
    total = float(power.sum()) + 1e-12
    bass = float(power[:, freqs_hz < 150.0].sum()) / total
    vocal = float(power[:, (freqs_hz >= 300.0) & (freqs_hz <= 3400.0)].sum()) / total
    frame_mag = spec.sum(axis=1) + 1e-12
    cent = (spec * freqs_hz).sum(axis=1) / frame_mag
    centroid = float(np.average(cent, weights=frame_mag))
    return bass, vocal, centroid


def _onsets(flux: np.ndarray, seconds: float) -> tuple[float, float]:
    """(peaks per second, peakiness). Peakiness is the p95 / median of the envelope."""
    if flux.size == 0 or float(flux.max()) <= 1e-8 or seconds <= 0:
        return 0.0, 1.0
    med = float(np.median(flux))
    p95 = float(np.percentile(flux, 95))
    peakiness = p95 / (med + 1e-9)
    if len(flux) < 3:
        return 0.0, peakiness
    # A steady tone has a flat envelope (median ≈ max), so it must not count as
    # a run of onsets. Clicks sit far above the median.
    thr = max(med * 4.0, 0.45 * float(flux.max()))
    mid = flux[1:-1]
    peaks = (mid > flux[:-2]) & (mid >= flux[2:]) & (mid >= thr) & (mid > 1e-6)
    rate = float(peaks.sum()) / seconds
    return rate, peakiness


def _tempo(flux: np.ndarray, sr_env: float) -> tuple[float, float]:
    """BPM in 60..200 and a 0..1 confidence, from the autocorrelation of the onset envelope.

    Candidates outside 80..160 are discounted, and a lag is reinforced when its double
    also correlates, so a click every half second reads as 120 rather than 60.
    """
    if flux.size < 8 or float(np.max(np.abs(flux))) <= 1e-8:
        return 0.0, 0.0
    centred = flux - float(flux.mean())
    n = len(centred)
    nfft = 1 << (2 * n - 1).bit_length()
    spec = np.fft.rfft(centred, nfft)
    ac = np.fft.irfft(spec * np.conjugate(spec), nfft)
    ac0 = float(ac[0])
    if ac0 <= 1e-12:
        return 0.0, 0.0
    ac = ac / ac0
    hop_sec = 1.0 / sr_env
    lag_min = max(1, int(math.floor(60.0 / (200.0 * hop_sec))))
    lag_max = min(len(ac) - 2, int(math.ceil(60.0 / (60.0 * hop_sec))))
    if lag_max <= lag_min:
        return 0.0, 0.0
    best_s, best_lag = -1e9, lag_min
    scored: list[tuple[float, int]] = []
    for lag in range(lag_min, lag_max + 1):
        bpm = 60.0 / (lag * hop_sec)
        if not (60.0 <= bpm <= 200.0):
            continue
        strength = float(ac[lag])
        if strength < 0.0:
            strength = 0.0
        two = lag * 2
        if two <= lag_max:
            strength += 0.5 * max(0.0, float(ac[two]))
        # Octave folding: keep the answer inside the range a person would tap.
        strength *= 1.2 if 80.0 <= bpm <= 160.0 else 0.82
        scored.append((strength, lag))
        if strength > best_s:
            best_s, best_lag = strength, lag
    if not scored:
        return 0.0, 0.0
    # Parabolic interpolation around the winning lag, on the raw autocorrelation.
    lag_f = float(best_lag)
    a, b, c = float(ac[best_lag - 1]), float(ac[best_lag]), float(ac[best_lag + 1])
    denom = a - 2.0 * b + c
    if abs(denom) > 1e-9:
        delta = 0.5 * (a - c) / denom
        lag_f += max(-0.5, min(0.5, delta))
    bpm = 60.0 / (lag_f * hop_sec)
    bpm = min(200.0, max(60.0, bpm))
    # Confidence: a sharp peak in the raw autocorrelation, and daylight to the runner-up.
    raw = max(0.0, float(ac[best_lag]))
    second = 0.0
    for strength, lag in scored:
        other = 60.0 / (lag * hop_sec)
        if abs(other - bpm) / bpm > 0.06:
            second = max(second, strength)
    contrast = (best_s - second) / (abs(best_s) + 1e-9)
    conf = _clamp(0.55 * _clamp((raw - 0.18) / 0.55) + 0.45 * _clamp(contrast))
    return float(bpm), float(conf)


def _measure(x: np.ndarray, sr: float, seconds: float, *, tempo: bool) -> dict:
    db = _blocks_db(x, sr)
    order = np.sort(db)
    louder = order[len(order) // 2:]
    loudness = float(louder.mean())
    p10, p90 = float(np.percentile(db, 10)), float(np.percentile(db, 90))
    dyn_db = max(0.0, p90 - p10)
    spec, flux, freqs = _spectrum(x)
    freqs_hz = freqs * float(sr)
    bass, vocal_share, centroid = _band_shares(spec, freqs_hz)
    onset_rate, peakiness = _onsets(flux, seconds)
    percussive = _clamp(0.55 * _clamp((peakiness - 1.4) / 6.0) + 0.45 * _clamp(onset_rate / 5.0))
    # magnitude-weighted centroid of the 11 kHz mix: about 700 Hz for a dark piano piece,
    # 1300-1800 Hz for bright guitar pop (calibrated on the captured songs in out/livecache)
    brightness = _clamp((centroid - 600.0) / (2000.0 - 600.0))
    vocal = _clamp(vocal_share - 0.45 * percussive)
    out = {
        "loudness": loudness,
        "energy": _energy_from_loudness(loudness, onset_rate),
        "dynamics_db": dyn_db,
        "dynamics": _clamp(dyn_db / 25.0),
        "brightness": brightness,
        "centroid_hz": centroid,
        "percussive": percussive,
        "bass": _clamp(bass),
        "vocal": vocal,
        "vocal_conf": _VOCAL_CONF,
        "onset_rate": onset_rate,
    }
    if tempo:
        bpm, conf = _tempo(flux, sr / _HOP)
        out["bpm"] = bpm
        out["tempo_conf"] = conf
    return out


def features(pcm: np.ndarray, sr: int = 44100) -> dict:
    """Features of one stretch of PCM.

    ``pcm`` is float32 ``(N,)`` mono or ``(N, 2)`` stereo at ``sr`` (44100). Under 5 s
    only the duration is returned. At 60 s and beyond, ``early`` and ``late`` repeat
    energy and brightness for the first 30 s and for everything after it.
    """
    try:
        sr_f = float(sr)
    except (TypeError, ValueError):
        sr_f = 44100.0
    if sr_f <= 0:
        sr_f = 44100.0
    mono = _mono(pcm)
    seconds = len(mono) / sr_f
    if seconds < _MIN_SECONDS:
        return {"seconds": float(seconds)}
    dec, sr_d = _decimate(mono, sr_f)
    out = _measure(dec, sr_d, seconds, tempo=True)
    out["seconds"] = float(seconds)
    if seconds >= 60.0:
        n30 = int(30.0 * sr_d)
        n30 = min(max(n30, 1), max(len(dec) - 1, 1))
        early = _measure(dec[:n30], sr_d, n30 / sr_d, tempo=False)
        late = _measure(dec[n30:], sr_d, max(seconds - 30.0, 0.1), tempo=False)
        out["early"] = {"energy": early["energy"], "brightness": early["brightness"]}
        out["late"] = {"energy": late["energy"], "brightness": late["brightness"]}
    return out


def features_from_store(store, t0: float, t1: float) -> dict | None:
    """Features for song-time ``[t0, t1)`` held in a ``PCMStore``.

    Returns None when ``store.span()`` is missing or does not meet the window, or when
    ``store.read`` reports that almost none of the window is real audio (the second value
    is the coverage fraction, 0..1). A second value above 1 is treated as a start time
    instead, and the samples are analysed when they are not silent.
    """
    try:
        span = store.span()
    except Exception:
        return None
    if not span or span[0] is None or span[1] is None:
        return None
    try:
        t0, t1 = float(t0), float(t1)
        if not (t1 > t0) or t1 <= float(span[0]) + 1e-3 or t0 >= float(span[1]) - 1e-3:
            return None
    except (TypeError, ValueError):
        return None
    try:
        samples, second = store.read(t0, t1)
    except Exception:
        return None
    samples = np.asarray(samples)
    if samples.size == 0:
        return None
    try:
        second_f = float(second)
    except (TypeError, ValueError):
        second_f = 1.0
    if 0.0 <= second_f <= 1.0:
        if second_f < 0.2:
            return None
    elif float(np.max(np.abs(samples))) < 1e-5:
        return None
    return features(samples, sr=44100)
