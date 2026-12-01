"""Word times from the alignment worker: merging into lyrics, the score the engine retimes with,
the room's publish rhythm and the cache. The worker itself is not started (no torch here)."""

import asyncio
import tempfile
import unittest
from pathlib import Path

from portal.align import AlignCache, AlignService, SongAlignment, alignable, lyrics_key, merge, worker_lines
from portal.lyrics import LyricLine, Lyrics
from portal.score import build_score

TRACK = {"id": "t1", "title": "Song", "artist": "Band", "album": None, "duration": 60}


def line_lyrics():
    return Lyrics("lrclib:1", "line", [
        LyricLine(5.0, "one two three"),
        LyricLine(9.0, ""),
        LyricLine(10.0, "four (five) six"),
        LyricLine(15.0, "seven eight"),
    ])


class MergeTest(unittest.TestCase):
    def test_worker_lines_skip_empty_and_keep_tokens(self):
        lines = worker_lines(line_lyrics())
        self.assertEqual([l["i"] for l in lines], [0, 2, 3])
        self.assertEqual(lines[1]["words"], ["four", "(five)", "six"])

    def test_merge_times_only_the_aligned_lines(self):
        found = {0: [[5.2, 5.5, 0.3], [5.6, 5.9, 0.3], [6.0, 6.8, 0.2]]}
        merged = merge(line_lyrics(), found)
        self.assertEqual(merged.tier, "word")
        self.assertEqual(merged.lines[0].t, 5.2)
        self.assertEqual([w["w"] for w in merged.lines[0].words], ["one", "two", "three"])
        self.assertIsNone(merged.lines[2].words)
        self.assertEqual(merged.lines[2].t, 10.0)

    def test_merge_ignores_a_line_whose_word_count_disagrees(self):
        merged = merge(line_lyrics(), {3: [[15.1, 15.4, 0.3]]})
        self.assertIsNone(merged.lines[3].words)

    def test_retimed_score_has_the_same_words(self):
        """The engine plans a retime (not a full reset) only when the words are identical."""
        base = build_score(TRACK, line_lyrics())
        merged = build_score(TRACK, merge(line_lyrics(), {
            0: [[5.2, 5.5, 0.3], [5.6, 5.9, 0.3], [6.0, 6.8, 0.2]],
            2: [[10.1, 10.4, 0.3], [10.5, 10.8, 0.3], [10.9, 11.5, 0.3]]}))
        words = lambda s: [[w["w"] for w in l["words"]] for l in s["lines"]]
        self.assertEqual(words(base), words(merged))
        self.assertEqual(merged["tier"], "word")
        first = merged["lines"][0]["words"][0]
        self.assertEqual((first["t"], first["conf"]), (5.2, 0.8))
        # a line still on line timing keeps the low confidence that makes the engine sweep it
        last = merged["lines"][-1]["words"]
        self.assertTrue(all(w["conf"] < 0.5 for w in last))

    def test_alignable(self):
        self.assertTrue(alignable(line_lyrics()))
        self.assertFalse(alignable(None))
        self.assertFalse(alignable(Lyrics("x", "word", [LyricLine(1.0, "a", None, [{"w": "a", "t": 1.0, "e": 1.3}])])))

    def test_key_changes_with_the_lyrics(self):
        a = lyrics_key("Band|Song|60", line_lyrics())
        other = line_lyrics()
        other.lines[0].t = 5.5
        self.assertNotEqual(a, lyrics_key("Band|Song|60", other))
        self.assertEqual(a, lyrics_key("Band|Song|60", line_lyrics()))


class FakeService:
    def __init__(self, cache_dir):
        self.cache = AlignCache(Path(cache_dir))
        self.started, self.fed, self.stopped = [], [], []
        self.listener = None

    def start(self, key, duration, lyrics, listener):
        self.started.append(key)
        self.listener = listener
        return True

    def feed(self, key, msg):
        self.fed.append(msg["t"])

    def stop(self, key, listener):
        self.stopped.append(key)


class SongAlignmentTest(unittest.TestCase):
    def test_lines_publish_at_most_once_a_second_and_cache_when_done(self):
        async def go():
            with tempfile.TemporaryDirectory() as tmp:
                svc = FakeService(tmp)
                published = []
                al = SongAlignment(svc, "t1", "k1", line_lyrics(), 60, published.append, every=0.2)
                al.feed({"t": 1.0})
                self.assertEqual(svc.fed, [1.0])
                svc.listener("line", {"i": 0, "words": [[5.2, 5.5, .3], [5.6, 5.9, .3], [6.0, 6.8, .2]]})
                svc.listener("line", {"i": 2, "words": None})          # not trusted: no publish
                svc.listener("line", {"i": 3, "words": [[15.1, 15.4, .3], [15.5, 16.0, .3]]})
                await asyncio.sleep(0.05)
                self.assertEqual(len(published), 1)                     # both lines in one score
                self.assertEqual(published[0].lines[3].words[1]["t"], 15.5)
                svc.listener("done", {"aligned": 2, "lines": 3})
                self.assertEqual(sorted(svc.cache.get("k1")), [0, 3])
                al.close()
                self.assertEqual(svc.stopped, ["k1"])
                al.feed({"t": 2.0})
                self.assertEqual(svc.fed, [1.0])
        asyncio.run(go())

    def test_a_mostly_untrusted_song_is_not_cached(self):
        async def go():
            with tempfile.TemporaryDirectory() as tmp:
                svc = FakeService(tmp)
                al = SongAlignment(svc, "t1", "k2", line_lyrics(), 60, lambda _l: None)
                svc.listener("line", {"i": 0, "words": [[5.2, 5.5, .3], [5.6, 5.9, .3], [6.0, 6.8, .2]]})
                svc.listener("line", {"i": 2, "words": None})
                svc.listener("line", {"i": 3, "words": None})
                svc.listener("done", {})
                self.assertIsNone(svc.cache.get("k2"))
                al.close()
        asyncio.run(go())


class ServiceTest(unittest.TestCase):
    def test_disabled_without_its_virtualenv(self):
        with tempfile.TemporaryDirectory() as tmp:
            svc = AlignService(Path(tmp), {"align": True})
            self.assertFalse(svc.enabled)
            self.assertFalse(svc.start("k", 60, line_lyrics(), lambda *_: None))


if __name__ == "__main__":
    unittest.main()
