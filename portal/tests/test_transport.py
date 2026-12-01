"""Transport rules, replayed from a silent-lab timeline. No lyrics and no network."""

import json
import unittest
from pathlib import Path

from portal.transport import Transport, ease_anchor

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "transport_lab.json"


def load():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def feed(clock: Transport, event: dict):
    kind = event["kind"]
    if kind == "group":
        return clock.note_stream(event["now"], "group", event.get("state"))
    if kind in ("start", "end", "clear"):
        return clock.note_stream(event["now"], kind)
    return clock.note_queue(
        event["now"], state=event.get("state"), elapsed=event.get("elapsed"),
        at=event.get("at"), item_id=event.get("item"),
    )


def song_at(view, wall: float) -> float:
    """Where the song is at ``wall`` if the hub extrapolates a playing anchor."""
    assert view.anchor is not None
    return wall - view.anchor


class LabSeekTest(unittest.TestCase):
    """The three seeks from the lab: target, then target-plus-stretch-age, then the truth."""

    def test_the_inflated_sample_never_becomes_the_position(self):
        clock = Transport(follow="exact")
        views = []
        for event in load()["seek"]:
            view = feed(clock, event)
            if event["kind"] == "queue":
                views.append((event["elapsed"], view))
        # 102, then 108.423 must still sit on 102; the later sample is 102.252
        self.assertAlmostEqual(song_at(views[2][1], 6.387), 102, delta=0.02)
        self.assertAlmostEqual(song_at(views[3][1], 6.421), 102.03, delta=0.05)
        self.assertGreater(abs(song_at(views[3][1], 6.421) - 108.423), 5)
        self.assertAlmostEqual(views[4][1].position, 102.252, delta=0.01)
        # 182, not 195.589; then the exact report
        self.assertAlmostEqual(song_at(views[5][1], 20.027), 182, delta=0.02)
        self.assertAlmostEqual(song_at(views[6][1], 20.052), 182.03, delta=0.05)
        self.assertGreater(abs(song_at(views[6][1], 20.052) - 195.589), 10)
        self.assertAlmostEqual(views[7][1].position, 182.253, delta=0.01)
        # backward seek to 35, not 38.571
        self.assertAlmostEqual(song_at(views[8][1], 23.64), 35, delta=0.02)
        self.assertAlmostEqual(song_at(views[9][1], 23.664), 35.03, delta=0.05)
        self.assertGreater(abs(song_at(views[9][1], 23.664) - 38.571), 2)
        self.assertAlmostEqual(views[10][1].position, 35.252, delta=0.01)

    def test_the_first_chunk_lands_on_the_seek_target(self):
        """The chunk after each seek was stamped ~0.28 s after the target report.

        Placing it by the anchor from the integer report, and not by the inflated
        elapsed, puts it on the target plus that lead.
        """
        clock = Transport(follow="exact")
        data = load()
        walls = data["chunk_play_wall"]
        targets = (102, 182, 35)
        seen = []
        index = 0
        for event in data["seek"]:
            view = feed(clock, event)
            if event["kind"] == "queue" and event["elapsed"] in targets and view.playing:
                seen.append(song_at(view, walls[index]))
                index += 1
                if index == 3:
                    break
        self.assertEqual(len(seen), 3)
        self.assertAlmostEqual(seen[0], 102 + (6.702 - 6.387), delta=0.02)
        self.assertAlmostEqual(seen[1], 182 + (20.333 - 20.027), delta=0.02)
        self.assertAlmostEqual(seen[2], 35 + (23.941 - 23.64), delta=0.02)

    def test_an_inflated_sample_with_no_integer_echo_uses_the_stretch_age(self):
        clock = Transport()
        feed(clock, {"kind": "start", "now": 0})
        feed(clock, {"kind": "queue", "now": 0, "at": 0, "elapsed": 0, "state": "playing", "item": "a"})
        feed(clock, {"kind": "queue", "now": 6, "at": 6, "elapsed": 6, "state": "playing", "item": "a"})
        feed(clock, {"kind": "end", "now": 6.42})
        view = feed(clock, {"kind": "queue", "now": 6.43, "at": 6.421, "elapsed": 108.42328834533691,
                            "state": "playing", "item": "a"})
        self.assertAlmostEqual(song_at(view, 6.421), 102.002, delta=0.01)
        self.assertTrue(view.playing)

    def test_without_a_stream_the_pre_seek_position_is_held_until_the_truth(self):
        clock = Transport()
        feed(clock, {"kind": "queue", "now": 0, "at": 0, "elapsed": 0, "state": "playing", "item": "a"})
        feed(clock, {"kind": "queue", "now": 6, "at": 6, "elapsed": 6, "state": "playing", "item": "a"})
        held = feed(clock, {"kind": "queue", "now": 6.43, "at": 6.421, "elapsed": 108.423,
                            "state": "playing", "item": "a"})
        self.assertAlmostEqual(song_at(held, 6.421), 6.421, delta=0.01)
        truth = feed(clock, {"kind": "queue", "now": 6.72, "at": 6.72, "elapsed": 102.252,
                             "state": "playing", "item": "a"})
        self.assertAlmostEqual(truth.position, 102.252, delta=0.01)


