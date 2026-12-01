"""Auto preset selection against a fixed fake catalogue. No lyric text: the words
in the timed lines are invented, and the Christmas cases use titles only.

    .venv/bin/python -m pytest vizengine/tests/test_auto_select.py
"""

import hashlib
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import numpy as np

from vizengine.auto_select import (
    WEIGHTS,
    AutoDirector,
    SyncExecutor,
    auto_look,
    choose,
    in_season,
    profile,
    track_key,
)
from vizengine.presets import PRESETS_BY_ID

WORDS = "amber lantern river paper stone garden winter copper harbour meadow silver window".split()


def _preset(pid, name, *, flash="low", geometric=False, universal=False, tags):
    return {"id": pid, "look": pid, "name": name, "flash": flash, "geometric": geometric,
            "universal": universal, "tags": tags}


CATALOGUE = [
    _preset("soft", "Soft bokeh lights", tags={
        "short": "soft bokeh lights", "kind": "organic",
        "energy": (0.05, 0.45), "tempo": (60, 100), "valence": (0.35, 0.85), "warmth": 0.90,
        "lyrics_dense": 0.25, "lyrics_sparse": 0.92, "stands_alone": 0.55, "palette": 0.35,
        "genres": {"soul": 0.9, "folk": 0.5},
    }),
    _preset("soft-b", "Soft smoke", tags={
        "short": "soft smoke", "kind": "organic",
        "energy": (0.05, 0.45), "tempo": (60, 100), "valence": (0.35, 0.85), "warmth": 0.88,
        "lyrics_dense": 0.25, "lyrics_sparse": 0.90, "stands_alone": 0.55, "palette": 0.35,
        "genres": {"soul": 0.85, "folk": 0.45},
    }),
    _preset("grid", "A receding grid", geometric=True, universal=True, tags={
        "short": "a receding grid", "kind": "geometric",
        "energy": (0.35, 0.75), "tempo": (80, 140), "valence": (0.30, 0.80), "warmth": 0.35,
        "lyrics_dense": 0.70, "lyrics_sparse": 0.60, "stands_alone": 0.80, "palette": 0.70,
        "genres": {"pop": 0.4, "indie": 0.4},
    }),
    _preset("neon", "Neon rings", flash="medium", geometric=True, universal=True, tags={
        "short": "neon rings", "kind": "geometric",
        "energy": (0.50, 0.90), "tempo": (110, 160), "valence": (0.40, 0.90), "warmth": 0.20,
        "lyrics_dense": 0.55, "lyrics_sparse": 0.45, "stands_alone": 0.75, "palette": 1.0,
        "genres": {"edm": 0.85, "electronic": 0.6},
    }),
    _preset("rage", "A flashing tunnel", flash="high", geometric=True, tags={
        "short": "a flashing tunnel", "kind": "geometric",
        "energy": (0.70, 1.0), "tempo": (120, 190), "valence": (0.15, 0.60), "warmth": 0.15,
        "lyrics_dense": 0.60, "lyrics_sparse": 0.30, "stands_alone": 0.70, "palette": 0.40,
        "genres": {"hard": 0.95, "edm": 0.3},
    }),
    _preset("xmas", "Falling snow and warm lights", tags={
        "short": "falling snow and warm lights", "kind": "organic", "seasonal": "christmas",
        "energy": (0.50, 0.80), "tempo": (90, 140), "valence": (0.60, 1.0), "warmth": 0.95,
        "lyrics_dense": 0.40, "lyrics_sparse": 0.75, "stands_alone": 0.60, "palette": 0.45,
        "genres": {"holiday": 0.95},
    }),
    _preset("ink", "Heavy word cards", flash="medium", tags={
        "short": "heavy word cards", "kind": "type",
        "energy": (0.45, 0.90), "tempo": (80, 140), "valence": (0.20, 0.70), "warmth": 0.40,
        "lyrics_dense": 0.96, "lyrics_sparse": 0.15, "stands_alone": 0.12, "palette": 0.50,
        "genres": {"hip-hop": 0.95},
    }),
    _preset("alone", "A quiet field", tags={
        "short": "a quiet field", "kind": "organic",
        "energy": (0.20, 0.70), "tempo": (70, 140), "valence": (0.25, 0.75), "warmth": 0.55,
        "lyrics_dense": 0.20, "lyrics_sparse": 0.35, "stands_alone": 0.98, "palette": 0.25,
        "genres": {},
    }),
]

