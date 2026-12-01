"""Drive states, the calm bed, and beat tracking. CPU only.

No lyric text: scores carry times and nothing else.
"""

import base64
import math

import numpy as np

from vizengine import SAMPLE_RATE
from vizengine.audio import AudioFeed, _calm_bed, _sample_index
from vizengine.tools.reactivity import PMLevels, synthetic_song

SR = SAMPLE_RATE
DT = 1.0 / 30.0


def _feed_pcm(seconds, tone=None, t0=0.0):
    n = int(seconds * SR)
    if tone is None:
        tone = np.zeros(n, np.float32)
    if tone.ndim == 1:
        pcm = np.stack([tone, tone], axis=1)
    else:
        pcm = tone
    feed = AudioFeed()
    feed.store.write(t0, pcm.astype(np.float32))
    return feed


def _run(feed, t0, t1, **kw):
    out = []
    t = t0
    while t < t1 - 1e-9:
        pcm, feats = feed.frame(t, DT, **kw)
        out.append((t, pcm, feats))
        t += DT
    return out


def _band_rms(chunk):
    mono = chunk.mean(axis=1).astype(np.float64)
    spec = np.abs(np.fft.rfft(mono))
    fr = np.fft.rfftfreq(len(mono), 1.0 / SR)
    m = (fr >= 40.0) & (fr < 120.0)
    return float(np.sqrt(np.mean(spec[m] ** 2)))


