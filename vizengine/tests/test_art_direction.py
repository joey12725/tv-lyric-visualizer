"""Tests for the line-level treatment (the sweep), the Auto look, readable sizes and Low Lamp's
single slot. All lyric text here is invented for the test.

    .venv/bin/python -m pytest vizengine/tests
"""

import unittest

from vizengine import FONTS_DIR, looks
from vizengine.stage.planner import MIN_WORD_EM, build_plan, layout_phrase

WORDS = "amber lantern river paper stone garden winter copper harbour meadow silver window candle".split()


def _line(t, e, n, role="lead", start=0):
    return {"t": t, "e": e, "role": role, "text": " ".join(WORDS[(start + i) % len(WORDS)] for i in range(n))}


def _word_line(t, n, step, role="lead", start=0, bang=False):
    ws = [{"w": WORDS[(start + i) % len(WORDS)] + ("!" if bang else ""), "t": t + i * step, "e": t + (i + 0.8) * step,
           "conf": 0.9} for i in range(n)]
    return {"t": t, "e": ws[-1]["e"], "role": role, "words": ws}


def _score(lines, tier="line", duration=200.0, bpm=110.0, **track):
    return {"track": dict({"id": "t", "title": "Test", "duration": duration}, **track), "tier": tier, "bpm": bpm,
            "lines": lines, "sections": [], "beats": [], "downbeats": []}


class AutoLookTest(unittest.TestCase):
    """looks.auto_look is a thin entry point to vizengine/auto_select.py (tested there)."""

    def _tags(self, look_id):
        from vizengine import presets
        return presets.preset_for_look(look_id)["tags"]

    def test_dense_delivery_gets_a_preset_that_carries_words(self):
        s = _score([_line(2.5 * i, 2.5 * i + 2.4, 9, start=i) for i in range(70)], duration=180.0, bpm=95.0)
        self.assertGreaterEqual(self._tags(looks.auto_look(s))["lyrics_dense"], 0.5)

    def test_long_slow_lines_get_a_calm_preset(self):
        s = _score([_line(10 * i, 10 * i + 9.8, 12, start=3 * i) for i in range(18)], bpm=70.0)
        self.assertLessEqual(self._tags(looks.auto_look(s))["energy"][0], 0.3)

    def test_genre_counts(self):
        lines = [_line(3 * i, 3 * i + 2.4, 4, start=7 * i) for i in range(50)]
        hard = looks.auto_look(_score(lines, bpm=150.0, genres=["Heavy Metal"]))
        calm = looks.auto_look(_score(lines, bpm=70.0, genres=["Ambient"]))
        self.assertNotEqual(hard, calm)
        self.assertLessEqual(self._tags(calm)["energy"][0], 0.3)

    def test_every_answer_is_a_look_and_is_stable(self):
        ids = {l["id"] for l in looks.LOOKS}
        for s in (None, {}, {"lines": "x"}, _score([_line(1, 2, 1)]), _score([{"t": "a"}])):
            a = looks.auto_look(s)
            self.assertIn(a, ids)
            self.assertEqual(a, looks.auto_look(s))
        self.assertEqual(looks.public_looks()[0]["id"], "auto")
        self.assertEqual(len(looks.public_looks()), 1 + len(looks.LOOKS))


class LinePlanTest(unittest.TestCase):
    def test_a_long_untimed_line_is_cut_into_balanced_phrases(self):
        plan = build_plan(_score([_line(10, 16, 11), _line(16, 22, 3)]), max_words=4)
        first = [p for p in plan.phrases if p.line_idx == 0]
        self.assertEqual(sum(len(p.words) for p in first), 11)
        self.assertEqual(len(first), 3)
        self.assertTrue(all(2 <= len(p.words) <= 4 and p.unit == "line" for p in first))
        self.assertTrue(all(a.t1 <= b.t0 + 1e-6 for a, b in zip(first, first[1:])))
        # a look may take more words from an untimed line than from a timed one (poster stacks)
        plan = build_plan(_score([_line(10, 16, 6)]), max_words=3, line_words=6)
        self.assertEqual([len(p.words) for p in plan.phrases], [6])


