"""The portal's side of the bouncing-icon options: defaults, validation, the corner test."""
from __future__ import annotations

import unittest

from portal import app as app_mod


class _Engine:
    def __init__(self):
        self.sent = []

    def send(self, msg):
        self.sent.append(msg)


def _portal():
    p = app_mod.Portal.__new__(app_mod.Portal)
    p.control = {"lyrics": True, "overlay": {"mode": "lyrics", "icon": None, "count": 1, "distort": 0.35,
                                             "corner": "flood", "color": "random"}}
    p.engine = _Engine()
    p.icons = []
    p.state_changed = lambda: None
    return p


class IconOptionsTest(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(app_mod.ICON_CORNER_EFFECTS[0], "flood")
        self.assertEqual(app_mod.ICON_COLOR_MODES[0], "random")
        from vizengine.stage import icons
        self.assertEqual(app_mod.ICON_CORNER_EFFECTS, icons.CORNER_EFFECTS)
        self.assertEqual(app_mod.ICON_COLOR_MODES, icons.COLOR_MODES)

    def test_the_engines_default_icon_becomes_the_choice(self):
        p = _portal()
        cat = [{"id": "badge", "name": "TV badge", "builtin": True}, {"id": "mylogo", "name": "mylogo", "builtin": False}]
        p._engine_status({"type": "icons", "icons": cat, "default": "mylogo"})
        self.assertEqual(p.control["overlay"]["icon"], "mylogo")
        p.control["overlay"]["icon"] = "badge"                      # a choice is kept
        p._engine_status({"type": "icons", "icons": cat, "default": "mylogo"})
        self.assertEqual(p.control["overlay"]["icon"], "badge")
        p.control["overlay"]["icon"] = "gone"                       # a file that was removed is not
        p._engine_status({"type": "icons", "icons": cat[:1], "default": "badge"})
        self.assertEqual(p.control["overlay"]["icon"], "badge")

    def test_options_are_validated_and_sent(self):
        p = _portal()
        p.handle_command({"type": "icon_test", "what": "corner"})      # not in icon mode: nothing happens
        self.assertEqual(p.engine.sent, [])
        p.handle_command({"type": "set_overlay", "mode": "icons", "corner": "shockwave", "color": "room"})
        self.assertEqual((p.control["overlay"]["corner"], p.control["overlay"]["color"]), ("shockwave", "room"))
        self.assertEqual(p.engine.sent[-1]["corner"], "shockwave")
        self.assertEqual(p.engine.sent[-1]["color"], "room")
        p.handle_command({"type": "set_overlay", "corner": "explode", "color": ["x"]})
        self.assertEqual((p.control["overlay"]["corner"], p.control["overlay"]["color"]), ("shockwave", "room"))
        p.handle_command({"type": "icon_test"})
        self.assertEqual(p.engine.sent[-1], {"type": "icon_test", "what": "corner"})


if __name__ == "__main__":
    unittest.main()