class AlignmentTest:
    def test_click_lands_in_the_frame_that_ends_at_song_time(self):
        click_t = 10.0
        # float write, mono and stereo, and an s16 message, native rate and another rate
        cases = []
        # mono float
        buf = np.zeros(SR, np.float32)
        click_i = int(round((click_t - 9.5) * SR))
        buf[click_i] = 0.8
        cases.append(("float-mono", dict(samples=buf, t=9.5, message=False)))
        # stereo float
        stereo = np.stack([buf, buf * 0.5], axis=1)
        cases.append(("float-stereo", dict(samples=stereo, t=9.5, message=False)))
        # s16 mono message, known scale
        s16 = np.zeros(SR, np.int16)
        s16[click_i] = 16384
        cases.append(("s16-mono", dict(samples=s16, t=9.5, message=True, channels=1, rate=SR, expect=16384 / 32768)))
        # s16 stereo
        inter = np.zeros(SR * 2, np.int16)
        inter[0::2] = s16
        inter[1::2] = s16 // 2
        cases.append(("s16-stereo", dict(samples=inter, t=9.5, message=True, channels=2, rate=SR, expect=16384 / 32768)))
        # other sample rate: one second at 48 kHz, click halfway (song time 9.5 + 0.5)
        n48 = 48000
        s48 = np.zeros(n48, np.int16)
        s48[n48 // 2] = 16000
        cases.append(("s16-48k", dict(samples=s48, t=9.5, message=True, channels=1, rate=48000, expect=None)))

        dt = DT
        n_feed = max(576, int(round(dt * SR)))
        song_t = 10.0 + 180 / SR
        end = int(round(song_t * SR))
        for name, spec in cases:
            feed = AudioFeed()
            if spec["message"]:
                raw = np.asarray(spec["samples"])
                msg = {
                    "t": spec["t"], "rate": spec["rate"], "channels": spec["channels"],
                    "format": "s16", "b64": base64.b64encode(raw.astype("<i2").tobytes()).decode(),
                }
                feed.store.write_message(msg)
                click_at = spec["t"] + (0.5 if spec["rate"] != SR else click_i / SR)
            else:
                feed.store.write(spec["t"], spec["samples"])
                click_at = spec["t"] + click_i / SR
            pcm, feats = feed.frame(song_t, dt, playing=True, clock=song_t, track_loaded=True)
            assert feats["drive"] == "real", name
            assert feats["has_audio"] is True
            assert len(pcm) == n_feed
            click = int(round(click_at * SR))
            expected = click - (end - n_feed)
            peak = int(np.argmax(np.abs(pcm[:, 0])))
            assert abs(peak - expected) <= 1, (name, peak, expected)
            if spec.get("expect") is not None:
                assert abs(float(pcm[peak, 0]) - spec["expect"]) < 1e-4, (name, float(pcm[peak, 0]))

    def test_s16_constant_scales_by_32768(self):
        feed = AudioFeed()
        raw = np.full(SR // 2, -16384, np.int16)
        feed.store.write_message({
            "t": 0.0, "rate": SR, "channels": 1, "format": "s16",
            "b64": base64.b64encode(raw.tobytes()).decode(),
        })
        pcm, _ = feed.frame(0.4, DT, playing=True, clock=0.4, track_loaded=True)
        assert abs(float(pcm[:, 0].mean()) - (-16384 / 32768)) < 1e-4


class BedTest:
    def test_idle_bed_is_steady_for_projectm(self):
        feed = AudioFeed()
        levels = PMLevels()
        bass, mid, treb = [], [], []
        for i in range(30 * 12):
            clock = i * DT
            pcm, feats = feed.frame(0.0, DT, playing=False, clock=clock, track_loaded=False)
            assert feats["drive"] == "idle"
            assert feats["onset"] == 0.0
            assert feats["has_audio"] is False
            assert 0.30 <= feats["bass"] <= 0.55
            assert 0.30 <= feats["mid"] <= 0.55
            assert 0.30 <= feats["treb"] <= 0.55
            assert 0.12 <= feats["energy"] <= 0.20
            row = levels.step(pcm, DT)
            if i > 90:
                bass.append(row["bass"])
                mid.append(row["mid"])
                treb.append(row["treb"])
        for name, v in (("bass", bass), ("mid", mid), ("treb", treb)):
            a = np.array(v)
            assert a.min() >= 0.6 and a.max() <= 1.6, (name, a.min(), a.max())
            assert np.abs(np.diff(a)).mean() < 0.03, (name, np.abs(np.diff(a)).mean())
            # nothing pulsing faster than 0.2 Hz: the fast residual around a 2 s trend stays tiny
            ker = np.ones(60) / 60.0
            slow = np.convolve(np.pad(a, (30, 29), mode="edge"), ker, mode="valid")
            assert np.abs(a - slow).mean() < 0.02, (name, np.abs(a - slow).mean())

    def test_gap_has_no_kick_and_resume_has_no_onset_spike(self):
        feed = AudioFeed()
        feed.set_score({"bpm": 128, "beats": [], "downbeats": [], "lines": [], "sections": []})
        # fresh gap: same bed as idle, onset exactly 0, no 40-120 Hz pulse
        gap_band, idle_band = [], []
        idle = AudioFeed()
        for i in range(40):
            clock = i * DT
            pcm, feats = feed.frame(clock, DT, playing=True, clock=clock, track_loaded=True)
            assert feats["drive"] == "gap", feats["drive"]
            assert feats["onset"] == 0.0
            assert feats["has_audio"] is False
            gap_band.append(_band_rms(pcm))
            ipcm, _ = idle.frame(0.0, DT, playing=False, clock=clock, track_loaded=False)
            idle_band.append(_band_rms(ipcm))
        g, b = np.array(gap_band), np.array(idle_band)
        assert np.max(np.abs(g - b)) / (np.mean(b) + 1e-9) < 0.05
        assert g.std() / (g.mean() + 1e-9) < 0.08

        # real audio, a hole, then real again: the resume must not spike onset
        tone_n = int(4.0 * SR)
        tt = np.arange(tone_n) / SR
        tone = (0.18 * np.sin(2 * np.pi * 220.0 * tt)).astype(np.float32)
        pcm = np.stack([tone, tone], axis=1)
        hole0, hole1 = int(1.0 * SR), int(1.8 * SR)
        feed = AudioFeed()
        feed.set_score({"bpm": 100, "beats": [], "lines": []})
        feed.store.write(0.0, pcm[:hole0])
        feed.store.write(1.8, pcm[hole1:])
        feed.note_pcm(0.0)
        saw_hole = False
        resumed = None
        onsets = []
        for i in range(int(3.2 / DT)):
            t = i * DT
            _, feats = feed.frame(t, DT, playing=True, clock=t, track_loaded=True)
            if 1.15 <= t <= 1.55:
                assert feats["drive"] == "gap", (t, feats["drive"])
                assert feats["onset"] == 0.0
                saw_hole = True
            if saw_hole and t > 1.6 and feats["drive"] == "real" and resumed is None:
                resumed = t
            if resumed is not None and resumed <= t <= resumed + 0.20:
                onsets.append(feats["onset"])
        assert saw_hole
        assert resumed is not None and resumed > 1.6
        assert onsets and max(onsets) < 0.05

    def test_long_idle_stays_bounded_and_the_clock_folds(self):
        feed = AudioFeed()
        for i in range(4 * 360):          # 4 hours, one frame per 10 s of clock
            clock = i * 10.0
            pcm, feats = feed.frame(0.0, DT, playing=False, clock=clock, track_loaded=False)
            assert feats["drive"] == "idle"
            assert math.isfinite(feats["energy"]) and 0.0 <= feats["bass"] <= 1.0
            rms = float(np.sqrt(np.mean(pcm.astype(np.float64) ** 2)))
            assert 0.01 < rms < 0.2, rms
        # the bed is exactly periodic at 210 s, including many folds later
        n = max(576, int(round(DT * SR)))
        a = _calm_bed(_sample_index(12.5), n)
        b = _calm_bed(_sample_index(12.5 + 210.0 * 68), n)   # 210*68 = 14280 s, just under 4 h
        assert np.max(np.abs(a - b)) < 1e-5


class BeatAndMetaTest:
    def test_tracker_locks_phase_with_a_correct_and_a_doubled_prior(self):
        pcm, score, kicks = synthetic_song(seconds=40.0, bpm=120.0)
        for prior in (120.0, 240.0, 60.0, None):
            feed = AudioFeed()
            sc = dict(score)
            sc["bpm"] = prior
            sc["beats"] = []
            sc["downbeats"] = []
            feed.set_score(sc)
            feed.store.write(0.0, pcm)
            feed.note_pcm(0.0)
            errs = []
            last = None
            period = None
            for i in range(int(16.0 / DT)):
                t = i * DT
                _, last = feed.frame(t, DT, playing=True, clock=t, track_loaded=True)
                if feed.tracker.period:
                    period = feed.tracker.period
                if period and 12.0 <= t <= 15.5:
                    beat = t - last["beat_phase"] * period
                    err = min(abs((beat - k + period / 2) % period - period / 2) for k in kicks)
                    errs.append(err)
            assert last["drive"] == "real"
            assert last["has_beats"] is True
            assert period is not None
            assert abs(period - 0.5) / 0.5 < 0.02, (prior, period)
            assert errs and max(errs) < 0.030, (prior, max(errs) if errs else None)

    def test_tracker_holds_its_phase_through_a_drumless_bridge(self):
        # synthetic_song(40 s): drums stop at 22 s and return at 28 s
        pcm, score, kicks = synthetic_song(seconds=40.0, bpm=120.0)
        feed = AudioFeed()
        sc = dict(score, beats=[], downbeats=[])
        feed.set_score(sc)
        feed.store.write(0.0, pcm)
        feed.note_pcm(0.0)
        errs = []
        for i in range(int(34.0 / DT)):
            t = i * DT
            _, f = feed.frame(t, DT, playing=True, clock=t, track_loaded=True)
            period = feed.tracker.period
            if period and 18.0 <= t <= 33.0 and f["has_beats"]:
                beat = t - f["beat_phase"] * period
                errs.append(abs((beat - kicks[0] + period / 2) % period - period / 2))
        assert errs and max(errs) < 0.030, max(errs) if errs else None

    def test_meta_phase_recovers_a_lyric_grid_offset(self):
        bpm = 120.0
        period = 60.0 / bpm
        offset = 0.21
        lines = []
        for bar in range(6):
            t0 = offset + bar * 4 * period
            words = [{"t": t0 + j * period, "e": t0 + (j + 1) * period} for j in range(4)]
            lines.append({"t": t0, "e": t0 + 4 * period, "words": words})
        feed = AudioFeed()
        feed.set_score({
            "bpm": bpm, "beats": [], "downbeats": [], "lines": lines,
            "sections": [{"t": 0.0, "type": "verse"}, {"t": 4.0, "type": "chorus"}],
        })
        last = None
        for i in range(int(3.2 / DT)):
            t = i * DT
            _, last = feed.frame(t, DT, playing=True, clock=t, track_loaded=True)
        assert last["drive"] == "meta"
        assert last["synthetic"] is True
        song_t = 3.2 - DT
        expected = (song_t - offset) / period
        expected -= math.floor(expected)
        err = abs(last["beat_phase"] - expected)
        err = min(err, 1.0 - err) * period
        assert err < 0.040, err
        # the kick is still fading at the start of the meta span: no fake hats between beats
        assert last["has_audio"] is False


# pytest collects test_* functions; these classes use unittest-style names, so bind them
def test_click_lands_in_the_frame_that_ends_at_song_time():
    AlignmentTest().test_click_lands_in_the_frame_that_ends_at_song_time()


def test_s16_constant_scales_by_32768():
    AlignmentTest().test_s16_constant_scales_by_32768()


def test_idle_bed_is_steady_for_projectm():
    BedTest().test_idle_bed_is_steady_for_projectm()


def test_gap_has_no_kick_and_resume_has_no_onset_spike():
    BedTest().test_gap_has_no_kick_and_resume_has_no_onset_spike()


def test_long_idle_stays_bounded_and_the_clock_folds():
    BedTest().test_long_idle_stays_bounded_and_the_clock_folds()


def test_tracker_locks_phase_with_a_correct_and_a_doubled_prior():
    BeatAndMetaTest().test_tracker_locks_phase_with_a_correct_and_a_doubled_prior()


def test_tracker_holds_its_phase_through_a_drumless_bridge():
    BeatAndMetaTest().test_tracker_holds_its_phase_through_a_drumless_bridge()


def test_meta_phase_recovers_a_lyric_grid_offset():
    BeatAndMetaTest().test_meta_phase_recovers_a_lyric_grid_offset()


def test_meta_without_a_sure_phase_breathes_instead_of_kicking():
    from vizengine.audio import AudioFeed, _phase_confidence
    rng = np.random.default_rng(3)
    words = sorted(rng.uniform(0, 60, 200))
    score = {"bpm": 120.0, "beats": [], "downbeats": [], "tier": "word", "sections": [],
             "lines": [{"t": float(words[i]), "words": [{"t": float(w)} for w in words[i:i + 5]]} for i in range(0, 200, 5)]}
    feed = AudioFeed()
    feed.set_score(score)
    assert feed._meta_conf < 0.25
    onsets = []
    for i in range(int(20.0 / DT)):
        t = i * DT
        _, f = feed.frame(t, DT, playing=True, clock=t, track_loaded=True)
        if t > 4.0:
            onsets.append(f["onset"])
    assert f["drive"] == "meta" and f["synthetic"]
    assert max(onsets) < 0.3, max(onsets)
    on_grid = [i * 0.5 + 0.13 for i in range(120)]
    assert _phase_confidence([(t, 1.0) for t in on_grid], 0.5) > 0.9
