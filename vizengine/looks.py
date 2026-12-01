"""The eight looks, as data, plus the automatic director.

A look = dial settings + typography + palette + layout policy + preset pool selectors + grade.
Every look is rendered by the same eight primitives in vizengine.stage; nothing here is code
for a specific look.

Dials (all 0..1; None = computed by the director from the song):
  liquid   hard-edged, separate letters (0)  ->  blobby, merging, wobbling (1)
  punch    soft critically-damped arrivals (0) -> fast overshooting pops, slams, bass kicks (1)
  size     all words one size (0) -> strong size contrast between setup and payoff words (1)
  mask     solid letters (0) -> payoff word is a window onto visual B (0.5) -> every letter is (1)
  bleed    text sits on the picture (0) -> text burns into / is carried by the picture (1)
  variety  same place and treatment every phrase (0) -> new composition per phrase (1)
  presence small and quiet (0) -> large and loud (1)
"""
from __future__ import annotations

import math

DIAL_NAMES = ("liquid", "punch", "size", "mask", "bleed", "variety", "presence")

# Preset selectors are case-insensitive substrings matched against preset paths
# (cream-of-the-crop category folders). To be refined by a preset census.
LOOKS = [
    {
        "id": "tidewater",
        "name": "Tidewater",
        "description": "Dream-pop and ballads. Rounded words bud off one another, swell on held notes, then drift downstream as a wake in the picture.",
        "lyrics": True,
        "dials": {"liquid": 0.85, "punch": 0.15, "size": None, "mask": 0.0, "bleed": 0.8,
                  "variety": 0.35, "presence": 0.55},
        "fonts": {"main": ("nunito", {"wght": 800}), "payoff": ("nunito", {"wght": 900}),
                  "aside": ("nunito", {"wght": 700})},
        "upper": False,
        "base_size": 0.13,
        "template": "line", "max_words": 6, "max_lines": 2, "align": "center", "line_words": 5,
        "region": (0.5, 0.58, 0.30, 0.17), "anchor": "free",
        "release": "drift", "linger": 0.5,
        "style": "ink", "deflect": 0.7, "kick": 0.1, "rim": 0.042, "through": 0.3,
        "detail": 0.3, "ghost": 0.9, "gloss": 0.8, "ripple": 0.5, "bleed_hue": 0.7,
        "burn_melt": 0.55, "ghost_drift": 0.22,
        # how each emphasis reason is drawn (stage/planner.py DEFAULT_EMPHASIS lists the keys):
        # beads of ink that take the tide's colour: a mint bead (theme, plain payoff), and for the
        # title a pale warm one running to mint, which swells and is the last to drift off
        "emphasis": {"title": {"cls": 3, "color": "#fff1cf", "color2": "payoff", "tint": 1.0, "grad": 0.85,
                               "hold": 0.6, "lit": 0.8},
                     "theme": {"cls": 2, "tint": 0.7, "grad": 0.0, "lit": 0.4},
                     "held": {"cls": 1, "tint": 0.25, "track": 1.8, "rise": 0.06, "lit": 0.5},
                     "pair": {"cls": 1, "tint": 0.85, "rise": 0.10, "lit": 0.5},
                     "last": {"cls": 1, "tint": 0.45, "grad": 0.0},
                     "warm": "#ffc078", "cool": "#8cc8ff"},
        "palette": ["#06121f", "#0f3b57", "#2a8f9d", "#8fe3d0", "#f4f1de"],
        "grade": {"amount": 0.25, "contrast": 1.0, "sat": 0.95},
        "presets": {"a": ["Reaction/Liquid", "Dancer/Aurora", "Reaction/Cloudy", "Supernova/Gas",
                          "Hypnotic"],
                    "b": []},
        "blend_seconds": 6.0, "cut_on": "none",
    },
    {
        "id": "pressure-drop",
        "name": "Pressure Drop",
        "description": "Dance and EDM. Huge condensed caps whose letters are windows onto a second visual; on the chorus hook that visual floods the whole screen.",
        "lyrics": True,
        "dials": {"liquid": 0.3, "punch": 0.9, "size": 0.7, "mask": 1.0, "bleed": 0.45,
                  "variety": 0.2, "presence": 1.0},
        "fonts": {"main": ("anton", {}), "payoff": ("anton", {}),
                  "aside": ("bigshoulders", {"wght": 800})},
        "upper": True,
        "base_size": 0.22,
        "template": "hero", "max_words": 3, "max_lines": 2, "align": "center", "line_words": 6,
        "region": (0.5, 0.5, 0.10, 0.08), "anchor": "fixed",
        "release": "collapse", "linger": 0.5,
        "style": "window", "deflect": 0.8, "kick": 1.0, "rim": 0.022, "through": 0.0,
        "detail": 0.2, "ghost": 0.5, "gloss": 0.35, "flood": True, "ripple": 1.0, "burn_melt": 0.85,
        # every letter is a window, so the focus is the one that is not: solid cream (plain
        # payoff), solid gold (theme), gold running to magenta and held (title)
        "emphasis": {"title": {"cls": 3, "fill": 1.0, "win": 0.0, "tint": 1.0, "grad": 0.85, "hold": 0.35,
                               "lit": 0.8, "slam": 1.4},
                     "theme": {"cls": 2, "fill": 1.0, "win": 0.0, "tint": 0.9, "grad": 0.0, "lit": 0.4},
                     "held": {"cls": 1, "track": 1.6, "rise": 0.0, "lit": 0.5},
                     "pair": {"cls": 1, "fill": 1.0, "win": 0.0, "tint": 0.9, "rise": 0.07, "lit": 0.5},
                     "last": {"cls": 1, "fill": 1.0, "win": 0.0, "tint": 0.0, "grad": 0.0},
                     "warm": "#ffb000", "cool": "#59c7ff"},
        "palette": ["#07030f", "#3d0b5c", "#e0138a", "#ffb000", "#fff6e0"],
        "grade": {"amount": 0.2, "contrast": 1.08, "sat": 1.1},
        "presets": {"a": ["Geometric", "Fractal", "Waveform/Wire Tunnel", "Hypnotic"],
                    "b": ["Supernova", "Sparkle/Jewel", "Sparkle/Glimmer", "Particles"]},
        "blend_seconds": 2.0, "cut_on": "section",
    },
    {
        "id": "rapids",
        "name": "Rapids",
        "description": "Hip-hop. Tight heavy-caps cards replaced in place with hard pops and sideways smears; the payoff word lands big and gold, and each card burns a ghost into the picture.",
        "lyrics": True,
        "dials": {"liquid": 0.35, "punch": 0.85, "size": 0.75, "mask": 0.0, "bleed": 0.9,
                  "variety": 0.3, "presence": 0.8},
        "fonts": {"main": ("archivo", {"wght": 900, "wdth": 68}),
                  "payoff": ("archivo", {"wght": 900, "wdth": 100}),
                  "aside": ("archivo", {"wght": 700, "wdth": 80})},
        "upper": True,
        "base_size": 0.15,
        "template": "card", "max_words": 4, "max_lines": 2, "align": "left",
        "region": (0.5, 0.52, 0.22, 0.2), "anchor": "section",
        "release": "smear", "linger": 0.35,
        "style": "ink", "deflect": 0.5, "kick": 0.7, "rim": 0.05, "through": 0.08,
        "detail": 0.5, "ghost": 0.8, "burn": 0.35, "burn_melt": 0.6, "ghost_curl": 0.35, "ripple": 0.8,
        # gold is the accent: a gold word (plain payoff), a big wide gold word (theme), gold
        # running to red, slammed and held (title); a held word stretches, a pair is gold and steel
        "emphasis": {"title": {"cls": 3, "tint": 1.0, "grad": 0.7, "hold": 0.25, "lit": 0.8, "slam": 1.5},
                     "theme": {"cls": 2, "tint": 0.9, "grad": 0.0, "lit": 0.4},
                     "held": {"cls": 1, "tint": 0.4, "color": "payoff", "track": 1.6, "rise": 0.0, "lit": 0.5},
                     "pair": {"cls": 1, "tint": 0.9, "rise": 0.08, "lit": 0.5},
                     "last": {"cls": 1, "tint": 0.85, "grad": 0.0},
                     "warm": "#f2c14e", "cool": "#8fb8e8"},
        "palette": ["#0b0b0d", "#2b2f3a", "#d43a2f", "#f2c14e", "#f7f3e8"],
        "grade": {"amount": 0.15, "contrast": 1.1, "sat": 0.9},
        "presets": {"a": ["Drawing", "Reaction/Windy", "Reaction/Whirlpools", "Waveform/Wire",
                          "Dancer/Glowsticks"],
                    "b": []},
        "blend_seconds": 1.5, "cut_on": "section",
    },
    {
        "id": "marquee",
        "name": "Marquee",
        "description": "Bright, quirky pop. Every phrase is a new little composition somewhere else: plain setup words and one loud serif payoff word with a gradient and glowing rim.",
        "lyrics": True,
        "dials": {"liquid": 0.2, "punch": 0.8, "size": 1.0, "mask": 0.0, "bleed": 0.35,
                  "variety": 1.0, "presence": 0.75},
        "fonts": {"main": ("archivo", {"wght": 700, "wdth": 100}),
                  "payoff": ("fraunces", {"wght": 900, "SOFT": 100, "WONK": 1, "opsz": 144}),
                  "aside": ("caveat", {"wght": 700})},
        "upper": False,
        "base_size": 0.12,
        "template": "stack", "max_words": 8, "max_lines": 4, "align": "left", "line_words": 6,
        "payoff_cls": 3, "aside_cap": 0.13,
        # phrases search the dark margin around the bright surface (stage._place_marquee).
        # The idle drop sits in the dark top band, clear of that surface.
        "region": (0.50, 0.16, 0.40, 0.10), "anchor": "new",
        "release": "collapse", "linger": 0.9,
        "style": "ink", "deflect": 1.45, "kick": 0.3, "rim": 0.06, "through": 0.0,
        "detail": 0.4, "ghost": 0.45, "gradient": True, "ripple": 0.7,
        # the phrase's gradient is the accent: on a positional payoff (still the main font) and on
        # the title, the only serif (payoff_cls 3). Theme stays the main font, one flat accent.
        "emphasis": {"title": {"cls": 3, "tint": 1.0, "grad": 1.0, "hold": 0.5, "lit": 0.9, "slam": 1.4},
                     "theme": {"cls": 2, "tint": 1.0, "grad": 0.0, "lit": 0.4},
                     "held": {"cls": 1, "tint": 0.5, "color": "word", "grad": 0.0, "track": 1.6, "rise": 0.05,
                              "lit": 0.5},
                     "pair": {"cls": 1, "tint": 1.0, "rise": 0.10, "lit": 0.6},
                     "last": {"cls": 1, "tint": 1.0, "grad": 1.0},
                     "warm": "#ffd23f", "cool": "#6fb1ff"},
        "palette": ["#141033", "#2d6cdf", "#ff5d73", "#ffd23f", "#fffaf0"],
        # per-phrase accent pairs (payoff gradient from -> to), chosen by seed
        "phrase_palettes": [("#ffd23f", "#ff5d73"), ("#7ef9c5", "#2d9cdb"), ("#ff9f1c", "#ff4d9d"),
                            ("#c6f432", "#17c3b2"), ("#ffe66d", "#ff6b35"), ("#f7aef8", "#6f8cff")],
        "grade": {"amount": 0.22, "contrast": 1.03, "sat": 1.0},
        "presets": {"a": ["Dancer/Blobby", "Drawing", "Geometric", "Sparkle/Mass", "Particles"],
                    "b": []},
        "pulse": 0.3, "blend_seconds": 2.5, "cut_on": "section",
    },
    {
        "id": "glasswork",
        "name": "Glasswork",
        "description": "Light letters sit over slow swirling colour, edged with a thin bright line, while the flow parts around them.",
        "lyrics": True,
        "dials": {"liquid": None, "punch": None, "size": 0.55, "mask": 0.0, "bleed": 0.6,
                  "variety": 0.4, "presence": 0.85},
        "fonts": {"main": ("unbounded", {"wght": 800}), "payoff": ("unbounded", {"wght": 900}),
                  "aside": ("unbounded", {"wght": 600})},
        "upper": False,
        "base_size": 0.105,
        "template": "stack", "max_words": 6, "max_lines": 3, "align": "center", "line_words": 5,
        "region": (0.5, 0.5, 0.2, 0.16), "anchor": "free",
        "release": "melt", "linger": 1.1,
        "style": "glass", "deflect": 1.6, "kick": 0.5, "rim": 0.03, "through": 1.0,
        "detail": 0.25, "ghost": 0.6, "wake": 0.5, "ghost_glow": 0.08, "frost": 0.28, "ripple": 0.6,
        "burn_melt": 1.0, "burn": 0.18,
        # clear glass is the rule, so meaning stains it: milk glass (theme), deep stained glass
        # that lingers (title); a pair is one pane lifted and one sunk
        "emphasis": {"title": {"cls": 3, "fill": 0.18, "tint": 1.0, "grad": 0.6, "hold": 0.5, "lit": 0.8},
                     "theme": {"cls": 2, "fill": 0.10, "tint": 1.0, "grad": 0.0, "lit": 0.4},
                     "held": {"cls": 1, "track": 1.7, "rise": 0.05, "lit": 0.5},
                     "pair": {"cls": 1, "fill": 0.10, "tint": 1.0, "pol": True, "rise": 0.09, "lit": 0.5},
                     "last": {"cls": 1, "tint": 0.0, "grad": 0.0, "lit": 0.3},
                     "warm": "#ffd9a8", "cool": "#9fd4ff"},
        "palette": ["#050a14", "#123a5a", "#3fb8c9", "#bff3ff", "#ffffff"],
        "grade": {"amount": 0.12, "contrast": 1.04, "sat": 1.0},
        "presets": {"a": ["Reaction/Liquid", "Fractal", "Dancer/Aurora", "Supernova/Radiate",
                          "Hypnotic"],
                    "b": []},
        "blend_seconds": 5.0, "cut_on": "none",
    },
    {
        "id": "low-lamp",
        "name": "Low Lamp",
        "description": "A dim warm glow that fills the frame. One quiet line sits low, a light walks along it, and it rises away.",
        "lyrics": True,
        "dials": {"liquid": 0.7, "punch": 0.0, "size": 0.1, "mask": 0.0, "bleed": 0.5,
                  "variety": 0.05, "presence": 0.25},
        "fonts": {"main": ("robotoflex", {"wght": 620, "wdth": 110, "opsz": 60}),
                  "payoff": ("robotoflex", {"wght": 700, "wdth": 110, "opsz": 60}),
                  "aside": ("robotoflex", {"wght": 560, "wdth": 100})},
        "upper": False,
        "base_size": 0.12,
        "template": "line", "max_words": 7, "max_lines": 1, "align": "center", "line_mode": "whole",
        "region": (0.5, 0.82, 0.04, 0.02), "anchor": "fixed", "ping_pong": 0,
        "release": "evaporate", "linger": 2.2,
        "style": "ink", "deflect": 0.3, "kick": 0.0, "rim": 0.05, "through": 0.25,
        "detail": 0.5, "ghost": 0.08, "settle": 0.62, "ink_tint": 0.45, "bleed_hue": 0.5,
        "burn_melt": 0.7, "burn": 0.0,
        # quiet: nothing changes size much. The focus stays lit while the line settles back
        # (plain payoff), warms to amber (theme), and the title is the last thing to evaporate
        "emphasis": {"title": {"cls": 2, "tint": 0.9, "grad": 0.0, "hold": 0.7, "lit": 1.0, "slam": 1.0},
                     "theme": {"cls": 1, "tint": 0.55, "grad": 0.0, "lit": 0.7},
                     "held": {"cls": 1, "track": 1.5, "rise": 0.03, "lit": 0.6},
                     "pair": {"cls": 0, "tint": 0.7, "rise": 0.05, "lit": 0.6},
                     "last": {"cls": 0, "tint": 0.0, "grad": 0.0, "lit": 0.6},
                     "warm": "#ffc27a", "cool": "#b9cfe8"},
        "palette": ["#0a0605", "#3b1a12", "#a8572a", "#f0b872", "#fff1dc"],
        "grade": {"amount": 0.8, "contrast": 1.06, "sat": 0.85, "gain": 0.95},
        "presets": {"a": ["Supernova/Gas/Geiss - Plasma.milk",
                          "Supernova/Gas/Tripgnosis - Flare 2.milk",
                          "Supernova/Gas/Bmelgren&unchained-amb(mythicrainmix).milk",
                          "Reaction/Cloudy/ORB - Ethereal Plain.milk",
                          "Reaction/Cloudy/Cope - Inferno.milk"],
                    "b": []},
        "pulse": 0.45, "dynamics": 0.45, "blend_seconds": 10.0, "cut_on": "none",
    },
    {
        "id": "drift",
        "name": "Drift",
        "description": "Slow mirrored swirling smoke. One small quiet line sits centre-low and evaporates.",
        "lyrics": True,
        "dials": {"liquid": 0.75, "punch": 0.0, "size": 0.1, "mask": 0.0, "bleed": 0.25,
                  "variety": 0.05, "presence": 0.28},
        "fonts": {"main": ("fraunces", {"wght": 560, "opsz": 48, "SOFT": 50}),
                  "payoff": ("fraunces", {"wght": 560, "opsz": 48, "SOFT": 50}),
                  "aside": ("fraunces", {"wght": 500, "opsz": 48, "SOFT": 30})},
        "upper": False, "base_size": 0.09,
        "template": "line", "max_words": 6, "max_lines": 1, "align": "center", "line_mode": "whole",
        "region": (0.5, 0.62, 0.04, 0.02), "anchor": "fixed",
        "release": "evaporate", "linger": 1.8,
        "style": "ink", "deflect": 0.35, "kick": 0.0, "rim": 0.04, "through": 0.0,
        "detail": 0.2, "ghost": 0.35, "burn_melt": 0.8,
        "emphasis": {"title": {"cls": 2, "tint": 0.35, "grad": 0.0, "hold": 0.45, "lit": 0.5},
                     "theme": {"cls": 1, "tint": 0.3, "grad": 0.0, "color": "#f0d2b0"},
                     "held": {"cls": 0, "grad": 0.0},
                     "pair": {"cls": 0, "grad": 0.0},
                     "last": {"cls": 0, "grad": 0.0},
                     "warm": "#f0d2b0", "cool": "#c9d4e8"},
        "palette": ["#030611", "#132a5e", "#5b2a86", "#12a6a0", "#e9c46a"],
        "grade": {"amount": 0.45, "contrast": 0.96, "sat": 1.0, "gain": 0.9},
        "presets": {"a": ["Supernova/Gas", "Reaction/Liquid Gradient", "Reaction/Cloudy",
                          "Dancer/Aurora", "Hypnotic"],
                    "b": []},
        "pulse": 0.45, "dynamics": 0.45, "blend_seconds": 14.0, "cut_on": "none", "period_a": 90.0,
    },
    {
        "id": "portal",
        "name": "Portal",
        "description": "A liquid blob that thumps on the beat is a window onto a second visual. With lyrics the blob is a ring around the words, and the words are windows; it floods on a chorus.",
        "lyrics": True,
        "dials": {"liquid": 0.9, "punch": 0.8, "size": 0.5, "mask": 1.0, "bleed": 0.5,
                  "variety": 0.5, "presence": 0.8},
        "fonts": {"main": ("unbounded", {"wght": 800}), "payoff": ("unbounded", {"wght": 800}),
                  "aside": ("unbounded", {"wght": 700})},
        "upper": True, "base_size": 0.16,
        "template": "hero", "max_words": 2, "max_lines": 2, "align": "center",
        "region": (0.5, 0.5, 0.1, 0.1), "anchor": "fixed",
        "release": "collapse", "linger": 0.5,
        "style": "portal", "deflect": 1.6, "kick": 1.0, "rim": 0.03, "through": 0.0,
        "detail": 0.15, "ghost": 0.5, "b_remap": 0.4,
        # windows, not a second blob: the title is a larger window that holds, the theme a tinted one
        "emphasis": {"title": {"cls": 2, "win": 1.0, "fill": 0.0, "tint": 0.85, "grad": 0.45,
                               "hold": 0.35, "lit": 0.6},
                     "theme": {"cls": 1, "win": 1.0, "fill": 0.0, "tint": 0.4, "grad": 0.0, "lit": 0.3},
                     "held": {"cls": 1, "win": 1.0, "fill": 0.0, "track": 1.4, "grad": 0.0},
                     "pair": {"cls": 1, "win": 1.0, "fill": 0.0, "tint": 0.55, "grad": 0.0},
                     "last": {"cls": 1, "win": 1.0, "fill": 0.0, "tint": 0.15, "grad": 0.0},
                     "warm": "#ffb000", "cool": "#59c7ff"},
        "palette": ["#04060f", "#1b1464", "#00b3c6", "#f72585", "#ffe8a3"],
        "grade": {"amount": 0.18, "contrast": 1.02, "sat": 0.62},
        "presets": {"a": ["Geometric", "Fractal", "Waveform", "Hypnotic"],
                    "b": ["Supernova", "Sparkle", "Particles", "Reaction/Liquid"]},
        "blend_seconds": 1.5, "cut_on": "phrase",
    },
]

