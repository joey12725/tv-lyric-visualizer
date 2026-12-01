"""Catalogue invariants and the settings model. No picture is drawn here."""

import json
import unittest
from pathlib import Path

from vizengine import looks, presets
from vizengine.tests import HAVE_PACK, NEEDS_BUILD

_ROOT = Path(__file__).resolve().parents[2]
_PACK = _ROOT / "third_party" / "presets" / "cream-of-the-crop"
_MILK = _ROOT / "vizengine" / "data" / "milk"
_POOLS = _ROOT / "vizengine" / "data" / "pools.json"


class CatalogueTest(unittest.TestCase):
    def test_ids_are_unique_and_not_auto(self):
        ids = [p["id"] for p in presets.PRESETS]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertNotIn(presets.AUTO, ids)
        self.assertEqual(list(presets.PRESETS_BY_ID), ids)

    def test_every_preset_points_at_a_real_look(self):
        for p in presets.PRESETS:
            self.assertIn(p["look"], looks.LOOKS_BY_ID, p["id"])

    def test_flash_and_limiter_levels_are_known(self):
        for p in presets.PRESETS:
            self.assertIn(p["flash"], presets.FLASH_LEVELS, p["id"])
            self.assertIn(p["limiter"], presets.LIMITER_LEVELS, p["id"])
            self.assertIsInstance(p["palette"], dict)
            self.assertGreaterEqual(p["palette"]["strength"], 0.0)
            self.assertLessEqual(p["palette"]["strength"], 1.0)
            self.assertGreaterEqual(p["palette"]["hue_keep"], 0.0)
            self.assertLessEqual(p["palette"]["hue_keep"], 1.0)

    def test_overlays_are_a_subset(self):
        for p in presets.PRESETS:
            self.assertTrue(p["overlays"], p["id"])
            self.assertTrue(set(p["overlays"]) <= set(presets.OVERLAYS), p["id"])

    def test_five_universal_when_the_catalogue_is_full(self):
        # the four line-art universals, plus one flowy one (bokeh) that held up in the
        # full matrix (8 palettes x 3 overlays, out/looks/universal_bokeh.jpg)
        n = sum(1 for p in presets.PRESETS if p.get("universal"))
        if n < 4:
            self.skipTest("catalogue still being filled (%d universal)" % n)
        self.assertEqual(n, 5)

    def test_public_catalogue_hides_engine_fields(self):
        cat = presets.public_catalogue()
        self.assertEqual(cat[0]["id"], presets.AUTO)
        self.assertEqual([e["id"] for e in cat[1:]], [p["id"] for p in presets.PRESETS])
        for e in cat:
            self.assertFalse({"look", "palette", "limiter"} & set(e))
            self.assertIn("name", e)
            self.assertIn("overlays", e)

    def test_preset_for_look_maps_back(self):
        for p in presets.PRESETS:
            self.assertEqual(presets.preset_for_look(p["look"])["id"], p["id"])
        self.assertEqual(presets.preset_for_look("no-such-look")["id"], presets.DEFAULT_PRESET)

    def test_names_are_unique_literal_and_short(self):
        names = [p["name"] for p in presets.PRESETS]
        self.assertEqual(len(names), len(set(names)))
        for p in presets.PRESETS:
            self.assertLessEqual(len(p["name"]), 70, p["id"])
            self.assertGreaterEqual(len(p["name"].split()), 4, p["id"])
            self.assertTrue(p["description"].strip(), p["id"])

    def test_every_overlay_and_exactly_four_universal(self):
        universals = [p["id"] for p in presets.PRESETS if p.get("universal")]
        self.assertEqual(universals, ["grid-floor", "wire-tunnel", "ring-orbit", "scope-line", "bokeh"])
        for p in presets.PRESETS:
            self.assertEqual(list(p["overlays"]), list(presets.OVERLAYS), p["id"])

    def test_flashy_names_say_flashy(self):
        for p in presets.PRESETS:
            says = "flashy" in p["name"].lower()
            self.assertEqual(says, p["flash"] == "high", p["id"])

    @unittest.skipUnless(HAVE_PACK, NEEDS_BUILD)
    def test_palette_takes_the_four_colours_and_names_fit(self):
        # A four-colour choice has to show. Strength and hue-keep are the two dials.
        soft = ("tidewater", "glasswork", "low-lamp", "drift", "marquee",
                "rapids", "portal", "pressure-drop")
        for p in presets.PRESETS:
            self.assertGreaterEqual(p["palette"]["strength"], 0.85, p["id"])
            self.assertLessEqual(p["palette"]["hue_keep"], 0.15, p["id"])
            self.assertLessEqual(len(p["name"]), 60, p["id"])
            self.assertLessEqual(len(p["description"]), 220, p["id"])
        data = json.loads(_POOLS.read_text("utf-8"))
        for pid in soft:
            pool = data[pid]
            paths = list(pool.get("a") or []) + list(pool.get("b") or [])
            self.assertGreaterEqual(len(pool.get("a") or []), 4, pid)
            for rel in paths:
                if rel.startswith("@orig/"):
                    path = _MILK / rel[len("@orig/"):]
                else:
                    path = _PACK / rel
                self.assertTrue(path.is_file(), f"{pid}: {rel}")

    def test_the_eight_original_ids_stay(self):
        ids = [p["id"] for p in presets.PRESETS]
        for old in ("tidewater", "pressure-drop", "rapids", "marquee",
                    "glasswork", "low-lamp", "drift", "portal"):
            self.assertIn(old, ids)

    @unittest.skipUnless(HAVE_PACK, NEEDS_BUILD)
    def test_every_pool_file_exists_including_originals(self):
        data = json.loads(_POOLS.read_text("utf-8"))
        for p in presets.PRESETS:
            pool = data.get(p["id"])
            if pool is None:
                # the organic presets and the Christmas preset keep their pool on the look
                # (vizengine/looks_organic.py); our own files there are absolute paths
                from vizengine import looks_organic
                look = next((l for l in looks_organic.LOOKS_ORGANIC if l["id"] == p["look"]), None)
                self.assertIsNotNone(look, p["id"])
                pool = {s: ["@orig/" + Path(x).name if Path(x).is_absolute() else x
                            for x in look["presets"][s]] for s in ("a", "b")}
            self.assertIsInstance(pool, dict, p["id"])
            paths = list(pool.get("a") or []) + list(pool.get("b") or [])
            n = len(pool.get("a") or [])
            # Wide older pools stay as they are. Every other pool is a short curated list:
            # one member is enough when only one picture matches the name.
            if p["id"] not in ("pressure-drop", "low-lamp", "drift", "portal",
                               "tidewater", "glasswork", "rapids"):
                self.assertGreaterEqual(n, 1, p["id"])
                self.assertLessEqual(n, 8, p["id"])
            self.assertGreaterEqual(n, 1, p["id"])
            for rel in paths:
                self.assertIsInstance(rel, str, p["id"])
                if rel.startswith("@orig/"):
                    path = _MILK / rel[len("@orig/"):]
                else:
                    path = _PACK / rel
                self.assertTrue(path.is_file(), f"{p['id']}: {rel}")

    def test_rapids_was_widened_and_portal_b_is_not_the_old_liquid(self):
        data = json.loads(_POOLS.read_text("utf-8"))
        rapids = data["rapids"]["a"]
        self.assertGreaterEqual(len(rapids), 6)
        self.assertLessEqual(len(rapids), 12)
        joined = " ".join(rapids)
        self.assertNotIn("Superstrings I", joined)
        self.assertNotIn("Rhythm Of My Life [Flexi - multiverse]", joined)
        self.assertNotIn("Omniscient Presence", joined)   # blooms the whole frame to white
        blob = " ".join(data["portal"]["b"]).lower()
        self.assertNotIn("liquid gradient", blob)
        self.assertNotIn("staine glass", blob)
        self.assertNotIn("grindpuff", blob)
        self.assertEqual(data["ring-orbit"]["a"], ["@orig/geo-orbit-dots.milk"])
        self.assertNotIn("spike-mirror", data)
        self.assertNotIn("moire", data)
        drift = " ".join(data["drift"]["a"])
        self.assertNotIn("The Cloud WIP", drift)
        self.assertNotIn("Many Colors 2", drift)
        self.assertNotIn("cartune", drift)

    def test_geometric_pools_keep_their_original_and_not_the_stripe_tunnel(self):
        data = json.loads(_POOLS.read_text("utf-8"))
        anchors = {
            "wire-tunnel": "geo-wire-tunnel.milk",
            "scope-line": "geo-lissajous-trail.milk",
            "grid-floor": "geo-perspective-grid.milk",
            "ring-orbit": "geo-orbit-dots.milk",
            "kaleido-flash": "geo-flashy-kaleidoscope.milk",
            "poly-spin": "geo-wire-solid.milk",
            "spiro-petals": "geo-spirograph.milk",
            "sunburst": "geo-sunburst.milk",
            "arc-rings": "geo-arc-rings.milk",
            "spectrum-bars": "geo-spectrum-bars.milk",
            "star-streak": "geo-starfield.milk",
            "wave-ribbon": "geo-waveform-ribbon.milk",
            "concentric": "geo-concentric-polygons.milk",
            "poly-field": "geo-polygon-field.milk",
            "line-mandala": "geo-kaleidoscope.milk",
            "square-tunnel": "geo-light-tunnel-flashy.milk",
            "honeycomb": "geo-hex-grid-pulse.milk",
        }
        for pid, name in anchors.items():
            self.assertIn("@orig/" + name, data[pid]["a"], pid)
        blob = " ".join(data["grid-floor"]["a"])
        self.assertNotIn("Matrix Blockout", blob)


