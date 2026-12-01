"""The page's settings message: stored, forwarded, and translated until the engine echoes it.

No server and no network. Nothing here contains a token or lyric text.
"""

import asyncio
import json
import unittest

from portal.app import DEFAULT_CONFIG, Portal


def make_portal():
    cfg = dict(DEFAULT_CONFIG, ma_token_file="/nonexistent/ma_token")
    portal = Portal(cfg, "fake")
    sent: list = []
    portal.engine.send = lambda msg: sent.append(msg) or True
    return portal, sent


class SettingsPassthroughTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_settings_message_is_normalised_forwarded_and_translated_until_the_engine_echoes(self):
        portal, sent = make_portal()
        portal.handle_command({
            "type": "settings", "preset": "glasswork", "overlay": "icon",
            "colors": ["#FF00AA", "nope", "#abc"], "brightness": 2,
        })
        stored = portal.control["settings"]
        self.assertEqual(stored["preset"], "glasswork")
        self.assertEqual(stored["overlay"], "icon")
        self.assertEqual(stored["colors"], ["#ff00aa", "#aabbcc"])
        self.assertEqual(stored["brightness"], 1.0)
        self.assertEqual(portal.control["look"], "glasswork")
        self.assertEqual(portal.control["overlay"]["mode"], "icons")
        self.assertFalse(portal.control["lyrics"])
        self.assertEqual(sent[0]["type"], "settings")
        self.assertEqual(sent[0]["overlay"], "icon")
        self.assertEqual(sent[0]["brightness"], 1.0)
        self.assertIn({"type": "look", "id": "glasswork"}, sent)
        self.assertTrue(any(m["type"] == "overlay" and m["mode"] == "icons" for m in sent))
        self.assertTrue(any(m["type"] == "palette" and m["colors"] == ["#ff00aa", "#aabbcc"] for m in sent))
        self.assertTrue(any(m["type"] == "lyrics" and m["enabled"] is False for m in sent))

    async def test_partial_settings_keep_the_other_fields(self):
        portal, sent = make_portal()
        portal.handle_command({"type": "settings", "preset": "drift", "overlay": "none", "brightness": 0.25})
        sent.clear()
        portal.handle_command({"type": "settings", "brightness": 0.8})
        stored = portal.control["settings"]
        self.assertEqual((stored["preset"], stored["overlay"], stored["brightness"]), ("drift", "none", 0.8))
        self.assertEqual(sent[0]["preset"], "drift")
        self.assertEqual(sent[0]["overlay"], "none")

    async def test_an_echo_stops_the_translation(self):
        portal, sent = make_portal()
        portal._engine_status({
            "type": "settings", "preset": "rapids", "overlay": "none",
            "colors": [], "brightness": 0.5, "look": "rapids",
        })
        self.assertTrue(portal._engine_echoes_settings)
        self.assertEqual(portal.control["settings"]["preset"], "rapids")
        self.assertEqual(portal.control["overlay"]["mode"], "off")
        self.assertEqual(portal.control["look"], "rapids")
        sent.clear()
        portal.handle_command({"type": "settings", "preset": "marquee", "overlay": "lyrics"})
        self.assertEqual([m["type"] for m in sent], ["settings"])
        self.assertEqual(sent[0]["preset"], "marquee")
        self.assertEqual(sent[0]["overlay"], "lyrics")

    async def test_old_page_messages_still_work(self):
        portal, sent = make_portal()
        portal.looks = [{"id": "low-lamp", "name": "Low Lamp", "description": "", "lyrics": True}]
        portal.handle_command({"type": "set_look", "id": "low-lamp"})
        self.assertEqual(portal.control["look"], "low-lamp")
        self.assertEqual(portal.control["settings"]["preset"], "low-lamp")
        self.assertTrue(any(m["type"] == "look" and m["id"] == "low-lamp" for m in sent))
        self.assertFalse(any(m["type"] == "settings" for m in sent))
        portal.handle_command({"type": "set_overlay", "mode": "icons", "count": 2})
        self.assertEqual(portal.control["overlay"]["mode"], "icons")
        self.assertEqual(portal.control["overlay"]["count"], 2)
        self.assertEqual(portal.control["settings"]["overlay"], "icon")
        portal.handle_command({"type": "set_palette", "name": "custom",
                               "colors": ["#112233", "#abcdef"], "amount": 0.4})
        self.assertEqual(portal.control["palette"]["colors"], ["#112233", "#abcdef"])
        self.assertEqual(portal.control["settings"]["colors"], ["#112233", "#abcdef"])

    async def test_restart_resends_settings_with_the_rest(self):
        portal, sent = make_portal()
        portal.control["look"] = "portal"
        portal.control["settings"] = {
            "preset": "portal", "overlay": "icon", "colors": ["#010203"], "brightness": 0.2,
        }
        portal._engine_echoes_settings = True
        portal._engine_started()
        self.assertFalse(portal._engine_echoes_settings)
        kinds = [m["type"] for m in sent]
        for kind in ("source", "look", "dials", "palette", "offset", "lyrics", "overlay", "calm", "settings"):
            self.assertIn(kind, kinds)
        settings = [m for m in sent if m["type"] == "settings"][-1]
        self.assertEqual(settings["preset"], "portal")
        self.assertEqual(settings["overlay"], "icon")
        self.assertEqual(settings["colors"], ["#010203"])
        self.assertEqual(settings["brightness"], 0.2)
        self.assertLess(kinds.index("overlay"), kinds.index("settings"))

    async def test_presets_are_relayed_and_looks_fill_in_when_they_are_missing(self):
        portal, _sent = make_portal()
        seen = []
        portal.broadcast = lambda msg: seen.append(msg)
        portal.state_changed = lambda: None
        portal._engine_status({"type": "hello", "width": 10})
        self.assertEqual(portal.presets, [])
        looks = [
            {"id": "tidewater", "name": "Slow dark liquid with rounded flowing words",
             "description": "Dark liquid.", "lyrics": True},
            {"id": "drift", "name": "Calm slow dark jewel colours", "description": "Calm.", "lyrics": False},
        ]
        portal._engine_status({"type": "looks", "looks": looks})
        snap = portal.snapshot()
        self.assertEqual([p["id"] for p in snap["presets"]], ["tidewater", "drift"])
        self.assertIn("lyrics", snap["presets"][0]["overlays"])
        self.assertEqual(snap["presets"][0]["name"], "Slow dark liquid with rounded flowing words")
        catalogue = [
            {"id": "auto", "name": "Auto (picks a preset for each song)", "description": "Chooses.",
             "universal": False, "flash": "medium", "overlays": ["lyrics", "icon", "none"], "geometric": False},
            {"id": "tidewater", "name": "Slow dark liquid with rounded flowing words", "description": "Dark.",
             "universal": True, "flash": "low", "overlays": ["lyrics", "icon", "none"], "geometric": False},
        ]
        portal._engine_status({"type": "looks", "looks": looks, "presets": catalogue})
        self.assertEqual(portal.presets, catalogue)
        self.assertEqual(portal.snapshot()["presets"], catalogue)
        self.assertTrue(any(m.get("type") == "presets" and m.get("presets") == catalogue for m in seen))
        portal._engine_status({"type": "hello", "presets": catalogue[:1]})
        self.assertEqual(portal.presets, catalogue[:1])

    async def test_a_settings_change_is_broadcast_to_every_page(self):
        portal, _sent = make_portal()

        class WS:
            def __init__(self):
                self.sent = []
                self.closed = False

            async def send_str(self, text):
                self.sent.append(json.loads(text))

        pages = [WS(), WS()]
        portal.ws_clients.update(pages)
        portal.handle_command({"type": "settings", "preset": "marquee", "colors": []})
        await asyncio.sleep(0)
        for page in pages:
            msg = [m for m in page.sent if m["type"] == "settings"][-1]
            self.assertEqual(msg["preset"], "marquee")
            self.assertEqual(msg["colors"], [])
            self.assertEqual(msg["look"], "marquee")

    async def test_a_preset_the_engine_listed_is_kept_even_if_this_copy_does_not_know_it(self):
        portal, sent = make_portal()
        portal.presets = [{"id": "wire-grid", "name": "Clean wire grid", "overlays": ["lyrics", "icon", "none"]}]
        portal.handle_command({"type": "settings", "preset": "wire-grid", "overlay": "none"})
        self.assertEqual(portal.control["settings"]["preset"], "wire-grid")
        self.assertEqual(portal.control["overlay"]["mode"], "off")
        self.assertEqual(sent[0]["preset"], "wire-grid")

    async def test_garbage_settings_do_not_wipe_the_preset_or_the_brightness(self):
        portal, _sent = make_portal()
        portal.handle_command({"type": "settings", "preset": "marquee", "brightness": 0.3})
        portal.handle_command({
            "type": "settings", "preset": "../x", "overlay": "nope",
            "colors": "not-a-color", "brightness": "lots",
        })
        stored = portal.control["settings"]
        self.assertEqual(stored["preset"], "marquee")
        self.assertEqual(stored["overlay"], "auto")          # the default, untouched by "nope"
        self.assertEqual(stored["brightness"], 0.3)
        self.assertEqual(stored["colors"], [])


if __name__ == "__main__":
    unittest.main()
