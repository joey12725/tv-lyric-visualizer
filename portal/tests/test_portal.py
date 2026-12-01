"""Portal control logic, without an engine process or a Music Assistant server."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiohttp import web

from portal import app as portal_app
from portal.app import DEFAULT_CONFIG, Portal
from portal.lyrics import LyricsFetcher


def make_portal() -> tuple[Portal, list]:
    cfg = dict(DEFAULT_CONFIG, ma_token_file="/nonexistent/ma_token")
    portal = Portal(cfg, "fake")
    sent: list = []
    portal.engine.send = lambda msg: sent.append(msg) or True
    return portal, sent


class FakeMA:
    status = "connected"

    def __init__(self):
        self.pos = (False, 30.0, 1000.0, 1.0)

    def position(self, queue):
        return self.pos


QUEUE = {"queue_id": "q", "state": "paused",
         "current_item": {"queue_item_id": "qi-1", "name": "A - B", "duration": 100}}


class PortalTest(unittest.IsolatedAsyncioTestCase):
    async def test_beats_reach_the_engine_while_they_keep_arriving(self):
        portal, sent = make_portal()
        portal.token = "x"                       # live source
        portal.track = {"id": "t"}
        portal.score = {"tier": "line", "lines": [], "beats": [], "downbeats": []}
        with mock.patch.object(portal_app, "BEATS_INTERVAL", 0.15):
            for n in range(1, 9):                # a beat every 50 ms: faster than the interval
                portal._tap_beats("t", [0.5 * k for k in range(n)], [])
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.2)
        scores = [m for m in sent if m["type"] == "score"]
        self.assertGreaterEqual(len(scores), 2)  # the old restart-on-every-beat timer sent none until the end
        self.assertLessEqual(len(scores), 5)
        self.assertEqual(len(scores[-1]["score"]["beats"]), 8)

    async def test_palette_colours_must_be_hex(self):
        portal, sent = make_portal()
        portal.handle_command({"type": "set_palette", "name": "custom",
                               "colors": ["#FF0010", "#zzzzzz", "#12345", 7, "#abcdef;"]})
        self.assertEqual(portal.control["palette"]["colors"], ["#ff0010"])
        self.assertEqual(sent[-1]["colors"], ["#ff0010"])

    async def test_seek_while_paused_is_sent(self):
        portal, sent = make_portal()
        portal.token = "x"
        portal.control["source"] = "live"
        portal.ma = FakeMA()
        portal._apply_queue(QUEUE)               # new track, paused at 30 s
        if portal._score_task:
            portal._score_task.cancel()
        sent.clear()
        portal._apply_queue(QUEUE)               # nothing moved
        self.assertFalse([m for m in sent if m["type"] == "transport"])
        portal.ma.pos = (False, 75.0, 1010.0, 1.0)
        portal._apply_queue(QUEUE)
        transports = [m for m in sent if m["type"] == "transport"]
        self.assertEqual(len(transports), 1)
        self.assertFalse(transports[0]["playing"])
        self.assertAlmostEqual(transports[0]["position"], 75.0)


    async def test_a_stopped_queue_clears_the_lyrics_in_the_engine(self):
        """Seen live: after a stop (or a portal restart mid-song) the engine kept the score, sat at
        song time zero and showed the song's first word for as long as nothing played."""
        portal, sent = make_portal()
        portal.token = "x"
        portal.control["source"] = "live"
        portal.ma = FakeMA()
        portal.ma.pos = (True, 30.0, 1000.0, 1.0)
        portal._apply_queue(dict(QUEUE, state="playing"))
        sent.clear()
        portal._apply_queue(dict(QUEUE, state="idle"))
        self.assertIsNone(portal.track)
        scores = [m for m in sent if m["type"] == "score"]
        self.assertEqual(len(scores), 1)
        self.assertIsNone(scores[0]["score"])
        self.assertIsNone([m for m in sent if m["type"] == "transport"][-1]["track_id"])
        await asyncio.sleep(0)                   # let the cancelled lyric lookup finish


class StubMA:
    """Enough of MAClient for the portal's choice of player and queue."""

    status = "connected"

    def __init__(self, players, queues):
        self.players, self.queues = players, queues
        self.watch_queue = None

    def queue_for_player(self, pid):
        from portal.ma import MAClient
        return MAClient.queue_for_player(self, pid)

    def player_list(self):
        from portal.ma import MAClient
        return MAClient.player_list(self)

    def position(self, queue):
        return queue["state"] == "playing", float(queue.get("elapsed_time") or 0), 1000.0, 1.0


def _queue(qid, state, item="i"):
    return {"queue_id": qid, "state": state, "elapsed_time": 12.0,
            "current_item": {"queue_item_id": f"{qid}-{item}", "name": "A - B", "duration": 100}}


