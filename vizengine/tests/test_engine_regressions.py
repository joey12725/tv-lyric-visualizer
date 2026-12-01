"""Regression tests for defects found in review. All lyric text comes from the built-in demo song.

    .venv/bin/python -m unittest discover -s vizengine/tests -t .

The stage test needs a headless GL context and the fonts from scripts/setup.sh; it is skipped
when either is missing.
"""

import copy
import unittest

from vizengine import FONTS_DIR, demo
from vizengine.audio import AudioFeed, BeatGrid
from vizengine.control import Transport
from vizengine.render import Engine


class BeatGridTest(unittest.TestCase):
    def test_repeated_beats_do_not_divide_by_zero(self):
        # two or three beats known, two of them identical, no bpm: this used to raise
        # ZeroDivisionError inside the render loop and take the engine down on every restart
        for beats in ([1.0, 1.0], [1.0, 2.0, 2.0], [3.0, 3.0, 3.0]):
            grid = BeatGrid({"beats": beats, "downbeats": beats})
            for t in (0.0, 0.5, 1.0, 2.5, 9.0):
                phase, _ = grid.beat(t)
                self.assertTrue(0.0 <= phase <= 1.0)
                self.assertTrue(0.0 <= grid.bar(t) <= 1.0)
            feed = AudioFeed()
            feed.set_score({"beats": beats, "downbeats": beats})
            feed.frame(5.0, 1 / 30)

    def test_grid_is_deduplicated(self):
        self.assertEqual(BeatGrid({"beats": [2.0, 1.0, 1.0, 1.0004, float("nan")]}).beats, [1.0, 2.0])


class _FakeStage:
    def __init__(self):
        self.calls = []

    def set_score(self, score):
        self.calls.append("set_score")

    def update_beats(self, score):
        self.calls.append("update_beats")

    def retime(self, score):
        self.calls.append("retime")


def _bare_engine():
    e = Engine.__new__(Engine)      # the control logic only: no GL, no projectM
    e.feed = AudioFeed()
    e.transport = Transport()
    e.stage = _FakeStage()
    e._stage_errors = 0
    e.score = None
    e.demo = None
    e.demo_anchor = None
    e.mode = "live"
    e._sections, e._phrases = [], []
    e.refresh_pools = lambda: None
    return e


class EngineControlTest(unittest.TestCase):
    def test_offset_survives_a_source_switch(self):
        e = _bare_engine()
        e.handle({"type": "offset", "ms": 250})
        e.handle({"type": "source", "mode": "live"})
        self.assertAlmostEqual(e.transport.offset, 0.25)
        e.handle({"type": "transport", "playing": True, "position": 10.0, "at": 1000.0, "track_id": "t"})
        self.assertAlmostEqual(e.transport.song_time(1001.0), 11.25)

    def test_beats_only_score_update_does_not_reset_the_stage(self):
        e = _bare_engine()
        score = demo.build_score()
        first = copy.deepcopy(score)
        first["beats"], first["downbeats"] = [], []
        e.handle({"type": "score", "track_id": "t", "score": first})
        e.handle({"type": "score", "track_id": "t", "score": copy.deepcopy(score)})
        self.assertEqual(e.stage.calls, ["set_score", "update_beats"])
        self.assertTrue(e.feed.grid.beats)
        other = copy.deepcopy(score)
        other["lines"] = other["lines"][:-1]
        e.handle({"type": "score", "track_id": "t", "score": other})
        e.handle({"type": "score", "track_id": "t", "score": None})
        self.assertEqual(e.stage.calls[2:], ["set_score", "set_score"])

    def test_same_words_with_new_times_is_a_retime(self):
        e = _bare_engine()
        score = demo.build_score()
        e.handle({"type": "score", "track_id": "t", "score": copy.deepcopy(score)})
        later = _shifted(score, 0.2)
        e.handle({"type": "score", "track_id": "t", "score": later})
        self.assertEqual(e.stage.calls, ["set_score", "retime"])
        self.assertIs(e.score, later)
        other = _shifted(score, 0.2)
        other["track"] = {"id": "another song"}
        e.handle({"type": "score", "track_id": "u", "score": other})
        self.assertEqual(e.stage.calls[-1], "set_score")


def _shifted(score, dt):
    """The same score with every word dt seconds later (what the aligner does to a line)."""
    out = copy.deepcopy(score)
    for ln in out["lines"]:
        ln["t"] = round(ln["t"] + dt, 3)
        ln["e"] = round(ln["e"] + dt, 3)
        for w in ln["words"]:
            w["t"] = round(w["t"] + dt, 3)
            w["e"] = round(w["e"] + dt, 3)
    return out


