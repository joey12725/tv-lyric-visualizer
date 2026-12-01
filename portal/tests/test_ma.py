"""portal.ma and portal.audio_tap against the mock server (no real network)."""

import asyncio
import base64
import math
import time
import unittest
from unittest import mock

from aiohttp import web

from portal.audio_tap import AudioTap, parse_frame, snap_rate
from portal.lyrics import lyrics_from_ma
from portal.ma import MAClient, track_from_queue
from portal.tests.mock_ma import RATE, TOKEN, MockMA


async def serve(mock: MockMA):
    runner = web.AppRunner(mock.app())
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"http://127.0.0.1:{port}"


async def until(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        await asyncio.sleep(0.02)
    return False


class MAClientTest(unittest.IsolatedAsyncioTestCase):
    async def test_connect_read_and_follow_events(self):
        mock = MockMA(clock_skew=3.25)
        runner, url = await serve(mock)
        changes = []
        client = MAClient(url, TOKEN, lambda kind, oid: changes.append((kind, oid)))
        task = asyncio.create_task(client.run())
        try:
            self.assertTrue(await until(lambda: client.status == "connected"))
            self.assertEqual(client.user, "tester")
            self.assertEqual(set(client.players), {"player1", "player2"})  # joined from a partial result
            self.assertAlmostEqual(client.clock.offset, 3.25, delta=0.02)
            names = [p["name"] for p in client.player_list()]
            self.assertEqual(names[0], "Kitchen")  # the playing one sorts first

            queue = client.queue_for_player("player1")
            track = track_from_queue(queue)
            self.assertEqual((track["title"], track["artist"], track["first_artist"], track["album"]),
                             ("Test Pattern Blues", "Nobody, Someone", "Nobody", "Bench"))
            self.assertEqual((track["isrc"], track["duration"], track["id"]), ("XX0000000001", 200.0, "qi-1"))
            self.assertEqual(track["image_url"], "http://example.invalid/a.jpg")

            playing, position, at, _ = client.position(queue)
            self.assertTrue(playing)
            # position extrapolated to now, with the server's clock skew removed
            self.assertAlmostEqual(position + (time.time() - at), time.time() - mock.song_zero, delta=0.03)

            plain, lrc = await client.get_lyrics(track)
            self.assertEqual(lyrics_from_ma(lrc, plain).tier, "line")
            self.assertEqual(await client.get_bpm(track), 96.0)

            # a seek arrives as queue_time_updated carrying only the new elapsed time
            await mock.push_event("queue_time_updated", "player1", 120.0)
            self.assertTrue(await until(lambda: ("queue_time", "player1") in changes))
            playing, position, at, _ = client.position(client.queues["player1"])
            self.assertAlmostEqual(position + (time.time() - at), 120.0, delta=0.1)

            paused = dict(mock.queue, state="paused", elapsed_time=121.0)
            await mock.push_event("queue_updated", "player1", paused)
            self.assertTrue(await until(lambda: client.queues["player1"]["state"] == "paused"))

            with self.assertRaises(PermissionError):
                await client.command("player_queues/play", queue_id="player1")
            allowed = {"auth", "time", "players/all", "player_queues/all", "player_queues/get",
                       "metadata/get_track_lyrics", "music/item"}
            self.assertTrue(set(mock.commands) <= allowed, mock.commands)
        finally:
            await client.stop()
            task.cancel()
            await runner.cleanup()

    async def test_bad_token(self):
        mock = MockMA()
        runner, url = await serve(mock)
        client = MAClient(url, "wrong", lambda kind, oid: None)
        task = asyncio.create_task(client.run())
        try:
            self.assertTrue(await until(lambda: client.status == "auth_failed"))
        finally:
            await client.stop()
            task.cancel()
            await runner.cleanup()

    async def test_no_token_is_inert(self):
        client = MAClient("http://127.0.0.1:9", None, lambda kind, oid: None)
        await client.run()
        self.assertEqual(client.status, "no_token")


class AudioTapTest(unittest.IsolatedAsyncioTestCase):
    def test_frame_helpers(self):
        import struct
        self.assertEqual(parse_frame(struct.pack(">Bq", 22, 99) + bytes(1024))[:2], ("wave", 99))
        self.assertEqual(parse_frame(struct.pack(">BqB", 17, 5, 1)), ("beat", 5, b"\x01"))
        self.assertIsNone(parse_frame(b"\x16\x00"))
        self.assertIsNone(parse_frame(struct.pack(">Bq", 99, 1) + b"x"))
        self.assertEqual(snap_rate(1024e6 / 44100), 44100)
        self.assertEqual(snap_rate(1024e6 / 48000), 48000)
        self.assertEqual(snap_rate(21333), 48000)
        self.assertIsNone(snap_rate(1024e6 / 60000))

    async def test_pcm_is_stamped_with_song_time(self):
        mock = MockMA()
        runner, url = await serve(mock)
        sent, beats, palettes = [], [], []
        tap = AudioTap(url, TOKEN, lambda: ("qi-1", mock.song_zero, True, time.time() - mock.song_zero), sent.append,
                       on_beats=lambda tid, b, d: beats.append((tid, b, d)), on_palette=palettes.append)
        tap.set_player("player1")
        task = asyncio.create_task(tap.run())
        try:
            # the first seconds arrive as one burst while the clock estimate is still settling
            self.assertTrue(await until(lambda: len(sent) >= 80, 10.0), tap.describe())
            self.assertEqual(tap.status, "streaming")
            self.assertTrue(tap.live)
            self.assertEqual(tap.rate, RATE)
            self.assertGreater(tap.lead, 3.5)  # frames arrive well ahead of audible time
            self.assertEqual(palettes[0], ["#ff0010", "#010203"])
            msg = sent[-1]
            self.assertEqual((msg["type"], msg["rate"], msg["channels"], msg["format"]), ("pcm", RATE, 1, "u8"))
            pcm = base64.b64decode(msg["b64"])
            self.assertEqual(len(pcm) % 1024, 0)
            # the mock's tone is a pure function of media time: recover the time offset from its phase
            worst = 0.0
            for m in sent[-10:]:
                data = base64.b64decode(m["b64"])
                err = 0.0
                for i in range(0, 600, 37):
                    expect = 128 + 100 * math.sin(2 * math.pi * 440 * (m["t"] + i / RATE))
                    err = max(err, abs(expect - data[i]))
                worst = max(worst, err)
            # 100-amplitude 440 Hz: 1 ms of misalignment is ~27 counts. Allow clock-sync noise.
            self.assertLess(worst, 40, "pcm timestamps are off by more than about 1.5 ms")
            # consecutive messages are contiguous in song time
            a, b = sent[-2], sent[-1]
            self.assertAlmostEqual(b["t"] - a["t"], len(base64.b64decode(a["b64"])) / RATE, delta=0.0005)
            # beat times are re-issued as the clock estimate settles
            good = lambda: bool(beats) and all(abs(x - round(x)) < 0.003 for x in beats[-1][1])
            self.assertTrue(await until(good, 6.0), beats[-1:] )
            tid, bts, downs = beats[-1]
            self.assertEqual(tid, "qi-1")
            self.assertTrue(set(downs) <= set(bts) and all(round(x) % 4 == 0 for x in downs))
        finally:
            task.cancel()
            await runner.cleanup()

    async def test_plugin_missing_and_bad_token(self):
        mock = MockMA(relay=False)
        runner, url = await serve(mock)
        tap = AudioTap(url, TOKEN, lambda: None, lambda m: None)
        tap.set_player("player1")
        task = asyncio.create_task(tap.run())
        try:
            self.assertTrue(await until(lambda: tap.status == "plugin_missing"))
            self.assertFalse(tap.live)
        finally:
            task.cancel()
            await runner.cleanup()
        mock = MockMA()
        runner, url = await serve(mock)
        tap = AudioTap(url, "wrong", lambda: None, lambda m: None)
        tap.set_player("player1")
        task = asyncio.create_task(tap.run())
        try:
            self.assertTrue(await until(lambda: tap.status == "auth_failed"))
        finally:
            task.cancel()
            await runner.cleanup()


class WatchAndGroupTest(unittest.IsolatedAsyncioTestCase):
    async def test_several_queues_are_watched_and_only_silent_players_can_be_grouped(self):
        client = MAClient("http://unused", "t", lambda *a: None)
        client.set_watch("living_room", "q1")
        client.set_watch("bedroom", "q2")
        self.assertEqual(client.watch_queues, {"q1", "q2"})
        client.watch_queue = "legacy"          # the old single assignment does not drop the rooms
        self.assertTrue({"q1", "q2", "legacy"} <= client.watch_queues)
        seen = []

        async def command(name, **args):
            seen.append(args.get("queue_id"))
            return {"queue_id": args.get("queue_id"), "state": "paused"}

        client.command = command
        await client._poll_queues()
        self.assertEqual(set(seen), {"q1", "q2", "legacy"})

        with self.assertRaises(PermissionError):
            await client.group_silent("q1", "leader")
        client.silent_players.add("silent")
        sent = []

        async def send_json(payload):
            sent.append(payload)
            client._pending[payload["message_id"]].set_result(True)

        client._ws = mock.Mock(closed=False)
        client._ws.send_json = send_json
        await client.group_silent("silent", "leader")
        await client.ungroup_silent("silent")
        self.assertEqual(
            [(m["command"], m["args"]) for m in sent],
            [("players/cmd/group", {"player_id": "silent", "target_player": "leader"}),
             ("players/cmd/ungroup", {"player_id": "silent"})],
        )
        with self.assertRaises(PermissionError):
            await MAClient.command(client, "players/cmd/group", player_id="silent", target_player="leader")
        self.assertEqual(len(sent), 2)          # command() refused before a third send


if __name__ == "__main__":
    unittest.main()