DEC = datetime(2026, 12, 10, 20, 0, 0)
JUL = datetime(2026, 7, 10, 15, 0, 0)


def _line(t, n, step, start=0):
    ws = [{"w": WORDS[(start + i) % len(WORDS)], "t": round(t + i * step, 3),
           "e": round(t + (i + 0.7) * step, 3)} for i in range(n)]
    return {"t": t, "e": ws[-1]["e"], "role": "lead", "words": ws}


def _ballad(**over):
    score = {
        "track": {"title": "Afternoon Paper", "artist": "Harbour, Meadow", "album": "Lantern",
                  "duration": 200, "first_artist": "Harbour"},
        "tier": "none", "bpm": 90, "beats": [], "sections": [], "lines": [],
        "info": {"families": {"soul": 0.9}, "mood_av": {"energy": 0.25, "valence": 0.70, "n": 4},
                 "year": 1976, "explicit": False, "moods": ["tender"]},
    }
    score.update(over)
    return score


def _xmas_ballad():
    score = _ballad()
    score["track"] = dict(score["track"], title="Last Christmas")
    return score


def _hard():
    return {
        "track": {"title": "Copper Gate", "artist": "Stone", "album": "Gate", "duration": 180},
        "tier": "none", "bpm": 168, "lines": [], "sections": [],
        "info": {"families": {"hard": 1.0}, "mood_av": {"energy": 0.92, "valence": 0.35, "n": 3},
                 "year": 1994},
    }


def _dense():
    lines = [_line(3.0 * i, 8, 0.22, start=i) for i in range(40)]
    return {
        "track": {"title": "Afternoon Paper", "artist": "Harbour, Meadow", "album": "Lantern",
                  "duration": 200, "first_artist": "Harbour"},
        "tier": "word", "bpm": 98, "lines": lines, "sections": [
            {"t": 0.0, "e": 30.0, "type": "verse"},
            {"t": 30.0, "e": 50.0, "type": "chorus"},
            {"t": 50.0, "e": 80.0, "type": "verse"},
        ],
        "info": {"families": {"hip-hop": 1.0}, "mood_av": {"energy": 0.72, "valence": 0.40, "n": 3},
                 "year": 2014},
    }


def _scores(result):
    return dict(result["ranking"])


class TrackAndSeasonTest(unittest.TestCase):
    def test_track_key_uses_first_artist_title_and_whole_seconds(self):
        self.assertEqual(track_key({"artist": "Harbour, Meadow", "title": "Afternoon Paper",
                                    "duration": 200.8}), "harbour|afternoon paper|200")
        self.assertEqual(track_key({"first_artist": "ABBA", "artist": "Someone Else",
                                    "title": "Waterloo", "duration": 180}), "abba|waterloo|180")
        self.assertEqual(track_key(None), "||0")
        self.assertEqual(track_key({"duration": "nope", "artist": 3}), "||0")

    def test_season_boundaries(self):
        self.assertFalse(in_season(datetime(2026, 11, 24, 23, 0)))
        self.assertTrue(in_season(datetime(2026, 11, 25, 0, 1)))
        self.assertTrue(in_season(datetime(1999, 12, 25)))
        self.assertTrue(in_season(datetime(2027, 1, 6, 23, 59)))
        self.assertFalse(in_season(datetime(2027, 1, 7, 0, 0)))
        self.assertFalse(in_season(None))


