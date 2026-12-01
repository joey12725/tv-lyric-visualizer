"""portal/autopick.py: the context Auto gets from the portal, and the picks it remembers."""
import asyncio
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from portal import autopick


def _track(tid, album="A"):
    return {"id": tid, "title": "T" + tid, "artist": "X", "first_artist": "X", "album": album, "duration": 200.0}


class AutoPickTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        self.ap = autopick.AutoPick(self.root, room="patio")

    def tearDown(self):
        self.tmp.cleanup()

    def test_engine_reports_build_the_recent_list(self):
        t1, t2 = _track("1"), _track("2")
        self.assertTrue(self.ap.note_engine({"auto": {"preset": "drift", "reason": "slow: smoke"}}, t1))
        self.assertFalse(self.ap.note_engine({"auto": {"preset": "drift", "reason": "slow: smoke"}}, t1))
        # the same song refined: replaces its entry, does not add one
        self.assertTrue(self.ap.note_engine({"auto": {"preset": "tidewater", "reason": "r", "refined": True}}, t1))
        self.assertEqual(len(self.ap.recent), 1)
        self.ap.note_engine({"auto": {"preset": "honeycomb", "reason": "r2"}}, t2)
        ctx = self.ap.context(t2, now=dt.datetime(2026, 12, 1, 20, 5))
        self.assertEqual([r["preset"] for r in ctx["recent"]], ["tidewater"])     # the current song is left out
        self.assertEqual(ctx["recent"][0]["kind"], "organic")
        self.assertEqual(ctx["now"], "2026-12-01T20:05")
        self.assertEqual(ctx["flash_max"], "high")
        self.assertEqual(self.ap.describe(t2)["preset"], "honeycomb")
        self.assertIsNone(self.ap.describe(t1))

    def test_flash_ceiling_from_rooms_json(self):
        (self.root / "config" / "rooms.json").write_text(json.dumps({"rooms": {"patio": {"auto_flash_max": "medium"}}}))
        self.assertEqual(self.ap.flash_max(), "medium")
        (self.root / "config" / "rooms.json").write_text(json.dumps({"rooms": {"patio": {"auto_flash_max": "bogus"}}}))
        self.assertEqual(self.ap.flash_max(), "high")

    def test_decorate_and_bounded_wait(self):
        async def slow(track, ma, cache_dir):
            await asyncio.sleep(5)
            return {"v": 1}

        async def run():
            with mock.patch.object(autopick.songinfo, "gather", slow):
                self.ap.start(_track("9"), None)
                return await self.ap.info(_track("9"), wait=0.05)

        self.assertIsNone(asyncio.run(run()))
        score = {"lines": []}
        self.ap.decorate(score, _track("9"), {"v": 1, "families": {"soul": 1.0}})
        self.assertEqual(score["info"]["families"], {"soul": 1.0})
        self.assertIn("recent", score["context"])


if __name__ == "__main__":
    unittest.main()