try:                                   # the newer presets' looks live in their own module
    from .looks_extra import LOOKS_EXTRA as _EXTRA
    LOOKS.extend(l for l in _EXTRA if l.get("id") not in {x["id"] for x in LOOKS})
except ImportError:
    pass

try:                                   # the organic presets and the Christmas preset (2026-11-30)
    from .looks_organic import LOOKS_ORGANIC as _ORGANIC
    LOOKS.extend(l for l in _ORGANIC if l.get("id") not in {x["id"] for x in LOOKS})
except ImportError:
    pass

LOOKS_BY_ID = {l["id"]: l for l in LOOKS}

ORIG_PREFIX = "@orig/"          # pool entries for this project's own presets (vizengine/data/milk)


def _resolve_entry(p):
    if p.startswith(ORIG_PREFIX):
        from pathlib import Path
        return str(Path(__file__).parent / "data" / "milk" / p[len(ORIG_PREFIX):])
    return p


def _load_pools():
    """Replace the folder-substring selectors with the curated pools from the preset census
    (vizengine/data/pools.json: paths relative to the preset pack root). A missing or broken
    file leaves the substring selectors above as the fallback."""
    import json
    from pathlib import Path
    try:
        data = json.loads((Path(__file__).parent / "data" / "pools.json").read_text("utf-8"))
    except Exception:
        return
    for look in LOOKS:
        pools = data.get(look["id"])
        if not isinstance(pools, dict):
            continue
        for side in ("a", "b"):
            paths = [_resolve_entry(p) for p in (pools.get(side) or []) if isinstance(p, str)]
            if paths:
                look["presets"][side] = paths


