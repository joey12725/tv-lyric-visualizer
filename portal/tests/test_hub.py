"""Hub sessions, grouping, settings and the HTTP origin check. No real Music Assistant."""

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from portal.app import DEFAULT_CONFIG, _origin_allowed, make_app
from portal import hub as hub_mod
from portal.handover import SwitchingEngine
from portal.hub import Hub, codec_from_help, engine_messages
from portal.stream_policy import DeviceRules, needs_check


def safe_cfg(**extra):
    cfg = dict(DEFAULT_CONFIG, ma_token_file="/nonexistent/ma_token", ma_url="http://127.0.0.1:9",
               sendspin=False, ha=False, lrclib=False)
    cfg.update(extra)
    return cfg


async def _idle_engine(self):
    self.running = True
    try:
        while not self._stop:
            await asyncio.sleep(0.02)
    finally:
        self.running = False


class EngineMessagesTest(unittest.TestCase):
    def test_old_engine_gets_todays_messages_and_no_brightness(self):
        settings = {"preset": "tidewater", "overlay": "icon", "colors": ["#112233"],
                    "brightness": 0.4, "lyric_offset_ms": -150, "showing": True}
        msgs = engine_messages(settings, {})
        kinds = [m["type"] for m in msgs]
        self.assertNotIn("settings", kinds)
        self.assertIn({"type": "look", "id": "tidewater"}, msgs)
        self.assertTrue(any(m["type"] == "overlay" and m["mode"] == "icons" for m in msgs))
        self.assertTrue(any(m["type"] == "lyrics" and m["enabled"] is False for m in msgs))
        self.assertTrue(any(m["type"] == "palette" and m["colors"] == ["#112233"] and m["amount"] == 0.6
                            for m in msgs))
        self.assertNotIn("brightness", kinds)
        self.assertIn({"type": "offset", "ms": -150}, msgs)

    def test_an_engine_that_accepts_settings_gets_one_message(self):
        settings = {"preset": "marquee", "overlay": "none", "colors": [], "brightness": 0.25,
                    "lyric_offset_ms": 40}
        for info in ({"settings": True}, {"catalogue": [{"id": "marquee"}]}):
            msgs = engine_messages(settings, info)
            self.assertEqual(msgs[0]["type"], "settings")
            self.assertEqual(msgs[0]["preset"], "marquee")
            self.assertEqual(msgs[0]["overlay"], "none")
            self.assertEqual(msgs[0]["brightness"], 0.25)
            self.assertEqual([m["type"] for m in msgs], ["settings", "offset"])

    def test_codec_maps_to_nvenc_when_help_lists_it(self):
        listed = "--codec {h264_nvenc,hevc_nvenc,libx264}"
        self.assertEqual(codec_from_help("hevc", listed), "hevc_nvenc")
        self.assertEqual(codec_from_help("h264", listed), "h264_nvenc")
        self.assertIsNone(codec_from_help("auto", listed))
        h264_only = "--codec {h264_nvenc,libx264}"
        self.assertIsNone(codec_from_help("hevc", h264_only))
        self.assertEqual(codec_from_help("h264", h264_only), "h264_nvenc")
        plain = "--codec {h264,hevc}"
        self.assertEqual(codec_from_help("hevc", plain), "hevc")
        self.assertEqual(codec_from_help("h264", plain), "h264")


class FakeMA:
    status = "connected"

    def __init__(self):
        self.players = {}
        self.queues = {}
        self.silent_players = set()
        self.calls = []

    def queue_for_player(self, pid):
        return self.queues.get(pid)

    def player_list(self):
        return []

    async def group_silent(self, silent, leader):
        if silent not in self.silent_players:
            raise PermissionError(silent)
        self.calls.append(("group", silent, leader))

    async def ungroup_silent(self, silent):
        if silent not in self.silent_players:
            raise PermissionError(silent)
        self.calls.append(("ungroup", silent))


class FakeSpin:
    def __init__(self):
        self.client_id = "CID"
        self.closed = False

    async def close(self):
        self.closed = True


