"""Music reactivity: does the picture follow the music, at the right moment?

    .venv/bin/python -m vizengine.tools.reactivity                      # the table (four real songs)
    .venv/bin/python -m vizengine.tools.reactivity --synthetic          # the bundled test signal
    .venv/bin/python -m vizengine.tools.reactivity --only id,id --songs a,b --seconds 40 --start 20
    .venv/bin/python -m vizengine.tools.reactivity record --preset ID [--song SLUG|synthetic]
        [--mode real|meta|idle|paused|live] [--start S] [--seconds N] [--milk FILE] [--out DIR]
        # per-frame trace (npz) + a contact sheet of the picture across the span

Each run renders the preset exactly as the settings message sets it (own colours, no overlay,
its own limiter) offline at 640x360, and records per frame:

    audio given to projectM   coverage (real / synthetic), level, and projectM's own bass, mid,
                              treb and their _att values (a port of its Loudness code, fed the
                              very samples the engine handed to projectM)
    stage features            bass, mid, treb, energy, onset, beat phase, has_audio
    reference audio           measured independently from the song: broadband onset strength,
                              kick strength (30-150 Hz flux), loudness (dB)
    the picture               the finished frame and visual A on its own: mean luminance, change
                              (mean absolute luminance difference to the previous frame), 3x3
                              regions

Scores (all on the finished picture):

    pulse   how strongly picture change follows the audio's onsets: the best correlation of the
            transient part of the change signal with onset strength at a lag of 0..3 frames
    lag     the lag (frames) of the best correlation over -6..+12 (0..2 = on time)
    follow  how well the picture's level of activity follows loudness: correlation over 2 s
            windows of loudness with change and with brightness (the larger)
    score   100 * (0.6 * min(1, pulse / 0.45) + 0.4 * min(1, follow / 0.7))

Nothing here plays sound.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent.parent
SR = 44100
W, H = 640, 360
FPS = 30
# Your own captures in out/livecache (scripts/capture_song.py), renamed to these slugs; none are shipped.
DEFAULT_SONGS = ("pop-fast", "german-rock", "rap-fast", "dream-pop")
FLOOR = 35          # real songs: every catalogue preset scores at least this on each (docs/presets.md)
SYNTH_FLOOR = 50    # the bundled test signal (vizengine/tests/test_reactivity_floor.py)
PULSE_FULL = 0.45
FOLLOW_FULL = 0.70


# --------------------------------------------------------------------------- test signal

def synthetic_song(seconds: float = 40.0, bpm: float = 120.0, seed: int = 7):
    """A deterministic test song: kick / snare / hats / bass / pad in four sections.

    0-25 %   quiet verse (kick and hats at about -16 dB)
    25-55 %  loud chorus (full kit, bass, pad)
    55-70 %  breakdown (pad only, no drums)
    70-100 % loud chorus again
    Returns (pcm (n, 2) float32, score dict, kick times).
    """
    rng = np.random.default_rng(seed)
    n = int(seconds * SR)
    t = np.arange(n) / SR
    beat = 60.0 / bpm
    out = np.zeros(n, np.float32)
    bounds = [0.0, 0.25 * seconds, 0.55 * seconds, 0.70 * seconds, seconds]
    kinds = ["verse", "chorus", "bridge", "chorus"]

    def section(x):
        for i in range(4):
            if bounds[i] <= x < bounds[i + 1]:
                return i
        return 3

    kicks = []
    noise = rng.uniform(-1, 1, n).astype(np.float32)
    k = 0
    while k * beat < seconds:
        bt = k * beat
        s = section(bt)
        lvl = (0.16, 0.9, 0.0, 0.9)[s]
        i0 = int(bt * SR)
        if lvl > 0:
            kicks.append(bt)
            m = min(n - i0, int(0.35 * SR))
            d = np.arange(m) / SR
            f = 45.0 + 90.0 * np.exp(-d * 30.0)
            ph = 2 * np.pi * np.cumsum(f) / SR
            out[i0:i0 + m] += lvl * 0.9 * np.exp(-d * 9.0) * np.sin(ph)
            if s in (1, 3) and k % 2 == 1:        # snare on 2 and 4
                m2 = min(n - i0, int(0.2 * SR))
                d2 = np.arange(m2) / SR
                sn = np.convolve(noise[i0:i0 + m2], [0.5, -0.5], mode="same")
                out[i0:i0 + m2] += lvl * 0.45 * np.exp(-d2 * 18.0) * (sn + 0.4 * np.sin(2 * np.pi * 190 * d2))
            # off-beat hat
            j0 = int((bt + beat / 2) * SR)
            if j0 < n:
                m3 = min(n - j0, int(0.05 * SR))
                d3 = np.arange(m3) / SR
                hat = np.diff(noise[j0:j0 + m3 + 1])
                out[j0:j0 + m3] += max(lvl, 0.12) * 0.25 * np.exp(-d3 * 80.0) * hat
        k += 1
    # bass line and pad
    sec_lvl = np.array([section(x) for x in t[::SR // 10]])
    lvl_bass = np.repeat(np.array([0.1, 0.35, 0.0, 0.35])[sec_lvl], SR // 10)[:n]
    lvl_pad = np.repeat(np.array([0.05, 0.12, 0.18, 0.12])[sec_lvl], SR // 10)[:n]
    lvl_bass = np.pad(lvl_bass, (0, n - len(lvl_bass)), mode="edge")
    lvl_pad = np.pad(lvl_pad, (0, n - len(lvl_pad)), mode="edge")
    notes = np.array([55.0, 55.0, 65.4, 49.0])
    bar = (t / (4 * beat)).astype(int) % 4
    bass = np.sin(2 * np.pi * np.cumsum(notes[bar]) / SR) * (0.5 + 0.5 * np.cos(2 * np.pi * t / beat))
    pad = sum(np.sin(2 * np.pi * f * t + i) for i, f in enumerate((220.0, 277.2, 329.6, 440.0))) / 4
    out += (lvl_bass * bass + lvl_pad * pad).astype(np.float32)
    out = np.clip(out, -1, 1)
    pcm = np.stack([out, out * 0.97], axis=1).astype(np.float32)
    score = {"bpm": bpm, "beats": [], "downbeats": [], "lines": [], "tier": "none", "mood": {},
             "sections": [{"t": bounds[i], "type": kinds[i]} for i in range(4)], "track": {"title": "test"}}
    return pcm, score, kicks


# --------------------------------------------------------------------------- reference audio

_NF = 2048
_WIN = np.hanning(_NF).astype(np.float32)
_FR = np.fft.rfftfreq(_NF, 1.0 / SR)


def reference_features(pcm: np.ndarray, times: np.ndarray) -> dict:
    """Onset strength, kick strength and loudness at each song time (window ending there)."""
    mono = pcm.mean(axis=1) if pcm.ndim == 2 else pcm
    n = len(mono)
    kick_band = (_FR >= 30) & (_FR < 150)
    onset, kick, loud = [], [], []
    prev = None
    hop = int(SR / FPS)
    for t in times:
        e = int(round(t * SR))
        s = e - _NF
        if s < 0 or e > n:
            seg = np.zeros(_NF, np.float32)
            a, b = max(0, s), min(n, e)
            if b > a:
                seg[a - s:b - s] = mono[a:b]
        else:
            seg = mono[s:e]
        mag = np.log1p(100.0 * np.abs(np.fft.rfft(seg * _WIN)))
        if prev is None:
            onset.append(0.0)
            kick.append(0.0)
        else:
            d = np.maximum(mag - prev, 0.0)
            onset.append(float(d.sum()))
            kick.append(float(d[kick_band].sum()))
        prev = mag
        tail = seg[-hop:]
        loud.append(20.0 * math.log10(float(np.sqrt(np.mean(tail * tail))) + 1e-5))
    return {"onset": np.array(onset), "kick": np.array(kick), "loud": np.array(loud)}


def kick_times(kick_env: np.ndarray, fps: int = FPS) -> np.ndarray:
    """Frame indices of kick onsets: peaks of the kick flux above an adaptive threshold."""
    x = kick_env
    out = []
    k = int(fps * 1.5)
    for i in range(1, len(x) - 1):
        lo, hi = max(0, i - k), min(len(x), i + k)
        thr = np.median(x[lo:hi]) + 1.5 * np.std(x[lo:hi])
        if x[i] > thr and x[i] >= x[i - 1] and x[i] >= x[i + 1] and (not out or i - out[-1] >= 6):
            out.append(i)
    return np.array(out, int)


# --------------------------------------------------------------------------- projectM's own levels

class PMLevels:
    """A port of libprojectM 4.2's PCM -> bass/mid/treb (+ _att) path, fed what projectM was fed."""

    def __init__(self) -> None:
        self.ring = np.zeros((576, 2), np.float32)
        n_in = 480
        i = np.arange(n_in)
        self.env = (0.5 + 0.5 * np.sin(i * (2 * np.pi / n_in) - np.pi / 2)).astype(np.float32)
        k = np.arange(512)
        self.eq = (-0.02 * np.log((512 - k) / 512.0)).astype(np.float32)
        self.avg = np.zeros(3)
        self.long = np.zeros(3)
        self.frame = 0

    def step(self, samples: np.ndarray, dt: float) -> dict:
        x = np.asarray(samples, np.float32).reshape(-1, 2)
        if len(x) >= 576:
            self.ring = x[-576:].copy()
        else:
            self.ring = np.concatenate([self.ring[len(x):], x])
        spec = 0.0
        for c in range(2):
            w = self.ring[:, c] * 128.0
            d = 0.5 * (w + np.concatenate([w[:1], w[:-1]]))
            f = np.fft.fft(d[:480] * self.env, 1024)
            spec = spec + 0.5 * self.eq * np.abs(f[:512])
        cur = np.array([spec[0:85].sum(), spec[85:170].sum(), spec[170:256].sum()])
        res = {}
        for b in range(3):
            rate = (0.2 if cur[b] > self.avg[b] else 0.5) ** (30.0 * dt)
            self.avg[b] = self.avg[b] * rate + cur[b] * (1 - rate)
            rate = (0.9 if self.frame < 50 else 0.992) ** (30.0 * dt)
            self.long[b] = self.long[b] * rate + cur[b] * (1 - rate)
            rel = 1.0 if abs(self.long[b]) < 0.001 else cur[b] / self.long[b]
            att = 1.0 if abs(self.long[b]) < 0.001 else self.avg[b] / self.long[b]
            name = ("bass", "mid", "treb")[b]
            res[name] = float(rel)
            res[name + "_att"] = float(att)
        self.frame += 1
        res["wave_peak"] = float(np.abs(self.ring).max())
        return res


