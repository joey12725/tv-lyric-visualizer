"""The organic presets and the Christmas preset (added 2026-11-30): catalogue integrity, and every
one of them renders a real picture with a user palette and each of the three overlays."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from vizengine import looks, looks_organic, presets
from vizengine.tests import HAVE_PACK, HAVE_PROJECTM, NEEDS_BUILD

ROOT = Path(__file__).resolve().parents[2]
PACK = ROOT / "third_party" / "presets" / "cream-of-the-crop"
NEW = [l["id"] for l in looks_organic.LOOKS_ORGANIC]
TAG_KEYS = ("short", "kind", "energy", "tempo", "valence", "warmth", "density", "lyrics_dense",
            "lyrics_sparse", "stands_alone", "palette", "genres")
GENRES = {"hip-hop", "edm", "electronic", "pop", "rock", "hard", "indie", "folk", "soul", "jazz",
          "classical", "ambient", "world", "holiday"}


class OrganicCatalogueTest(unittest.TestCase):
    def test_the_new_presets_are_in_the_catalogue_and_not_geometric(self):
        self.assertGreaterEqual(len(NEW), 8)
        for pid in NEW:
            p = presets.PRESETS_BY_ID.get(pid)
            self.assertIsNotNone(p, pid)
            self.assertEqual(p["look"], pid)
            self.assertIn(pid, looks.LOOKS_BY_ID)
            self.assertFalse(p["geometric"], pid)
            self.assertEqual(list(p["overlays"]), list(presets.OVERLAYS), pid)
            self.assertLessEqual(len(p["name"]), 60, pid)
            self.assertEqual(looks.LOOKS_BY_ID[pid]["name"], p["name"], pid)
            if p["flash"] == "high":
                self.assertIn("flashy", p["name"].lower(), pid)

    def test_every_new_preset_carries_full_tags_for_auto(self):
        for pid in NEW:
            tags = presets.PRESETS_BY_ID[pid].get("tags") or {}
            for k in TAG_KEYS:
                self.assertIn(k, tags, f"{pid}: {k}")
            self.assertEqual(tags["kind"], "organic", pid)
            self.assertTrue(set(tags["genres"]) <= GENRES, pid)
            for k in ("energy", "valence"):
                lo, hi = tags[k]
                self.assertTrue(0.0 <= lo < hi <= 1.0, f"{pid}: {k}")

    def test_exactly_one_christmas_preset_and_it_says_so(self):
        xmas = [p for p in presets.PRESETS if (p.get("tags") or {}).get("seasonal") == "christmas"]
        self.assertEqual([p["id"] for p in xmas], ["christmas-lights"])
        self.assertIn("Christmas", xmas[0]["name"])
        self.assertEqual(xmas[0]["tags"]["genres"].get("holiday"), 1.0)

    @unittest.skipUnless(HAVE_PACK, NEEDS_BUILD)
    def test_pools_exist_and_our_own_files_are_ours(self):
        used_elsewhere = set()
        for l in looks.LOOKS:
            if l["id"] not in NEW:
                used_elsewhere.update(Path(x).name for x in l["presets"]["a"] + l["presets"]["b"])
        for l in looks_organic.LOOKS_ORGANIC:
            self.assertTrue(l["presets"]["a"], l["id"])
            for x in l["presets"]["a"] + l["presets"]["b"]:
                path = Path(x) if Path(x).is_absolute() else PACK / x
                self.assertTrue(path.is_file(), f"{l['id']}: {x}")
                self.assertNotIn(Path(x).name, used_elsewhere, f"{l['id']} shares {x}")
                if Path(x).is_absolute():
                    text = path.read_text("utf-8", "replace")
                    self.assertTrue(text.startswith("// original"), x)
                    self.assertIn("MILKDROP_PRESET_VERSION", text, x)
                    # the reactivity convention: state lives in per-frame variables, not in q
                    # (projectM resets q every frame), and no music-following rate times `time`
                    self.assertNotRegex(text, r"q\d+ = q\d+ \*", x)

    def test_the_universal_flowy_preset_takes_the_palette_fully(self):
        p = presets.PRESETS_BY_ID["bokeh"]
        self.assertTrue(p["universal"])
        self.assertEqual(p["palette"]["strength"], 1.0)
        self.assertEqual(p["palette"]["hue_keep"], 0.0)


@unittest.skipIf(os.environ.get("VIZ_SKIP_RENDER_TESTS"), "render tests switched off")
@unittest.skipUnless(HAVE_PROJECTM and HAVE_PACK, NEEDS_BUILD)
class OrganicRenderTest(unittest.TestCase):
    """Each new preset, with a user palette, under each overlay: a picture that is not black,
    not blank and not one flat colour. Offline renders on the built-in demo song (no audio out)."""

    COLORS = "#1b1f3b,#3e5c76,#c0607a,#f0ebd8"

    def _render(self, job):
        pid, overlay, out = job
        name = f"{pid}_{overlay}"
        r = subprocess.run(
            [sys.executable, "-m", "vizengine.tools.audit", "--preset", pid, "--song", "demo",
             "--start", "30", "--seconds", "1", "--every", "29", "--cols", "1", "--tile", "320",
             "--width", "480", "--height", "270", "--overlay", overlay, "--colors", self.COLORS,
             "--out", out, "--name", name],
            cwd=ROOT, capture_output=True, text=True, timeout=300)
        return job, r, Path(out) / f"{name}.jpg"

    def test_every_new_preset_renders_with_a_palette_and_each_overlay(self):
        import numpy as np
        from PIL import Image
        with tempfile.TemporaryDirectory() as out:
            jobs = [(pid, ov, out) for pid in NEW for ov in presets.OVERLAYS if ov != "auto"]  # auto = lyrics or icon
            with ThreadPoolExecutor(3) as ex:
                results = list(ex.map(self._render, jobs))
            for (pid, ov, _), r, img in results:
                self.assertTrue(img.is_file(), f"{pid}/{ov}: {r.stderr[-400:]}")
                a = np.asarray(Image.open(img).convert("RGB"), dtype=np.float32)[24:]
                self.assertGreater(a.mean(), 4.0, f"{pid}/{ov}: black")
                self.assertGreater(a.std(), 6.0, f"{pid}/{ov}: flat")