class FakeBridge:
    def __init__(self, connected=True):
        self.connected = connected
        self.written = []
        self.launched = []
        self.published = []
        self.catalogue = None

    async def write(self, room, values):
        self.written.append((room, dict(values)))
        return self.connected

    def settings(self, room):
        return {}

    def set_catalogue(self, catalogue):
        self.catalogue = catalogue

    def publish_status(self, room, info):
        self.published.append((room, info))

    async def fire_launcher(self, room, action):
        self.launched.append((room, action))
        return True

    async def start(self):
        return None

    async def stop(self):
        return None


class SessionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = mock.patch.object(hub_mod.RoomEngine, "run", _idle_engine)
        self.engine.start()

    def tearDown(self):
        self.engine.stop()

    def hub(self, **cfg):
        return Hub(safe_cfg(**cfg), "fake")

    async def test_acquire_keeps_the_session_through_the_grace_period(self):
        hub = self.hub()
        hub.release_grace = 0.05
        session = await hub.acquire("bedroom", "viewer", None)
        self.assertTrue(session.active)
        self.assertEqual(session.room, "bedroom")
        await hub.release("bedroom", "viewer")
        self.assertTrue(session.active)
        again = await hub.acquire("bedroom", "viewer-2", None)
        self.assertIs(again, session)
        await hub.release("bedroom", "viewer-2")
        await asyncio.sleep(0.12)
        self.assertFalse(session.active)
        await hub.stop()

    async def test_groups_when_the_leader_is_playing_or_paused_not_when_idle(self):
        hub = self.hub()
        room = hub.mappings["living_room"]
        room.players = ["leader"]
        room.group_with = "leader"
        room.grouping = "auto"
        session = await hub.acquire("living_room", "tv", None)
        ma = FakeMA()
        ma.players = {
            "leader": {"player_id": "leader", "can_group_with": ["silent"]},
            "silent": {"player_id": "silent", "output_protocols": [{"output_protocol_id": "CID"}]},
        }
        ma.queues = {"leader": {"queue_id": "leader", "state": "idle"}}
        session.ma = ma
        session.player_id = "leader"
        order = []

        async def close():
            order.append("close")

        session.sendspin = FakeSpin()
        session.sendspin.close = close
        await session.maybe_group()
        self.assertEqual(ma.calls, [])
        ma.queues["leader"]["state"] = "paused"
        await session.maybe_group()
        self.assertEqual(ma.calls, [("group", "silent", "leader")])
        real_ungroup = ma.ungroup_silent

        async def ungroup(silent):
            order.append("ungroup")
            await real_ungroup(silent)

        ma.ungroup_silent = ungroup
        await session.shutdown_silent()
        self.assertEqual(order, ["ungroup", "close"])
        self.assertFalse(session._group_ok)
        await hub.stop()

    async def test_set_values_uses_the_bridge_when_it_is_up(self):
        hub = self.hub()
        bridge = FakeBridge(connected=True)
        hub.bridge = bridge
        session = hub.preview
        sent = []
        session.engine.send = lambda msg: sent.append(msg) or True
        result = await session.set_values({"preset": "glasswork", "brightness": 0.2}, "tv")
        self.assertEqual(result, {"ok": True})
        self.assertEqual(bridge.written[-1][0], "preview")
        self.assertEqual(bridge.written[-1][1]["preset"], "glasswork")
        self.assertTrue(any(m["type"] == "look" and m["id"] == "glasswork" for m in sent))
        self.assertFalse(any(m["type"] == "settings" for m in sent))
        session._engine_echoes_settings = True
        sent.clear()
        bridge.connected = False
        result = await session.set_values({"overlay": "icon"}, "browser")
        self.assertEqual(result, {"ok": True, "local_only": True})
        self.assertEqual(sent[0]["type"], "settings")
        self.assertEqual(sent[0]["overlay"], "icon")
        bad = await session.set_values({"preset": "../nope"}, "tv")
        self.assertEqual(bad["ok"], False)
        await hub.stop()

    async def test_showing_from_ha_opens_and_closes_and_a_restore_does_not(self):
        hub = self.hub()
        bridge = FakeBridge()
        hub.bridge = bridge
        session = await hub.acquire("living_room", "tv", None)
        seen = []
        session.subscribe(seen.append)
        await hub.on_ha("living_room", {"showing": True, "_origin": "ha"})
        self.assertIn(("living_room", "open"), bridge.launched)
        await hub.on_ha("living_room", {"showing": False, "_origin": "ha"})
        self.assertIn(("living_room", "close"), bridge.launched)
        self.assertIn("settings", seen)
        bridge.launched.clear()
        await hub.on_ha("living_room", {"showing": True, "_origin": "restore"})
        self.assertEqual(bridge.launched, [])
        await hub.stop()

    async def test_owner_open_fires_once_and_a_tv_keeps_the_ladder(self):
        hub = self.hub()
        bridge = FakeBridge()
        hub.bridge = bridge
        with mock.patch.object(hub_mod, "OPEN_FAIL_S", 0.05):
            await hub.on_ha("patio", {"showing": True, "_origin": "ha"})
            self.assertEqual(bridge.launched, [("patio", "open")])
            session = await hub.acquire("patio", "tv-1", {"type": "hello", "protocol": 2, "display": {"height": 1080}})
            await asyncio.sleep(0.12)
            self.assertTrue(session.settings()["showing"])
            self.assertEqual(bridge.launched, [("patio", "open")])
            blob = hub.room_blob("patio")["stream"]
            self.assertEqual(blob["codec"], "h264")
            self.assertEqual(blob["rung"], "1080p-h264")
            self.assertIn("best for this TV", blob["reason"])
        await hub.on_ha("bedroom", {"showing": True, "_origin": "ha"})
        await hub.on_ha("bedroom", {"showing": False, "_origin": "ha"})
        opens = [item for item in bridge.launched if item[0] == "bedroom" and item[1] == "open"]
        self.assertEqual(opens, [("bedroom", "open")])
        self.assertIn(("bedroom", "close"), bridge.launched)
        await hub.stop()

    async def test_open_fails_closed_when_no_tv_becomes_visible(self):
        hub = self.hub()
        bridge = FakeBridge()
        hub.bridge = bridge
        with mock.patch.object(hub_mod, "OPEN_FAIL_S", 0.05):
            await hub.on_ha("bedroom", {"showing": True, "_origin": "ha"})
            self.assertTrue(hub.saved_settings["bedroom"]["showing"])
            await asyncio.sleep(0.15)
            self.assertFalse(hub.saved_settings["bedroom"]["showing"])
            self.assertEqual(bridge.launched, [("bedroom", "open")])
            failed = [info for room, info in bridge.published if room == "bedroom" and info.get("status") == "open_failed"]
            self.assertTrue(failed)
            self.assertEqual(failed[-1].get("reason"), "asleep")
        await hub.stop()

    async def test_restore_does_not_open_and_settles_off(self):
        hub = self.hub()
        bridge = FakeBridge()
        hub.bridge = bridge
        with mock.patch.object(hub_mod, "VISIBLE_GONE_S", 0.05):
            await hub.on_ha("patio", {"showing": True, "_origin": "restore"})
            self.assertEqual(bridge.launched, [])
            self.assertTrue(hub.saved_settings["patio"]["showing"])
            await asyncio.sleep(0.15)
            self.assertFalse(hub.saved_settings["patio"]["showing"])
            self.assertEqual(bridge.launched, [])
        await hub.stop()

    async def test_last_visible_tv_turns_the_switch_off(self):
        hub = self.hub()
        bridge = FakeBridge()
        hub.bridge = bridge
        with mock.patch.object(hub_mod, "VISIBLE_GONE_S", 0.05):
            session = await hub.acquire("bedroom", "tv", {"protocol": 4})
            await hub.on_ha("bedroom", {"showing": True, "_origin": "ha"})
            session.note_visible("tv", True, "resumed")
            await hub.release("bedroom", "tv")
            self.assertTrue(session.settings()["showing"])
            await asyncio.sleep(0.15)
            self.assertFalse(session.settings()["showing"])
        await hub.stop()

    async def test_empty_session_stops_after_a_lost_timer(self):
        hub = self.hub()
        bridge = FakeBridge()
        hub.bridge = bridge
        hub.release_grace = 0.05
        session = await hub.acquire("bedroom", "tv", {"protocol": 2})
        ma = FakeMA()
        ma.silent_players.add("silent")
        session.ma = ma
        session.preview_id = "silent"
        spin = FakeSpin()
        session.sendspin = spin
        session._group_handle = asyncio.get_running_loop().call_later(30, lambda: None)
        await hub.release("bedroom", "tv")
        task = hub._release_tasks.pop("bedroom", None)
        if task is not None:
            task.cancel()
        session._viewers.clear()
        hub._empty_since["bedroom"] = time.monotonic() - 1
        await hub._reap_idle()
        self.assertFalse(session.active)
        self.assertIsNone(session._group_handle)
        self.assertTrue(spin.closed)
        self.assertIn(("ungroup", "silent"), ma.calls)
        self.assertTrue(any(info.get("status") == "off" for room, info in bridge.published if room == "bedroom"))
        await hub.stop()

    async def test_shutdown_does_not_regroup_or_log_a_missing_player(self):
        hub = self.hub()
        room = hub.mappings["bedroom"]
        room.players = ["leader"]
        room.group_with = "leader"
        room.grouping = "auto"
        session = await hub.acquire("bedroom", "tv", None)
        ma = FakeMA()
        ma.players = {
            "leader": {"player_id": "leader", "can_group_with": ["silent"]},
            "silent": {"player_id": "silent", "output_protocols": [{"output_protocol_id": "CID"}]},
        }
        ma.queues = {"leader": {"queue_id": "leader", "state": "playing"}}
        session.ma = ma
        session.player_id = "leader"
        session.sendspin = FakeSpin()
        started = asyncio.Event()
        release = asyncio.Event()

        async def group_silent(silent, leader):
            ma.calls.append(("group", silent, leader))
            started.set()
            await release.wait()

        ma.group_silent = group_silent
        task = asyncio.create_task(session.maybe_group())
        await started.wait()
        stopping = asyncio.create_task(session.shutdown_silent())
        await asyncio.sleep(0)
        release.set()
        await task
        await stopping
        self.assertFalse(session._group_ok)
        self.assertNotIn(None, [call[1] for call in ma.calls])
        self.assertTrue(any(call[0] == "ungroup" for call in ma.calls))
        await hub.stop()

    async def test_here_is_false_only_while_following_another_room(self):
        session = hub_mod.RoomSession.__new__(hub_mod.RoomSession)
        session._on_tv_track = False
        session.playing = True
        session.track = None
        for why, here in (("room", True), ("chosen", True), ("none", True), ("house", False)):
            session._listening = {"player_id": "x", "name": "x", "why": why, "playing": True}
            self.assertEqual(session._here(), here, why)
        session._on_tv_track = True                 # the TV's own app is this room's music
        session.track = {"artist": "a", "title": "t"}
        self.assertTrue(session._here())

    async def test_auto_source_follows_the_house_then_holds(self):
        players = [
            {"id": "bed", "name": "Bedroom Speaker", "state": "idle", "order": 0},
            {"id": "living", "name": "Living Room Speaker", "state": "playing", "elapsed": 30, "order": 1},
            {"id": "other", "name": "Other", "state": "playing", "elapsed": 5, "order": 2},
            {"id": "preview", "name": "Visualizer Preview", "state": "playing", "synced_to": "living", "order": 3},
        ]
        first = hub_mod.choose_listening(
            players, room_ids=["bed"], silent_ids={"preview"}, current_id=None, source="auto",
        )
        self.assertEqual(first["player_id"], "other")
        self.assertEqual(first["why"], "house")
        held = hub_mod.choose_listening(
            players, room_ids=["bed"], silent_ids={"preview"}, current_id="living", source="auto",
        )
        self.assertEqual(held["player_id"], "living")
        self.assertEqual(held["why"], "house")
        playing = dict(players[0], state="playing", elapsed=1)
        room = hub_mod.choose_listening(
            [playing, *players[1:]], room_ids=["bed"], silent_ids={"preview"}, current_id="living", source="auto",
        )
        self.assertEqual((room["player_id"], room["why"]), ("bed", "room"))
        chosen = hub_mod.choose_listening(
            players, room_ids=["bed"], silent_ids={"preview"}, current_id=None, source="living",
        )
        self.assertEqual(chosen["why"], "chosen")
        options = hub_mod.source_options(players, room_ids=["bed"], silent_ids={"preview"})
        self.assertEqual([item["id"] for item in options], ["auto", "bed", "living", "other"])
        self.assertTrue(options[1]["room"])
        self.assertFalse(options[2]["room"])

    async def test_source_setting_is_validated_and_followed(self):
        hub = self.hub()
        session = await hub.acquire("bedroom", "tv", None)
        session.mapping.players = ["bed"]
        session._source_options = [
            {"id": "auto", "name": "Auto"},
            {"id": "bed", "name": "Bedroom Speaker", "room": True, "playing": False},
            {"id": "living", "name": "Living Room Speaker", "room": False, "playing": True},
        ]
        bad = await session.set_values({"source": "nope"}, "tv")
        self.assertFalse(bad["ok"])
        ok = await session.set_values({"source": "living"}, "tv")
        self.assertTrue(ok["ok"])
        self.assertEqual(session.settings()["source"], "living")
        ma = FakeMA()
        ma.players = {
            "bed": {"player_id": "bed", "display_name": "Bedroom Speaker", "available": True},
            "living": {"player_id": "living", "display_name": "Living Room Speaker", "available": True},
        }
        ma.queues = {
            "bed": {"queue_id": "bed", "state": "playing"},
            "living": {"queue_id": "living", "state": "paused"},
        }
        ma.set_watch = lambda owner, qid: None
        session.ma = ma
        session._ma_changed("source", None)
        self.assertEqual(session.state()["listening"]["why"], "chosen")
        self.assertEqual(session.state()["listening"]["player_id"], "living")
        self.assertFalse(session.state()["listening"]["playing"])
        await hub.stop()