class StageBeatsTest(unittest.TestCase):
    def test_update_beats_keeps_live_phrases(self):
        try:
            from vizengine import gl as G
            from vizengine.stage import Stage
            ctx = G.create_context()
        except Exception as exc:
            self.skipTest(f"no GL context: {exc!r}")
        if not FONTS_DIR.is_dir():
            self.skipTest("fonts missing: run scripts/setup.sh")
        try:
            stage = Stage(ctx, 640, 360, str(FONTS_DIR))
            score = demo.build_score()
            first = copy.deepcopy(score)
            first["beats"], first["downbeats"] = [], []
            stage.set_score(first)
            dt = 1 / 30
            t = 29.0
            while t < 32.0:                      # into the first chorus line
                stage.prepare(t, dt, {})
                t += dt
            live = [i.ph.idx for i in stage.insts if i.state == "live"]
            self.assertTrue(live, "expected a phrase on screen at 32 s of the demo song")
            phrases = [(p.t0, len(p.words)) for p in stage.plan.phrases]

            stage.update_beats(copy.deepcopy(score))
            stage.prepare(t, dt, {})
            self.assertEqual([i.ph.idx for i in stage.insts if i.state == "live"], live)
            self.assertEqual([(p.t0, len(p.words)) for p in stage.plan.phrases], phrases)
            self.assertEqual(len(stage.plan.beats), len(score["beats"]))
            self.assertAlmostEqual(stage.plan.beat, 0.5, places=3)

            stage.set_score(copy.deepcopy(score))   # the old path, for contrast: everything lets go
            self.assertFalse([i for i in stage.insts if i.state == "live"])
        finally:
            ctx.release()


class StageTimingTest(unittest.TestCase):
    """Retimed lyrics keep what is on screen; a pause lets the words go and resume brings back
    the phrase being sung."""

    def setUp(self):
        try:
            from vizengine import gl as G
            from vizengine.stage import Stage
            self.ctx = G.create_context()
        except Exception as exc:
            self.skipTest(f"no GL context: {exc!r}")
        if not FONTS_DIR.is_dir():
            self.ctx.release()
            self.skipTest("fonts missing: run scripts/setup.sh")
        self.stage = Stage(self.ctx, 640, 360, str(FONTS_DIR))
        self.score = demo.build_score()
        self.stage.set_score(copy.deepcopy(self.score))

    def tearDown(self):
        self.ctx.release()

    def run_to(self, t, until, feats=None):
        dt = 1 / 30
        while t < until:
            self.stage.prepare(t, dt, dict(feats or {}))
            t += dt
        return t

    def live(self):
        return [i for i in self.stage.insts if i.state == "live"]

    def test_retime_keeps_live_phrases(self):
        t = self.run_to(29.0, 32.0)
        live = self.live()
        self.assertTrue(live, "expected a phrase on screen at 32 s of the demo song")
        self.stage.retime(_shifted(self.score, 0.15))
        self.stage.prepare(t, 1 / 30, {})
        self.assertEqual([id(i) for i in self.live()][:len(live)], [id(i) for i in live])
        # the rest of the song is planned on the new times
        later = [p for p in self.stage.plan.phrases if p.t0 > t + 5]
        old = [p for p in __import__("vizengine.stage.planner", fromlist=["build_plan"]).build_plan(
            self.score, max_words=self.stage.look["max_words"], size_dial=self.stage.dials.get("size", 0.5),
            line_words=self.stage.look.get("line_words"), emphasis=self.stage.look.get("emphasis")).phrases
            if p.t0 > t + 5]
        self.assertTrue(later)
        self.assertAlmostEqual(later[0].t0, old[0].t0 + 0.15, places=2)

    def test_pause_lets_go_and_resume_rejoins(self):
        t = self.run_to(29.0, 32.0)
        self.assertTrue(self.live())
        # paused: the clock stops, and within a second and a half nothing is left on screen
        for _ in range(45):
            self.stage.prepare(t, 1 / 30, {"playing": False})
        self.assertFalse(self.live())
        self.assertFalse([i for i in self.stage.insts if i.state == "releasing"])
        # resumed at the same moment: the phrase being sung comes back
        self.run_to(t, t + 0.5, {"playing": True})
        self.assertTrue(self.live())


if __name__ == "__main__":
    unittest.main()