class ChristmasTest(unittest.TestCase):
    def test_known_titles_and_the_one_that_is_not(self):
        def lik(title):
            return profile({"track": {"title": title, "artist": "A", "duration": 180}})["christmas"]["value"]

        self.assertGreaterEqual(lik("Last Christmas"), 0.5)
        self.assertGreaterEqual(lik("Let It Snow!"), 0.5)
        self.assertGreaterEqual(lik("Fairytale of New York"), 0.5)
        self.assertGreaterEqual(lik("Do They Know It's Christmas?"), 0.5)
        self.assertLess(lik("Hallelujah"), 0.2)
        album = profile({"track": {"title": "Untitled", "artist": "A", "album": "Christmas Hits",
                                    "duration": 100}})
        self.assertGreaterEqual(album["christmas"]["value"], 0.5)
        # theme words raise the likelihood and are not kept on the profile
        themed = profile({"track": {"title": "Untitled", "artist": "A", "duration": 120},
                          "sem": {"themes": ["sleigh", "reindeer"]}})
        self.assertGreaterEqual(themed["christmas"]["value"], 0.5)
        blob = json.dumps(themed)
        self.assertNotIn("sleigh", blob)
        self.assertNotIn("reindeer", blob)

    def test_in_season_picks_it_and_july_only_raises_the_score(self):
        song = _xmas_ballad()
        plain = _ballad()
        winter = choose(song, catalogue=CATALOGUE, now=DEC)
        summer = choose(song, catalogue=CATALOGUE, now=JUL)
        ordinary = choose(plain, catalogue=CATALOGUE, now=DEC)
        self.assertEqual(winter["preset"], "xmas")
        self.assertIn("Christmas song", winter["reason"])
        self.assertNotEqual(summer["preset"], "xmas")
        self.assertGreater(_scores(summer)["xmas"], _scores(ordinary).get("xmas", -99))
        self.assertNotEqual(ordinary["preset"], "xmas")
        # a song aimed at the hard preset never falls through to the seasonal one
        self.assertNotEqual(choose(_hard(), catalogue=CATALOGUE, now=DEC)["preset"], "xmas")

    def test_holiday_family_counts_and_a_non_christmas_song_is_penalised(self):
        holiday = _ballad()
        holiday["info"] = dict(holiday["info"], families={"holiday": 0.9, "soul": 0.2})
        holiday["track"] = dict(holiday["track"], title="Afternoon Paper")
        self.assertGreaterEqual(profile(holiday)["christmas"]["value"], 0.5)
        self.assertEqual(choose(holiday, catalogue=CATALOGUE, now=DEC)["preset"], "xmas")


class ChooseTest(unittest.TestCase):
    def test_same_inputs_pick_the_same_preset(self):
        a = choose(_ballad(), catalogue=CATALOGUE, now=JUL)
        b = choose(_ballad(), catalogue=CATALOGUE, now=JUL)
        self.assertEqual(a, b)
        self.assertLessEqual(len(a["reason"]), 90)
        self.assertTrue(a["reason"].endswith("soft bokeh lights") or ":" in a["reason"])

    def test_variety_penalty_will_not_repeat_the_preset(self):
        song = _ballad()
        first = choose(song, catalogue=CATALOGUE, now=JUL)
        self.assertIn(first["preset"], ("soft", "soft-b"))
        again = choose(song, catalogue=CATALOGUE, now=JUL, recent=[
            {"preset": first["preset"], "kind": "organic", "album": "Lantern"}])
        self.assertNotEqual(again["preset"], first["preset"])
        self.assertAlmostEqual(_scores(first)[first["preset"]] - _scores(again)[first["preset"]],
                               -WEIGHTS["variety_same"], places=3)

    def test_three_of_a_kind_costs_the_next_one(self):
        song = _ballad()
        recent = [{"preset": "ink", "kind": "organic", "album": "Other"}] * 3
        plain = choose(song, catalogue=CATALOGUE, now=JUL)
        penalised = choose(song, catalogue=CATALOGUE, now=JUL, recent=recent)
        self.assertAlmostEqual(_scores(penalised)["soft"] - _scores(plain)["soft"],
                               WEIGHTS["variety_kind"], places=3)
        self.assertAlmostEqual(_scores(penalised)["grid"] - _scores(plain)["grid"], 0.0, places=3)

    def test_same_album_prefers_the_opposite_kind(self):
        song = _ballad()
        recent = [{"preset": "soft", "kind": "organic", "album": "Lantern"}]
        plain = choose(song, catalogue=CATALOGUE, now=JUL)
        mixed = choose(song, catalogue=CATALOGUE, now=JUL, recent=recent)
        self.assertAlmostEqual(_scores(mixed)["grid"] - _scores(plain)["grid"],
                               WEIGHTS["variety_album"], places=3)

    def test_user_colours_prefer_a_high_palette(self):
        bare = {"track": {"title": "Plain Window", "artist": "A", "duration": 200}}
        own = choose(bare, catalogue=CATALOGUE, settings={"overlay": "none"})
        coloured = choose(bare, catalogue=CATALOGUE, settings={"overlay": "none", "colors": ["#123456"]})
        self.assertEqual(own["preset"], "alone")
        self.assertEqual(coloured["preset"], "neon")
        self.assertIn("your colours", coloured["reason"])

    def test_no_lyrics_and_overlay_none_prefer_what_stands_alone(self):
        bare = {"track": {"title": "Plain Window", "artist": "A", "duration": 200}}
        self.assertEqual(choose(bare, catalogue=CATALOGUE)["preset"], "alone")
        # timed words are present, but the overlay is not lyrics, so density must not win
        covered = choose(_dense(), catalogue=CATALOGUE, settings={"overlay": "none"})
        shown = choose(_dense(), catalogue=CATALOGUE, settings={"overlay": "lyrics"})
        covered_tags = next(p["tags"] for p in CATALOGUE if p["id"] == covered["preset"])
        self.assertGreaterEqual(covered_tags["stands_alone"], 0.75)
        self.assertNotEqual(covered_tags["kind"], "type")     # the words are the show: no words, no show
        self.assertEqual(shown["preset"], "ink")
        self.assertIn("dense rap verses", shown["reason"])
        self.assertNotIn("amber", shown["reason"])
        self.assertNotIn("lantern", shown["reason"])

    def test_flash_ceiling_drops_the_high_presets(self):
        song = _hard()
        open_room = choose(song, catalogue=CATALOGUE, room={"flash_max": "high"})
        capped = choose(song, catalogue=CATALOGUE, room={"flash_max": "low"})
        self.assertEqual(open_room["preset"], "rage")
        self.assertNotEqual(capped["preset"], "rage")
        self.assertNotIn("rage", _scores(capped))
        self.assertNotIn("neon", _scores(capped))  # medium is also above "low"
        self.assertNotIn("ink", _scores(capped))

    def test_missing_and_malformed_scores_still_pick(self):
        ids = {p["id"] for p in CATALOGUE}
        broken = {"track": {"duration": "long", "artist": 5, "title": None},
                  "bpm": "fast", "beats": ["x", None], "mood": [], "sem": "no",
                  "info": {"families": "nope", "mood_av": None, "year": "nineteen", "keywords": None},
                  "lines": ["nope", {"words": "x"}], "sections": "no"}
        picks = set()
        for score in (None, {}, {"track": {}}, broken):
            got = choose(score, catalogue=CATALOGUE, now=JUL)
            self.assertIn(got["preset"], ids)
            self.assertEqual(got, choose(score, catalogue=CATALOGUE, now=JUL))
            picks.add(got["preset"])
        # no measured dimensions: the jitter, not one fixed preset, decides
        for i in range(16):
            picks.add(choose({"track": {"title": f"Track {i}", "artist": "A", "duration": 180}},
                             catalogue=CATALOGUE)["preset"])
        self.assertGreater(len(picks), 1)

    def test_snapshot_of_a_fixed_profile(self):
        got = choose(_ballad(), catalogue=CATALOGUE, now=datetime(2026, 6, 1, 21, 30))
        ranking = [(i, round(s, 4)) for i, s in got["ranking"]]
        self.assertEqual(ranking, SNAPSHOT)
        self.assertEqual(got["preset"], ranking[0][0])
        self.assertLessEqual(len(got["reason"]), 90)