class HttpTest(unittest.IsolatedAsyncioTestCase):
    def test_origin_rule(self):
        request = mock.Mock()
        request.headers = {}
        self.assertTrue(_origin_allowed(request))
        request.headers = {"Host": "127.0.0.1:8791", "Origin": "http://127.0.0.1:8791"}
        self.assertTrue(_origin_allowed(request))
        request.headers = {"Host": "127.0.0.1:8791", "Origin": "http://evil.example"}
        self.assertFalse(_origin_allowed(request))

    async def test_ws_and_video_reject_a_foreign_origin_and_state_has_no_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            secret = "tok-" + "ab" * 24
            token = Path(tmp) / "token"
            token.write_text(secret)
            cfg = safe_cfg(ma_token_file=str(token))
            with mock.patch.object(hub_mod.RoomEngine, "run", _idle_engine):
                app = make_app(cfg, "fake")
                async with TestClient(TestServer(app)) as client:
                    foreign = {"Origin": "http://evil.example", "Host": client.host + ":" + str(client.port)}
                    # TestClient sets Host itself; pass Origin only and let Host be the server.
                    ws = await client.get("/ws", headers={"Origin": "http://evil.example"})
                    video = await client.get("/video", headers={"Origin": "http://evil.example:9"})
                    self.assertEqual(ws.status, 403)
                    self.assertEqual(video.status, 403)
                    state = await client.get("/api/state")
                    body = await state.text()
                    self.assertNotIn(secret, body)
                    data = json.loads(body)
                    self.assertIn("rooms", data)
                    self.assertIn("preview", data["rooms"])
                    self.assertIn("ha", data)
                    self.assertIn("control", data)
                    self.assertNotIn("token", json.dumps(data["ma"]).lower())
            # foreign was unused if Host is rewritten; the Origin alone must not match
            self.assertIn("evil.example", foreign["Origin"])


