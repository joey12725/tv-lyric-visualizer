"""Every catalogue preset must react to music: a regression guard on the bundled test signal.

The signal (``tools.reactivity.synthetic_song``) is a kick pattern with a quiet verse, a loud
chorus and a drumless bridge. Each preset is rendered offline exactly as the settings message
sets it and scored by ``tools.reactivity.score``; the floor is ``SYNTH_FLOOR``. Needs the GPU,
libprojectM and the fonts (skipped without them). About two minutes on the desktop.
``VIZ_SKIP_REACTIVITY=1`` skips it.
"""
from __future__ import annotations

import os
import unittest

from vizengine import PROJECTM_LIB, presets
from vizengine.tools import reactivity

SYNTH_FLOOR = reactivity.SYNTH_FLOOR


class ReactivityFloorTest(unittest.TestCase):
    def test_every_preset_clears_the_floor_on_the_test_signal(self):
        if os.environ.get("VIZ_SKIP_REACTIVITY"):
            self.skipTest("VIZ_SKIP_REACTIVITY is set")
        if not PROJECTM_LIB.exists():
            self.skipTest("libprojectM missing: run scripts/setup.sh")
        ids = [p["id"] for p in presets.PRESETS]
        res = reactivity.synthetic_scores(ids)
        errors = {pid: r["error"][-300:] for pid, r in res.items() if "error" in r}
        if errors and all("GL" in e or "EGL" in e for e in errors.values()):
            self.skipTest(f"no GL context: {next(iter(errors.values()))}")
        self.assertFalse(errors, errors)
        low = {pid: (r["score"], r["pulse"], r["lag"], r["follow"]) for pid, r in res.items() if r["score"] < SYNTH_FLOOR}
        self.assertFalse(low, f"below the reactivity floor {SYNTH_FLOOR} (score, pulse, lag, follow): {low}")
        # where the picture clearly pulses, it must pulse on the beat (lag in frames)
        late = {pid: r["lag"] for pid, r in res.items() if r["pulse"] >= 0.3 and not -1 <= r["lag"] <= 3}
        self.assertFalse(late, f"picture response not on the beat (lag in frames): {late}")


if __name__ == "__main__":
    unittest.main()
