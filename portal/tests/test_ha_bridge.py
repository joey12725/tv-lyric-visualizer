"""Home Assistant bridge, with a fake MQTT client and a local HTTP server. No network."""

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web

from portal import ha_bridge as bridge_mod
from portal.ha_bridge import HABridge, USER_AGENT
from portal.hub_api import ROOMS
from vizengine import presets

AUTO_NAME = presets.public_catalogue()[0]["name"]
PRESET_NAME = {p["id"]: p["name"] for p in presets.public_catalogue()}


class _Info:
    def __init__(self, mid: int, rc: int = 0) -> None:
        self.mid = mid
        self.rc = rc


class FakeMQTT:
    """Just enough of paho for HABridge: callbacks are the ones the bridge assigns."""

    def __init__(self) -> None:
        self.published: list[dict] = []
        self.subs: list[tuple[str, int]] = []
        self.will = None
        self.reconnect = None
        self.user = None
        self.password = None
        self.retained: list[tuple[str, str]] = []
        self.auto_ack = True
        self._mid = 0
        self._delivered = False
        self.looping = False
        self.on_connect = None
        self.on_connect_fail = None
        self.on_disconnect = None
        self.on_message = None
        self.on_publish = None

    def username_pw_set(self, username, password=None):
        self.user = username
        self.password = password

    def will_set(self, topic, payload=None, qos=0, retain=False):
        self.will = (topic, payload, qos, retain)

    def reconnect_delay_set(self, min_delay=1, max_delay=120):
        self.reconnect = (min_delay, max_delay)

    def connect_async(self, host, port=1883, keepalive=60, **kwargs):
        self.connected_to = (host, port, keepalive)

    def loop_start(self):
        self.looping = True
        asyncio.get_running_loop().call_soon(self._fire_connect)

    def _fire_connect(self):
        if self.on_connect:
            self.on_connect(self, None, None, 0, None)

    def loop_stop(self):
        self.looping = False

    def disconnect(self):
        self.looping = False
        if self.on_disconnect:
            self.on_disconnect(self, None, None, 0, None)

    def subscribe(self, topic, qos=1):
        self.subs.append((topic, qos))
        if not self._delivered:
            self._delivered = True
            for retained_topic, payload in self.retained:
                self.deliver(retained_topic, payload)

    def publish(self, topic, payload=None, qos=0, retain=False, properties=None):
        self._mid += 1
        text = payload.decode() if isinstance(payload, (bytes, bytearray)) else "" if payload is None else str(payload)
        info = _Info(self._mid)
        self.published.append({"topic": topic, "payload": text, "qos": qos, "retain": retain, "mid": info.mid})
        if self.auto_ack and self.on_publish:
            self.on_publish(self, None, info.mid, 0, None)
        return info

    def deliver(self, topic: str, payload: str) -> None:
        message = SimpleNamespace(topic=topic, payload=payload.encode())
        if self.on_message:
            self.on_message(self, None, message)


def _configs(fake: FakeMQTT) -> dict[str, dict]:
    found = {}
    for item in fake.published:
        if item["topic"].endswith("/config") and item["payload"]:
            found[item["topic"]] = json.loads(item["payload"])
    return found


def _payloads(fake: FakeMQTT, topic: str) -> list[str]:
    return [item["payload"] for item in fake.published if item["topic"] == topic]


class HABridgeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bridge: HABridge | None = None

    async def asyncTearDown(self):
        if self.bridge is not None:
            await self.bridge.stop()

    def make(self, **kwargs) -> tuple[HABridge, FakeMQTT, list]:
        root = Path(self.tmp.name)
        login = root / "login"
        login.write_text("hub-user\nsecret-pass\n", encoding="utf-8")
        cache = root / "ha_settings.json"
        fake = FakeMQTT()
        changes: list[tuple[str, dict]] = []

        async def on_change(room, values):
            changes.append((room, dict(values)))

        params = dict(
            host="127.0.0.1", port=1883, login_file=str(login),
            hub_url="http://hub.example/visualizer", on_change=on_change,
            cache_path=str(cache), token_file=str(root / "missing-token.json"),
            client_factory=lambda: fake, restore_timeout=0.15, connect_timeout=2,
            publish_timeout=1, sensor_min_interval=2, ha_url="http://127.0.0.1:9",
        )
        params.update(kwargs)
        self.bridge = HABridge(**params)
        self.fake = fake
        self.changes = changes
        self.cache_path = cache
        return self.bridge, fake, changes

    async def settle(self):
        for _ in range(8):
            await asyncio.sleep(0)

    def ha(self):
        return [values for _room, values in self.changes if values.get("_origin") == "ha"]

    async def test_discovery_payloads(self):
        bridge, fake, changes = self.make()
        with self.assertLogs("portal.ha_bridge", level="INFO") as captured:
            await bridge.start()
        self.assertNotIn("secret-pass", "\n".join(captured.output))
        self.assertTrue(bridge.connected)
        self.assertEqual(fake.user, "hub-user")
        self.assertEqual(fake.will, ("tv_visualizer/hub/availability", "offline", 1, True))
        self.assertEqual(fake.reconnect, (1, 30))
        self.assertEqual(fake.subs, [
            ("tv_visualizer/+/+/state", 1),
            ("tv_visualizer/+/+/set", 1),
            ("homeassistant/status", 1),
        ])
        blob = json.dumps(fake.published)
        self.assertNotIn("secret-pass", blob)
        self.assertNotIn("stat_t", blob)
        self.assertNotIn("cmd_t", blob)
        self.assertNotIn("uniq_id", blob)
        self.assertNotIn("avty_t", blob)
        self.assertNotIn("suggested_area", blob)
        self.assertNotIn("position", blob)

        configs = _configs(fake)
        self.assertEqual(len(configs), 1 + 2 + 15 * len(ROOMS))
        names = [p["name"] for p in presets.public_catalogue()]
        for room, display in ROOMS.items():
            self.assertEqual(bridge.entity_ids(room), {
                "preset": f"select.visualizer_{room}_preset",
                "overlay": f"select.visualizer_{room}_overlay",
                "no_lyrics_icon": f"switch.visualizer_{room}_no_lyrics_icon",
                "colors": [f"light.visualizer_{room}_color_{i}" for i in range(1, 5)],
                "brightness": f"number.visualizer_{room}_brightness",
                "lyric_offset_ms": f"number.visualizer_{room}_lyric_offset",
                "showing": f"switch.visualizer_{room}_showing",
                "source": f"select.visualizer_{room}_source",
            })
            preset = configs[f"homeassistant/select/tv_visualizer_{room}/preset/config"]
            self.assertEqual(preset["name"], "Preset")
            self.assertEqual(preset["default_entity_id"], f"select.visualizer_{room}_preset")
            self.assertEqual(preset["unique_id"], f"tv_visualizer_{room}_preset")
            self.assertEqual(preset["options"], names)
            self.assertEqual(preset["options"][0], AUTO_NAME)
            self.assertEqual(preset["state_topic"], f"tv_visualizer/{room}/preset/state")
            self.assertEqual(preset["command_topic"], f"tv_visualizer/{room}/preset/set")
            self.assertEqual(preset["availability_topic"], "tv_visualizer/hub/availability")
            self.assertEqual(preset["payload_available"], "online")
            self.assertEqual(preset["payload_not_available"], "offline")
            self.assertEqual(preset["device"]["identifiers"], [f"tv_visualizer_{room}"])
            self.assertEqual(preset["device"]["name"], f"{display} Visualizer")
            self.assertEqual(preset["device"]["manufacturer"], "tv-visualizer")
            self.assertEqual(preset["device"]["model"], "TV visualizer room")
            self.assertEqual(preset["device"]["via_device"], "tv_visualizer_hub")
            self.assertNotIn("suggested_area", preset["device"])

            switch = configs[f"homeassistant/switch/tv_visualizer_{room}/showing/config"]
            self.assertIsNone(switch["name"])  # takes the device name
            self.assertEqual(switch["default_entity_id"], f"switch.visualizer_{room}_showing")
            self.assertEqual(switch["icon"], "mdi:television-play")
            self.assertEqual(switch["payload_on"], "ON")
            self.assertEqual(switch["payload_off"], "OFF")

            overlay = configs[f"homeassistant/select/tv_visualizer_{room}/overlay/config"]
            self.assertEqual(overlay["options"], ["Lyrics, bouncing icon when idle", "Lyrics", "Bouncing icon", "None"])
            nl = configs[f"homeassistant/switch/tv_visualizer_{room}/no_lyrics_icon/config"]
            self.assertEqual(nl["default_entity_id"], f"switch.visualizer_{room}_no_lyrics_icon")
            self.assertEqual(nl["command_topic"], f"tv_visualizer/{room}/no_lyrics_icon/set")
            self.assertEqual(overlay["default_entity_id"], f"select.visualizer_{room}_overlay")

            light = configs[f"homeassistant/light/tv_visualizer_{room}/color_1/config"]
            self.assertEqual(light["name"], "Colour 1")
            self.assertEqual(light["schema"], "json")
            self.assertEqual(light["supported_color_modes"], ["rgb"])
            self.assertIs(light["brightness"], True)
            self.assertEqual(light["icon"], "mdi:palette")
            self.assertEqual(light["default_entity_id"], f"light.visualizer_{room}_color_1")
            self.assertEqual(light["unique_id"], f"tv_visualizer_{room}_color_1")

            brightness = configs[f"homeassistant/number/tv_visualizer_{room}/brightness/config"]
            self.assertEqual(brightness["min"], 0)
            self.assertEqual(brightness["max"], 100)
            self.assertEqual(brightness["step"], 5)
            self.assertEqual(brightness["mode"], "slider")
            self.assertEqual(brightness["unit_of_measurement"], "%")
            self.assertEqual(brightness["default_entity_id"], f"number.visualizer_{room}_brightness")

            lyric = configs[f"homeassistant/number/tv_visualizer_{room}/lyric_offset_ms/config"]
            self.assertEqual(lyric["min"], -2000)
            self.assertEqual(lyric["max"], 2000)
            self.assertEqual(lyric["step"], 50)
            self.assertEqual(lyric["mode"], "box")
            self.assertEqual(lyric["unit_of_measurement"], "ms")
            self.assertEqual(lyric["default_entity_id"], f"number.visualizer_{room}_lyric_offset")
            self.assertEqual(lyric["unique_id"], f"tv_visualizer_{room}_lyric_offset_ms")

            status = configs[f"homeassistant/sensor/tv_visualizer_{room}/status/config"]
            self.assertEqual(status["name"], "Status")
            self.assertNotIn("command_topic", status)
            self.assertNotIn("position", status["json_attributes_template"])
            self.assertIn("audio_mode", status["json_attributes_template"])
            self.assertIn("stream", status["json_attributes_template"])

        hub = configs["homeassistant/sensor/tv_visualizer_hub/hub_url/config"]
        self.assertEqual(hub["default_entity_id"], "sensor.tv_visualizer_hub")
        self.assertEqual(hub["unique_id"], "tv_visualizer_hub_url")
        self.assertEqual(hub["device"]["identifiers"], ["tv_visualizer_hub"])
        self.assertEqual(hub["device"]["name"], "TV Visualizer Hub")
        self.assertNotIn("via_device", hub["device"])
        self.assertNotIn("suggested_area", hub["device"])
        self.assertEqual(_payloads(fake, "tv_visualizer/hub/hub_url/state"),
                         [json.dumps({"state": "http://hub.example/visualizer", "url": "http://hub.example/visualizer"},
                                     separators=(",", ":"))])
        self.assertEqual(_payloads(fake, "tv_visualizer/hub/availability")[-1], "online")
        for item in fake.published:
            self.assertEqual(item["qos"], 1)
            self.assertTrue(item["retain"])
        self.assertEqual(len(changes), len(ROOMS))
        self.assertTrue(all(values["_origin"] == "restore" for _room, values in changes))

        fake.published.clear()
        await bridge.stop()
        self.bridge = None
        offline = [item for item in fake.published if item["topic"] == "tv_visualizer/hub/availability"]
        self.assertEqual(offline[-1]["payload"], "offline")
        self.assertEqual(offline[-1]["qos"], 1)
        self.assertTrue(offline[-1]["retain"])

    async def test_restore_retained_over_cache_over_defaults(self):
        bridge, fake, changes = self.make()
        self.cache_path.write_text(json.dumps({
            "version": 1,
            "rooms": {"living_room": {
                "preset": "tidewater", "overlay": "none", "brightness": 0.8,
                "lyric_offset_ms": 100, "showing": True,
                "lights": {
                    "color_1": {"on": True, "r": 255, "g": 0, "b": 0, "brightness": 255},
                    "color_2": {"on": False, "r": 0, "g": 255, "b": 0, "brightness": 200},
                    "color_3": {"on": False, "r": 0, "g": 0, "b": 255, "brightness": 255},
                    "color_4": {"on": False, "r": 10, "g": 20, "b": 30, "brightness": 255},
                },
            }},
        }), encoding="utf-8")
        fake.retained = [
            ("tv_visualizer/living_room/preset/state", PRESET_NAME["rapids"]),
            ("tv_visualizer/living_room/showing/state", "OFF"),
            ("tv_visualizer/patio/brightness/state", "70"),
        ]
        await bridge.start()

        living = bridge.settings("living_room")
        self.assertEqual(living["preset"], "rapids")          # retained beats the cache
        self.assertFalse(living["showing"])                   # retained beats the cache
        self.assertEqual(living["overlay"], "none")           # cache, broker never had it
        self.assertEqual(round(living["brightness"] * 100), 80)
        self.assertEqual(living["lyric_offset_ms"], 100)
        self.assertEqual(living["colors"], ["#ff0000"])

        bedroom = bridge.settings("bedroom")                  # neither retained nor cache
        self.assertEqual(bedroom["preset"], "auto")
        self.assertEqual(bedroom["overlay"], "auto")
        self.assertTrue(bedroom["no_lyrics_icon"])
        self.assertEqual(bedroom["brightness"], 0.5)
        self.assertEqual(bedroom["lyric_offset_ms"], 0)
        self.assertFalse(bedroom["showing"])
        self.assertEqual(bedroom["colors"], [])

        patio = bridge.settings("patio")
        self.assertEqual(round(patio["brightness"] * 100), 70)
        self.assertEqual(patio["preset"], "auto")
        self.assertEqual(patio["overlay"], "auto")

        self.assertEqual(_payloads(fake, "tv_visualizer/living_room/preset/state"), [PRESET_NAME["rapids"]])
        color_2 = json.loads(_payloads(fake, "tv_visualizer/living_room/color_2/state")[0])
        self.assertEqual(color_2["state"], "OFF")
        self.assertEqual(color_2["brightness"], 200)
        self.assertEqual(color_2["color"], {"r": 0, "g": 255, "b": 0})
        bedroom_light = json.loads(_payloads(fake, "tv_visualizer/bedroom/color_1/state")[0])
        self.assertEqual(bedroom_light["state"], "OFF")
        self.assertEqual(bedroom_light["color"], {"r": 255, "g": 106, "b": 0})

        self.assertEqual([room for room, _values in changes], list(ROOMS))
        self.assertTrue(all(values["_origin"] == "restore" for _room, values in changes))
        self.assertFalse(self.ha())
        saved = json.loads(self.cache_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["rooms"]["living_room"]["preset"], "rapids")
        self.assertFalse(saved["rooms"]["living_room"]["showing"])
        self.assertEqual(saved["rooms"]["bedroom"]["preset"], "auto")

    async def test_restore_returns_as_soon_as_every_retained_value_is_in(self):
        bridge, fake, _changes = self.make(restore_timeout=5)
        retained = []
        for room in ROOMS:
            for key in ("showing", "no_lyrics_icon", "preset", "overlay", "source", "color_1", "color_2", "color_3",
                        "color_4", "brightness", "lyric_offset_ms"):
                if key in ("showing", "no_lyrics_icon"):
                    payload = "OFF"
                elif key == "preset":
                    payload = AUTO_NAME
                elif key == "source":
                    payload = "Auto"
                elif key == "overlay":
                    payload = "Lyrics"
                elif key.startswith("color_"):
                    payload = json.dumps({"state": "OFF", "brightness": 255, "color": {"r": 1, "g": 2, "b": 3}})
                elif key == "brightness":
                    payload = "50"
                else:
                    payload = "0"
                retained.append((f"tv_visualizer/{room}/{key}/state", payload))
        retained.append(("tv_visualizer/patio/lyric_offset_ms/state", "200"))
        # The patio lyric line above is a second copy; the loop already added "0".
        # Deliver 200 last so it wins. Drop the earlier patio lyric.
        retained = [item for item in retained
                    if item[0] != "tv_visualizer/patio/lyric_offset_ms/state"]
        retained.append(("tv_visualizer/patio/lyric_offset_ms/state", "200"))
        fake.retained = retained
        started = time.monotonic()
        await bridge.start()
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(bridge.settings("patio")["lyric_offset_ms"], 200)

    async def test_ha_command_updates_listener(self):
        bridge, fake, _changes = self.make(restore_timeout=0.05)
        await bridge.start()
        fake.deliver("tv_visualizer/living_room/preset/set", PRESET_NAME["tidewater"])
        await self.settle()
        fake.deliver("tv_visualizer/living_room/overlay/set", "Bouncing icon")
        await self.settle()
        fake.deliver("tv_visualizer/living_room/showing/set", "ON")
        await self.settle()
        fake.deliver("tv_visualizer/living_room/brightness/set", "85")
        await self.settle()
        fake.deliver("tv_visualizer/living_room/lyric_offset_ms/set", "150")
        await self.settle()

        self.assertEqual(self.ha(), [
            {"preset": "tidewater", "_origin": "ha"},
            {"overlay": "icon", "_origin": "ha"},
            {"showing": True, "_origin": "ha"},
            {"brightness": 85 / 100, "_origin": "ha"},
            {"lyric_offset_ms": 150, "_origin": "ha"},
        ])
        settings = bridge.settings("living_room")
        self.assertEqual(settings["preset"], "tidewater")
        self.assertEqual(settings["overlay"], "icon")
        self.assertTrue(settings["showing"])
        self.assertEqual(settings["brightness"], 85 / 100)
        self.assertEqual(settings["lyric_offset_ms"], 150)
        self.assertEqual(_payloads(fake, "tv_visualizer/living_room/preset/state")[-1], PRESET_NAME["tidewater"])
        self.assertEqual(_payloads(fake, "tv_visualizer/living_room/overlay/state")[-1], "Bouncing icon")
        self.assertEqual(_payloads(fake, "tv_visualizer/living_room/showing/state")[-1], "ON")

    async def test_colour_lights_on_off_and_brightness(self):
        bridge, fake, _changes = self.make(restore_timeout=0.05)
        await bridge.start()

        def send(payload):
            fake.deliver("tv_visualizer/bedroom/color_1/set", payload)

        send(json.dumps({"state": "ON", "brightness": 128, "color": {"r": 255, "g": 128, "b": 0}}))
        await self.settle()
        fake.deliver("tv_visualizer/bedroom/color_3/set",
                     json.dumps({"state": "ON", "brightness": 255, "color": {"r": 0, "g": 0, "b": 255}}))
        await self.settle()
        self.assertEqual(bridge.settings("bedroom")["colors"], ["#804000", "#0000ff"])

        send(json.dumps({"state": "OFF"}))
        await self.settle()
        self.assertEqual(bridge.settings("bedroom")["colors"], ["#0000ff"])
        kept = json.loads(_payloads(fake, "tv_visualizer/bedroom/color_1/state")[-1])
        self.assertEqual(kept["state"], "OFF")
        self.assertEqual(kept["brightness"], 128)
        self.assertEqual(kept["color"], {"r": 255, "g": 128, "b": 0})
        self.assertEqual(kept["color_mode"], "rgb")

        send(json.dumps({"state": "ON"}))
        await self.settle()
        self.assertEqual(bridge.settings("bedroom")["colors"], ["#804000", "#0000ff"])

        before = len(self.changes)
        ok = await bridge.write("bedroom", {"colors": ["#804000", "#0000ff"]})
        self.assertTrue(ok)
        self.assertEqual(len(self.changes), before)           # echo must not flatten or notify
        still = json.loads(_payloads(fake, "tv_visualizer/bedroom/color_1/state")[-1])
        self.assertEqual(still["brightness"], 128)
        self.assertEqual(still["color"]["r"], 255)

        ok = await bridge.write("bedroom", {"colors": ["#00ff00"]})
        self.assertTrue(ok)
        self.assertEqual(len(self.changes), before)
        self.assertEqual(bridge.settings("bedroom")["colors"], ["#00ff00"])
        green = json.loads(_payloads(fake, "tv_visualizer/bedroom/color_1/state")[-1])
        self.assertEqual(green["state"], "ON")
        self.assertEqual(green["color"], {"r": 0, "g": 255, "b": 0})
        self.assertEqual(green["brightness"], 255)
        off = json.loads(_payloads(fake, "tv_visualizer/bedroom/color_3/state")[-1])
        self.assertEqual(off["state"], "OFF")

    async def test_unknown_preset_is_ignored(self):
        bridge, fake, _changes = self.make(restore_timeout=0.05)
        await bridge.start()
        before = len(self.changes)
        current = _payloads(fake, "tv_visualizer/living_room/preset/state")[-1]
        fake.deliver("tv_visualizer/living_room/preset/set", "Not a preset")
        await self.settle()
        self.assertEqual(len(self.changes), before)
        self.assertEqual(bridge.settings("living_room")["preset"], "auto")
        self.assertEqual(_payloads(fake, "tv_visualizer/living_room/preset/state")[-1], current)
        self.assertEqual(current, AUTO_NAME)

    async def test_write_publishes_without_listener(self):
        bridge, fake, _changes = self.make(restore_timeout=0.05)
        await bridge.start()
        before = list(self.changes)
        ok = await bridge.write("living_room", {
            "preset": "glasswork", "showing": True, "brightness": 0.83, "lyric_offset_ms": 75,
        })
        self.assertTrue(ok)
        self.assertEqual(self.changes, before)
        settings = bridge.settings("living_room")
        self.assertEqual(settings["preset"], "glasswork")
        self.assertTrue(settings["showing"])
        self.assertEqual(round(settings["brightness"] * 100), 85)
        self.assertEqual(settings["lyric_offset_ms"], 100)
        self.assertEqual(_payloads(fake, "tv_visualizer/living_room/preset/state")[-1], PRESET_NAME["glasswork"])
        self.assertEqual(_payloads(fake, "tv_visualizer/living_room/showing/state")[-1], "ON")
        self.assertEqual(_payloads(fake, "tv_visualizer/living_room/brightness/state")[-1], "85")
        self.assertEqual(_payloads(fake, "tv_visualizer/living_room/lyric_offset_ms/state")[-1], "100")
        sent = [item for item in fake.published if item["topic"].endswith("/preset/state")][-1]
        self.assertEqual(sent["qos"], 1)
        self.assertTrue(sent["retain"])

        fake.auto_ack = False
        bridge._publish_timeout = 0.1
        try:
            self.assertFalse(await bridge.write("living_room", {"overlay": "none"}))
        finally:
            fake.auto_ack = True
        self.assertEqual(self.changes, before)
        self.assertEqual(bridge.settings("living_room")["overlay"], "none")

    async def test_ha_birth_republishes(self):
        bridge, fake, changes = self.make(restore_timeout=0.05)
        await bridge.start()
        fake.published.clear()
        before = len(changes)
        fake.deliver("homeassistant/status", "online")
        await self.settle()
        topics = {item["topic"] for item in fake.published}
        self.assertNotIn("homeassistant/select/tv_visualizer_living_room/preset/config", topics)
        self.assertNotIn("tv_visualizer/living_room/preset/state", topics)
        self.assertIn("tv_visualizer/hub/availability", topics)
        self.assertEqual(_payloads(fake, "tv_visualizer/hub/availability")[-1], "online")
        self.assertEqual(len(changes), before)

    async def test_sensor_rate_limit(self):
        bridge, fake, _changes = self.make(restore_timeout=0.05, sensor_min_interval=0.2)
        await bridge.start()
        fake.published.clear()
        bridge.publish_status("living_room", {
            "status": "playing", "audio_mode": "real", "source": "music_assistant", "viewers": 2,
            "width": 1920, "height": 1080, "codec": "h264", "fps": 30,
            "track": {"artist": "Ada", "title": "Bridge"},
            "preset_name": "Slow dark liquid with rounded flowing words",
            "position": 3.5, "lyrics": "nope",
            "stats": {"decoder": "omx", "shown": 10, "dropped_late": 1, "late_ms_p50": 4, "rtt_us": 100},
        })
        await self.settle()
        status = [json.loads(p) for p in _payloads(fake, "tv_visualizer/living_room/status/state")]
        self.assertEqual(len(status), 1)
        self.assertEqual(status[0]["state"], "playing")
        self.assertEqual(status[0]["audio_mode"], "real")
        self.assertEqual(status[0]["source"], "music_assistant")
        self.assertEqual(status[0]["viewers"], 2)
        self.assertEqual(status[0]["stream"], "1920x1080 h264 30fps")
        self.assertEqual(status[0]["tv"], "omx")
        self.assertNotIn("shown", status[0]["tv"])
        self.assertNotIn("dropped", status[0]["tv"])
        self.assertNotIn("position", status[0])
        self.assertNotIn("lyrics", status[0])
        self.assertNotIn("late_ms_p50", json.dumps(status[0]))
        self.assertEqual(_payloads(fake, "tv_visualizer/living_room/track/state"), ["Ada - Bridge"])
        self.assertEqual(_payloads(fake, "tv_visualizer/living_room/current_preset/state"),
                         ["Slow dark liquid with rounded flowing words"])
        audio = json.loads(_payloads(fake, "tv_visualizer/living_room/audio_mode/state")[0])
        self.assertEqual(audio, {"state": "Real audio", "mode": "real"})

        bridge.publish_status("living_room", {"status": "paused", "position": 9})
        await self.settle()
        self.assertEqual(len(_payloads(fake, "tv_visualizer/living_room/status/state")), 1)
        await asyncio.sleep(0.35)
        await self.settle()
        paused = [json.loads(p) for p in _payloads(fake, "tv_visualizer/living_room/status/state")]
        self.assertEqual([item["state"] for item in paused], ["playing", "paused"])
        self.assertNotIn("position", paused[-1])

        bridge.publish_status("living_room", {"status": "paused", "position": 12, "lyrics": "still-no"})
        await self.settle()
        await asyncio.sleep(0.35)
        self.assertEqual(len(_payloads(fake, "tv_visualizer/living_room/status/state")), 2)

        bridge.publish_status("bedroom", {"track": {"artist": "", "title": ""}, "audio_mode": "demo"})
        await self.settle()
        self.assertEqual(_payloads(fake, "tv_visualizer/bedroom/track/state"), ["Nothing playing"])
        demo = json.loads(_payloads(fake, "tv_visualizer/bedroom/audio_mode/state")[0])
        self.assertEqual(demo["state"], "Demo")
        self.assertEqual(demo["mode"], "demo")

    async def test_restored_showing_does_not_fire_launcher(self):
        seen: list[dict] = []

        async def handler(request):
            seen.append(await request.json())
            return web.json_response({"ok": True})

        app = web.Application()
        app.router.add_post("/api/events/tv_visualizer_command", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            bridge, fake, changes = self.make(
                restore_timeout=0.05, ha_url=f"http://127.0.0.1:{port}",
                token_file=str(Path(self.tmp.name) / "secrets.json"),
            )
            Path(self.tmp.name, "secrets.json").write_text(
                json.dumps({"homeAssistant": {"token": "tok-test-not-real"}}), encoding="utf-8")
            self.cache_path.write_text(json.dumps({
                "version": 1,
                "rooms": {"bedroom": {"showing": True, "preset": "auto", "overlay": "lyrics",
                                      "brightness": 0.5, "lyric_offset_ms": 0}},
            }), encoding="utf-8")
            await bridge.start()
            self.assertTrue(bridge.settings("bedroom")["showing"])
            self.assertEqual(seen, [])
            restore = [values for room, values in changes if room == "bedroom" and values["_origin"] == "restore"]
            self.assertEqual(len(restore), 1)
        finally:
            await runner.cleanup()

    async def test_fire_launcher_posts_event(self):
        seen: list[dict] = []

        async def handler(request):
            seen.append({
                "auth": request.headers.get("Authorization"),
                "ua": request.headers.get("User-Agent"),
                "body": await request.json(),
            })
            return web.json_response({"message": "Event tv_visualizer_command fired."})

        app = web.Application()
        app.router.add_post("/api/events/tv_visualizer_command", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        token_path = Path(self.tmp.name) / "secrets.json"
        try:
            bridge, _fake, _changes = self.make(
                restore_timeout=0.05, ha_url=f"http://127.0.0.1:{port}", token_file=str(token_path),
            )
            await bridge.start()
            self.assertFalse(await bridge.fire_launcher("bedroom", "open"))
            self.assertEqual(seen, [])
            self.assertFalse(await bridge.fire_launcher("bedroom", "explode"))
            token_path.write_text(json.dumps({"homeAssistant": {"token": "tok-test-not-real"}}), encoding="utf-8")
            self.assertTrue(await bridge.fire_launcher("bedroom", "open"))
            self.assertTrue(await bridge.fire_launcher("living_room", "close"))
            self.assertEqual(seen, [
                {"auth": "Bearer tok-test-not-real", "ua": USER_AGENT,
                 "body": {"room": "bedroom", "command": "visualizer", "action": "open",
                          "hub": "http://hub.example/visualizer"}},
                {"auth": "Bearer tok-test-not-real", "ua": USER_AGENT,
                 "body": {"room": "living_room", "command": "visualizer", "action": "close",
                          "hub": "http://hub.example/visualizer"}},
            ])
        finally:
            await runner.cleanup()
        self.assertFalse(await bridge.fire_launcher("bedroom", "open"))

    async def test_catalogue_republish(self):
        bridge, fake, _changes = self.make(restore_timeout=0.05)
        await bridge.start()
        fake.published.clear()
        bridge.set_catalogue([
            {"id": "auto", "name": "Auto"},
            {"id": "only", "name": "Only One"},
        ])
        await self.settle()
        options = []
        for item in fake.published:
            if item["topic"].endswith("/preset/config") and item["payload"]:
                options.append(json.loads(item["payload"])["options"])
        self.assertEqual(options, [["Auto", "Only One"]] * len(ROOMS))

    async def test_source_options_republish_only_when_they_change(self):
        bridge, fake, changes = self.make(restore_timeout=0.05)
        await bridge.start()
        fake.published.clear()
        options = [{"id": "auto", "name": "Auto"}, {"id": "up1", "name": "Bedroom Speaker"}]
        self.assertTrue(bridge.set_sources("bedroom", options))
        await self.settle()
        configs = _configs(fake)
        topic = "homeassistant/select/tv_visualizer_bedroom/source/config"
        self.assertEqual(configs[topic]["options"], ["Auto", "Bedroom Speaker"])
        self.assertEqual(configs[topic]["default_entity_id"], "select.visualizer_bedroom_source")
        fake.deliver("tv_visualizer/bedroom/source/set", "Bedroom Speaker")
        await self.settle()
        self.assertEqual(bridge.settings("bedroom")["source"], "up1")
        self.assertIn({"source": "up1", "_origin": "ha"}, self.ha())
        fake.published.clear()
        self.assertFalse(bridge.set_sources("bedroom", options))
        await self.settle()
        self.assertEqual(fake.published, [])

    async def test_open_all_button(self):
        seen = []

        async def on_all(action):
            seen.append(action)

        bridge, fake, _changes = self.make(restore_timeout=0.05, on_all=on_all)
        await bridge.start()
        configs = _configs(fake)
        opened = configs["homeassistant/button/tv_visualizer_hub/open_all/config"]
        closed = configs["homeassistant/button/tv_visualizer_hub/close_all/config"]
        self.assertEqual(opened["default_entity_id"], "button.tv_visualizer_open_all")
        self.assertEqual(closed["default_entity_id"], "button.tv_visualizer_close_all")
        self.assertEqual(opened["device"]["identifiers"], ["tv_visualizer_hub"])
        fake.deliver("tv_visualizer/hub/open_all/set", "PRESS")
        await self.settle()
        fake.deliver("tv_visualizer/hub/close_all/set", "PRESS")
        await self.settle()
        self.assertEqual(seen, ["open", "close"])


class BridgeMathTest(unittest.TestCase):
    def test_colour_scale_rounds_half_up(self):
        self.assertEqual(bridge_mod._with_brightness(255, 128, 0, 128), "#804000")
        self.assertEqual(bridge_mod._with_brightness(255, 0, 0, 255), "#ff0000")
        self.assertEqual(bridge_mod._with_brightness(10, 0, 0, 0), "#000000")
