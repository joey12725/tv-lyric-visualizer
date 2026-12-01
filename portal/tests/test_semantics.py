"""Meaning-aware emphasis, score side: title normalisation and matching, thresholds, the missing
model, the provider hook.  Test vocabulary is single common words; no lyric lines."""
import tempfile
import unittest
from pathlib import Path

from portal import semantics as S
from portal.lyrics import LyricLine, Lyrics
from portal.score import build_score
from portal.tests.semantics_pairs import ENTRIES

HAVE_MODEL = S.data_ready()


def _score(title, lines, tier="line"):
    """lines: lists of words; each word lasts 0.4 s."""
    out, t = [], 10.0
    for words in lines:
        ws = []
        for w in words:
            ws.append({"w": w, "t": t, "e": t + 0.4, "conf": 0.9, "emph": 0.5, "flags": []})
            t += 0.5
        out.append({"t": ws[0]["t"], "e": ws[-1]["e"], "role": "lead", "words": ws})
        t += 1.0
    return {"track": {"id": "x", "title": title, "artist": "nobody"}, "tier": tier, "lines": out}


def _flagged(score, flag):
    return [w["w"] for ln in score["lines"] for w in ln["words"] if flag in w["flags"]]


class Normalise(unittest.TestCase):
    def test_title_tokens(self):
        cases = {
            "Bang!": ["bang"],
            "Rock & Roll": ["rock", "and", "roll"],
            "10 Mile Stereo": ["ten", "mile", "stereo"],
            "99 Red Things": ["ninety", "nine", "red", "things"],
            "Blue Door (feat. Somebody)": ["blue", "door"],
            "Blue Door feat. Somebody": ["blue", "door"],
            "Blue Door - Remastered 2011": ["blue", "door"],
            "Blue Door - 2011 Remaster": ["blue", "door"],
            "Blue Door [Live]": ["blue", "door"],
            "(Not Really) Blue Door": ["blue", "door"],
            "Cinnamon, Part 4": ["cinnamon"],
            "Runnin' Home": ["running", "home"],
            "Don't Stop": ["dont", "stop"],
            "Café Señor": ["cafe", "senor"],
            "BLUE   door...": ["blue", "door"],
            "": [],
        }
        for title, want in cases.items():
            self.assertEqual(S.title_tokens(title), want, title)

    def test_a_title_that_is_only_a_bracket_keeps_its_words(self):
        self.assertEqual(S.title_tokens("(Blue Door)"), ["blue", "door"])

    def test_large_numbers_stay_digits(self):
        self.assertEqual(S.norm_tokens("1999"), ["1999"])
        self.assertEqual(S.norm_tokens("7"), ["seven"])


class Match(unittest.TestCase):
    def test_whole_run_and_single_content_words(self):
        title = S.title_tokens("Blue Door")
        got = S.match_title(title, "open the blue door and the door is blue".split())
        self.assertEqual([(a, b) for a, b, _ in got], [(2, 4), (6, 7), (8, 9)])
        self.assertEqual(got[0][2], 1.0)
        self.assertLess(got[1][2], 1.0)

    def test_function_word_title_matches_only_whole(self):
        title = S.title_tokens("Be with You")
        self.assertEqual(S.match_title(title, "you and me with you".split()), [])
        self.assertEqual([(a, b) for a, b, _ in S.match_title(title, "want to be with you now".split())],
                         [(2, 5)])

    def test_partial_run_drops_function_words_at_its_ends(self):
        title = S.title_tokens("The Night We Met")
        got = S.match_title(title, "in the night again".split())
        self.assertEqual([(a, b) for a, b, _ in got], [(2, 3)])
        self.assertEqual(S.match_title(title, "we saw the others".split()), [])

    def test_plural_and_case_and_punctuation(self):
        sc = _score("Lantern", [["Two", "LANTERNS,", "glowing"], ["a", "lantern's", "light"]])
        S.annotate(sc, vectors=None, lexicon=None)
        self.assertEqual(_flagged(sc, "title"), ["LANTERNS,", "lantern's"])

    def test_numeral_title_matches_spelled_out_words(self):
        sc = _score("10 Mile Road", [["ten", "mile", "road", "ahead"]])
        S.annotate(sc, vectors=None, lexicon=None)
        ws = sc["lines"][0]["words"]
        self.assertEqual(_flagged(sc, "title"), ["ten", "mile", "road"])
        self.assertEqual(len({w["run"] for w in ws[:3]}), 1)
        self.assertNotIn("run", ws[3])