class PreviewPlayerTest(unittest.IsolatedAsyncioTestCase):
    """Which player is followed, and when the silent player's audio is used."""

    def portal_with(self, players, queues):
        portal, sent = make_portal()
        portal.token = "x"
        portal.control["source"] = "live"
        portal.ma = StubMA(players, queues)
        portal.sendspin = mock.Mock(client_id="CID", stream_active=False, status="connected")
        portal.sendspin.describe.return_value = {"live": True}
        return portal, sent

    def finish(self, portal):
        if portal._score_task:
            portal._score_task.cancel()

    async def test_follows_the_preview_player_when_it_plays_alone(self):
        players = {
            "room": {"player_id": "room", "name": "Room", "active_source": "room"},
            "up9": {"player_id": "up9", "name": "Visualizer Preview", "active_source": "up9",
                    "output_protocols": [{"output_protocol_id": "CID"}]},
        }
        portal, _ = self.portal_with(players, {"room": _queue("room", "playing"), "up9": _queue("up9", "idle")})
        portal._ma_changed("snapshot", None)
        self.assertEqual(portal.player_id, "room")
        self.assertFalse(portal.use_preview_audio)
        self.assertIsNone(portal._preview_anchor())
        self.assertEqual(portal._audio_state()["mode"], "synthetic")
        self.assertIn("Visualizer Preview", portal._audio_state()["hint"])
        portal.ma.queues["up9"] = _queue("up9", "playing")
        portal._ma_changed("queue", "up9")
        self.assertEqual(portal.player_id, "up9")              # the room is still playing; the preview wins
        self.assertTrue(portal.use_preview_audio)
        track_id, anchor, playing, sampled_at, duration = portal._preview_anchor()
        self.assertEqual((track_id, playing, sampled_at, duration), ("up9-i", True, 1000.0, 100.0))
        self.assertAlmostEqual(anchor, 988.0)
        self.assertEqual(portal._audio_state()["mode"], "live")
        portal.sendspin.poke.assert_called()
        self.finish(portal)

    async def test_uses_its_audio_when_it_sits_in_the_followed_rooms_group(self):
        players = {
            "room": {"player_id": "room", "name": "Room", "active_source": "room", "group_members": ["room", "up9"]},
            "up9": {"player_id": "up9", "name": "Visualizer Preview", "active_source": "room", "synced_to": "room",
                    "output_protocols": [{"output_protocol_id": "CID"}]},
            "den": {"player_id": "den", "name": "Den", "active_source": "den"},
        }
        queues = {"room": _queue("room", "playing"), "up9": _queue("up9", "idle"), "den": _queue("den", "playing")}
        portal, _ = self.portal_with(players, queues)
        portal._ma_changed("snapshot", None)
        self.assertEqual(portal.player_id, "up9")
        self.assertEqual(portal.track["id"], "room-i")          # the room's queue, through the preview player
        self.assertTrue(portal.use_preview_audio)
        portal.handle_command({"type": "set_player", "id": "den"})   # another room, picked by hand
        self.assertEqual(portal.track["id"], "den-i")
        self.assertFalse(portal.use_preview_audio)              # the preview player does not hear the den
        self.assertIsNone(portal._preview_anchor())
        portal.handle_command({"type": "set_player", "id": "room"})  # the room itself: same queue, same audio
        self.assertTrue(portal.use_preview_audio)
        self.finish(portal)

    async def test_another_player_that_only_shares_the_name_is_not_the_preview(self):
        players = {"x": {"player_id": "x", "name": "Visualizer Preview", "active_source": "x",
                         "output_protocols": [{"output_protocol_id": "someone-else"}]}}
        portal, _ = self.portal_with(players, {"x": _queue("x", "playing")})
        portal._ma_changed("snapshot", None)
        self.assertIsNone(portal.preview_id)
        self.assertFalse(portal.use_preview_audio)
        self.finish(portal)


class LrclibErrorsTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_body_that_is_not_json_is_a_failure_not_a_crash(self):
        async def garbage(request):
            return web.Response(text="<html>rate limited</html>", content_type="text/html")

        server = web.Application()
        server.router.add_get("/get", garbage)
        server.router.add_get("/search", garbage)
        runner = web.AppRunner(server)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        with tempfile.TemporaryDirectory() as tmp:
            fetcher = LyricsFetcher(Path(tmp), base_url=f"http://127.0.0.1:{port}")
            fetcher._last_request = -10.0
            try:
                self.assertIsNone(await fetcher.lrclib("Nobody", "Test Pattern Blues", None, 200))
                self.assertEqual(list(Path(tmp).iterdir()), [])   # failures are not cached as misses
            finally:
                await fetcher.close()
                await runner.cleanup()


if __name__ == "__main__":
    unittest.main()