_load_pools()

# Portal's second picture is what the blob, the ring and the words open onto.
# It has to be darker than the liquid and actually patterned (fine lines, a spiral,
# a tunnel, sparkle squares). A bright low-contrast picture was crushed to a flat
# white disc by the window, and the flood of it was a grey hash the words sank into.
# These are the same paths as pools.json "portal"."b"; a missing file is skipped.
_PORTAL_B = (
    "Particles/Points Trails/EoS - linefield.milk",
    "Fractal/Nested Spiral/Stahlregen + martin - Spiral Beats (Spiral City).milk",
    "Dancer/Swarm/martin - the sewers.milk",
    "Sparkle/Squares/suksma - barium titanate --- Isosceles edit07.milk",
)


def _portal_b_detail():
    look = LOOKS_BY_ID.get("portal")
    if look is None:
        return
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "third_party" / "presets" / "cream-of-the-crop"
    kept = [p for p in _PORTAL_B if (root / p).is_file()]
    if kept:
        look["presets"]["b"] = kept


_portal_b_detail()
DEFAULT_LOOK = "tidewater"


def get_look(look_id):
    return LOOKS_BY_ID.get(look_id) or LOOKS_BY_ID[DEFAULT_LOOK]


AUTO_ENTRY = {"id": "auto", "name": "Auto",
              "description": "Picks a preset for each song from its lyrics, tempo and mood.",
              "lyrics": True}


