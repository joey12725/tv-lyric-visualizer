"""Lyric parsers and score builder. All lyric text here is original test text."""

import textwrap
import unittest

from portal.lyrics import (Lyrics, LyricLine, clean_title, lyrics_from_lrclib_record, lyrics_from_ma,
                           parse_lrc, parse_lyricsfile, pick_candidate)
from portal.score import build_score, syllables

LRC = textwrap.dedent("""\
    [ti:Test Pattern Blues]
    [ar:Nobody]
    [length:01:00]
    [00:05.00]Copper kettle on the windowsill
    [00:09.50]Counting pigeons, standing still
    [00:14.00]
    [00:20.25][00:40.25]Turn the dial, turn the dial
    [00:24.25][00:44.25]Static humming for a while (for a while)
    [00:50.000](Fading out now)
    """)

ENHANCED = textwrap.dedent("""\
    [00:10.00] <00:10.00>Paper <00:10.40>lanterns <00:11.10>over <00:11.35>water <00:12.90>
    [00:13.00]<00:13.00>Slow<00:13.30>ly <00:13.80>go<00:14.20>ing <00:14.50>dark
    """)

LYRICSFILE = textwrap.dedent("""\
    version: "1.0"
    metadata:
      title: Test Pattern Blues
      artist: Nobody
      album: Bench
      duration_ms: 60000
    lines:
    - text: "Marble staircase LOUD tonight "
      start_ms: 4000
      end_ms: 7000
      words:
      - text: "Marble "
        start_ms: 4000
        end_ms: 4400
      - text: "stair"
        start_ms: 4400
        end_ms: 4700
      - text: "case "
        start_ms: 4700
        end_ms: 5000
      - text: "LOUD "
        start_ms: 5000
        end_ms: 5300
      - text: "tonight "
        start_ms: 5300
        end_ms: 7000
    - text: "No word times on this one"
      start_ms: 8000
    - text: "Starts only "
      start_ms: 12000
      words:
      - text: "Starts "
        start_ms: 12000
      - text: "only "
        start_ms: 12500
    plain: "ignored"
    """)


class LrcTest(unittest.TestCase):
    def test_line_level(self):
        ly = parse_lrc(LRC)
        self.assertEqual(ly.tier, "line")
        times = [l.t for l in ly.lines]
        self.assertEqual(times, sorted(times))
        self.assertEqual(times, [5.0, 9.5, 14.0, 20.25, 24.25, 40.25, 44.25, 50.0])
        self.assertEqual(ly.lines[0].text, "Copper kettle on the windowsill")
        self.assertEqual(ly.lines[2].text, "")
        self.assertEqual(ly.lines[5].text, "Turn the dial, turn the dial")

    def test_offset_tag_and_formats(self):
        ly = parse_lrc("[offset:+500]\n[1:02]whole seconds\n[01:02:50]colon hundredths\n[00:03.5]tenths\nno tag here\n")
        self.assertEqual([round(l.t, 2) for l in ly.lines], [3.0, 61.5, 62.0])

    def test_enhanced_word_tags(self):
        ly = parse_lrc(ENHANCED)
        self.assertEqual(ly.tier, "word")
        first, second = ly.lines
        self.assertEqual(first.text, "Paper lanterns over water")
        self.assertEqual([w["w"] for w in first.words], ["Paper", "lanterns", "over", "water"])
        self.assertEqual([w["t"] for w in first.words], [10.0, 10.4, 11.1, 11.35])
        self.assertEqual(first.words[-1]["e"], 12.9)
        self.assertEqual(first.e, 12.9)
        # syllable tokens without a space between them are joined into one word
        self.assertEqual([w["w"] for w in second.words], ["Slowly", "going", "dark"])
        self.assertEqual(second.words[0]["t"], 13.0)
        self.assertEqual(second.words[0]["e"], 13.8)

    def test_garbage_is_not_lyrics(self):
        self.assertEqual(parse_lrc("just some prose\nwith no tags").tier, "none")
        self.assertIsNone(lyrics_from_ma(None, "plain words only"))
        self.assertEqual(lyrics_from_ma(None, "[00:01.00]timed text in the plain field").tier, "line")


class LyricsfileTest(unittest.TestCase):
    def test_words_and_syllables(self):
        ly = parse_lyricsfile(LYRICSFILE)
        self.assertEqual(ly.tier, "word")
        self.assertEqual(len(ly.lines), 3)
        self.assertEqual([w["w"] for w in ly.lines[0].words], ["Marble", "staircase", "LOUD", "tonight"])
        self.assertEqual(ly.lines[0].words[1]["t"], 4.4)
        self.assertEqual(ly.lines[0].words[1]["e"], 5.0)
        self.assertIsNone(ly.lines[1].words)
        self.assertEqual(ly.lines[2].words[0]["e"], 12.5)  # filled from the next word's start
        self.assertIsNone(ly.lines[2].words[1]["e"])

    def test_bad_yaml(self):
        self.assertEqual(parse_lyricsfile("lines: [unclosed").tier, "none")
        self.assertEqual(parse_lyricsfile("just: a mapping").tier, "none")

    def test_record_prefers_word_level(self):
        rec = {"id": 7, "lyricsfile": LYRICSFILE, "syncedLyrics": LRC}
        ly = lyrics_from_lrclib_record(rec)
        self.assertEqual((ly.tier, ly.source), ("word", "lrclib:7"))
        ly = lyrics_from_lrclib_record({"id": 8, "syncedLyrics": LRC})
        self.assertEqual((ly.tier, ly.source), ("line", "lrclib:8"))


