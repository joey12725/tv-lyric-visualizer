"""Meaning-aware emphasis, planner side: at most one focus per phrase, the budget, determinism,
a repeated chorus, the fallbacks.  Test vocabulary is single common words; no lyric lines."""
import unittest

from vizengine import looks
from vizengine.stage import planner
from vizengine.stage.planner import REASONS, build_plan, emphasis_table

NOUNS = ("table paper street phone money sister morning chair pencil market window garden river "
         "engine pillow candle doctor bridge letter kitchen").split()
GLUE = "the a and of in to it we".split()


def _song(n_lines=60, title="Blue Lantern", tier="word", chorus_every=0, track="t1", sem=True):
    """Lines of five words with a content word last; every `chorus_every`-th line is the chorus."""
    lines, t = [], 10.0
    for i in range(n_lines):
        if chorus_every and i % chorus_every == 0:
            words = ["we", "are", "blue", "lantern"]
        else:
            words = [GLUE[i % 8], NOUNS[i % 20], GLUE[(i + 3) % 8], GLUE[(i + 5) % 8], NOUNS[(i * 7 + 3) % 20]]
        ws = []
        for w in words:
            ws.append({"w": w, "t": round(t, 2), "e": round(t + 0.35, 2), "conf": 0.9})
            t += 0.4
        lines.append({"t": ws[0]["t"], "e": ws[-1]["e"], "role": "lead", "words": ws})
        t += 1.2
    score = {"track": {"id": track, "title": title, "duration": t}, "tier": tier, "lines": lines, "bpm": 100}
    if not sem:
        score["sem"] = {"v": 0}        # marks the score as already annotated: nothing is added
    return score


def _focus(plan):
    return [(p.reason, tuple(i for i, w in enumerate(p.words) if w.focus)) for p in plan.phrases]


