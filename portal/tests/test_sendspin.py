"""The silent Sendspin player's placement of audio on the song, and the play_test safety gate.

No server and no network: the aiosendspin client is replaced by a stand-in whose clock is the
local clock, so a server timestamp is simply unix microseconds.
"""

import base64
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from portal.sendspin_player import (
    BATCH_FRAMES, FRAME_BYTES, RATE, SendspinPlayer, find_ma_player, sendspin_url, visualizer_setup,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import play_test  # noqa: E402

FMT = SimpleNamespace(codec=SimpleNamespace(value="pcm"),
                      pcm_format=SimpleNamespace(sample_rate=RATE, channels=2, bit_depth=16))


class FakeClient:
    connected = True

    def is_time_synchronized(self):
        return True

    def now_us(self):
        return int(time.time() * 1e6)

    def compute_play_time(self, server_us):
        return server_us


def make_player(anchor_info, **kw):
    sent = []
    player = SendspinPlayer("ws://unused", Path("/nonexistent"), lambda: anchor_info[0], sent.append, **kw)
    player._client = FakeClient()
    return player, sent


def chunk(frames=441):
    return b"\x01\x00" * (frames * 2)


def feed(player, start_wall, count, frames=441, first_index=0):
    """``count`` contiguous 10 ms chunks; chunk i sounds at start_wall + i * 10 ms."""
    for i in range(first_index, first_index + count):
        player._on_chunk(int(round((start_wall + i * frames / RATE) * 1e6)), chunk(frames), FMT, 0)
    player._tick()


def spans(sent):
    return [(m["t"], len(base64.b64decode(m["b64"])) // FRAME_BYTES, m.get("track_id")) for m in sent]


class PlacementTest(unittest.TestCase):
    def test_audio_lands_at_wall_minus_anchor_and_runs_are_contiguous(self):
        now = time.time()
        info = [("t1", now - 30.0, True, now + 1.0, 200.0)]   # song at 30 s now; position reported after the stream
        player, sent = make_player(info)
        feed(player, now + 2.0, 100)                          # audio that sounds 2 s from now = song time 32 s
        out = spans(sent)
        self.assertAlmostEqual(out[0][0], 32.0, places=3)
        self.assertEqual(sum(n for _, n, _ in out), 100 * 441)
        for (t0, n0, _), (t1, _, _) in zip(out, out[1:]):
            self.assertEqual(round(t0 * RATE) + n0, round(t1 * RATE))   # sample-exact joins
        self.assertTrue(all(tid == "t1" for _, _, tid in out))
        self.assertLessEqual(max(n for _, n, _ in out), BATCH_FRAMES + 441)
        self.assertTrue(player.live)

    def test_waits_for_a_position_reported_after_the_stream_started(self):
        now = time.time()
        info = [("t1", now - 30.0, True, now - 5.0, 200.0)]   # position is older than the stream
        player, sent = make_player(info)
        feed(player, now + 0.1, 20)
        self.assertEqual(sent, [])
        info[0] = ("t1", now - 60.0, True, time.time() + 0.01, 200.0)   # fresh report (after a seek to 60 s)
        player.poke()
        player._tick()
        self.assertAlmostEqual(spans(sent)[0][0], 60.1, places=2)
        self.assertEqual(sum(n for _, n, _ in spans(sent)), 20 * 441)   # nothing that waited was lost

    def test_next_track_audio_is_held_until_the_transport_moves_on(self):
        now = time.time()
        info = [("t1", now - 98.0, True, now + 1.0, 100.0)]   # 2 s before the end of a 100 s track
        player, sent = make_player(info)
        feed(player, now, 500)                                # 5 s of audio: 2 s of this track, 3 s of the next
        first = spans(sent)
        self.assertTrue(all(tid == "t1" for _, _, tid in first))
        self.assertLess(max(t + n / RATE for t, n, _ in first), 100.3)
        held = player._pending_frames
        self.assertGreater(held, 2.5 * RATE)
        self.assertTrue(player.live)                          # holding is not "no audio"
        del sent[:]
        info[0] = ("t2", now + 2.0, True, now + 1.0, 180.0)   # the transport is on the next track now
        player.poke()
        player._tick()
        nxt = spans(sent)
        self.assertTrue(all(tid == "t2" for _, _, tid in nxt))
        self.assertAlmostEqual(nxt[0][0], 0.25, delta=0.03)   # the held audio starts where track 1 was cut off
        self.assertEqual(sum(n for _, n, _ in nxt), held)

    def test_small_transport_corrections_do_not_move_audio_but_a_seek_does(self):
        now = time.time()
        info = [("t1", now - 10.0, True, now - 4.0, 200.0)]
        player, sent = make_player(info)
        player._stream_started_wall = now - 10.0              # long-running stream: no settling
        player.stream_first_us = 1
        feed(player, now + 1.0, 50)
        info[0] = ("t1", now - 10.010, True, now - 4.0, 200.0)   # 10 ms correction: ignored
        feed(player, now + 1.0, 50, first_index=50)
        out = spans(sent)
        self.assertEqual(round(out[0][0] * RATE) + sum(n for _, n, _ in out), round((out[-1][0]) * RATE) + out[-1][1])
        self.assertEqual(player.relocks, 0)
        info[0] = ("t1", now - 70.0, True, now - 4.0, 200.0)     # a seek: audio follows at once
        del sent[:]
        feed(player, now + 1.0, 10, first_index=100)
        self.assertAlmostEqual(spans(sent)[0][0], 72.0, places=2)
        self.assertEqual(player.relocks, 1)

    def test_audio_sent_before_a_start_correction_is_placed_again(self):
        """Seen live: MA's first position after a start was 0.46 s out, the opening burst was
        forwarded by it, and the first five seconds of the song kept that error."""
        now = time.time()
        info = [("t1", now + 0.46, True, now + 0.01, 200.0)]      # first report: song zero 0.46 s late
        player, sent = make_player(info)
        feed(player, now, 300)                                    # the burst: 3 s of audio from "now"
        self.assertAlmostEqual(spans(sent)[0][0], 0.0, places=2)  # (what lay before zero was trimmed)
        wrong = sum(n for _, n, _ in spans(sent))
        self.assertLess(wrong, 300 * 441)
        del sent[:]
        info[0] = ("t1", now, True, time.time(), 200.0)           # the exact report, a second later
        feed(player, now, 10, first_index=300)
        out = spans(sent)
        self.assertEqual(player.relocks, 1)
        self.assertAlmostEqual(out[0][0], 0.0, places=2)
        # every chunk that has not sounded yet is there again, under the right anchor, in one run
        self.assertGreaterEqual(sum(n for _, n, _ in out), 310 * 441 - 441 * 60)
        self.assertAlmostEqual(out[-1][0] + out[-1][1] / RATE, 3.10, places=2)
        for (t0, n0, _), (t1, _, _) in zip(out, out[1:]):
            self.assertEqual(round(t0 * RATE) + n0, round(t1 * RATE))
        self.assertEqual(player._pending_frames, 0)

    def test_nothing_is_sent_when_paused_or_unwanted(self):
        now = time.time()
        info = [None]
        player, sent = make_player(info)
        feed(player, now + 0.5, 30)
        info[0] = ("t1", now - 10.0, False, now + 1.0, 200.0)
        feed(player, now + 0.5, 30, first_index=30)
        self.assertEqual(sent, [])
        self.assertFalse(player.live)

    def test_stream_clear_drops_what_was_buffered(self):
        now = time.time()
        info = [None]
        player, sent = make_player(info)
        feed(player, now + 0.5, 30)
        self.assertGreater(player._pending_frames, 0)
        player._on_stream_clear(None)
        self.assertEqual(player._pending_frames, 0)
        self.assertIsNone(player.stream_first_us)

    def test_other_formats_are_refused(self):
        player, sent = make_player([("t1", time.time(), True, time.time() + 1, None)])
        bad = SimpleNamespace(codec=SimpleNamespace(value="pcm"),
                              pcm_format=SimpleNamespace(sample_rate=48000, channels=2, bit_depth=16))
        player._on_chunk(int(time.time() * 1e6), chunk(), bad, 0)
        self.assertEqual(sent, [])
        self.assertEqual(player.status, "error")

    def test_volume_commands_are_only_remembered(self):
        player, _ = make_player([None])
        player._client = None
        player._on_command(SimpleNamespace(player=SimpleNamespace(volume=30, mute=True)))
        self.assertEqual((player.volume, player.muted), (30, True))


class OwnershipTest(unittest.TestCase):
    def test_only_one_process_can_be_the_player(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            a = SendspinPlayer("ws://unused", Path(tmp), lambda: None, lambda m: None)
            b = SendspinPlayer("ws://unused", Path(tmp), lambda: None, lambda m: None)
            self.assertTrue(a._own_the_player())
            self.assertTrue(a._own_the_player())
            self.assertFalse(b._own_the_player())
            a._lock_file.close()
            a._lock_file = None
            self.assertTrue(b._own_the_player())
            b._lock_file.close()

    def test_a_capture_claims_the_player_and_a_dead_claim_is_ignored(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            portal = SendspinPlayer("ws://unused", Path(tmp), lambda: None, lambda m: None)
            capture = SendspinPlayer("ws://unused", Path(tmp), lambda: None, lambda m: None, claim=True)
            self.assertFalse(portal._claimed_by_other())
            capture._write_claim()                       # written with this process's pid ...
            self.assertFalse(portal._claimed_by_other()) # ... which is the portal's own here
            (Path(tmp) / "claim").write_text(str(os.getppid()))
            self.assertTrue(portal._claimed_by_other())  # a live other process
            (Path(tmp) / "claim").write_text("999999999")
            self.assertFalse(portal._claimed_by_other()) # nobody there any more
            self.assertFalse((Path(tmp) / "claim").exists())


class PauseAndBeatsTest(unittest.TestCase):
    def test_paused_follows_the_group_and_a_seek_does_not_look_paused(self):
        player, _ = make_player([None])
        self.assertFalse(player.paused)
        player.group_state = "stopped"
        player.stream_active = False
        self.assertTrue(player.paused)          # a pause: MA says stopped, and the stream has ended
        player.group_state = "playing"
        player.stream_active = False
        self.assertFalse(player.paused)         # a seek ends the stream and leaves the group playing
        player.group_state = "paused"
        self.assertTrue(player.paused)

    def test_visualizer_asks_for_beats_only(self):
        _support, state = visualizer_setup(1000)
        self.assertEqual(list(state.types), ["beat"])
        player, _ = make_player([None])
        self.assertTrue(player.visualizer)

    def test_beats_are_song_time_on_the_same_anchor_as_the_audio(self):
        from aiosendspin.models.visualizer import VisualizerFrame

        now = time.time()
        heard = []
        player, _ = make_player([("t1", now - 10.0, True, now, 200.0)])
        player.on_beats = lambda track, beats, downs: heard.append((track, list(beats), list(downs)))
        player._anchor = now - 10.0
        player._anchor_track = "t1"
        beat = int((now - 10.0 + 5.0) * 1e6)
        player._on_visualizer([
            VisualizerFrame(timestamp_us=beat, is_downbeat=True),
            VisualizerFrame(timestamp_us=beat + 500_000, is_downbeat=False),
            VisualizerFrame(timestamp_us=beat, loudness=40),  # not a beat, even with a stamp
        ])
        self.assertEqual(heard[-1][0], "t1")
        self.assertAlmostEqual(heard[-1][1][0], 5.0, places=2)
        self.assertAlmostEqual(heard[-1][1][1], 5.5, places=2)
        self.assertEqual(heard[-1][2], [heard[-1][1][0]])

    def test_stream_edges_are_named_for_the_hub(self):
        player, _ = make_player([None])
        player._on_stream_end(["player"])
        self.assertEqual(player.stream_edge, "end")
        self.assertFalse(player.stream_active)
        player._on_stream_start(None)
        self.assertEqual(player.stream_edge, "start")
        self.assertTrue(player.stream_active)


class PlayMediaRetryTest(unittest.IsolatedAsyncioTestCase):
    async def test_connection_aborted_is_tried_twice_more(self):
        from unittest import mock
        calls = []

        class Gate:
            async def queue_command(self, command, queue_id, **kwargs):
                calls.append(command)
                if len(calls) < 3:
                    raise RuntimeError("player_queues/play_media: Connection aborted.")
                return {"started": True}

        with mock.patch.object(play_test.asyncio, "sleep", new=mock.AsyncMock()) as slept:
            result = await play_test.Remote.play_media(Gate(), "up1", "library://track/1")
        self.assertEqual(result, {"started": True})
        self.assertEqual(calls, ["player_queues/play_media"] * 3)
        self.assertEqual(slept.await_count, 2)

    async def test_any_other_error_is_not_retried(self):
        calls = []

        class Gate:
            async def queue_command(self, command, queue_id, **kwargs):
                calls.append(command)
                raise RuntimeError("player_queues/play_media: no such track")

        with self.assertRaises(RuntimeError):
            await play_test.Remote.play_media(Gate(), "up1", "library://track/1", pause=0)
        self.assertEqual(len(calls), 1)


class HelpersTest(unittest.TestCase):
    def test_url_and_player_lookup(self):
        self.assertEqual(sendspin_url("http://music-assistant.local:8095"), "ws://music-assistant.local:8927/sendspin")
        self.assertEqual(sendspin_url("http://x:8095", "ws://y:1/z"), "ws://y:1/z")
        players = {
            "up1": {"output_protocols": [{"output_protocol_id": "CID"}]},
            "up2": {"output_protocols": [{"output_protocol_id": "CID"}, {"output_protocol_id": "airplay1"}]},
            "other": {"output_protocols": [{"output_protocol_id": "X"}]},
        }
        self.assertEqual(find_ma_player(players, "CID"), "up1")
        self.assertEqual(find_ma_player({"CID": {}}, "CID"), "CID")
        self.assertIsNone(find_ma_player(players, "nope"))
        self.assertIsNone(find_ma_player(players, None))


def _player(pid, name="Visualizer Preview", outputs=("CID",), **extra):
    return dict({"player_id": pid, "name": name, "available": True, "group_members": [], "synced_to": None,
                 "active_group": None, "active_source": pid,
                 "output_protocols": [{"output_protocol_id": o} for o in outputs]}, **extra)


class PlayTestGateTest(unittest.TestCase):
    """scripts/play_test.py may only ever command our own silent player."""

    def test_accepts_only_the_preview_player(self):
        players = [_player("up1"), _player("room", name="Living Room", outputs=("other",))]
        self.assertEqual(play_test.check_target(players, None, "CID"), "up1")
        self.assertEqual(play_test.check_target(players, "up1", "CID"), "up1")
        with self.assertRaises(play_test.Refused):
            play_test.check_target(players, "room", "CID")

    def test_a_player_that_only_shares_the_name_is_refused(self):
        with self.assertRaises(play_test.Refused):
            play_test.check_target([_player("fake", outputs=("someone-else",))], None, "CID")
        with self.assertRaises(play_test.Refused):   # our client inside a real speaker's protocol list
            play_test.check_target([_player("spk", outputs=("CID", "airplay"))], None, "CID")

    def test_refused_while_grouped_or_unavailable_or_missing(self):
        for extra in ({"group_members": ["up1", "room"]}, {"synced_to": "room"}, {"active_group": "g"},
                      {"active_source": "room"}, {"available": False}):
            with self.assertRaises(play_test.Refused, msg=str(extra)):
                play_test.check_target([_player("up1", **extra)], None, "CID")
        with self.assertRaises(play_test.Refused):
            play_test.check_target([], None, "CID")

    def test_only_queue_commands_pass_the_gate(self):
        self.assertNotIn("players/cmd/group", play_test.QUEUE_COMMANDS)
        self.assertTrue(all(c.startswith("player_queues/") for c in play_test.QUEUE_COMMANDS))
        self.assertFalse(play_test.QUEUE_COMMANDS & play_test.READ_COMMANDS)


if __name__ == "__main__":
    unittest.main()
