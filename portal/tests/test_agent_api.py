"""The assistant API: token required, settings validated, a stopped room goes through on_ha."""

import tempfile
import unittest
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from portal import agent_api


class FakeSession:
    def __init__(self):
        self.calls = []

    async def set_values(self, values, origin):
        self.calls.append((values, origin))
        return {"ok": True}


class FakeHub:
    def __init__(self):
        self.cfg = {}
        self.sessions = {}
        self.bridge = None
        self.on_ha_calls = []

    def room_blob(self, room):
        return {"running": room in self.sessions, "viewers": 0, "settings": {"preset": "auto"},
                "state": {"status": "idle", "track": {"title": "T", "image": "http://x/y.jpg"}}}

    async def on_ha(self, room, values):
        self.on_ha_calls.append((room, values))


class AgentApiTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.hub = FakeHub()
        app = web.Application()
        app["hub"] = self.hub
        agent_api.add_routes(app, self.root)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.tmp.cleanup()

    def token(self, value="t" * 32):
        (self.root / "config").mkdir(exist_ok=True)
        (self.root / "config" / "api_token").write_text(value + "\n")
        return {"Authorization": f"Bearer {value}"}

    async def test_off_without_a_token_file(self):
        resp = await self.client.get("/api/v1/rooms", headers={"Authorization": "Bearer anything-at-all-here"})
        self.assertEqual(resp.status, 403)

    async def test_wrong_token_is_refused(self):
        self.token()
        resp = await self.client.get("/api/v1/rooms", headers={"Authorization": "Bearer " + "x" * 32})
        self.assertEqual(resp.status, 403)

    async def test_rooms_and_presets(self):
        auth = self.token()
        body = await (await self.client.get("/api/v1/rooms", headers=auth)).json()
        self.assertTrue(body["ok"])
        self.assertEqual([r["id"] for r in body["rooms"]], ["living_room", "bedroom", "patio"])
        self.assertNotIn("image", body["rooms"][0]["now_playing"]["track"])
        presets = await (await self.client.get("/api/v1/presets", headers=auth)).json()
        self.assertEqual(presets["presets"][0]["id"], "auto")

    async def test_set_on_a_stopped_room_goes_through_on_ha(self):
        auth = self.token()
        resp = await self.client.post("/api/v1/rooms/living-room/settings", json={"showing": True}, headers=auth)
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.hub.on_ha_calls, [("living_room", {"showing": True, "_origin": "ha"})])

    async def test_set_on_a_running_room_uses_the_session(self):
        auth = self.token()
        session = FakeSession()
        self.hub.sessions["bedroom"] = session
        resp = await self.client.post("/api/v1/rooms/bedroom/settings", json={"brightness": 0.4}, headers=auth)
        self.assertEqual(resp.status, 200)
        self.assertEqual(session.calls, [({"brightness": 0.4}, "tv")])

    async def test_bad_requests(self):
        auth = self.token()
        self.assertEqual((await self.client.post("/api/v1/rooms/attic/settings", json={"showing": True},
                                                 headers=auth)).status, 404)
        self.assertEqual((await self.client.post("/api/v1/rooms/bedroom/settings", json={"volume": 3},
                                                 headers=auth)).status, 400)
        self.assertEqual((await self.client.post("/api/v1/rooms/bedroom/settings", json={"preset": "nope"},
                                                 headers=auth)).status, 400)


if __name__ == "__main__":
    unittest.main()
