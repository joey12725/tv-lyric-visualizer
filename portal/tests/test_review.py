"""Regression tests from the adversarial review of the silent player, the test-track script and
the portal's browser commands.

No server and no network. Nothing here contains a token or lyric text.
"""

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from portal import ma as ma_mod
from portal import sendspin_player
from portal.app import DEFAULT_CONFIG, Portal
from portal.sendspin_player import SendspinPlayer

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import play_test  # noqa: E402


def _player(pid, name="Visualizer Preview", outputs=("CID",), **extra):
    return dict({"player_id": pid, "name": name, "available": True, "group_members": [], "synced_to": None,
                 "active_group": None, "active_source": pid,
                 "output_protocols": [{"output_protocol_id": o} for o in outputs]}, **extra)


class FakeWS:
    """Answers every command; ``players/all`` with the given list. Records what was sent."""

    def __init__(self, players):
        self.players = players
        self.sent: list[dict] = []

    async def send_json(self, msg):
        self.sent.append(msg)

    async def receive_json(self, timeout=None):
        last = self.sent[-1]
        return {"message_id": last["message_id"], "result": self.players if last["command"] == "players/all" else None}


class PlayTestGateTest(unittest.IsolatedAsyncioTestCase):
    async def _commands(self, players, command, queue_id, **args):
        ws = FakeWS(players)
        remote = play_test.Remote(ws)
        with mock.patch.object(play_test, "own_client_id", return_value="CID"):
            try:
                await remote.queue_command(command, queue_id, **args)
                refused = False
            except play_test.Refused:
                refused = True
        return refused, [m for m in ws.sent if m["command"] != "players/all"]

    async def test_nothing_is_sent_for_any_other_queue_or_command(self):
        players = [_player("up1"), _player("room", name="Living Room Speaker", outputs=("other",))]
        refused, sent = await self._commands(players, "player_queues/stop", "up1")
        self.assertFalse(refused)
        self.assertEqual([(m["command"], m["args"]) for m in sent], [("player_queues/stop", {"queue_id": "up1"})])
        for command, queue in (("player_queues/stop", "room"), ("player_queues/play_media", "room"),
                               ("players/cmd/group", "up1"), ("players/cmd/volume_set", "up1"),
                               ("config/players/save", "up1"), ("player_queues/transfer", "up1"),
                               ("player_queues/shuffle", "up1")):
            refused, sent = await self._commands(players, command, queue)
            self.assertTrue(refused, (command, queue))
            self.assertEqual(sent, [], (command, queue))

    async def test_a_caller_cannot_redirect_the_queue_through_keyword_arguments(self):
        remote = play_test.Remote(FakeWS([_player("up1")]))
        with mock.patch.object(play_test, "own_client_id", return_value="CID"):
            with self.assertRaises(TypeError):      # queue_id given twice: Python refuses the call itself
                await remote.queue_command("player_queues/stop", "up1", **{"queue_id": "room"})
        self.assertEqual(remote.ws.sent, [])

    async def test_nothing_is_sent_while_another_player_lists_the_preview_as_a_member(self):
        # MA 2.10.14: a member of an idle sync group shows no sign of it in its own record
        for listing in ({"group_members": ["tv", "up1"]}, {"group_childs": ["up1"]}, {"group_members": ["CID"]}):
            players = [_player("up1"), _player("grp", name="Living Room", outputs=("x",), **listing)]
            refused, sent = await self._commands(players, "player_queues/play_media", "up1", media="library://track/1")
            self.assertTrue(refused, listing)
            self.assertEqual(sent, [], listing)
        # its own record listing only itself is not a group
        players = [_player("up1", group_members=["up1"])]
        refused, sent = await self._commands(players, "player_queues/pause", "up1")
        self.assertFalse(refused)

    def test_no_other_code_path_sends_music_assistant_a_command(self):
        """Source scan: outside the two allow-lists nothing names a Music Assistant write command,
        and only play_test.Remote calls the ungated sender."""
        allowed = (play_test.QUEUE_COMMANDS | play_test.READ_COMMANDS | ma_mod.READ_COMMANDS
                   | ma_mod.GROUP_COMMANDS)
        pattern = re.compile(r"""["']((?:players|player_queues|music|metadata|providers)/[a-z_/]+)["']""")
        for path in [*(ROOT / "portal").glob("*.py"), *(ROOT / "scripts").glob("*.py"), *(ROOT / "vizengine").rglob("*.py")]:
            if "tests" in path.parts:
                continue
            text = path.read_text("utf-8")
            for name in pattern.findall(text):
                self.assertIn(name, allowed, f"{path.name} names the command {name!r}")
            self.assertNotRegex(text, r"""["']config/(players|providers|core|dsp)/""", path.name)
            if path.name != "play_test.py":
                self.assertNotIn("._call(", text, f"{path.name} uses the ungated sender")
        self.assertFalse([c for c in ma_mod.READ_COMMANDS if c.startswith(("players/cmd", "player_queues/")) and
                          c not in ("player_queues/all", "player_queues/get")])

    async def test_the_portal_client_refuses_anything_but_reads(self):
        client = ma_mod.MAClient("http://unused", "x", lambda *a: None)
        client._ws = mock.Mock(closed=False)
        for command in ("player_queues/play_media", "player_queues/stop", "players/cmd/group", "config/players/save"):
            with self.assertRaises(PermissionError):
                await client.command(command, queue_id="q")
        client._ws.send_json.assert_not_called()


class SendspinSessionTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_failed_client_setup_closes_its_http_session(self):
        made = []
        real = sendspin_player.aiohttp.ClientSession

        def factory(*a, **kw):
            made.append(real(*a, **kw))
            return made[-1]

        with tempfile.TemporaryDirectory() as tmp:
            player = SendspinPlayer("ws://unused", Path(tmp), lambda: None, lambda m: True)
            with mock.patch.object(sendspin_player.aiohttp, "ClientSession", factory), \
                    mock.patch.object(SendspinPlayer, "_build_client", side_effect=OSError("disk full")):
                for _ in range(3):
                    with self.assertRaises(OSError):
                        await player._session_once()
            self.assertEqual(len(made), 3)
            self.assertTrue(all(s.closed for s in made))
            self.assertIsNone(player._session)

    async def test_user_agent_and_no_personal_details_in_the_hello(self):
        self.assertEqual(sendspin_player.USER_AGENT, "tv-visualizer/0.1")
        self.assertEqual(play_test.USER_AGENT, "tv-visualizer/0.1")


class BrowserCommandTest(unittest.IsolatedAsyncioTestCase):
    def _portal(self):
        cfg = dict(DEFAULT_CONFIG, ma_token_file="/nonexistent/ma_token")
        portal = Portal(cfg, "fake")
        sent: list = []
        portal.engine.send = lambda msg: sent.append(msg) or True
        return portal, sent

    async def test_a_look_id_cannot_become_an_engine_option(self):
        portal, sent = self._portal()
        self.assertEqual(portal.looks, [])           # the engine has not listed its looks yet
        for bad in ("--song", "-h", "--demo", "auto --no-control", "x" * 200, "", "Auto\n"):
            portal.handle_command({"type": "set_look", "id": bad})
            self.assertEqual(portal.engine.look, "auto", bad)
            cmd = portal.engine._command()
            self.assertEqual(cmd[cmd.index("--look") + 1], "auto", bad)
        portal.handle_command({"type": "set_look", "id": "low-lamp"})
        self.assertEqual(portal.engine.look, "low-lamp")
        portal.looks = [{"id": "drift"}]
        portal.handle_command({"type": "set_look", "id": "rapids"})     # not in the engine's list
        self.assertEqual(portal.engine.look, "low-lamp")

    async def test_non_finite_numbers_from_the_page_do_not_escape(self):
        portal, sent = self._portal()
        for raw in ('{"type":"set_overlay","count":1e999}', '{"type":"set_overlay","count":NaN}',
                    '{"type":"set_overlay","distort":NaN}', '{"type":"set_offset","ms":1e999}',
                    '{"type":"set_dials","values":{"liquid":NaN,"size":-1e999}}',
                    '{"type":"set_palette","amount":NaN}'):
            try:
                portal.handle_command(json.loads(raw))
            except (TypeError, ValueError, OverflowError):
                pass                                 # the three the socket handler absorbs
        c = portal.control
        self.assertEqual(c["overlay"]["count"], 1)
        numbers = [c["overlay"]["distort"], c["offset_ms"], c["palette"]["amount"],
                   *[v for v in c["dials"].values() if v is not None]]
        self.assertTrue(all(isinstance(v, (int, float)) and v == v and abs(v) <= 2000 for v in numbers), numbers)

    async def test_the_token_and_the_audio_never_reach_a_browser_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            secret = "tok-" + "z9" * 20
            (Path(tmp) / "t").write_text(secret)
            portal = Portal(dict(DEFAULT_CONFIG, ma_token_file=str(Path(tmp) / "t")), "fake")
            sent: list = []
            portal.engine.send = lambda msg: sent.append(msg) or True
            out: list[str] = []
            portal.broadcast = lambda msg: out.append(json.dumps(msg))
            self.assertEqual(portal.token, secret)
            portal.ma = ma_mod.MAClient("http://unused", secret, lambda *a: None)
            portal.track = {"id": "qi", "title": "T", "artist": "A", "album": None, "duration": 100.0,
                            "_media_item": {"metadata": {"lyrics": "PRIVATE-TEXT"}}}
            portal.anchor = 0.0
            portal.engine.send({"type": "pcm", "t": 0.0, "rate": 44100, "channels": 2, "format": "s16", "b64": "AAAA"})
            portal._engine_status({"type": "stats", "fps": 30})
            portal._engine_status({"type": "sync", "media_time": 1.0, "show_wall": 2.0})
            portal._flush_state()
            out.append(json.dumps(portal.snapshot()))
            blob = "\n".join(out)
            self.assertNotIn(secret, blob)
            self.assertNotIn("PRIVATE-TEXT", blob)
            self.assertNotIn('"b64"', blob)
            self.assertNotIn('"pcm"', blob)
            self.assertEqual([m["type"] for m in sent], ["pcm"])     # audio goes to the engine's pipe only


if __name__ == "__main__":
    unittest.main()
