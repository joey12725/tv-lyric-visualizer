"""The "auto" overlay: lyrics while a song with lyrics plays, the icon when nothing plays,
and the no-lyrics toggle. Exercises Stage._auto_overlay without a GL context."""
import unittest

from vizengine import presets
from vizengine.stage import stage as stage_mod
from vizengine.stage.planner import Plan
from vizengine.stage.stage import AUTO_IDLE_AFTER, Stage


def bare_stage(overlay="auto", shown="off", no_lyrics_icon=True):
    st = Stage.__new__(Stage)
    st.overlay = overlay
    st.shown = shown
    st.no_lyrics_icon = no_lyrics_icon
    st._still_since = None
    st.wall = 0.0
    st.last_t = None
    st.score = None
    st.plan = Plan()
    st.done = set()
    st.insts = []
    st.released = 0

    class _G:
        g = 0.0
    st.idle = {"g": _G()}
    return st


def run(st, seconds, playing, step=0.1, here=True):
    t = 0.0
    while t < seconds - 1e-9:
        st.wall += step
        st._auto_overlay(playing, here)
        t += step


LYRICS = {"lines": [{"t": 1.0, "words": [{"w": "hi", "t": 1.0}]}]}
NO_LYRICS = {"lines": []}


class AutoOverlayTest(unittest.TestCase):
    def test_nothing_playing_shows_the_icon_after_a_moment(self):
        st = bare_stage()
        run(st, AUTO_IDLE_AFTER - 0.3, playing=False)
        self.assertEqual(st.mode, "off")          # a short stop changes nothing
        run(st, 0.5, playing=False)
        self.assertEqual(st.mode, "icons")

    def test_playing_a_song_with_lyrics_shows_lyrics(self):
        st = bare_stage(shown="icons")
        st.score = LYRICS
        run(st, 0.2, playing=True)
        self.assertEqual(st.mode, "lyrics")
        self.assertTrue(st.lyrics_enabled)

    def test_pause_goes_back_to_the_icon(self):
        st = bare_stage(shown="lyrics")
        st.score = LYRICS
        run(st, 1.0, playing=False)
        self.assertEqual(st.mode, "lyrics")       # within the grace period
        run(st, AUTO_IDLE_AFTER, playing=False)
        self.assertEqual(st.mode, "icons")
        run(st, 0.2, playing=True)
        self.assertEqual(st.mode, "lyrics")

    def test_song_without_lyrics_follows_the_toggle(self):
        st = bare_stage(shown="lyrics")
        st.score = NO_LYRICS
        run(st, 0.2, playing=True)
        self.assertEqual(st.mode, "icons")
        st.no_lyrics_icon = False
        run(st, 0.2, playing=True)
        self.assertEqual(st.mode, "off")

    def test_unknown_score_between_songs_holds_what_is_up(self):
        st = bare_stage(shown="icons")
        st.score = None
        run(st, 1.0, playing=True)
        self.assertEqual(st.mode, "icons")
        st.shown = "lyrics"
        run(st, 1.0, playing=True)
        self.assertEqual(st.mode, "lyrics")

    def test_music_in_another_room_shows_the_icon(self):
        st = bare_stage(shown="lyrics")
        st.score = LYRICS
        run(st, AUTO_IDLE_AFTER + 0.5, playing=True, here=False)
        self.assertEqual(st.mode, "icons")
        run(st, 0.2, playing=True, here=True)     # the room's own speaker starts
        self.assertEqual(st.mode, "lyrics")

    def test_other_overlays_are_left_alone(self):
        st = bare_stage(overlay="lyrics", shown="off")
        run(st, AUTO_IDLE_AFTER + 1, playing=False)
        self.assertEqual(st.mode, "lyrics")


class AutoSettingsTest(unittest.TestCase):
    def test_default_is_auto_with_the_icon_for_songs_without_lyrics(self):
        s = presets.normalize({})
        self.assertEqual(s["overlay"], "auto")
        self.assertTrue(s["no_lyrics_icon"])

    def test_toggle_round_trips_and_ignores_junk(self):
        s = presets.normalize({"no_lyrics_icon": False})
        self.assertFalse(s["no_lyrics_icon"])
        self.assertFalse(presets.normalize({"no_lyrics_icon": "yes"}, s)["no_lyrics_icon"])
        self.assertTrue(presets.normalize({"no_lyrics_icon": True}, s)["no_lyrics_icon"])

    def test_effective_overlay_for_a_preset_without_icons(self):
        self.assertEqual(presets.effective_overlay({"preset": presets.PRESETS[0]["id"], "overlay": "auto"}), "auto")
        fake = dict(presets.PRESETS[0], id="_test-lyrics-only", overlays=["lyrics", "none"])
        presets.PRESETS_BY_ID[fake["id"]] = fake
        try:
            self.assertEqual(presets.effective_overlay({"preset": fake["id"], "overlay": "auto"}), "lyrics")
        finally:
            del presets.PRESETS_BY_ID[fake["id"]]

    def test_stage_overlays_include_auto(self):
        self.assertIn("auto", stage_mod.OVERLAYS)


if __name__ == "__main__":
    unittest.main()