HEVC = {
    "protocol": 4,
    "client": {"model": "AFTKMST12", "sdk": 25},
    "display": {"width": 3840, "height": 2160, "refresh_hz": 60},
    "decoders": [{
        "mime": "video/hevc", "name": "OMX.MS.HEVC.Decoder", "hw": True,
        "profiles": ["main"], "max_width": 3840, "max_height": 2160, "max_fps": 60,
    }, {
        "mime": "video/avc", "hw": True, "profiles": ["high"],
        "max_width": 1920, "max_height": 1088, "max_fps": 60,
    }],
}
PASS = {"ok": True, "conclusive": True, "reason": "clean", "psnr": 41.0, "bad_blocks": 0}
FAIL = {"ok": False, "conclusive": True, "reason": "green blocks", "psnr": 25.0, "bad_blocks": 120}
MOTION = {"ok": False, "conclusive": False, "reason": "motion", "psnr": 19.3, "bad_blocks": 0}


def _instant(calls):
    def retarget(self, rung, reason, step_up=False):
        previous = object.__getattribute__(self, "rung")
        calls.append((rung.name, reason, step_up))
        object.__setattr__(self, "rung", rung)
        object.__setattr__(self, "_reason", reason)
        switched = object.__getattribute__(self, "_on_switched")
        if switched is not None:
            switched({
                "from": previous.name if previous is not None else None,
                "to": rung.name, "reason": reason, "at": 0, "ms": 0,
            })

    return retarget


class SwitchTruthTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = mock.patch.object(hub_mod.RoomEngine, "run", _idle_engine)
        self.engine.start()

    def tearDown(self):
        self.engine.stop()

    async def test_a_v1_connection_turns_the_switch_on_without_opening(self):
        hub = Hub(safe_cfg(), "fake")
        bridge = FakeBridge()
        hub.bridge = bridge
        session = await hub.acquire("patio", "tv", {"protocol": 2, "display": {"height": 1080}})
        await asyncio.sleep(0)
        self.assertTrue(session.settings()["showing"])
        self.assertEqual(bridge.written, [("patio", {"showing": True})])
        self.assertEqual(bridge.launched, [])
        self.assertEqual(hub._open_tasks, {})
        await hub.stop()

    async def test_a_v4_tv_turns_the_switch_on_only_once_it_is_visible(self):
        hub = Hub(safe_cfg(), "fake")
        bridge = FakeBridge()
        hub.bridge = bridge
        session = await hub.acquire("bedroom", "tv", {"protocol": 4})
        await asyncio.sleep(0)
        self.assertFalse(session.settings()["showing"])
        self.assertEqual(bridge.written, [])
        self.assertEqual(bridge.launched, [])
        session.note_visible("tv", True, "resumed")
        await asyncio.sleep(0)
        self.assertTrue(session.settings()["showing"])
        self.assertEqual(bridge.written, [("bedroom", {"showing": True})])
        self.assertEqual(bridge.launched, [])
        session.note_visible("tv", True, "resumed")
        await asyncio.sleep(0)
        self.assertEqual(len(bridge.written), 1)
        await hub.stop()


class DecodeCheckHubTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = mock.patch.object(hub_mod.RoomEngine, "run", _idle_engine)
        self.engine.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.store = DeviceRules(Path(self.tmp.name) / "device_rules.json")

    def tearDown(self):
        self.engine.stop()
        self.tmp.cleanup()

    def hub(self):
        hub = Hub(safe_cfg(), "fake")
        hub.device_rules = self.store
        return hub

    async def test_a_pass_stays_and_a_failure_steps_down_for_good(self):
        hub = self.hub()
        session = await hub.acquire("living_room", "tv", HEVC)
        session.client_stats["tv"] = {"decoder_opts": {"view": "texture"}}
        session.note_visible("tv", True, "resumed")
        self.assertEqual(session.engine.rung.name, "2160p-hevc")
        self.assertNotIn("verified", session.stream_text())
        calls = []
        with mock.patch.object(SwitchingEngine, "retarget", _instant(calls)):
            session.note_decode_check("tv", {"decoder": "OMX.MS.HEVC.Decoder"}, PASS)
            self.assertEqual(calls, [])
            self.assertEqual(session.engine.rung.name, "2160p-hevc")
            self.assertIn("2160p-hevc", [item.name for item in session.eligible_ladder()])
            self.assertIn("verified clean", session.stream_text())
            self.assertIn("verified clean", session.stream_blob()["decoder_check"])

            session.note_decode_check("tv", {"decoder": "OMX.MS.HEVC.Decoder"}, FAIL)
            self.assertEqual(calls[0][0], "1440p-hevc")
            self.assertFalse(calls[0][2])
            self.assertNotIn("2160p-hevc", [item.name for item in session.eligible_ladder()])
            self.assertIn("failed the decoder check", calls[0][1])
            # A quiet minute cannot climb back onto the rung this device failed.
            state = hub.stream.rooms["living_room"]
            state.ignore_until = 0
            state.clear_since = 0
            hub._policy_tick(10_000)
            self.assertEqual(session.engine.rung.name, "1440p-hevc")
            self.assertNotIn("2160p-hevc", [item.name for item in session.eligible_ladder()])
        other = {"model": "OTHER", "sdk": 25, "decoder": "OMX.MS.HEVC.Decoder"}
        from portal.stream_policy import ceiling, ladder_filter
        kept = ladder_filter(other, ceiling(HEVC, None), store=self.store)
        self.assertEqual(kept[0].name, "2160p-hevc")
        await hub.stop()

    async def test_two_inconclusive_checks_stay_and_recheck_later(self):
        hub = self.hub()
        session = await hub.acquire("living_room", "tv", HEVC)
        session.client_stats["tv"] = {"decoder_opts": {"view": "texture"}}
        calls = []
        with mock.patch.object(SwitchingEngine, "retarget", _instant(calls)):
            session.note_decode_check("tv", {"decoder": "OMX.MS.HEVC.Decoder"}, MOTION)
            session.note_decode_check("tv", {"decoder": "OMX.MS.HEVC.Decoder"}, MOTION)
            self.assertEqual(calls, [])
            self.assertEqual(session.engine.rung.name, "2160p-hevc")
            self.assertIn("2160p-hevc", [item.name for item in session.eligible_ladder()])
        device = {"model": "AFTKMST12", "sdk": 25, "decoder": "OMX.MS.HEVC.Decoder"}
        self.assertIsNone(needs_check(device, "2160p-hevc", time.time() + 30, store=self.store))
        later = needs_check(device, "2160p-hevc", time.time() + 15 * 60 + 5, store=self.store)
        self.assertEqual(later["kind"], "recheck")
        self.assertIn("inconclusive", session.stream_blob()["decoder_check"])
        await hub.stop()

    async def test_every_hevc_failure_moves_the_room_to_h264(self):
        hub = self.hub()
        session = await hub.acquire("living_room", "tv", HEVC)
        session.client_stats["tv"] = {"decoder_opts": {"view": "texture"}}
        from portal.stream_policy import record_check
        device = {"model": "AFTKMST12", "sdk": 25, "decoder": "OMX.MS.HEVC.Decoder"}
        for name in ("1440p-hevc", "1080p-hevc", "720p-hevc"):
            record_check(device, name, FAIL, time.time(), store=self.store)
        calls = []
        with mock.patch.object(SwitchingEngine, "retarget", _instant(calls)):
            session.note_decode_check("tv", {"decoder": "OMX.MS.HEVC.Decoder"}, FAIL)
        self.assertIn("tv", hub.stream.hevc_failed)
        self.assertEqual(calls[0][0], "1080p-h264")
        self.assertEqual(session.eligible_ladder()[0].codec, "h264")
        await hub.stop()

    async def test_only_a_visible_v4_tv_is_asked(self):
        hub = self.hub()
        session = await hub.acquire("living_room", "tv", HEVC)
        session.client_stats["tv"] = {"decoder_opts": {"view": "texture"}}
        asked = []

        class Sock:
            viewer = "tv"
            protocol = 4

            async def request_decode_check(self, spec):
                asked.append(spec)

        with mock.patch("portal.tv_stream.live_sessions", return_value=[Sock()]):
            hub._policy_tick()
            await asyncio.sleep(0)
            self.assertEqual(asked, [])
            session.note_visible("tv", True, "resumed")
            hub._policy_tick()
            await asyncio.sleep(0)
            self.assertEqual(asked[0]["kind"], "probe")
            self.assertEqual(asked[0]["count"], 3)
            hub._policy_tick()
            await asyncio.sleep(0)
            self.assertEqual(len(asked), 1)
        old = dict(HEVC, protocol=3)
        other = await hub.acquire("patio", "tv2", old)
        other.note_visible("tv2", True, "connected")
        asked.clear()
        with mock.patch("portal.tv_stream.live_sessions", return_value=[Sock()]):
            hub._policy_tick()
            await asyncio.sleep(0)
        self.assertEqual(asked, [])
        await hub.stop()


    async def test_a_surface_detour_verdict_is_ignored(self):
        hub = self.hub()
        session = await hub.acquire("living_room", "tv", HEVC)
        session.client_stats["tv"] = {"decoder_opts": {"view": "surface"}}
        session.note_visible("tv", True, "resumed")
        calls = []
        with mock.patch.object(SwitchingEngine, "retarget", _instant(calls)):
            session.note_decode_check("tv", {"decoder": "OMX.MS.HEVC.Decoder"}, FAIL)
        self.assertEqual(calls, [])
        self.assertEqual(session.engine.rung.name, "2160p-hevc")
        await hub.stop()


if __name__ == "__main__":
    unittest.main()