# Deterministic ranking of _ballad() on CATALOGUE at 2026-06-01 21:30. Literal on purpose.
SNAPSHOT = [
    ("soft", 4.4494),
    ("soft-b", 4.4115),
    ("alone", 3.8486),
    ("grid", 2.6569),
    ("neon", 1.1915),
]


class RealCatalogueTest(unittest.TestCase):
    def test_every_pick_is_a_real_preset(self):
        for score in (None, {}, _ballad(), _xmas_ballad(), _hard(), _dense()):
            got = choose(score, now=DEC)
            self.assertIn(got["preset"], PRESETS_BY_ID)
            self.assertEqual(got["look"], PRESETS_BY_ID[got["preset"]].get("look") or got["preset"])
        self.assertIn(auto_look(_ballad()), {p["look"] for p in PRESETS_BY_ID.values()} | set(PRESETS_BY_ID))


class TuningRulesTest(unittest.TestCase):
    """Rules added while tuning on the library."""

    def test_a_description_keyword_alone_is_not_a_christmas_song(self):
        score = _ballad()
        score["info"] = dict(score["info"], keywords=["christmas"])     # the artist once made a holiday record
        got = choose(score, catalogue=CATALOGUE, now=DEC)
        self.assertNotEqual(got["preset"], "xmas")
        self.assertNotIn("Christmas", got["reason"])

    def test_everyday_holiday_words_only_nudge(self):
        for title in ("Holiday", "Santa Monica", "Blood Upon the Snow"):
            score = _hard()
            score["track"] = dict(score["track"], title=title)
            self.assertNotEqual(choose(score, catalogue=CATALOGUE, now=DEC)["preset"], "xmas", title)

    def test_a_repeated_hook_favours_presets_built_for_it(self):
        cat = [dict(p, tags=dict(p["tags"])) for p in CATALOGUE]
        for p in cat:
            if p["id"] == "grid":
                p["tags"]["hooks"] = 1.0
        song = _dense()
        plain = dict(_scores(choose(song, catalogue=CATALOGUE, settings={"overlay": "lyrics"})))
        hooked = dict(_scores(choose(song, catalogue=cat, settings={"overlay": "lyrics"})))
        self.assertGreater(hooked["grid"], plain["grid"])
        # without words on screen the hook means nothing
        a = dict(_scores(choose(song, catalogue=CATALOGUE, settings={"overlay": "none"})))
        b = dict(_scores(choose(song, catalogue=cat, settings={"overlay": "none"})))
        self.assertAlmostEqual(a.get("grid", 0.0), b.get("grid", 0.0))

    def test_every_real_preset_has_the_tags_auto_needs(self):
        for p in PRESETS_BY_ID.values():
            tags = p.get("tags") or {}
            self.assertTrue(isinstance(tags.get("short"), str) and tags["short"].strip(), p["id"])
            self.assertIn(tags.get("kind"), ("organic", "geometric", "type"), p["id"])


