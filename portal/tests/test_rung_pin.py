"""A room can be pinned to one ladder rung. Health still runs; the picture stays."""

import asyncio
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from portal.app import make_app
from portal.handover import SwitchingEngine
from portal.hub import Hub
from portal.tests.test_hub import _idle_engine, safe_cfg

HEVC = {
    "type": "hello",
    "display": {"width": 3840, "height": 2160, "refresh_hz": 60},
    "decoders": [{
        "mime": "video/hevc", "hw": True, "profiles": ["main"],
        "max_width": 3840, "max_height": 2160, "max_fps": 60,
    }],
}


def instant(calls):
    def retarget(self, rung, reason, step_up=False):
        previous = object.__getattribute__(self, "rung")
        calls.append((rung.name, reason, step_up))
        object.__setattr__(self, "rung", rung)
        object.__setattr__(self, "_reason", reason)
        switched = object.__getattribute__(self, "_on_switched")
        if switched is None:
            return
        switched({
            "from": previous.name if previous is not None else None,
            "to": rung.name, "reason": reason, "at": 0, "ms": 0,
        })

    return retarget


class PinPolicyTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = mock.patch("portal.hub.RoomEngine.run", _idle_engine)
        self.engine.start()

    def tearDown(self):
        self.engine.stop()

    async def test_a_pin_is_held_and_other_rooms_only_feel_its_pixels(self):
        hub = Hub(safe_cfg(tv_pixel_budget=5), "fake")
        living = await hub.acquire("living_room", "tv", HEVC)
        patio = await hub.acquire("patio", "tv2", HEVC)
        self.assertEqual(living.engine.rung.name, "1440p-hevc")
        self.assertEqual(patio.engine.rung.name, "1080p-hevc")
        pinned = hub.set_rung_pin("living_room", "1440p-hevc")
        self.assertTrue(pinned["ok"])
        self.assertEqual(hub.room_blob("living_room")["stream"]["pinned"], "1440p-hevc")
        calls = []
        with mock.patch.object(SwitchingEngine, "retarget", instant(calls)):
            hub._policy_tick()
            self.assertEqual(living.engine.rung.name, "1440p-hevc")
            self.assertEqual(living._shown_reason, "pinned for testing")
            self.assertEqual(patio.engine.rung.name, "720p-hevc")
            self.assertEqual([item[0] for item in calls], ["720p-hevc"])
            self.assertIn("share the GPU", calls[0][1])
            self.assertFalse(calls[0][2])

            # Health records the trouble and lowers its cap. The pin does not move.
            state = hub.stream.rooms["living_room"]
            state.ignore_until = 0
            hub.stream.feed("living_room", 10_000, {"clients": [{"dropped_frames": 1}]})
            hub.stream.feed("living_room", 10_001, {"clients": [{"dropped_frames": 4}]})
            self.assertGreater(hub.stream.rooms["living_room"].cap, 0)
            calls.clear()
            hub._policy_tick(10_002)
            self.assertEqual(calls, [])
            self.assertEqual(living.engine.rung.name, "1440p-hevc")
            self.assertEqual(living._shown_reason, "pinned for testing")

            # Unpin, and the budget is allowed to move the room again.
            self.assertIsNone(hub.set_rung_pin("living_room", None)["pinned"])
            self.assertIsNone(hub.room_blob("living_room")["stream"]["pinned"])
            hub._policy_tick(10_003)
            self.assertEqual(living.engine.rung.name, "1080p-hevc")
            self.assertEqual(calls[0][0], "1080p-hevc")
        await hub.stop()

    async def test_a_pin_is_the_first_picture_and_a_stopped_room_still_shows_it(self):
        hub = Hub(safe_cfg(), "fake")
        self.assertEqual(hub.set_rung_pin("bedroom", "1440p-hevc")["error"], "unknown_rung")
        self.assertIn("1080p-h264", hub.set_rung_pin("bedroom", "720p-h264")["ladder"])
        self.assertEqual(hub.room_blob("bedroom")["stream"], {"pinned": "720p-h264"})
        session = await hub.acquire("bedroom", "tv", None)
        self.assertEqual(session.engine.rung.name, "720p-h264")
        self.assertEqual(session._shown_reason, "pinned for testing")
        self.assertIsNone(hub.room_blob("preview")["stream"])
        await hub.stop()


class ForcedPinTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = mock.patch("portal.hub.RoomEngine.run", _idle_engine)
        self.engine.start()

    def tearDown(self):
        self.engine.stop()

    async def test_force_allows_any_decodable_rung_for_measuring(self):
        hub = Hub(safe_cfg(), "fake")
        caps = {
            "type": "hello", "display": {"width": 1920, "height": 1080},
            "decoders": [
                {"mime": "video/hevc", "hw": True, "profiles": ["main"], "max_width": 3840, "max_height": 2160},
                {"mime": "video/avc", "hw": True, "profiles": ["high"], "max_width": 3840, "max_height": 2160},
            ],
        }
        session = await hub.acquire("patio", "tv", caps)
        # a 1080p panel: the policy never offers 2160p or H.264 to this HEVC box
        self.assertEqual(hub.set_rung_pin("patio", "2160p-hevc")["error"], "unknown_rung")
        bad = hub.set_rung_pin("patio", "nonsense", force=True)
        self.assertEqual(bad["error"], "unknown_rung")
        self.assertNotIn("patio", hub.pinned_forced)
        ok = hub.set_rung_pin("patio", "2160p-hevc", force=True)
        self.assertTrue(ok["ok"], ok)
        self.assertIn("1080p-h264", ok["ladder"])
        calls = []
        with mock.patch.object(SwitchingEngine, "retarget", instant(calls)):
            hub._policy_tick()
        self.assertEqual(session.engine.rung.name, "2160p-hevc")
        hub.set_rung_pin("patio", "1080p-h264", force=True)
        with mock.patch.object(SwitchingEngine, "retarget", instant(calls)):
            hub._policy_tick()
        self.assertEqual(session.engine.rung.name, "1080p-h264")
        self.assertEqual(hub.set_rung_pin("patio", None)["pinned"], None)
        self.assertNotIn("patio", hub.pinned_forced)
        await hub.stop()


class ParkedCapsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = mock.patch("portal.hub.RoomEngine.run", _idle_engine)
        self.engine.start()

    def tearDown(self):
        self.engine.stop()

    async def test_the_last_tv_leaving_keeps_its_ladder_until_another_says_hello(self):
        hub = Hub(safe_cfg(), "fake")
        session = await hub.acquire("living_room", "tv1", HEVC)
        self.assertEqual(session.eligible_ladder()[0].name, "2160p-hevc")
        await hub.release("living_room", "tv1")
        # during the release grace the room keeps the departed TV's ladder: no pointless handover
        self.assertEqual(session.eligible_ladder()[0].name, "2160p-hevc")
        await hub.acquire("living_room", "tv2", {"type": "hello", "display": {"height": 1080},
                                                  "decoders": [{"mime": "video/avc", "hw": True}]})
        self.assertEqual(session.eligible_ladder()[0].name, "1080p-h264")
        await hub.stop()


class PinHttpTest(unittest.IsolatedAsyncioTestCase):
    async def test_post_pins_rejects_and_obeys_the_origin_rule(self):
        with mock.patch("portal.hub.RoomEngine.run", _idle_engine):
            app = make_app(safe_cfg(), "fake")
            async with TestClient(TestServer(app)) as client:
                hub = app["hub"]
                session = await hub.acquire("living_room", "tv", None)
                await asyncio.sleep(0)
                ok = await client.post("/api/tv/rung", json={"room": "living_room", "rung": "1080p-h264"})
                self.assertEqual(ok.status, 200)
                body = await ok.json()
                self.assertEqual(body["pinned"], "1080p-h264")
                self.assertEqual(body["room"], "living_room")
                state = await (await client.get("/api/state")).json()
                stream = state["rooms"]["living_room"]["stream"]
                self.assertEqual(stream["pinned"], "1080p-h264")
                self.assertEqual(stream["rung"], "1080p-h264")
                self.assertEqual(stream["reason"], "pinned for testing")
                self.assertEqual(session._shown_reason, "pinned for testing")

                bad = await client.post("/api/tv/rung", json={"room": "living_room", "rung": "1440p-hevc"})
                self.assertEqual(bad.status, 400)
                rejected = await bad.json()
                self.assertEqual(rejected["error"], "unknown_rung")
                self.assertEqual(rejected["ladder"], ["1080p-h264", "720p-h264"])
                self.assertEqual(hub.pinned.get("living_room"), "1080p-h264")

                cleared = await client.post("/api/tv/rung", json={"room": "living_room", "rung": None})
                self.assertEqual(cleared.status, 200)
                self.assertIsNone((await cleared.json())["pinned"])
                self.assertIsNone(hub.room_blob("living_room")["stream"]["pinned"])

                foreign = await client.post(
                    "/api/tv/rung", json={"room": "living_room", "rung": "720p-h264"},
                    headers={"Origin": "http://evil.example"},
                )
                self.assertEqual(foreign.status, 403)
                unknown = await client.post("/api/tv/rung", json={"room": "attic", "rung": None})
                self.assertEqual(unknown.status, 400)
                self.assertEqual((await unknown.json())["error"], "unknown_room")