class StageArtTest(unittest.TestCase):
    def setUp(self):
        try:
            from vizengine import gl as G
            from vizengine.stage import Stage
            self.ctx = G.create_context()
        except Exception as exc:
            self.skipTest(f"no GL context: {exc!r}")
        import os
        if not os.path.isdir(str(FONTS_DIR)):
            self.skipTest("fonts missing: run scripts/setup.sh")
        self.Stage = Stage

    def tearDown(self):
        ctx = getattr(self, "ctx", None)
        if ctx is not None:
            ctx.release()

    def _run(self, stage, t0, t1, feats, probe=None):
        t, dt = t0, 1 / 30
        while t < t1:
            stage.prepare(t, dt, feats)
            if probe:
                probe(t)
            t += dt

    def test_sweep_follows_the_voice_band_within_bounds(self):
        # short enough that the line is not treated as a padded gap (that compresses the spread)
        score = _score([_line(2, 5, 5), _line(5.2, 8.2, 5, start=5)])
        got = {}
        for name, mid in (("loud", 1.0), ("quiet", 0.0)):
            stage = self.Stage(self.ctx, 640, 360, str(FONTS_DIR))
            stage.set_look("tidewater", snap=True)
            stage.set_score(score)
            seen = []

            def probe(t, stage=stage, seen=seen):
                for inst in stage.insts:
                    if inst.ph.idx == 0 and inst.tv is not None and 2.0 < t < 5.0:
                        self.assertEqual(inst.line_mode, "sweep")
                        self.assertLessEqual(inst.tv, t + 0.12 + 1e-6)
                        self.assertGreaterEqual(inst.tv, t - 0.18 - 1e-6)
                        seen.append((t, inst.tv, int(inst.started.sum())))
            self._run(stage, 1.0, 5.2, {"has_audio": True, "mid": mid, "onset": 0.0}, probe)
            got[name] = seen
        at = lambda seen, t: min(seen, key=lambda r: abs(r[0] - t))
        self.assertGreater(at(got["loud"], 3.6)[1], at(got["quiet"], 3.6)[1] + 0.2)   # the sweep leads / lags
        self.assertGreaterEqual(at(got["loud"], 3.6)[2], at(got["quiet"], 3.6)[2])
        self.assertEqual(at(got["quiet"], 4.8)[2], 5)                                  # and still finishes the line

    def test_no_word_is_set_below_the_readable_size(self):
        stage = self.Stage(self.ctx, 1280, 720, str(FONTS_DIR))
        for look_id in ("rapids", "marquee", "glasswork", "tidewater"):
            look = looks.get_look(look_id)
            plan = build_plan(_score([_word_line(5, 8, 0.4)], tier="word"), max_words=8)
            for ph in plan.phrases:
                for w in ph.words:
                    w.cls = 0
                ph.words[3].cls = 2
                lay = layout_phrase(ph, look, dict(stage.dials, size=1.0, presence=1.0), stage.book, 1280, 720)
                self.assertGreaterEqual(min(w.size for w in lay.words), MIN_WORD_EM * 720 * 0.999, look_id)

    def test_low_lamp_lines_share_one_slot(self):
        # ping_pong is 0: the old line leaves upward out of the one slot, it does not stack
        stage = self.Stage(self.ctx, 640, 360, str(FONTS_DIR))
        stage.set_look("low-lamp", snap=True)
        stage.set_score(_score([_line(2, 6, 5), _line(6, 10, 5, start=5), _line(10, 14, 5, start=2)]))
        ys = {}
        self._run(stage, 1.0, 13.0, {}, lambda t: [ys.setdefault(i.ph.line_idx, i.origin[1]) for i in stage.insts])
        self.assertEqual(sorted(ys), [0, 1, 2])
        # the quiet line is larger than it was; the shared slot still lands on one baseline
        self.assertAlmostEqual(ys[0], ys[1], delta=4)
        self.assertAlmostEqual(ys[0], ys[2], delta=4)

    def test_auto_follows_the_score_and_a_pinned_look_does_not(self):
        stage = self.Stage(self.ctx, 640, 360, str(FONTS_DIR))
        dense = _score([_line(2.5 * i, 2.5 * i + 2.4, 9, start=i) for i in range(70)], duration=180.0, bpm=95.0)
        stage.set_look("auto")
        stage.set_score(dense)
        from vizengine import presets
        picked = stage.status()["look"]
        # Auto (vizengine/auto_select.py) picks a preset that carries wordy lyrics
        self.assertGreaterEqual(presets.preset_for_look(picked)["tags"]["lyrics_dense"], 0.5)
        self.assertEqual(stage.status()["look_mode"], "auto")
        self.assertTrue(stage.status()["auto"]["reason"])
        self.assertEqual(stage.plan.tier, "line")
        stage.set_score(None)       # a track change: the picture stays until the next score
        self.assertEqual(stage.status()["look"], picked)
        stage.set_look("marquee")
        stage.set_score(dense)
        self.assertEqual(stage.status()["look"], "marquee")
        self.assertEqual(stage.status()["look_mode"], "pinned")


if __name__ == "__main__":
    unittest.main()
