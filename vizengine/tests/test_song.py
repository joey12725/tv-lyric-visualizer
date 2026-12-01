"""A captured song (scripts/capture_song.py) loads into the shape of the demo song."""

import json
import tempfile
import unittest
import wave
from pathlib import Path

import numpy as np

from vizengine import SAMPLE_RATE
from vizengine.audio import AudioFeed, load_song
from vizengine.render import parse_args


def write_song(folder: Path, seconds: float, rate: int = SAMPLE_RATE, channels: int = 2) -> None:
    n = int(seconds * rate)
    tone = (np.sin(2 * np.pi * 220 * np.arange(n) / rate) * 12000).astype("<i2")
    with wave.open(str(folder / "audio.wav"), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(np.repeat(tone[:, None], channels, axis=1).tobytes())
    (folder / "score.json").write_text(json.dumps({"tier": "none", "lines": [], "sections": [], "beats": [],
                                                   "downbeats": [], "bpm": 120}))


class SongTest(unittest.TestCase):
    def test_loads_as_stereo_float_at_engine_rate(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_song(Path(tmp), 2.0)
            song = load_song(tmp)
            self.assertEqual(song.pcm.shape, (2 * SAMPLE_RATE, 2))
            self.assertEqual(song.pcm.dtype, np.float32)
            self.assertAlmostEqual(song.duration, 2.0, places=3)
            self.assertEqual(song.score["bpm"], 120)
            self.assertAlmostEqual(float(np.abs(song.pcm).max()), 12000 / 32768, places=2)
            feed = AudioFeed()                       # the engine writes it at song time zero, like the demo
            feed.store.write(0.0, song.pcm)
            _, feats = feed.frame(1.0, 1 / 30)
            self.assertTrue(feats["has_audio"])

    def test_other_rates_and_mono_are_converted(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_song(Path(tmp), 1.0, rate=48000, channels=1)
            song = load_song(tmp)
            self.assertEqual(song.pcm.shape, (SAMPLE_RATE, 2))
            self.assertAlmostEqual(song.duration, 1.0, places=3)

    def test_song_option_is_accepted(self):
        self.assertEqual(parse_args(["--song", "out/livecache/x", "--stills", "out/s"]).song, "out/livecache/x")
        self.assertIsNone(parse_args(["--demo"]).song)


if __name__ == "__main__":
    unittest.main()