class Annotate(unittest.TestCase):
    def test_missing_model_and_lexicon_degrade_to_the_title(self):
        sc = _score("Blue Door", [["the", "blue", "door", "is", "happy"], ["a", "terrible", "window"]])
        S.annotate(sc, vectors=None, lexicon=None)
        self.assertEqual(sc["sem"]["model"], None)
        self.assertFalse(sc["sem"]["lexicon"])
        self.assertEqual(_flagged(sc, "title"), ["blue", "door"])
        self.assertEqual(_flagged(sc, "theme") + _flagged(sc, "pos") + _flagged(sc, "neg"), [])
        for ln in sc["lines"]:
            for w in ln["words"]:
                self.assertTrue(0.0 <= w["sal"] <= 1.0)
        title_sal = min(w["sal"] for w in sc["lines"][0]["words"] if "title" in w["flags"])
        self.assertGreater(title_sal, max(w["sal"] for w in sc["lines"][1]["words"]))

    def test_missing_model_directory(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(Exception):
                S.Store(Path(d))

    def test_no_title_and_no_lines(self):
        sc = _score(None, [["some", "happy", "words"]])
        S.annotate(sc)
        self.assertEqual(_flagged(sc, "title") + _flagged(sc, "theme"), [])
        self.assertFalse(sc["sem"]["title"])
        empty = {"track": {"title": "X"}, "tier": "none", "lines": []}
        self.assertIn("sem", S.annotate(empty))

    def test_twice_is_the_same(self):
        sc = _score("Blue Door", [["the", "blue", "door", "is", "happy"], ["sooo", "terrible"]])
        S.annotate(sc)
        first = [[(w["flags"], w["sal"], w.get("val"), w.get("run")) for w in ln["words"]] for ln in sc["lines"]]
        S.annotate(sc)
        again = [[(w["flags"], w["sal"], w.get("val"), w.get("run")) for w in ln["words"]] for ln in sc["lines"]]
        self.assertEqual(first, again)

    def test_copy_leaves_the_original_alone(self):
        sc = _score("Blue Door", [["the", "blue", "door"]])
        out = S.annotate(sc, inplace=False)
        self.assertNotIn("sem", sc)
        self.assertNotIn("sal", sc["lines"][0]["words"][1])
        self.assertIn("title", out["lines"][0]["words"][1]["flags"])

    @unittest.skipUnless(S.get_lexicon(), "valence lexicon missing")
    def test_valence_and_negation(self):
        sc = _score("Window", [["a", "happy", "morning"], ["a", "terrible", "morning"], ["not", "happy", "today"]])
        S.annotate(sc, vectors=None)
        self.assertEqual(_flagged(sc, "pos"), ["happy"])
        self.assertEqual(_flagged(sc, "neg"), ["terrible"])
        self.assertGreater(sc["lines"][0]["words"][1]["val"], 0.4)
        self.assertLess(sc["lines"][1]["words"][1]["val"], -0.4)
        for ln in sc["lines"]:
            for w in ln["words"]:
                self.assertTrue(-1.0 <= w.get("val", 0.0) <= 1.0)

    def test_held_needs_word_timing_or_a_stretched_spelling(self):
        sc = _score("Window", [["we", "go", "home"], ["we", "go", "hooome"]], tier="word")
        sc["lines"][0]["words"][2]["e"] = sc["lines"][0]["words"][2]["t"] + 2.0
        S.annotate(sc, vectors=None, lexicon=None)
        self.assertEqual(_flagged(sc, "held"), ["home", "hooome"])
        sc = _score("Window", [["we", "go", "home"]], tier="line")
        sc["lines"][0]["words"][2]["e"] = sc["lines"][0]["words"][2]["t"] + 2.0
        S.annotate(sc, vectors=None, lexicon=None)
        self.assertEqual(_flagged(sc, "held"), [])

    @unittest.skipUnless(HAVE_MODEL, "theme tables missing: run scripts/setup.sh")
    def test_theme_words_and_filler(self):
        filler = "table paper street phone money sister morning pencil market love".split()
        sc = _score("Umbrella", [["the", "rain", "and", "the"] + filler[:5], ["a", "storm", "of"] + filler[5:]])
        S.annotate(sc)
        self.assertEqual(sorted(_flagged(sc, "theme")), ["rain", "storm"])
        self.assertEqual(sc["sem"]["model"], S.MODEL_NAME)
        for key in ("v", "model", "lexicon", "title", "provider", "counts", "ms"):
            self.assertIn(key, sc["sem"])

    @unittest.skipUnless(HAVE_MODEL, "theme tables missing: run scripts/setup.sh")
    def test_sm_whips_chains_sex(self):
        filler = "table phone money baby night heart love clock".split()
        sc = _score("S&M", [["the", "whips", "and", "chains", "and", "sex"], filler])
        S.annotate(sc)
        themed = set(_flagged(sc, "theme"))
        self.assertTrue({"whips", "chains", "sex"} <= themed)
        self.assertTrue(themed.isdisjoint(filler))

    @unittest.skipUnless(HAVE_MODEL, "theme tables missing: run scripts/setup.sh")
    def test_a_few_literal_titles(self):
        for title, want in (("Umbrella", "rain"), ("Firework", "flame"), ("Hurricane", "storm")):
            sc = _score(title, [[want, "table", "phone", "money"]])
            S.annotate(sc)
            self.assertIn(want, _flagged(sc, "theme"), title)
            self.assertTrue(set(_flagged(sc, "theme")).isdisjoint({"table", "phone", "money"}))

    @unittest.skipUnless(HAVE_MODEL, "theme tables missing: run scripts/setup.sh")
    def test_tune_precision_floor(self):
        tune = [e for e in ENTRIES if e.split == "tune"]
        self.assertGreaterEqual(len(tune), 30)
        tp = fp = pos = 0
        for e in tune:
            hits = S.score_words(e.title, e.related.split() + e.unrelated.split(), lang=e.lang)
            for w in e.related.split():
                pos += 1
                tp += bool(hits[w]["theme"])
            for w in e.unrelated.split():
                fp += bool(hits[w]["theme"])
        self.assertGreaterEqual(tp / (tp + fp), 0.90)
        self.assertGreaterEqual(tp / pos, 0.45)

    @unittest.skipUnless(HAVE_MODEL, "theme tables missing: run scripts/setup.sh")
    def test_annotation_stays_under_the_time_budget(self):
        words = "rain storm table phone money sister morning pencil market window river street".split()
        bag = (words * 20)[:120]
        lines = [bag[i:i + 6] for i in range(0, len(bag), 6)]
        S.get_store()
        sc = _score("Umbrella", lines)
        S.annotate(sc)
        sc = _score("Umbrella", lines)
        t0 = __import__("time").perf_counter()
        S.annotate(sc)
        elapsed = (__import__("time").perf_counter() - t0) * 1000.0
        self.assertLess(sc["sem"]["ms"], 50.0)
        self.assertLess(elapsed, 50.0)

    def test_aliases_do_not_name_holdout_titles(self):
        aliases = S.get_aliases()
        hold = [e for e in ENTRIES if e.split == "holdout"]
        self.assertGreaterEqual(len(hold), 5)
        banned = set()
        for e in hold:
            banned.add(S.concept_key(e.title))
            toks = S.title_tokens(e.title)
            if toks:
                banned.add("_".join(toks))
        self.assertTrue(set(aliases).isdisjoint(banned))

    def test_concept_key_of_an_abbreviation(self):
        self.assertEqual(S.concept_key("S&M"), "s_m")
        self.assertEqual(S.concept_key("Rock & Roll"), "rock_roll")

    @unittest.skipUnless(HAVE_MODEL, "theme tables missing: run scripts/setup.sh")
    def test_rhymes_of_the_title_are_not_theme(self):
        self.assertTrue(S._rhymes("hang", "bang"))
        self.assertFalse(S._rhymes("storm", "bang"))
        sc = _score("Bang", [["the", "hang", "and", "the", "bang"]])
        S.annotate(sc)
        self.assertNotIn("hang", _flagged(sc, "theme"))


class Provider(unittest.TestCase):
    def tearDown(self):
        S.set_theme_provider(None)

    def test_null_default(self):
        self.assertEqual(S.get_theme_provider().name, "none")
        self.assertEqual(S.get_theme_provider().theme_words("a", "b", "c"), [])

    def test_provider_words_become_theme_and_are_cached(self):
        calls = []

        class Fake:
            name = "fake"

            def theme_words(self, title, artist, lyric):
                calls.append(title)
                return ["chains", "Whips"]

        with tempfile.TemporaryDirectory() as d:
            S.set_theme_provider(Fake(), cache_dir=Path(d))
            for _ in range(2):
                sc = _score("S&M", [["the", "whips", "and", "the", "chains", "again"]])
                S.annotate(sc, vectors=None, lexicon=None)
                self.assertEqual(_flagged(sc, "theme"), ["whips", "chains"])
                self.assertEqual(sc["sem"]["provider"], "fake")
            self.assertEqual(len(calls), 1)
            self.assertEqual(len(list(Path(d).glob("*.json"))), 1)

    def test_a_failing_provider_is_ignored(self):
        class Broken:
            name = "broken"

            def theme_words(self, title, artist, lyric):
                raise RuntimeError("down")

        S.set_theme_provider(Broken(), cache_dir=None)
        sc = _score("Blue Door", [["the", "blue", "door"]])
        S.annotate(sc, vectors=None, lexicon=None)
        self.assertEqual(_flagged(sc, "title"), ["blue", "door"])


class InScore(unittest.TestCase):
    def test_build_score_adds_the_flags_and_keeps_the_schema(self):
        lyr = Lyrics(tier="line", source="test", lines=[LyricLine(t=5.0, text="open the blue door"),
                                                         LyricLine(t=9.0, text="a quiet morning")])
        sc = build_score({"id": "t", "title": "Blue Door", "artist": "x", "duration": 30.0}, lyr, bpm=100.0)
        self.assertIn("sem", sc)
        words = sc["lines"][0]["words"]
        self.assertEqual([w["w"] for w in words if "title" in w["flags"]], ["blue", "door"])
        for ln in sc["lines"]:
            for w in ln["words"]:
                for key in ("w", "t", "e", "conf", "emph", "flags", "sal"):
                    self.assertIn(key, w)


if __name__ == "__main__":
    unittest.main()


class LanguageGuess(unittest.TestCase):
    def test_hangul_german_english(self):
        ko = [[["사랑"], ["오늘"], ["밤"], ["마음"]]] * 4
        de = [[["ich"], ["und"], ["du"], ["nicht"], ["haus"], ["der"]]] * 3
        en = [[["the"], ["and"], ["you"], ["house"], ["night"], ["road"]]] * 3
        self.assertEqual(S.guess_lang(ko), "ko")
        self.assertEqual(S.guess_lang(de), "de")
        self.assertIsNone(S.guess_lang(en))
        self.assertIsNone(S.guess_lang([[["ich"], ["und"]]]))      # too short to say

    def test_annotate_records_the_guess(self):
        score = _score("Haus", [["ich", "und", "du", "nicht", "der", "haus"]] * 3)
        S.annotate(score)
        self.assertEqual(score["sem"]["lang"], "de")