class CandidateTest(unittest.TestCase):
    def test_closest_duration_then_word_sync(self):
        cands = [
            {"id": 1, "duration": 215, "syncedLyrics": "x"},
            {"id": 2, "duration": 201, "syncedLyrics": "x"},
            {"id": 3, "duration": 199, "syncedLyrics": "x", "hasWordSync": True, "lyricsfile": "y"},
            {"id": 4, "duration": 200, "instrumental": True},
            {"id": 5, "duration": 200, "plainLyrics": "unsynced only"},
        ]
        self.assertEqual(pick_candidate(cands, 200)["id"], 3)
        self.assertEqual(pick_candidate(cands[:2], 200)["id"], 2)
        self.assertIsNone(pick_candidate(cands[:1], 200))  # 15 s off: a different edit
        self.assertIsNone(pick_candidate([], 200))

    def test_clean_title(self):
        self.assertEqual(clean_title("Paper Boats (feat. Somebody) - 2011 Remaster"), "Paper Boats")
        self.assertEqual(clean_title("Paper Boats [Live at the Shed]"), "Paper Boats")
        self.assertEqual(clean_title("(Untitled)"), "(Untitled)")


class ScoreTest(unittest.TestCase):
    track = {"id": "t1", "title": "Test Pattern Blues", "artist": "Nobody", "album": "Bench", "duration": 60.0}

    def test_line_tier_interpolates_inside_lines(self):
        score = build_score(self.track, parse_lrc(LRC))
        self.assertEqual(score["tier"], "line")
        first = score["lines"][0]
        self.assertEqual([w["w"] for w in first["words"]], ["Copper", "kettle", "on", "the", "windowsill"])
        self.assertTrue(all(w["conf"] == 0.3 for w in first["words"]))
        self.assertEqual(first["words"][0]["t"], 5.0)
        times = [w["t"] for w in first["words"]] + [first["words"][-1]["e"]]
        self.assertEqual(times, sorted(times))
        self.assertLessEqual(first["words"][-1]["e"], 9.5)
        durs = {w["w"]: w["e"] - w["t"] for w in first["words"]}
        self.assertGreater(durs["windowsill"], durs["the"] * 2)  # weighted by syllables
        # the empty timed line ended the stanza: nothing runs through it
        self.assertLessEqual(score["lines"][1]["e"], 14.0)

    def test_background_roles_from_parentheses(self):
        score = build_score(self.track, parse_lrc(LRC))
        roles = [(l["role"], " ".join(w["w"] for w in l["words"])) for l in score["lines"]]
        self.assertIn(("bg", "for a while"), roles)
        self.assertIn(("lead", "Static humming for a while"), roles)
        self.assertIn(("bg", "Fading out now"), roles)
        self.assertFalse(any("(" in w["w"] or ")" in w["w"] for l in score["lines"] for w in l["words"]))

    def test_sections(self):
        score = build_score(self.track, parse_lrc(LRC))
        kinds = [(s["type"], s["rep"]) for s in score["sections"]]
        self.assertEqual(kinds[0], ("intro", 1))
        self.assertIn(("chorus", 1), kinds)
        self.assertIn(("chorus", 2), kinds)
        self.assertIn(("verse", 1), kinds)
        self.assertIn("instrumental", [k for k, _ in kinds])  # the 10 s gap between the choruses
        spans = [(s["t"], s["e"]) for s in score["sections"]]
        self.assertEqual(spans, sorted(spans))
        self.assertTrue(all(e > t for t, e in spans))
        self.assertTrue(all("_lines" not in s for s in score["sections"]))

    def test_emphasis_and_flags(self):
        score = build_score(self.track, parse_lyricsfile(LYRICSFILE))
        self.assertEqual(score["tier"], "word")
        words = {w["w"]: w for l in score["lines"] for w in l["words"]}
        self.assertIn("shout", words["LOUD"]["flags"])
        self.assertIn("sustain", words["tonight"]["flags"])  # 1.7 s against a ~0.4 s median
        self.assertGreater(words["LOUD"]["emph"], words["Marble"]["emph"])
        self.assertLess(words["on"]["emph"], words["times"]["emph"])  # stop word vs content word
        self.assertEqual(sum("payoff" in w["flags"] for w in score["lines"][0]["words"]), 1)
        self.assertEqual(words["staircase"]["conf"], 0.7)
        self.assertEqual(words["No"]["conf"], 0.3)  # that line had no word times
        self.assertTrue(all(0 <= w["emph"] <= 1 and w["e"] > w["t"] for w in words.values()))

    def test_no_lyrics(self):
        score = build_score(self.track, None)
        self.assertEqual((score["tier"], score["lines"]), ("none", []))
        self.assertEqual(score["sections"], [{"t": 0.0, "e": 60.0, "type": "instrumental", "rep": 1}])
        self.assertEqual(build_score({"id": "x"}, Lyrics("s", "none"))["sections"], [])

    def test_partial_data_does_not_crash(self):
        score = build_score({"id": "x", "title": "T"}, Lyrics("s", "line", [LyricLine(1.0, "alone here")]), bpm=120.0)
        self.assertEqual(score["bpm"], 120.0)
        self.assertEqual(len(score["lines"]), 1)

    def test_syllables(self):
        self.assertEqual([syllables(w) for w in ("the", "kettle", "windowsill", "strength", "banana,")], [1, 2, 3, 1, 3])


if __name__ == "__main__":
    unittest.main()
