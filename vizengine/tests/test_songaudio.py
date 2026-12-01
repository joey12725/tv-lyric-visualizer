"""Audio features from raw PCM. Signals here are synthetic; nothing is played.

    .venv/bin/python -m pytest vizengine/tests/test_songaudio.py
"""

import time
import unittest

import numpy as np

from vizengine.audio import PCMStore
from vizengine.songaudio import features, features_from_store

SR = 44100


def _tone(freq, seconds, amp=0.4, sr=SR):
    n = int(seconds * sr)
    t = np.arange(n, dtype=np.float32) / sr
    return (amp * np.sin(2 * np.pi * freq * t)).astype(np.float32)


def _clicks(bpm, seconds, sr=SR):
    n = int(seconds * sr)
    x = np.zeros(n, np.float32)
    period = int(sr * 60.0 / bpm)
    click = int(0.008 * sr)
    t = np.arange(click, dtype=np.float32)
    env = np.exp(-t / (0.0012 * sr)).astype(np.float32)
    burst = env * np.sin(2 * np.pi * 1800.0 * t / sr)
    for i in range(0, n - click, period):
        x[i:i + click] += burst
    return x


class FeaturesTest(unittest.TestCase):
    def test_click_track_is_120_bpm(self):
        x = _clicks(120, 16.0)
        got = features(np.stack([x, x], axis=1), SR)
        self.assertAlmostEqual(got["bpm"], 120.0, delta=3.0)
        self.assertGreater(got["tempo_conf"], 0.6)
        # the same buffer as mono agrees, and a second call does not drift
        mono = features(x, SR)
        self.assertEqual(mono["bpm"], got["bpm"])
        self.assertEqual(mono["tempo_conf"], got["tempo_conf"])
        self.assertEqual(features(x, SR), mono)

    def test_silence_has_no_energy(self):
        got = features(np.zeros((SR * 8, 2), np.float32), SR)
        self.assertLess(got["energy"], 0.05)
        self.assertLess(got["loudness"], -60.0)
        self.assertLess(got["tempo_conf"], 0.2)

    def test_low_sine_is_mostly_bass(self):
        low = features(_tone(80, 8.0, amp=0.5), SR)
        self.assertGreater(low["bass"], 0.6)

    def test_noise_is_brighter_than_a_low_sine(self):
        rng = np.random.default_rng(0)
        noise = features(rng.standard_normal(SR * 8).astype(np.float32) * 0.2, SR)
        sine = features(_tone(200, 8.0, amp=0.4), SR)
        self.assertGreater(noise["brightness"], sine["brightness"] + 0.25)

    def test_loudness_maps_near_the_stated_points(self):
        # A steady sine whose RMS is about -10 dBFS and about -30 dBFS.
        minus_10 = features(_tone(440, 6.0, amp=0.3162 * 2 ** 0.5), SR)
        minus_30 = features(_tone(440, 6.0, amp=0.03162 * 2 ** 0.5), SR)
        self.assertAlmostEqual(minus_10["loudness"], -10.0, delta=1.5)
        self.assertAlmostEqual(minus_10["energy"], 0.85, delta=0.12)
        self.assertAlmostEqual(minus_30["loudness"], -30.0, delta=1.5)
        self.assertAlmostEqual(minus_30["energy"], 0.1, delta=0.08)

    def test_short_and_empty_input_only_report_duration(self):
        short = features(np.zeros(int(SR * 4.9), np.float32), SR)
        self.assertEqual(set(short), {"seconds"})
        self.assertAlmostEqual(short["seconds"], 4.9, places=2)
        empty = features(np.zeros((0, 2), np.float32), SR)
        self.assertEqual(empty, {"seconds": 0.0})
        full = features(np.zeros(SR * 5, np.float32), SR)
        self.assertIn("energy", full)

    def test_early_and_late_split_a_minute(self):
        quiet = _tone(150, 30.0, amp=0.02)
        loud = (np.random.default_rng(1).standard_normal(SR * 30).astype(np.float32) * 0.35)
        got = features(np.concatenate([quiet, loud]), SR)
        self.assertGreaterEqual(got["seconds"], 60.0)
        self.assertGreater(got["late"]["energy"], got["early"]["energy"] + 0.3)
        self.assertGreater(got["late"]["brightness"], got["early"]["brightness"] + 0.2)

    def test_thirty_seconds_stays_inside_the_budget(self):
        rng = np.random.default_rng(2)
        pcm = rng.standard_normal((SR * 30, 2)).astype(np.float32) * 0.1
        features(pcm[: SR], SR)  # warm the FFT planner
        t0 = time.perf_counter()
        features(pcm, SR)
        self.assertLess(time.perf_counter() - t0, 0.150)


class StoreTest(unittest.TestCase):
    def test_missing_or_uncovered_audio_is_none(self):
        store = PCMStore()
        self.assertIsNone(features_from_store(store, 0.0, 10.0))
        store.write(0.0, _tone(220, 6.0))
        self.assertIsNone(features_from_store(store, 40.0, 50.0))

    def test_stored_audio_is_measured(self):
        store = PCMStore()
        tone = _tone(220, 6.0)
        store.write(0.0, np.stack([tone, tone], axis=1))
        got = features_from_store(store, 0.0, 6.0)
        self.assertIsInstance(got, dict)
        self.assertGreater(got["seconds"], 5.0)
        self.assertIn("brightness", got)


if __name__ == "__main__":
    unittest.main()