class NormalizeTest(unittest.TestCase):
    def test_empty_message_is_the_defaults(self):
        self.assertEqual(presets.normalize({}), presets.DEFAULT_SETTINGS)
        self.assertEqual(presets.normalize(None), presets.DEFAULT_SETTINGS)
        self.assertEqual(presets.normalize("nope"), presets.DEFAULT_SETTINGS)

    def test_missing_fields_keep_the_current_value(self):
        cur = {"preset": "glasswork", "overlay": "icon", "colors": ["#112233"], "brightness": 0.25}
        out = presets.normalize({"brightness": 0.8}, cur)
        self.assertEqual(out["preset"], "glasswork")
        self.assertEqual(out["overlay"], "icon")
        self.assertEqual(out["colors"], ["#112233"])
        self.assertEqual(out["brightness"], 0.8)

    def test_bad_values_are_dropped(self):
        out = presets.normalize({
            "preset": "not-a-preset",
            "overlay": "sparkles",
            "colors": ["#ff00ff", "nope", "#abc", 3, "#1122334455"],
            "brightness": "loud",
        })
        self.assertEqual(out["preset"], presets.AUTO)
        self.assertEqual(out["overlay"], "auto")      # the default
        self.assertEqual(out["colors"], ["#ff00ff", "#aabbcc"])
        self.assertEqual(out["brightness"], presets.DEFAULT_BRIGHTNESS)

    def test_colors_are_clamped_and_a_string_splits(self):
        out = presets.normalize({"colors": ["#111111", "#222222", "#333333", "#444444", "#555555"]})
        self.assertEqual(len(out["colors"]), 4)
        out = presets.normalize({"colors": "#010203, #aabbcc ,bogus"})
        self.assertEqual(out["colors"], ["#010203", "#aabbcc"])
        out = presets.normalize({"colors": None})
        self.assertEqual(out["colors"], [])

    def test_brightness_is_clamped_and_nan_is_ignored(self):
        self.assertEqual(presets.normalize({"brightness": 4})["brightness"], 1.0)
        self.assertEqual(presets.normalize({"brightness": -1})["brightness"], 0.0)
        self.assertEqual(presets.normalize({"brightness": float("nan")})["brightness"], 0.5)
        cur = {"preset": "auto", "overlay": "lyrics", "colors": [], "brightness": 0.2}
        self.assertEqual(presets.normalize({"brightness": float("nan")}, cur)["brightness"], 0.2)

    def test_overlay_aliases(self):
        self.assertEqual(presets.normalize({"overlay": "icons"})["overlay"], "icon")
        self.assertEqual(presets.normalize({"overlay": "off"})["overlay"], "none")

    def test_known_preset_is_kept(self):
        self.assertEqual(presets.normalize({"preset": "low-lamp"})["preset"], "low-lamp")
        self.assertEqual(presets.normalize({"preset": "auto"})["preset"], "auto")