class DirectorTest(unittest.TestCase):
    def _director(self, features_fn=None, cache_dir=None):
        return AutoDirector(catalogue=CATALOGUE, executor=SyncExecutor(),
                            features_fn=features_fn, cache_dir=cache_dir)

    def test_settles_then_locks_and_a_new_track_opens_it(self):
        d = self._director()
        first = d.on_score(_ballad(), {"overlay": "lyrics"}, 1.0, now=JUL)
        self.assertEqual(first["preset"], "soft")
        self.assertIsNone(d.on_score(_ballad(), {"overlay": "lyrics"}, 3.0, now=JUL))
        changed = d.on_score(_dense(), {"overlay": "lyrics"}, 5.0, now=JUL)
        self.assertEqual(changed["preset"], "ink")
        self.assertIsNone(d.on_score(_ballad(), {"overlay": "lyrics"}, 12.0, now=JUL))
        self.assertEqual(d.status()["preset"], "ink")
        self.assertEqual(d.status()["source"], "metadata")
        self.assertFalse(d.status()["refined"])
        other = _ballad()
        other["track"] = dict(other["track"], title="Other Paper")
        fresh = d.on_score(other, {"overlay": "lyrics"}, 40.0, now=JUL)
        self.assertIsNotNone(fresh)
        # the two calm presets are within a jitter of each other, so a new title
        # may land on either; it must not stay on the locked rap pick
        self.assertIn(fresh["preset"], ("soft", "soft-b"))
        self.assertNotEqual(fresh["preset"], "ink")

    def test_settings_rechoose_immediately(self):
        d = self._director()
        d.on_score(_ballad(), {"overlay": "lyrics"}, 1.0, now=JUL)
        d.on_score(_ballad(), {"overlay": "lyrics"}, 20.0, now=JUL)  # locked
        got = d.on_settings({"overlay": "none", "colors": ["#123456"]}, 22.0)
        self.assertIsNotNone(got)
        self.assertIn("your colours", got["reason"])
        self.assertEqual(d.status()["preset"], got["preset"])

    def test_one_refinement_at_a_section_boundary(self):
        loud = {"seconds": 30.0, "bpm": 170.0, "tempo_conf": 0.9, "energy": 0.95,
                "brightness": 0.85, "percussive": 0.9, "bass": 0.15, "vocal": 0.2, "vocal_conf": 0.25}

        def fake(_store, _t0, _t1):
            return dict(loud)

        d = self._director(features_fn=fake)
        # no song facts: the audio is the main evidence (with facts it is blended with them)
        score = _ballad(info={})
        score["sections"] = [{"t": 0.0, "e": 30.0, "type": "intro"},
                             {"t": 30.0, "e": 60.0, "type": "chorus"},
                             {"t": 60.0, "e": 120.0, "type": "verse"}]
        first = d.on_score(score, {"overlay": "none"}, 0.5, now=JUL)["preset"]
        self.assertNotEqual(first, "rage")
        store = _Store(coverage=1.0, span=(0.0, 80.0))
        # 21 s of audio is enough to analyse, but no section has been crossed in range
        self.assertIsNone(d.tick(21.0, store))
        self.assertFalse(d.status()["refined"])
        self.assertEqual(d.status()["preset"], first)
        switched = d.tick(30.5, store)
        self.assertIsNotNone(switched)
        self.assertEqual(switched["preset"], "rage")
        self.assertTrue(d.status()["refined"])
        self.assertEqual(d.status()["source"], "audio")
        # one refinement only, even at a later boundary
        self.assertIsNone(d.tick(60.5, store))
        self.assertEqual(d.status()["preset"], "rage")

    def test_refinement_needs_the_margin_and_the_window(self):
        calm = {"seconds": 25.0, "bpm": 88.0, "tempo_conf": 0.85, "energy": 0.28,
                "brightness": 0.15, "percussive": 0.1, "bass": 0.55, "vocal": 0.4, "vocal_conf": 0.25}

        def fake(_store, _t0, _t1):
            return dict(calm)

        d = self._director(features_fn=fake)
        score = _ballad()
        score["sections"] = [{"t": 10.0, "e": 20.0, "type": "intro"},
                             {"t": 24.0, "e": 40.0, "type": "verse"},
                             {"t": 110.0, "e": 140.0, "type": "outro"}]
        d.on_score(score, {"overlay": "none"}, 0.0, now=JUL)
        store = _Store(coverage=1.0, span=(0.0, 130.0))
        self.assertIsNone(d.tick(12.0, store))   # boundary at 10 s is before the window
        self.assertIsNone(d.tick(24.5, store))   # audio agrees with the current pick
        self.assertFalse(d.status()["refined"])
        self.assertEqual(d.status()["preset"], "soft")
        self.assertIsNone(d.tick(112.0, store))  # 110 s is outside the 15–100 s window
        self.assertEqual(d.status()["source"], "metadata")

    def test_cached_whole_track_audio_is_not_refined_again(self):
        score = _ballad()
        score["info"] = dict(audio={
            "seconds": 180.0, "bpm": 168.0, "tempo_conf": 0.9, "energy": 0.95,
            "brightness": 0.8, "percussive": 0.85, "bass": 0.2, "vocal": 0.2, "vocal_conf": 0.25,
        })
        score["sections"] = [{"t": 30.0, "e": 50.0, "type": "chorus"}]

        def boom(*_a, **_k):
            raise AssertionError("live analysis should not run")

        d = self._director(features_fn=boom)
        first = d.on_score(score, {"overlay": "none"}, 0.0, now=JUL)
        self.assertEqual(first["preset"], "rage")
        self.assertEqual(d.status()["source"], "cached-audio")
        self.assertIsNone(d.tick(31.0, _Store(coverage=1.0, span=(0.0, 40.0))))
        self.assertFalse(d.status()["refined"])
        self.assertEqual(d.status()["preset"], "rage")

    def test_whole_track_cache_is_written_once_coverage_is_high_enough(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            d = self._director(features_fn=lambda store, t0, t1: {"seconds": t1 - t0, "energy": 0.4,
                                                                 "bpm": 90.0, "tempo_conf": 0.8},
                               cache_dir=cache)
            d.on_score(_ballad(), {"overlay": "none"}, 0.0, now=JUL)
            d.whole_track_done(_Store(coverage=0.5, span=(0.0, 200.0)), 200.0)
            self.assertEqual(list(cache.glob("*.json")), [])
            d.tick(5.0)         # the coverage check runs at most every 2 s of song time
            d.whole_track_done(_Store(coverage=0.95, span=(0.0, 200.0)), 200.0)
            key = track_key(_ballad()["track"])
            path = cache / (hashlib.sha1(key.encode("utf-8")).hexdigest() + ".json")
            self.assertTrue(path.is_file())
            saved = json.loads(path.read_text())
            self.assertEqual(saved["bpm"], 90.0)
            self.assertAlmostEqual(saved["energy"], 0.4)
            # a second call does not start another job or rewrite with a different span
            d.tick(10.0)
            d.whole_track_done(_Store(coverage=1.0, span=(0.0, 10.0)), 200.0)
            self.assertEqual(json.loads(path.read_text())["seconds"], saved["seconds"])


class _Store:
    def __init__(self, coverage, span):
        self._coverage = coverage
        self._span = span
        # one-second blocks like vizengine.audio.PCMStore: the first `coverage` of the span
        lo, hi = int(span[0]), int(span[1])
        self._blocks = {b: None for b in range(lo, lo + int(round((hi - lo) * coverage)))}

    def span(self):
        return self._span

    def read(self, t0, t1):
        return np.zeros((8, 2), np.float32), self._coverage


if __name__ == "__main__":
    unittest.main()