class Focus(unittest.TestCase):
    def test_at_most_one_unit_per_phrase(self):
        plan = build_plan(_song(chorus_every=5))
        for p in plan.phrases:
            fw = [w for w in p.words if w.focus]
            if not p.reason:
                self.assertEqual(fw, [])
                if len(p.words) > 1:
                    self.assertTrue(all(w.cls == 0 for w in p.words))
                continue
            self.assertIn(p.reason, REASONS)
            self.assertTrue(fw)
            self.assertEqual({w.focus for w in fw}, {p.reason})
            if p.reason == "pair":
                self.assertLessEqual(len(fw), 2)
            elif p.reason == "title":
                self.assertEqual(len({w.run for w in fw}), 1)
            else:
                self.assertEqual(len(fw), 1)

    def test_title_run_is_one_unit_with_the_strongest_treatment(self):
        plan = build_plan(_song(chorus_every=5))
        hits = [p for p in plan.phrases if p.reason == "title"]
        self.assertGreaterEqual(len(hits), 10)
        for p in hits:
            self.assertEqual([w.text for w in p.words if w.focus], ["blue", "lantern"])
            self.assertTrue(all(w.cls == 3 for w in p.words if w.focus))
            self.assertTrue(all(w.cls == 0 for w in p.words if not w.focus))

    def test_budget(self):
        for track in ("a", "b", "c", "d"):
            plan = build_plan(_song(n_lines=80, track=track))
            st = plan.focus_stats
            share = st["focus"] / st["phrases"]
            self.assertGreaterEqual(share, 0.38, track)
            self.assertLessEqual(share, 0.67, track)
            self.assertGreater(sum(1 for p in plan.phrases if not p.reason), 0)

    def test_never_more_than_a_few_in_a_row_without_the_title(self):
        plan = build_plan(_song(n_lines=80, title=None))
        run = longest = 0
        for p in plan.phrases:
            run = run + 1 if p.reason else 0
            longest = max(longest, run)
        self.assertLessEqual(longest, planner.FOCUS_RUN)

    def test_function_words_only_gives_no_focus(self):
        lines = [{"t": 5.0 + 3 * i, "e": 7.0 + 3 * i, "role": "lead",
                  "words": [{"w": w, "t": 5.0 + 3 * i + 0.4 * k, "e": 5.3 + 3 * i + 0.4 * k}
                            for k, w in enumerate(["and", "it", "is", "the"])]} for i in range(10)]
        plan = build_plan({"track": {"id": "f"}, "tier": "word", "lines": lines, "sem": {"v": 0}})
        self.assertEqual(plan.focus_stats["focus"], 0)
        self.assertTrue(all(w.cls == 0 for p in plan.phrases for w in p.words))

    def test_deterministic_and_seeded_by_track(self):
        a = _focus(build_plan(_song(track="same")))
        b = _focus(build_plan(_song(track="same")))
        self.assertEqual(a, b)
        c = _focus(build_plan(_song(track="other")))
        self.assertNotEqual(a, c)

    def test_a_repeated_phrase_keeps_its_choice(self):
        score = _song(n_lines=20, title=None)
        score["lines"] += [dict(ln, t=ln["t"] + 200, e=ln["e"] + 200,
                                words=[dict(w, t=w["t"] + 200, e=w["e"] + 200) for w in ln["words"]])
                           for ln in score["lines"]]
        got = _focus(build_plan(score))
        self.assertEqual(got[:20], got[20:])

    def test_no_title_falls_back_to_position(self):
        plan = build_plan(_song(title=None))
        st = plan.focus_stats
        self.assertEqual(st["title"] + st["theme"], 0)
        self.assertGreater(st["last"], 0)
        self.assertGreaterEqual(st["focus"] / st["phrases"], 0.38)

    def test_line_timed_song(self):
        plan = build_plan(_song(tier="line", chorus_every=6), max_words=4, line_words=5)
        self.assertTrue(all(p.unit == "line" for p in plan.phrases))
        self.assertGreater(plan.focus_stats["title"], 0)
        self.assertEqual(plan.focus_stats["held"], 0)

    def test_score_without_meaning_flags_still_plans(self):
        plan = build_plan(_song(sem=False, chorus_every=5))
        st = plan.focus_stats
        self.assertEqual(st["title"] + st["theme"] + st["pair"], 0)
        self.assertGreater(st["focus"], 0)

    def test_without_the_portal_package(self):
        import builtins
        real = builtins.__import__

        def no_portal(name, *a, **k):
            if name == "portal" or name.startswith("portal."):
                raise ImportError(name)
            return real(name, *a, **k)

        builtins.__import__ = no_portal
        try:
            plan = build_plan(_song(chorus_every=5))
        finally:
            builtins.__import__ = real
        self.assertEqual(plan.focus_stats["title"], 0)
        self.assertGreater(plan.focus_stats["focus"], 0)

    def test_held_last_word_is_a_candidate_and_rises_with_duration(self):
        def phrase(hold):
            words = [{"w": w, "t": 5.0 + 0.4 * k, "e": 5.3 + 0.4 * k, "conf": 0.9, "flags": []}
                     for k, w in enumerate(["we", "walk", "home"])]
            words[-1]["e"] = words[-1]["t"] + hold
            words[-1]["flags"] = ["held"]
            plan = build_plan({"track": {"id": "h"}, "tier": "word", "sem": {"v": 0},
                               "lines": [{"t": 5.0, "e": 9.0, "role": "lead", "words": words}]})
            return plan.phrases[0]
        short, long = phrase(1.0), phrase(2.4)
        self.assertEqual(long.reason, "held")
        self.assertEqual([w.text for w in long.words if w.focus], ["home"])
        cs = dict((c[1], c[0]) for c in planner._candidates(short))
        cl = dict((c[1], c[0]) for c in planner._candidates(long))
        self.assertGreater(cl["held"], cs["held"])
        self.assertGreaterEqual(long.words[-1].emph, 0.85)

    def test_valence_pair_is_mirrored_and_sparing(self):
        def line(i, a, b):
            t = 5.0 + 3.0 * i
            ws = [("so", 0, []), (a, 0.6, ["pos"]), ("and", 0, []), (b, -0.6, ["neg"])]
            return {"t": t, "e": t + 2, "role": "lead",
                    "words": [{"w": w + (str(i) if v else ""), "t": t + 0.4 * k, "e": t + 0.4 * k + 0.3,
                               "val": v, "flags": list(f), "sal": 0.5 if v else 0.1}
                              for k, (w, v, f) in enumerate(ws)]}
        plan = build_plan({"track": {"id": "p"}, "tier": "word", "sem": {"v": 0},
                           "lines": [line(i, "sweet", "bitter") for i in range(12)]})
        pairs = [p for p in plan.phrases if p.reason == "pair"]
        self.assertTrue(pairs)
        self.assertLessEqual(len(pairs), 2)
        for p in pairs:
            self.assertEqual(sorted(w.pole for w in p.words if w.focus), [-1, 1])
            self.assertEqual([w.pole for w in p.words if w.val > 0], [1])


class Treatments(unittest.TestCase):
    def test_every_lyric_look_draws_every_reason(self):
        for look in looks.LOOKS:
            if not look["lyrics"]:
                continue
            table = emphasis_table(look.get("emphasis"))
            self.assertIn("emphasis", look, look["id"])
            for r in REASONS:
                self.assertIn(r, look["emphasis"], look["id"])
                self.assertIn(table[r]["cls"], (0, 1, 2, 3))
            self.assertGreaterEqual(table["title"]["cls"], table["theme"]["cls"])
            self.assertGreaterEqual(table["theme"]["cls"], table["last"]["cls"])
            self.assertGreater(table["title"]["hold"], 0.0)
            self.assertGreater(table["held"]["track"], 1.0)
            # the title must differ from the theme by more than size
            self.assertNotEqual({k: v for k, v in table["title"].items() if k not in ("cls", "reason")},
                                {k: v for k, v in table["theme"].items() if k not in ("cls", "reason")})

    def test_default_table(self):
        t = emphasis_table(None)
        self.assertEqual(t["title"]["cls"], 3)
        self.assertEqual(t["last"]["reason"], "last")


if __name__ == "__main__":
    unittest.main()