def public_looks():
    """The list sent to the portal ({"type":"looks"}): Auto first, then the eight looks."""
    return [dict(AUTO_ENTRY)] + [{"id": l["id"], "name": l["name"], "description": l["description"],
                                  "lyrics": l["lyrics"]} for l in LOOKS]


def hex_rgb(h):
    h = h.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    try:
        return tuple(int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))
    except Exception:
        return (1.0, 1.0, 1.0)


def srgb_to_lin(c):
    return tuple(((x + 0.055) / 1.055) ** 2.4 if x > 0.04045 else x / 12.92 for x in c)


def luma(c):
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]


# --------------------------------------------------------------------------- director
def _clamp01(x):
    return 0.0 if x < 0 else 1.0 if x > 1 else x


def _f(x, default=None):
    try:
        v = float(x)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def song_features(score):
    """Reduce a (possibly partial or malformed) score to the handful of numbers the director uses."""
    score = score if isinstance(score, dict) else {}
    mood = score.get("mood") if isinstance(score.get("mood"), dict) else {}
    bpm = _f(score.get("bpm"))
    beats = [b for b in (_f(x) for x in (score.get("beats") or [])) if b is not None]
    if not bpm and len(beats) > 4:
        d = sorted(b2 - b1 for b1, b2 in zip(beats, beats[1:]) if b2 > b1)
        if d:
            bpm = 60.0 / d[len(d) // 2]
    if bpm is not None and not (30.0 <= bpm <= 300.0):
        bpm = None
    words = 0
    sung = 0.0
    for ln in score.get("lines") or []:
        if not isinstance(ln, dict):
            continue
        ws = [w for w in (ln.get("words") or []) if isinstance(w, dict)] if isinstance(ln.get("words"), list) else []
        words += len(ws)
        t0, t1 = _f(ln.get("t")), _f(ln.get("e"))
        if t0 is None and ws:
            t0 = _f(ws[0].get("t"))
        if t1 is None and ws:
            t1 = _f(ws[-1].get("e"), _f(ws[-1].get("t")))
        if t0 is not None and t1 is not None and t1 > t0:
            sung += t1 - t0
    wps = words / sung if sung > 1.0 else 2.0
    energy = _f(mood.get("energy"))
    if energy is None:
        energy = _clamp01(((bpm or 110.0) - 70.0) / 90.0) * 0.6 + 0.2
    return {
        "bpm": bpm or 110.0,
        "has_bpm": bool(bpm),
        "wps": wps,
        "energy": _clamp01(energy),
        "valence": _clamp01(_f(mood.get("valence"), 0.5)),
        "speechiness": _clamp01(_f(mood.get("speechiness"), _clamp01((wps - 2.0) / 3.0) * 0.5)),
        "acousticness": _clamp01(_f(mood.get("acousticness"), 0.4)),
    }


def auto_dials(feat, section_type=None):
    """Dial values for dials a look leaves as None. feat = song_features(score)."""
    e, v = feat["energy"], feat["valence"]
    sp, ac = feat["speechiness"], feat["acousticness"]
    slow = _clamp01((115.0 - feat["bpm"]) / 55.0)
    fast_words = _clamp01((feat["wps"] - 2.2) / 2.0)
    d = {
        "liquid": _clamp01(0.25 + 0.45 * slow + 0.25 * ac - 0.45 * sp - 0.25 * fast_words + 0.1 * (1 - e)),
        "punch": _clamp01(0.15 + 0.6 * e + 0.25 * sp + 0.15 * fast_words - 0.2 * ac),
        "size": _clamp01(0.35 + 0.35 * e + 0.2 * v),
        "mask": _clamp01(0.9 * e * (1 - ac) - 0.25),
        "bleed": _clamp01(0.45 + 0.3 * slow + 0.2 * sp),
        "variety": _clamp01(0.2 + 0.5 * v * e + 0.2 * sp),
        "presence": _clamp01(0.35 + 0.45 * e),
    }
    if section_type in ("chorus", "drop"):
        d["presence"] = _clamp01(d["presence"] + 0.15)
        d["size"] = _clamp01(d["size"] + 0.15)
        d["punch"] = _clamp01(d["punch"] + 0.1)
    elif section_type in ("bridge", "intro", "outro"):
        d["liquid"] = _clamp01(d["liquid"] + 0.1)
        d["presence"] = _clamp01(d["presence"] - 0.1)
    return d


AUTO = "auto"

def lyric_stats(score):
    """What the lyric sheet itself says about a song (no audio needed): how much of the track is
    sung, how fast, how repetitive, how long the lines are, how many asides and exclamations."""
    score = score if isinstance(score, dict) else {}
    track = score.get("track") if isinstance(score.get("track"), dict) else {}
    lines = []
    for ln in score.get("lines") or []:
        if not isinstance(ln, dict):
            continue
        ws = [str(w.get("w", "")) for w in (ln.get("words") or []) if isinstance(w, dict)] \
            if isinstance(ln.get("words"), list) else str(ln.get("text") or "").split()
        t0, t1 = _f(ln.get("t")), _f(ln.get("e"))
        if not ws or t0 is None:
            continue
        if t1 is None or t1 <= t0:
            t1 = t0 + max(1.2, 0.38 * len(ws))
        lines.append((t0, t1, ws, ln.get("role") == "bg"))
    if not lines:
        return None
    lead = [l for l in lines if not l[3]] or lines
    words = sum(len(l[2]) for l in lines)
    sung = sum(l[1] - l[0] for l in lead)
    span = max(l[1] for l in lines) - min(l[0] for l in lines)
    dur = _f(track.get("duration")) or span or 1.0
    keys = [" ".join("".join(ch for ch in w.lower() if ch.isalnum() or ch == "'") for w in l[2]) for l in lead]
    durs = sorted(l[1] - l[0] for l in lead)
    return {
        "lines": len(lines), "words": words,
        "wps_sung": words / max(sung, 1.0),
        "wpm_track": words / max(dur, 1.0) * 60.0,
        "cover": sung / max(dur, 1.0),
        "repeat": 1.0 - len(set(keys)) / len(keys),
        "aside": (len(lines) - len(lead)) / len(lines) if len(lead) < len(lines) else 0.0,
        "exclaim": sum(1 for l in lines for w in l[2] if "!" in w or "?" in w) / len(lines),
        "line_seconds": durs[len(durs) // 2],
        "words_per_line": words / len(lines),
    }


def auto_look(score):
    """Pick a look for a song (the "Auto" look): the look of the preset that
    ``vizengine.auto_select.choose`` ranks first for this score. Deterministic. A non-empty
    ``score["colors"]`` counts as the user's palette. The stage itself uses
    ``auto_select.AutoDirector`` (settings, the room's recent picks, the date, one audio
    refinement); this is the plain entry point for tools and old callers."""
    from . import auto_select       # imports this module: keep the import here
    look = auto_select.auto_look(score)
    return look if look in LOOKS_BY_ID else DEFAULT_LOOK


HALF_LIFE = 2.0


class Director:
    """Effective dial values: override > look value > automatic, smoothed (2 s half-life)."""

    def __init__(self):
        self.look = get_look(DEFAULT_LOOK)
        self.overrides = {}
        self.feat = song_features(None)
        self.section = None
        self.values = dict(self.targets())

    def set_look(self, look, snap=False):
        self.look = look
        if snap:
            self.values = dict(self.targets())

    def set_overrides(self, d):
        for k, v in (d or {}).items():
            if k in DIAL_NAMES:
                if v is None:
                    self.overrides.pop(k, None)
                else:
                    try:
                        self.overrides[k] = _clamp01(float(v))
                    except (TypeError, ValueError):
                        pass

    def set_score(self, score):
        self.feat = song_features(score)

    def targets(self):
        auto = auto_dials(self.feat, self.section)
        out = {}
        for k in DIAL_NAMES:
            if k in self.overrides:
                out[k] = self.overrides[k]
            elif self.look["dials"].get(k) is not None:
                out[k] = self.look["dials"][k]
            else:
                out[k] = auto[k]
        return out

    def update(self, dt, section_type=None):
        self.section = section_type
        a = 1.0 - math.pow(0.5, max(dt, 0.0) / HALF_LIFE)
        for k, g in self.targets().items():
            self.values[k] += (g - self.values[k]) * a
        return self.values