class LabPauseTest(unittest.TestCase):
    def test_idle_with_the_item_kept_is_paused_and_then_resumes(self):
        clock = Transport()
        events = load()["pause"]
        views = [feed(clock, event) for event in events[:5]]
        self.assertTrue(views[1].showing and not views[1].playing)  # group stopped, track kept
        self.assertAlmostEqual(views[1].position, 37.711, delta=0.02)
        self.assertAlmostEqual(views[3].position, 38.692, delta=0.001)  # frozen, not still advancing
        self.assertFalse(views[3].playing)
        self.assertEqual(views[3].item_id, "a")
        later = clock.view(5.0)
        self.assertAlmostEqual(later.position, 38.692, delta=0.001)
        self.assertFalse(later.playing)
        views += [feed(clock, event) for event in events[5:]]
        self.assertFalse(views[5].playing)  # group playing again, queue still idle
        self.assertAlmostEqual(views[6].position, 38, delta=0.001)
        self.assertTrue(views[7].playing)
        self.assertAlmostEqual(views[7].position, 38.253, delta=0.001)
        self.assertFalse(views[8].showing)  # clear removed the item: stopped

    def test_a_fresh_item_with_a_wild_elapsed_waits_for_the_real_start(self):
        clock = Transport()
        feed(clock, {"kind": "queue", "now": 0, "at": 0, "elapsed": 40, "state": "playing", "item": "a"})
        held = feed(clock, {"kind": "queue", "now": 1, "at": 1.0, "elapsed": 4.404,
                            "state": "playing", "item": "b"})
        self.assertEqual(held.item_id, "b")
        self.assertAlmostEqual(held.position, 0, delta=0.001)
        real = feed(clock, {"kind": "queue", "now": 1.32, "at": 1.32, "elapsed": 0.252,
                            "state": "playing", "item": "b"})
        self.assertAlmostEqual(real.position, 0.252, delta=0.001)

    def test_an_integer_start_in_the_middle_of_an_item_is_kept(self):
        clock = Transport()
        view = feed(clock, {"kind": "queue", "now": 0, "at": 0, "elapsed": 30, "state": "playing", "item": "b"})
        self.assertAlmostEqual(view.position, 30, delta=0.001)


class EaseTest(unittest.TestCase):
    def test_exact_takes_a_correction_and_ease_takes_a_third(self):
        self.assertEqual(ease_anchor(None, 10.0), (10.0, True))
        self.assertEqual(ease_anchor(10.0, 10.001, follow="exact"), (10.0, False))
        anchor, notify = ease_anchor(10.0, 10.05, follow="exact")
        self.assertAlmostEqual(anchor, 10.05)
        self.assertTrue(notify)
        anchor, notify = ease_anchor(10.0, 10.02, follow="ease")
        self.assertAlmostEqual(anchor, 10.006)
        self.assertFalse(notify)


if __name__ == "__main__":
    unittest.main()