# --------------------------------------------------------------------------- the recording

def _luma(rgb8: np.ndarray) -> np.ndarray:
    a = rgb8.astype(np.float32) / 255.0
    y = a[..., 0] * 0.2126 + a[..., 1] * 0.7152 + a[..., 2] * 0.0722
    hh, ww = y.shape
    return y.reshape(90, hh // 90, 160, ww // 160).mean(axis=(1, 3))


def record(preset: str, song: str = "pop-fast", mode: str = "real", start: float = 20.0,
           seconds: float = 40.0, milk: str = "", sheet: str = "", overlay: str = "none",
           preroll: float = 4.0, stage_env: dict | None = None) -> dict:
    """Render ``preset`` and return per-frame arrays (see the module docstring)."""
    os.environ["VIZ_SETTINGS"] = json.dumps({"preset": preset, "overlay": overlay, "colors": [], "brightness": 0.5})
    for k, v in (stage_env or {}).items():
        os.environ[k] = v
    sys.path.insert(0, str(ROOT))
    from vizengine import presets
    from vizengine.render import Engine, parse_args
    from vizengine.audio import Song, load_song
    look = presets.get_preset(preset)["look"] if preset in presets.PRESETS_BY_ID else preset
    args = ["--look", look, "--width", str(W), "--height", str(H), "--stills", str(ROOT / "out" / "audit" / "_tmp"),
            "--no-control"]
    if overlay == "none":
        args.append("--no-lyrics")
    if milk:
        args += ["--preset", milk]
    if mode != "idle":
        args.append("--demo")
    e = Engine(parse_args(args))
    # VIZ_CLOCK_OFFSET: start projectM's clock this many seconds in, as on an engine that has
    # been running for hours (the TVs and the preview run one engine for days)
    off = float(os.environ.get("VIZ_CLOCK_OFFSET", "0") or 0)
    for pm in (e.pm_a, e.pm_b):
        if pm is not None:
            pm.time_offset += off
    pcm = None
    score = None
    if mode != "idle":
        if song == "synthetic":
            pcm, score, _ = synthetic_song(max(seconds + start + 2, 40.0))
            e.demo = Song(score, pcm, len(pcm) / SR)
        else:
            e.demo = load_song(ROOT / "out" / "livecache" / song)
            pcm, score = e.demo.pcm, e.demo.score
        e.set_source("demo")
        if mode == "meta":
            sc = dict(score)
            sc["beats"], sc["downbeats"] = [], []
            e.feed.store.clear("meta")
            e.set_score(sc)

    fed: list[np.ndarray] = []
    real_add = e.pm_a.pcm_add_float

    def add(samples, channels=2):
        fed.append(np.array(samples, np.float32).reshape(-1, 2)[-576:])
        return real_add(samples, channels)
    e.pm_a.pcm_add_float = add
    feats_log: list[dict] = []
    real_frame = e.feed.frame

    def frame(*a, **kw):
        p, f = real_frame(*a, **kw)
        feats_log.append(dict(f))
        return p, f
    e.feed.frame = frame

    period = e.period
    f0 = int(round(start * FPS))
    first = max(0, f0 - int(round(preroll * FPS)))
    n = int(round(seconds * FPS))
    buf = bytearray(W * H * 4)
    rec = {k: [] for k in ("t", "cov", "fed_rms", "lum", "change", "lum_a", "change_a", "regions", "label")}
    pm_rec: list[dict] = []
    st_rec: list[dict] = []
    levels = PMLevels()
    prev_y = prev_ya = None
    thumbs = []
    pause_at = start + seconds * 0.5
    for f in range(first, f0 + n):
        media_t = (f - first) * period
        song_t = f * period
        advancing = True
        if mode == "idle":
            song_t, advancing = 0.0, False
        elif mode == "paused" and song_t >= pause_at:
            song_t, advancing = pause_at, False
        if e.demo is not None and mode != "idle":
            song_t %= e.demo.duration
        e.render_frame(media_t, song_t, advancing, {})
        lv = levels.step(fed[-1], period) if fed else {}
        if f < f0:
            continue
        e.readback.read_now(e.out.fbo, buf)
        rgb = np.frombuffer(bytes(buf), np.uint8).reshape(H, W, 4)[..., :3]
        y = _luma(rgb)
        ra = np.frombuffer(e.target_a.tex.read(), np.uint8).reshape(H, W, 4)[..., :3]
        ya = _luma(ra)
        fl = feats_log[-1] if feats_log else {}
        rec["t"].append(song_t)
        rec["cov"].append(1.0 if fl.get("has_audio") else 0.0)
        rec["fed_rms"].append(float(np.sqrt(np.mean(fed[-1] ** 2))) if fed else 0.0)
        rec["lum"].append(float(y.mean()))
        rec["lum_a"].append(float(ya.mean()))
        rec["change"].append(float(np.abs(y - prev_y).mean()) if prev_y is not None else 0.0)
        rec["change_a"].append(float(np.abs(ya - prev_ya).mean()) if prev_ya is not None else 0.0)
        rec["regions"].append(np.abs(y - prev_y)[:, :159].reshape(3, 30, 3, 53).mean(axis=(1, 3)).ravel()
                              if prev_y is not None else np.zeros(9))
        rec["label"].append(e.deck_a.label or "")
        pm_rec.append(lv)
        st_rec.append({k: fl.get(k) for k in ("bass", "mid", "treb", "energy", "onset", "beat_phase", "has_audio", "playing")})
        prev_y, prev_ya = y, ya
        if sheet and (f - f0) % max(1, n // 24) == 0 and len(thumbs) < 24:
            thumbs.append((song_t, rgb.copy()))
    st = (e.stage.status() or {})
    e.close()
    out = {k: np.array(v) for k, v in rec.items() if k not in ("label",)}
    out["label"] = rec["label"]
    for key in ("bass", "mid", "treb", "bass_att", "mid_att", "treb_att", "wave_peak"):
        out["pm_" + key] = np.array([d.get(key, 0.0) for d in pm_rec], float)
    for key in ("bass", "mid", "treb", "energy", "onset", "beat_phase"):
        out["st_" + key] = np.array([float(d.get(key) or 0.0) for d in st_rec], float)
    if pcm is not None and mode in ("real", "meta", "paused", "live"):
        ref = reference_features(pcm, np.array(rec["t"]))
        for k, v in ref.items():
            out["ref_" + k] = v
    out["meta"] = {"preset": preset, "song": song, "mode": mode, "start": start, "seconds": seconds,
                   "look": st.get("look"), "limiter": st.get("limiter")}
    if sheet and thumbs:
        _contact(thumbs, sheet, f"{preset} {song} {mode}")
    return out


def _contact(thumbs, path, label):
    from PIL import Image, ImageDraw
    tw, th = 320, 180
    cols = 6
    rows = math.ceil(len(thumbs) / cols)
    img = Image.new("RGB", (cols * tw, rows * (th + 14) + 16), (20, 20, 20))
    d = ImageDraw.Draw(img)
    d.text((4, 2), label, fill=(230, 230, 230))
    for i, (t, rgb) in enumerate(thumbs):
        x, y = (i % cols) * tw, 16 + (i // cols) * (th + 14)
        img.paste(Image.fromarray(rgb).resize((tw, th)), (x, y))
        d.text((x + 4, y + th), f"{t:6.2f}s", fill=(200, 200, 200))
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    img.save(path, quality=88)


# --------------------------------------------------------------------------- scoring

def _corr(x, y) -> float:
    x, y = np.asarray(x, float), np.asarray(y, float)
    if len(x) < 4 or x.std() < 1e-9 or y.std() < 1e-9:
        return 0.0
    return float(np.corrcoef(x, y)[0, 1])


def _hp(x, k=15):
    """The transient part: x minus its centred moving average over k frames."""
    x = np.asarray(x, float)
    if len(x) < k:
        return x - x.mean()
    ker = np.ones(k) / k
    pad = np.pad(x, (k // 2, k // 2), mode="edge")
    return x - np.convolve(pad, ker, mode="valid")[: len(x)]


def _smooth(x, k):
    ker = np.ones(k) / k
    pad = np.pad(np.asarray(x, float), (k // 2, k - 1 - k // 2), mode="edge")
    return np.convolve(pad, ker, mode="valid")


def score(rec: dict, which: str = "") -> dict:
    """pulse / lag / follow / score for a recording (``which``="_a": visual A before the stage)."""
    ch = rec["change" + which][1:]
    lum = rec["lum" + which][1:]
    on = rec["ref_onset"][1:]
    loud = rec["ref_loud"][1:]
    resp = _hp(ch)
    on_hp = _hp(on)
    lags = range(-6, 13)
    xc = {}
    for lag in lags:
        if lag >= 0:
            xc[lag] = _corr(on_hp[: len(on_hp) - lag], resp[lag:])
        else:
            xc[lag] = _corr(on_hp[-lag:], resp[: len(resp) + lag])
    pulse = max(xc[l] for l in range(0, 4))
    lag = max(xc, key=xc.get)
    k = 2 * FPS
    lo = _smooth(loud, k)[::FPS // 2]
    follow = max(_corr(lo, _smooth(np.log(ch + 1e-4), k)[::FPS // 2]), _corr(lo, _smooth(lum, k)[::FPS // 2]))
    s = 100.0 * (0.6 * min(1.0, max(0.0, pulse) / PULSE_FULL) + 0.4 * min(1.0, max(0.0, follow) / FOLLOW_FULL))
    kt = kick_times(rec["ref_kick"][1:])
    lift = None
    if len(kt) >= 4 and resp.std() > 1e-9:
        z = resp / resp.std()
        vals = [z[i:i + 4].max() for i in kt if i + 4 <= len(z)]
        lift = float(np.mean(vals)) if vals else None
    return {"pulse": round(pulse, 3), "lag": int(lag), "follow": round(follow, 3), "score": int(round(s)),
            "lift": None if lift is None else round(lift, 2), "kicks": int(len(kt)),
            "change": round(float(ch.mean()), 4), "lum": round(float(lum.mean()), 3)}


def idle_stats(rec: dict) -> dict:
    """For idle / paused spans: is it moving, steady in brightness, free of flicker and pulses?"""
    ch, lum = rec["change"][1:], rec["lum"][1:]
    blocks = lum[: len(lum) // FPS * FPS].reshape(-1, FPS).mean(axis=1) if len(lum) >= FPS else lum
    # flicker: frame-to-frame luminance jitter beyond the smooth trend
    jit = float(np.abs(_hp(lum, 5)).mean())
    # periodicity of change (a synthetic beat shows as a strong autocorrelation peak at 0.3-1 s)
    r = _hp(ch, 31)
    ac = 0.0
    if r.std() > 1e-9:
        r = (r - r.mean()) / r.std()
        acs = [float(np.mean(r[:-lag] * r[lag:])) for lag in range(9, 31)]
        ac = max(acs)
    return {"lum": round(float(lum.mean()), 3), "lum_min": round(float(blocks.min()), 3),
            "lum_max": round(float(blocks.max()), 3), "change": round(float(ch.mean()), 5),
            "still_frac": round(float((ch < 2e-4).mean()), 3), "jitter": round(jit, 5), "periodic": round(ac, 2)}


# --------------------------------------------------------------------------- CLI

def _one(args) -> dict:
    rec = record(args.one, args.song, args.mode, args.start, args.seconds, args.milk)
    out = {"id": args.one, "song": args.song, "mode": args.mode, "milk": os.path.basename(args.milk) if args.milk else ""}
    if args.mode in ("idle", "paused"):
        out.update(idle_stats(rec))
    else:
        out.update(score(rec))
        out["a"] = score(rec, "_a")
        out["labels"] = sorted(set(rec["label"]))
    return out


def _run_one(pid, song, mode, start, seconds, milk=""):
    cmd = [sys.executable, "-m", "vizengine.tools.reactivity", "--one", pid, "--song", song, "--mode", mode,
           "--start", str(start), "--seconds", str(seconds)]
    if milk:
        cmd += ["--milk", milk]
    r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=1800)
    for line in r.stdout.splitlines():
        if line.startswith("@@"):
            return json.loads(line[2:])
    return {"id": pid, "song": song, "error": (r.stderr or "")[-600:]}


def table(ids, songs, mode="real", start=20.0, seconds=40.0, jobs=6, json_out=""):
    from concurrent.futures import ThreadPoolExecutor
    jobs_l = [(pid, s) for pid in ids for s in songs]
    with ThreadPoolExecutor(jobs) as ex:
        res = list(ex.map(lambda js: _run_one(js[0], js[1], mode, start, seconds), jobs_l))
    by = {}
    for r in res:
        by.setdefault(r["id"], []).append(r)
    print(f"{'preset':16} " + " ".join(f"{s[:12]:>12}" for s in songs) + "   min  mean  (score pulse/lag/follow)")
    rows = []
    for pid in ids:
        cells, scs = [], []
        for s in songs:
            r = next((x for x in by.get(pid, []) if x.get("song") == s), None)
            if r is None or "error" in r:
                cells.append(f"{'ERR':>12}")
                continue
            scs.append(r["score"])
            cells.append(f"{r['score']:3d} {r['pulse']:.2f}/{r['lag']:+d}/{r['follow']:.1f}"[:12].rjust(12))
        mn = min(scs) if scs else 0
        mean = sum(scs) / len(scs) if scs else 0
        rows.append({"id": pid, "min": mn, "mean": mean})
        print(f"{pid:16} " + " ".join(cells) + f"  {mn:4d} {mean:5.1f}")
    if json_out:
        Path(json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(json_out).write_text(json.dumps(res, indent=1))
    errs = [r for r in res if "error" in r]
    for r in errs[:3]:
        print("error:", r["id"], r["song"], r["error"][-300:], file=sys.stderr)
    return res


SYNTH_START, SYNTH_SECONDS = 4.0, 24.0     # verse -> loud chorus -> drumless bridge of the test signal


def synthetic_scores(ids, jobs: int = 6, seconds: float = SYNTH_SECONDS, start: float = SYNTH_START) -> dict:
    """{preset id: result} on the bundled test signal (each preset in its own process)."""
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(jobs) as ex:
        res = list(ex.map(lambda pid: _run_one(pid, "synthetic", "real", start, seconds), ids))
    return {r["id"]: r for r in res}


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "record":
        ap = argparse.ArgumentParser(prog="reactivity record")
        ap.add_argument("--preset", required=True)
        ap.add_argument("--song", default="pop-fast")
        ap.add_argument("--mode", default="real", choices=("real", "meta", "idle", "paused"))
        ap.add_argument("--start", type=float, default=20.0)
        ap.add_argument("--seconds", type=float, default=30.0)
        ap.add_argument("--milk", default="")
        ap.add_argument("--overlay", default="none")
        ap.add_argument("--out", default="")
        a = ap.parse_args(argv[1:])
        out = Path(a.out or ROOT / "out" / "reactivity" / f"{a.preset}_{a.song}_{a.mode}")
        out.mkdir(parents=True, exist_ok=True)
        rec = record(a.preset, a.song, a.mode, a.start, a.seconds, a.milk, sheet=str(out / "sheet.jpg"), overlay=a.overlay)
        np.savez_compressed(out / "trace.npz", **{k: v for k, v in rec.items() if k not in ("meta", "label")},
                            label=np.array(rec["label"]))
        summary = idle_stats(rec) if a.mode in ("idle", "paused") else {"final": score(rec), "a": score(rec, "_a")}
        summary["meta"] = rec["meta"]
        (out / "summary.json").write_text(json.dumps(summary, indent=1))
        print(json.dumps(summary, indent=1))
        return 0
    ap = argparse.ArgumentParser(prog="python -m vizengine.tools.reactivity")
    ap.add_argument("--only", default="")
    ap.add_argument("--songs", default=",".join(DEFAULT_SONGS))
    ap.add_argument("--synthetic", action="store_true", help="score on the bundled test signal only")
    ap.add_argument("--mode", default="real", choices=("real", "meta", "idle", "paused"))
    ap.add_argument("--start", type=float, default=20.0)
    ap.add_argument("--seconds", type=float, default=40.0)
    ap.add_argument("--jobs", type=int, default=6)
    ap.add_argument("--json", default="")
    ap.add_argument("--one", default="", help=argparse.SUPPRESS)
    ap.add_argument("--song", default="pop-fast", help=argparse.SUPPRESS)
    ap.add_argument("--milk", default="", help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    if a.one:
        print("@@" + json.dumps(_one(a)))
        return 0
    sys.path.insert(0, str(ROOT))
    from vizengine import presets
    ids = [s.strip() for s in a.only.split(",") if s.strip()] or [p["id"] for p in presets.PRESETS]
    songs = ["synthetic"] if a.synthetic else [s.strip() for s in a.songs.split(",") if s.strip()]
    start = 0.0 if a.synthetic and a.start == 20.0 else a.start
    table(ids, songs, a.mode, start, a.seconds, a.jobs, a.json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