class OverlayTest(unittest.TestCase):
    def test_a_supported_overlay_is_used(self):
        s = presets.normalize({"preset": "tidewater", "overlay": "none"})
        self.assertEqual(presets.effective_overlay(s), "none")

    def test_lyrics_on_a_preset_without_them_falls_back(self):
        # a preset that supports only icon and none (none of today's do; a stand-in entry)
        fake = dict(presets.PRESETS[0], id="_test-no-lyrics", overlays=["icon", "none"])
        presets.PRESETS_BY_ID[fake["id"]] = fake
        try:
            s = presets.normalize({"preset": fake["id"], "overlay": "lyrics"})
            self.assertEqual(presets.effective_overlay(s), "icon")
            s = presets.normalize({"preset": fake["id"], "overlay": "none"})
            self.assertEqual(presets.effective_overlay(s), "none")
        finally:
            presets.PRESETS_BY_ID.pop(fake["id"], None)

    def test_auto_keeps_whatever_was_asked(self):
        s = presets.normalize({"preset": "auto", "overlay": "none"})
        self.assertEqual(presets.effective_overlay(s), "none")


class BrightnessTest(unittest.TestCase):
    def test_the_gain_curve(self):
        self.assertAlmostEqual(presets.brightness_gain(0.5), 1.0)
        self.assertAlmostEqual(presets.brightness_gain(0.0), 0.4)
        self.assertAlmostEqual(presets.brightness_gain(1.0), 1.3)
        self.assertAlmostEqual(presets.brightness_gain(0.25), 0.7)
        self.assertGreater(presets.brightness_gain(0.75), 1.0)
        self.assertLess(presets.brightness_gain(0.75), 1.3)


if __name__ == "__main__":
    unittest.main()


class PulseTest(unittest.TestCase):
    def test_brightness_pulse_is_gentle(self):
        """A look's bass "pulse" breathes the picture; above 0.5 it reads as pumping."""
        from vizengine import looks
        for look in looks.LOOKS:
            self.assertLessEqual(float(look.get("pulse", 0.0)), 0.5, look["id"])
        for lid in ("low-lamp", "drift", "marquee"):
            self.assertGreater(float(looks.get_look(lid).get("pulse", 0.0)), 0.0, lid)

