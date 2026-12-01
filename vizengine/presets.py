"""The preset catalogue and the simple settings model.

A *preset* is one selectable visual style (not a MilkDrop ``.milk`` file). It
bundles everything: the visual pool, the lyric typography and behaviour, the icon treatment, the
dials, how a four-colour palette is applied and how much the flash limiter does. Rendering data
lives in ``vizengine/looks.py`` (one look per preset, ``look`` below); this module is the public
face that Home Assistant, the hub and the preview page use.

Settings (the only thing a user sets)::

    {"type": "settings",
     "preset": "<preset id>" | "auto",
     "overlay": "auto" | "lyrics" | "icon" | "none",
     "no_lyrics_icon": bool,           # auto: a song without lyrics shows the icon (else the visual)
     "colors": ["#rrggbb", ...],        # 0 to 4 colours; empty = the preset's own colours
     "brightness": 0.0 .. 1.0}          # 0.5 = the preset as designed (default)

"auto" shows the lyrics while a song with lyrics plays and the icon when nothing plays (paused,
stopped or idle for a couple of seconds); a song without lyrics shows the icon when
``no_lyrics_icon`` is on, else only the visual. It cross-fades, never cuts (vizengine/stage).

Every field is optional in a message; a missing field keeps its current value. ``normalize`` turns
anything into a valid, complete settings dict.

Catalogue entry fields (``public_catalogue()`` is what the engine reports in ``hello``/``looks``):

    id          stable kebab-case id (the eight original looks keep their old ids)
    name        literal name saying what it looks like (and "flashy" when it is)
    description one or two plain sentences
    universal   True for the four presets that suit any good four-colour palette and every overlay
    flash       "low" | "medium" | "high"
    overlays    the overlays it supports, a subset of ("lyrics", "icon", "none", "auto")
    geometric   True for the clean-line / shape presets
"""
from __future__ import annotations

import re

import numpy as np

OVERLAYS = ("lyrics", "icon", "none", "auto")
FLASH_LEVELS = ("low", "medium", "high")
AUTO = "auto"
MAX_COLORS = 4
DEFAULT_BRIGHTNESS = 0.5

# Engine-side detail per preset (not reported publicly):
#   look        look id in vizengine/looks.py that renders it
#   palette     {"strength": 0..1, "hue_keep": 0..1}: how strongly user colours recolour the
#               picture (a luminance-ordered gradient map) and how much of the picture's own hue
#               is kept
#   limiter     "off" | "gentle" | "calm": the flash limiter for this preset
def _p(pid, name, description, *, universal=False, flash="low", geometric=False,
      strength=0.7, hue_keep=0.2, limiter="gentle", tags=None):
    out = {"id": pid, "look": pid, "name": name, "description": description,
           "universal": universal, "flash": flash, "overlays": list(OVERLAYS),
           "geometric": geometric, "palette": {"strength": strength, "hue_keep": hue_keep},
           "limiter": limiter}
    if tags:
        out["tags"] = dict(tags)     # Auto's descriptive tags (see _TAG_ROWS below)
    return out


# Picker order: the four universals, then calm pictures that fill the frame, then the
# energetic geometrics, then the type-spectacle presets (people scroll to those).
PRESETS: list[dict] = [
    _p("grid-floor", "Perspective grid floor with capital labels in its cells",
       "A receding floor grid under a dark sky with a polygon sun that rises, sets and changes shape. Capital labels sit in one floor cell.",
       universal=True, flash="low", geometric=True, limiter="off", strength=1.0, hue_keep=0.0),
    _p("wire-tunnel", "Slow wireframe tunnel with thin outlined words",
       "A tunnel of clean lines on black. Thin outlined words hold the middle, then drift outward with the tunnel.",
       universal=True, flash="low", geometric=True, limiter="off", strength=1.0, hue_keep=0.0),
    _p("ring-orbit", "Orbiting rings of dots with round words in the middle",
       "Rings of dots turn at different speeds around a dark centre. Round glossy words sit in that centre.",
       universal=True, flash="low", geometric=True, limiter="gentle", strength=1.0, hue_keep=0.0),
    _p("scope-line", "Oscilloscope curves with words that draw on like the beam",
       "A glowing figure of thin curves on black. Words are the same stroke and draw on in the dark band below the figure.",
       universal=True, flash="low", geometric=True, limiter="off", strength=1.0, hue_keep=0.0),
    _p("poly-spin", "Tumbling wireframe solids with capital letters beside them",
       "Two wireframe solids, one inside the other, tumble in a dark frame and change shape slowly. Capitals sit beside the cage.",
       flash="low", geometric=True, limiter="off", strength=0.92, hue_keep=0.10),
    _p("tidewater", "Slow flowing liquid light with rounded drifting words",
       "Slowly flowing, glowing liquid and smoke. Rounded glossy words bud off one another and drift away downstream.",
       flash="low", strength=0.92, hue_keep=0.10),
    _p("glasswork", "Light glassy letters over slow swirling colour",
       "Slow swirling colour fills the frame. Light letters with a thin bright edge sit over it and melt away.",
       flash="low", strength=0.95, hue_keep=0.08),
    _p("wave-ribbon", "Glowing waveform traces with rounded words above them",
       "Glowing oscilloscope traces run across a dark frame. Rounded words sit above the brightest trace.",
       flash="low", geometric=True, limiter="off", strength=0.92, hue_keep=0.10),
    _p("honeycomb", "Honeycomb grid that lights up in waves from the centre",
       "A flat honeycomb. Cells light in waves outward from the centre. One outlined line sits over the darker cells.",
       flash="medium", geometric=True, strength=0.92, hue_keep=0.10),
    _p("spiro-petals", "Large spirograph flower with a short line in the corner",
       "A large glowing spirograph that slowly turns and changes figure. A short line sits in the dark lower corner.",
       flash="low", geometric=True, limiter="calm", strength=0.95, hue_keep=0.08),
    _p("low-lamp", "Dim warm glow filling the frame with one quiet line",
       "A dim warm glow fills the frame. One quiet line sits low, a light walks along it, and it rises away.",
       flash="low", limiter="calm", strength=0.95, hue_keep=0.08),
    _p("drift", "Slow mirrored swirling smoke with one small quiet line",
       "Slow mirrored smoke swirls across the frame. One small quiet line sits centre-low and evaporates.",
       flash="low", limiter="calm", strength=0.95, hue_keep=0.08),
    _p("arc-rings", "Rotating rings of thick arcs with words in the open centre",
       "Thick circular arcs turn at different speeds and directions around an open dark centre. Round words sit in the centre.",
       flash="low", geometric=True, limiter="gentle", strength=1.0, hue_keep=0.0),
    _p("poly-field", "Outlined triangles and squares drifting in depth",
       "Outlined triangles and squares drift, turn and change depth on a dark field. Thin capitals sit in a gap.",
       flash="low", geometric=True, limiter="off", strength=0.92, hue_keep=0.10),
    _p("line-mandala", "Line mandala with a changing fold count and open centre",
       "A mandala of thin bars and triangles on black. The fold count changes slowly. One short outlined line sits in the dark centre.",
       flash="low", geometric=True, limiter="off", strength=0.92, hue_keep=0.10),
    _p("concentric", "Nested polygons pulsing on the beat around centred words",
       "Nested glowing polygons swell with the kick and change side count. One or two words in the centre slam on the beat.",
       flash="low", geometric=True, strength=0.92, hue_keep=0.10),
    _p("star-streak", "Stars streaking outward with slanted words flying with them",
       "Stars streak out from the centre. Light slanted words smear outward with them and disappear.",
       flash="low", geometric=True, strength=0.95, hue_keep=0.08),
    _p("kaleido-flash", "Flashy mirrored kaleidoscope with one big centred word",
       "Shapes mirrored into wedges turn round a dark centre and burst on the beat. One big word stays dead centre.",
       flash="high", geometric=True, strength=0.95, hue_keep=0.08),
    _p("sunburst", "Flashy sunburst of lines with words in the dark centre",
       "Lines radiate from an open centre and flare with the beat. One or two outlined words sit in the dark hole.",
       flash="high", geometric=True, strength=0.92, hue_keep=0.10),
    _p("square-tunnel", "Flashy glowing square tunnel that pulses on every beat",
       "Glowing square rings rush forward and flare toward white on the beat. One or two outlined words sit in the dark middle.",
       flash="high", geometric=True, strength=0.92, hue_keep=0.10),
    _p("spectrum-bars", "Mirrored spectrum bars that jump with the music",
       "Rounded bars across the lower frame jump with the music and mirror below a centre line. Bold words sit in the calm space above.",
       flash="low", geometric=True, strength=1.0, hue_keep=0.0),
    _p("marquee", "Bright playful words jumping around with one big fancy word",
       "Every phrase is a new small composition somewhere else: plain words, and one loud serif word with a gradient.",
       flash="low", strength=0.92, hue_keep=0.10),
    _p("rapids", "Fast heavy word cards over streaking lines",
       "Tight cards of heavy capitals, replaced in place, over dark pictures with bright streaks. The payoff word lands big and gold.",
       flash="medium", strength=0.95, hue_keep=0.08),
    _p("portal", "Thumping liquid blob that opens onto a second picture",
       "A liquid blob thumps with the beat and opens onto a calmer second picture. With words up, the words are windows and the blob stays outside them.",
       flash="medium", strength=0.92, hue_keep=0.10),
    _p("pressure-drop", "Giant see-through capitals that flood the screen on choruses",
       "Huge condensed capitals are windows onto a second visual. On a repeated chorus hook that visual floods the screen.",
       flash="medium", strength=0.92, hue_keep=0.10),
    # Organic presets (2026-11-30). Pools live on the look, not in pools.json.
    _p("ink-marble", "Swirling marbled ink with letters that bleed and melt",
       "Ink and paint swirl into marble veins. Soft serif letters soak into the flow, stain it, and melt away downstream.",
       flash="low", strength=0.95, hue_keep=0.08, tags={
           "short": "swirling marbled ink", "kind": "organic",
           "energy": (0.15, 0.6), "tempo": (70, 120), "valence": (0.2, 0.75),
           "warmth": 0.55, "density": 0.65, "lyrics_dense": 0.45, "lyrics_sparse": 0.85,
           "stands_alone": 0.85, "palette": 0.85,
           "genres": {"indie": 0.6, "electronic": 0.4, "ambient": 0.4, "soul": 0.3, "hard": -0.3}}),
    _p("silk-ribbons", "Glowing silk ribbons with light words drifting sideways",
       "Folds of satin move on a dark ground. A light serif line drifts with the cloth and stays up a long time.",
       flash="low", strength=0.95, hue_keep=0.08, tags={
           "short": "glowing silk ribbons", "kind": "organic",
           "energy": (0.05, 0.45), "tempo": (60, 110), "valence": (0.2, 0.8),
           "warmth": 0.6, "density": 0.35, "lyrics_dense": 0.25, "lyrics_sparse": 0.95,
           "stands_alone": 0.9, "palette": 0.85,
           "genres": {"ambient": 0.7, "soul": 0.6, "folk": 0.4, "jazz": 0.4, "edm": -0.5, "hard": -0.6}}),
    _p("fire-embers", "Flames and rising embers with words that evaporate",
       "Flames sit low and the top of the frame stays dark. Warm letters rest in that dark and lift away like sparks.",
       flash="low", strength=0.95, hue_keep=0.08, tags={
           "short": "flames and rising embers", "kind": "organic",
           "energy": (0.4, 0.85), "tempo": (80, 140), "valence": (0.15, 0.7),
           "warmth": 0.95, "density": 0.55, "lyrics_dense": 0.4, "lyrics_sparse": 0.8,
           "stands_alone": 0.85, "palette": 0.8,
           "genres": {"rock": 0.6, "hard": 0.4, "soul": 0.4, "indie": 0.3, "classical": -0.3}}),
    _p("nebula-smoke", "Soft nebula smoke with thin wide drifting words",
       "Smoke and a soft bright core drift across a dark field. Thin wide letters sit in the haze and evaporate.",
       flash="low", strength=0.95, hue_keep=0.08, tags={
           "short": "soft nebula smoke", "kind": "organic",
           "energy": (0.05, 0.5), "tempo": (55, 110), "valence": (0.15, 0.7),
           "warmth": 0.4, "density": 0.4, "lyrics_dense": 0.2, "lyrics_sparse": 0.95,
           "stands_alone": 0.9, "palette": 0.85,
           "genres": {"ambient": 0.8, "electronic": 0.5, "indie": 0.4, "classical": 0.3, "hip-hop": -0.4, "hard": -0.6}}),
    _p("bokeh", "Soft out-of-focus lights with round glowing words",
       "Discs of light drift out of focus. Round words glow softly in the middle and drift off with them.",
       universal=True, flash="low", strength=1.0, hue_keep=0.0, tags={
           "short": "soft out-of-focus lights", "kind": "organic",
           "energy": (0.1, 0.55), "tempo": (70, 120), "valence": (0.4, 0.95),
           "warmth": 0.65, "density": 0.35, "lyrics_dense": 0.3, "lyrics_sparse": 0.9,
           "stands_alone": 0.9, "palette": 1.0,
           "genres": {"pop": 0.5, "soul": 0.5, "indie": 0.4, "ambient": 0.4, "hard": -0.5}}),
    _p("lava-lamp", "Rising lava-lamp blobs with wobbling liquid letters",
       "Big soft blobs rise, merge and pinch off. Chubby letters wobble with them and pull apart the same way.",
       flash="low", strength=0.95, hue_keep=0.08, tags={
           "short": "rising lava-lamp blobs", "kind": "organic",
           "energy": (0.25, 0.7), "tempo": (75, 125), "valence": (0.3, 0.85),
           "warmth": 0.85, "density": 0.5, "lyrics_dense": 0.4, "lyrics_sparse": 0.8,
           "stands_alone": 0.85, "palette": 0.85,
           "genres": {"soul": 0.5, "electronic": 0.4, "pop": 0.4, "indie": 0.3, "hard": -0.3}}),
    _p("liquid-chrome", "Grey liquid metal with glass letters that refract it",
       "A grey liquid-metal surface fills the frame. Glass letters sit on it and bend the metal behind them.",
       flash="low", strength=0.95, hue_keep=0.08, tags={
           "short": "grey liquid metal", "kind": "organic",
           "energy": (0.2, 0.65), "tempo": (75, 130), "valence": (0.25, 0.75),
           "warmth": 0.25, "density": 0.45, "lyrics_dense": 0.4, "lyrics_sparse": 0.8,
           "stands_alone": 0.9, "palette": 0.95,
           "genres": {"electronic": 0.7, "indie": 0.4, "pop": 0.3, "ambient": 0.3, "folk": -0.3}}),
    _p("dusk-horizon", "Sun setting over a calm sea with one quiet line in the sky",
       "A sun sets and rises over minutes on a calm sea, with lit cloud bands and a glitter path on the water. One quiet line rests in the dark sky.",
       flash="low", strength=0.95, hue_keep=0.08, tags={
           "short": "sun setting over a calm sea", "kind": "organic",
           "energy": (0.0, 0.45), "tempo": (55, 105), "valence": (0.15, 0.7),
           "warmth": 0.8, "density": 0.3, "lyrics_dense": 0.2, "lyrics_sparse": 0.95,
           "stands_alone": 0.9, "palette": 0.85,
           "genres": {"ambient": 0.7, "folk": 0.5, "soul": 0.5, "jazz": 0.4, "classical": 0.4, "edm": -0.6, "hard": -0.6}}),
    _p("underwater", "Underwater light rippling over a sandy floor",
       "Light from the surface ripples over a sandy floor in a fine bright web and soft shafts slant down through teal water. Soft round words float in the open water.",
       flash="low", strength=0.95, hue_keep=0.08, tags={
           "short": "underwater light on sand", "kind": "organic",
           "energy": (0.05, 0.5), "tempo": (55, 115), "valence": (0.3, 0.85),
           "warmth": 0.45, "density": 0.4, "lyrics_dense": 0.3, "lyrics_sparse": 0.9,
           "stands_alone": 0.9, "palette": 0.85,
           "genres": {"ambient": 0.8, "electronic": 0.4, "indie": 0.4, "folk": 0.3, "classical": 0.3, "hip-hop": -0.3, "hard": -0.6}}),
    _p("window-rain", "Raindrops running down a night window",
       "Raindrops cling to a window at night and run down it, bending the out-of-focus city lights behind the glass. Rounded words sit on the glass and run down like the drops.",
       flash="low", strength=0.95, hue_keep=0.08, tags={
           "short": "rain on a night window", "kind": "organic",
           "energy": (0.0, 0.45), "tempo": (55, 110), "valence": (0.0, 0.6),
           "warmth": 0.6, "density": 0.45, "lyrics_dense": 0.35, "lyrics_sparse": 0.9,
           "stands_alone": 0.9, "palette": 0.8,
           "genres": {"indie": 0.6, "folk": 0.5, "soul": 0.5, "jazz": 0.5, "ambient": 0.5, "hip-hop": 0.1, "edm": -0.5, "hard": -0.6}}),
    _p("watercolour", "Watercolour paint blooming and bleeding on paper",
       "Pigment blooms on textured paper, bleeds wet into wet and dries with dark rims. Handwritten dark words sit on the paper.",
       flash="low", strength=0.9, hue_keep=0.12, tags={
           "short": "watercolour blooming on paper", "kind": "organic",
           "energy": (0.05, 0.5), "tempo": (60, 120), "valence": (0.35, 0.95),
           "warmth": 0.8, "density": 0.45, "lyrics_dense": 0.4, "lyrics_sparse": 0.9,
           "stands_alone": 0.85, "palette": 0.75,
           "genres": {"folk": 0.7, "indie": 0.6, "classical": 0.5, "jazz": 0.4, "soul": 0.3, "edm": -0.6, "hard": -0.7, "hip-hop": -0.3}}),
    _p("christmas-lights", "Christmas tree and twinkling lights in falling snow",
       "A lit Christmas tree on a snowy night, then strings of out-of-focus Christmas lights, with snow falling through both. The lights twinkle with the beat and the snow gusts with the music. Warm serif words.",
       flash="low", strength=0.85, hue_keep=0.15, tags={
           "short": "christmas tree and lights in snow", "kind": "organic", "seasonal": "christmas",
           "energy": (0.0, 0.85), "tempo": (55, 165), "valence": (0.3, 1.0),
           "warmth": 0.9, "density": 0.45, "lyrics_dense": 0.5, "lyrics_sparse": 0.9,
           "stands_alone": 0.95, "palette": 0.6,
           "genres": {"holiday": 1.0, "folk": 0.3, "jazz": 0.3, "soul": 0.2, "pop": 0.2, "edm": -0.3, "hard": -0.5}}),
    _p("night-flyover", "Slow helicopter glide over a city at night",
       "A slow sideways glide over a night city: lit windows, sodium streets with streams of headlights and tail-lights, blinking red roof lights, a dark river across the lower frame. Light words sit over the river.",
       flash="low", strength=0.9, hue_keep=0.12, tags={
           "short": "flying over a city at night", "kind": "organic",
           "energy": (0.1, 0.8), "tempo": (70, 140), "valence": (0.1, 0.75),
           "warmth": 0.65, "density": 0.6, "lyrics_dense": 0.5, "lyrics_sparse": 0.8,
           "stands_alone": 0.95, "palette": 0.8,
           "genres": {"hip-hop": 0.6, "electronic": 0.6, "indie": 0.4, "pop": 0.4, "soul": 0.3, "folk": -0.4, "classical": -0.4}}),
    _p("night-drive", "Rainy night drive seen through a wet windshield",
       "Driving a city highway at night in the rain: tail-lights ahead, oncoming headlights, sodium streetlights sweeping overhead, rain beading on the windshield and a wiper clearing it. A quiet line of words in the dark sky.",
       flash="low", strength=0.95, hue_keep=0.08, tags={
           "short": "rainy night drive", "kind": "organic",
           "energy": (0.1, 0.7), "tempo": (70, 135), "valence": (0.0, 0.65),
           "warmth": 0.65, "density": 0.5, "lyrics_dense": 0.5, "lyrics_sparse": 0.85,
           "stands_alone": 0.9, "palette": 0.8,
           "genres": {"electronic": 0.7, "indie": 0.6, "hip-hop": 0.5, "soul": 0.5, "rock": 0.3,
                      "pop": 0.3, "folk": -0.2, "classical": -0.4, "hard": -0.3}}),
    _p("neon-street", "Wet neon city street at night after rain",
       "A city street after rain: windows, neon signs and streetlamps mirrored in long streaks on the wet asphalt and puddles, light rain still falling. Tall condensed words hang in the sky between the buildings.",
       flash="low", strength=0.95, hue_keep=0.10, tags={
           "short": "wet neon street at night", "kind": "organic",
           "energy": (0.15, 0.8), "tempo": (70, 140), "valence": (0.1, 0.7),
           "warmth": 0.45, "density": 0.55, "lyrics_dense": 0.6, "lyrics_sparse": 0.7,
           "stands_alone": 0.9, "palette": 0.8,
           "genres": {"electronic": 0.7, "hip-hop": 0.6, "soul": 0.4, "indie": 0.4, "pop": 0.4,
                      "rock": 0.2, "jazz": 0.2, "folk": -0.4, "classical": -0.4, "holiday": -0.5}}),
    _p("storm-skyline", "City skyline across the water in a thunderstorm",
       "A night skyline across dark water in a thunderstorm: lit windows, rooftop beacons, slanted rain, reflections in the water, lightning in the clouds on the big hits. Tall condensed words above the towers.",
       flash="low", strength=0.95, hue_keep=0.08, tags={
           "short": "city skyline in a thunderstorm", "kind": "organic",
           "energy": (0.25, 0.9), "tempo": (70, 160), "valence": (0.0, 0.55),
           "warmth": 0.45, "density": 0.55, "lyrics_dense": 0.5, "lyrics_sparse": 0.8,
           "stands_alone": 0.9, "palette": 0.75,
           "genres": {"rock": 0.6, "hard": 0.5, "electronic": 0.5, "hip-hop": 0.5, "indie": 0.4,
                      "soul": 0.2, "folk": -0.2, "classical": 0.0, "ambient": 0.1}}),
    _p("starry-lake", "Milky Way over a still mountain lake",
       "The Milky Way arches over a pine ridge and a still mountain lake mirrors it. Shooting stars cross now and then and the bass ripples the lake. One quiet line rests in the dark sky.",
       flash="low", strength=0.95, hue_keep=0.10, tags={
           "short": "milky way over a mountain lake", "kind": "organic",
           "energy": (0.0, 0.55), "tempo": (50, 120), "valence": (0.1, 0.8),
           "warmth": 0.35, "density": 0.35, "lyrics_dense": 0.25, "lyrics_sparse": 0.95,
           "stands_alone": 0.95, "palette": 0.8,
           "genres": {"ambient": 0.8, "folk": 0.6, "indie": 0.5, "classical": 0.5, "electronic": 0.2, "edm": -0.5, "hard": -0.6}}),
]


# Descriptive tags for Auto (vizengine/auto_select.py; schema in docs/presets.md, Auto). Not public.
# Presets added with _p(..., tags={...}) keep their own; this table fills the original 25.
# kind, short, energy, tempo (bpm), valence, warmth, density, lyrics_dense, lyrics_sparse,
# stands_alone, palette, genre-family affinities (-1..1).
_TAG_ROWS = {
    "grid-floor": ("geometric", "neon grid floor and polygon sun", (0.35, 0.8), (90, 140), (0.4, 1.0), 0.25, 0.4, 0.75, 0.6, 0.8, 1.0,
        {"electronic": 0.9, "edm": 0.5, "pop": 0.4, "hip-hop": 0.3, "rock": 0.1, "folk": -0.6, "classical": -0.4, "soul": -0.2}),
    "wire-tunnel": ("geometric", "slow wireframe tunnel", (0.2, 0.65), (70, 130), (0.2, 0.8), 0.25, 0.35, 0.5, 0.8, 0.85, 1.0,
        {"electronic": 0.6, "indie": 0.4, "rock": 0.3, "ambient": 0.3, "folk": -0.4}),
    "ring-orbit": ("geometric", "orbiting rings of dots", (0.25, 0.7), (80, 130), (0.3, 0.9), 0.4, 0.4, 0.5, 0.75, 0.8, 1.0,
        {"pop": 0.5, "electronic": 0.5, "soul": 0.3, "indie": 0.3}),
    "scope-line": ("geometric", "glowing oscilloscope curves", (0.1, 0.55), (60, 120), (0.2, 0.8), 0.45, 0.25, 0.35, 0.9, 0.8, 1.0,
        {"ambient": 0.5, "electronic": 0.5, "jazz": 0.3, "indie": 0.3, "classical": 0.2}),
    "poly-spin": ("geometric", "tumbling wireframe solids", (0.35, 0.8), (90, 150), (0.2, 0.8), 0.25, 0.35, 0.7, 0.6, 0.75, 0.9,
        {"rock": 0.45, "indie": 0.35, "electronic": 0.4, "hard": 0.3}),
    "tidewater": ("organic", "slow flowing liquid light", (0.0, 0.5), (55, 110), (0.0, 0.7), 0.8, 0.6, 0.4, 0.9, 0.9, 0.8,
        {"ambient": 0.8, "folk": 0.6, "soul": 0.5, "indie": 0.4, "classical": 0.5, "jazz": 0.4, "edm": -0.5, "hard": -0.6, "hip-hop": -0.3}),
    "glasswork": ("organic", "glass letters over swirling colour", (0.2, 0.65), (70, 125), (0.3, 0.9), 0.65, 0.7, 0.55, 0.75, 0.7, 0.85,
        {"pop": 0.5, "indie": 0.5, "soul": 0.4, "electronic": 0.3, "folk": 0.3}),
    "wave-ribbon": ("geometric", "glowing waveform traces", (0.25, 0.7), (80, 125), (0.3, 0.9), 0.5, 0.4, 0.5, 0.75, 0.8, 0.9,
        {"soul": 0.6, "jazz": 0.5, "electronic": 0.4, "pop": 0.3}),
    "honeycomb": ("geometric", "honeycomb lighting up in waves", (0.5, 0.9), (95, 160), (0.3, 0.9), 0.3, 0.6, 0.85, 0.5, 0.7, 0.9,
        {"hip-hop": 0.8, "edm": 0.5, "electronic": 0.5, "pop": 0.3, "folk": -0.5}),
    "spiro-petals": ("geometric", "turning spirograph flower", (0.1, 0.55), (60, 120), (0.4, 1.0), 0.6, 0.25, 0.3, 0.85, 0.85, 0.9,
        {"folk": 0.5, "classical": 0.5, "ambient": 0.5, "jazz": 0.4, "world": 0.3, "hard": -0.6}),
    "low-lamp": ("organic", "dim warm glow", (0.0, 0.4), (50, 100), (0.0, 0.6), 1.0, 0.15, 0.2, 1.0, 0.7, 0.8,
        {"soul": 0.7, "folk": 0.7, "jazz": 0.7, "ambient": 0.6, "classical": 0.4, "edm": -0.7, "hard": -0.8, "hip-hop": -0.4}),
    "drift": ("organic", "slow mirrored smoke", (0.0, 0.45), (55, 110), (0.2, 0.8), 0.7, 0.5, 0.2, 0.95, 0.9, 0.8,
        {"ambient": 0.8, "electronic": 0.4, "indie": 0.4, "classical": 0.4, "folk": 0.3, "hard": -0.6, "hip-hop": -0.4}),
    "arc-rings": ("geometric", "turning rings of thick arcs", (0.3, 0.75), (85, 140), (0.3, 0.9), 0.35, 0.45, 0.45, 0.75, 0.8, 1.0,
        {"electronic": 0.6, "pop": 0.4, "indie": 0.3}),
    "poly-field": ("geometric", "drifting outlined triangles and squares", (0.25, 0.7), (80, 135), (0.4, 1.0), 0.35, 0.45, 0.6, 0.7, 0.8, 0.9,
        {"indie": 0.6, "pop": 0.4, "electronic": 0.5, "rock": 0.2}),
    "line-mandala": ("geometric", "line mandala", (0.15, 0.6), (60, 125), (0.3, 0.9), 0.5, 0.4, 0.3, 0.85, 0.9, 0.9,
        {"ambient": 0.4, "world": 0.5, "electronic": 0.4, "classical": 0.3, "jazz": 0.2}),
    "concentric": ("geometric", "nested polygons pulsing on the beat", (0.55, 0.95), (100, 150), (0.3, 1.0), 0.2, 0.5, 0.45, 0.6, 0.75, 0.9,
        {"edm": 0.8, "electronic": 0.6, "pop": 0.4, "hip-hop": 0.3, "folk": -0.6, "ambient": -0.5}),
    "star-streak": ("geometric", "stars streaking outward", (0.35, 0.85), (95, 160), (0.3, 0.9), 0.3, 0.4, 0.5, 0.7, 0.8, 0.9,
        {"electronic": 0.6, "edm": 0.4, "rock": 0.4, "indie": 0.3}),
    "kaleido-flash": ("geometric", "flashy mirrored kaleidoscope", (0.65, 1.0), (110, 175), (0.4, 1.0), 0.2, 0.8, 0.35, 0.5, 0.8, 0.9,
        {"edm": 0.9, "electronic": 0.5, "pop": 0.5, "hard": 0.3, "ambient": -0.8, "folk": -0.8, "classical": -0.6}),
    "sunburst": ("geometric", "flashy sunburst of lines", (0.72, 1.0), (110, 175), (0.4, 1.0), 0.4, 0.7, 0.35, 0.55, 0.8, 0.9,
        {"edm": 0.6, "hard": 0.6, "rock": 0.35, "pop": 0.3, "folk": -0.7, "ambient": -0.8}),
    "square-tunnel": ("geometric", "flashy pulsing square tunnel", (0.7, 1.0), (115, 180), (0.2, 0.9), 0.15, 0.7, 0.35, 0.5, 0.8, 0.9,
        {"edm": 0.9, "hard": 0.5, "electronic": 0.5, "hip-hop": 0.2, "folk": -0.8, "ambient": -0.8}),
    "spectrum-bars": ("geometric", "mirrored spectrum bars", (0.45, 0.9), (90, 150), (0.3, 1.0), 0.3, 0.5, 0.6, 0.6, 0.8, 1.0,
        {"edm": 0.6, "electronic": 0.5, "hip-hop": 0.5, "pop": 0.2, "folk": -0.4, "classical": -0.3}),
    "marquee": ("type", "playful jumping words", (0.45, 0.85), (90, 150), (0.6, 1.0), 0.5, 0.5, 0.65, 0.4, 0.2, 0.85,
        {"pop": 0.5, "indie": 0.4, "world": 0.3, "hip-hop": 0.2, "hard": -0.3, "ambient": -0.6, "classical": -0.5}),
    "rapids": ("type", "heavy word cards over streaks", (0.55, 1.0), (85, 170), (0.0, 0.8), 0.3, 0.6, 0.95, 0.3, 0.2, 0.85,
        {"hip-hop": 1.0, "hard": 0.3, "edm": 0.2, "rock": -0.3, "indie": -0.3, "pop": -0.2, "folk": -0.7, "ambient": -0.8,
         "classical": -0.6}),
    "portal": ("organic", "thumping liquid blob", (0.45, 0.9), (90, 150), (0.2, 0.9), 0.5, 0.7, 0.55, 0.6, 0.75, 0.8,
        {"electronic": 0.6, "edm": 0.5, "hip-hop": 0.4, "pop": 0.4, "soul": 0.3}),
    "pressure-drop": ("type", "giant see-through capitals", (0.62, 1.0), (100, 150), (0.3, 1.0), 0.3, 0.6, 0.4, 0.4, 0.2, 0.85,
        {"edm": 0.9, "electronic": 0.6, "pop": 0.3, "hip-hop": 0.3, "folk": -0.6, "ambient": -0.7}),
}

# built for a chorus hook that keeps coming back (Auto favours them for repetitive songs)
_HOOKS = {"pressure-drop": 1.0, "concentric": 0.5, "marquee": 0.2, "kaleido-flash": 0.3, "square-tunnel": 0.3}

for _row in PRESETS:
    _t = _TAG_ROWS.get(_row["id"])
    if _t is not None and not _row.get("tags"):
        _row["tags"] = dict(zip(("kind", "short", "energy", "tempo", "valence", "warmth", "density",
                                 "lyrics_dense", "lyrics_sparse", "stands_alone", "palette", "genres"), _t))
        if _row["id"] in _HOOKS:
            _row["tags"]["hooks"] = _HOOKS[_row["id"]]

PRESETS_BY_ID = {p["id"]: p for p in PRESETS}
DEFAULT_PRESET = "tidewater"

AUTO_ENTRY = {"id": AUTO, "name": "Auto (picks a preset for each song)",
              "description": "Chooses a preset for each song from what is known about it: genre, mood, tempo, lyrics, the season and your colours.",
              "universal": False, "flash": "medium", "overlays": list(OVERLAYS), "geometric": False}

_PUBLIC = ("id", "name", "description", "universal", "flash", "overlays", "geometric")


def get_preset(preset_id):
    return PRESETS_BY_ID.get(preset_id) or PRESETS_BY_ID[DEFAULT_PRESET]


def public_catalogue():
    """Auto first, then every preset, with only the public fields."""
    return [dict(AUTO_ENTRY)] + [{k: (list(p[k]) if isinstance(p[k], list) else p[k]) for k in _PUBLIC}
                                 for p in PRESETS]


_HEX = re.compile(r"^#?([0-9a-fA-F]{6}|[0-9a-fA-F]{3})$")


def norm_color(c):
    """'#abc' / 'abc' / '#AABBCC' -> '#aabbcc'; anything else -> None."""
    if not isinstance(c, str):
        return None
    m = _HEX.match(c.strip())
    if not m:
        return None
    h = m.group(1).lower()
    if len(h) == 3:
        h = "".join(ch * 2 for ch in h)
    return "#" + h


DEFAULT_SETTINGS = {"preset": AUTO, "overlay": "auto", "colors": [], "brightness": DEFAULT_BRIGHTNESS,
                    "no_lyrics_icon": True}


def normalize(msg, current=None):
    """A complete, valid settings dict from a (possibly partial or malformed) message.
    Fields missing from ``msg`` keep their value from ``current`` (or the defaults)."""
    out = dict(DEFAULT_SETTINGS if current is None else current)
    out["colors"] = list(out.get("colors") or [])
    msg = msg if isinstance(msg, dict) else {}
    p = msg.get("preset")
    if isinstance(p, str) and (p == AUTO or p in PRESETS_BY_ID):
        out["preset"] = p
    ov = msg.get("overlay")
    if ov == "icons":
        ov = "icon"
    if ov == "off":
        ov = "none"
    if ov in OVERLAYS:
        out["overlay"] = ov
    out["no_lyrics_icon"] = bool(out.get("no_lyrics_icon", True))
    if isinstance(msg.get("no_lyrics_icon"), bool):
        out["no_lyrics_icon"] = msg["no_lyrics_icon"]
    if "colors" in msg:
        cols = msg.get("colors")
        if isinstance(cols, str):
            cols = [c for c in cols.split(",") if c.strip()]
        if not isinstance(cols, (list, tuple)):
            cols = []
        out["colors"] = [c for c in (norm_color(x) for x in cols) if c][:MAX_COLORS]
    if "brightness" in msg:
        try:
            b = float(msg.get("brightness"))
            if b == b:
                out["brightness"] = min(1.0, max(0.0, b))
        except (TypeError, ValueError):
            pass
    return out


def effective_overlay(settings):
    """The overlay actually shown: the asked one if the preset supports it, else the closest."""
    pid = settings.get("preset")
    ov = settings.get("overlay", "lyrics")
    if pid == AUTO:
        return ov
    sup = get_preset(pid).get("overlays") or list(OVERLAYS)
    if ov in sup:
        return ov
    if ov == "auto" and "lyrics" in sup:
        # auto is lyrics and the icon taking turns: a preset that lists both can show it
        return "auto" if "icon" in sup else "lyrics"
    for alt in (("icon", "none") if ov in ("lyrics", "auto") else ("none",)):
        if alt in sup:
            return alt
    return sup[0]


LIMITER_LEVELS = ("off", "gentle", "calm")
RAMP_STOPS = 6
# Shader grade() (the user-colour branch) uses these. Change them in both places.
_RAMP_GAMMA = 0.85          # luma is bent slightly so the dark stops get a fair share of the picture
_LUMA_MATCH = 0.55          # how far the mapped colour's luma is pulled toward the pixel's luma
_LUMA_W = (0.2126, 0.7152, 0.0722)


def preset_for_look(look_id):
    """The preset whose ``look`` is ``look_id`` (the first one, when a look is shared).

    Auto uses this to follow the look it just picked: palette strength, hue keep and the
    flash limiter travel with that preset. An unknown look falls back to the default preset.
    """
    for p in PRESETS:
        if p.get("look") == look_id:
            return p
    return PRESETS_BY_ID[DEFAULT_PRESET]


def brightness_gain(b):
    """Gain applied at the end of the composite. 0.5 is exactly 1 (the picture as designed),
    0 is 0.4, 1 is 1.3. The shader then runs the same soft shoulder it always has, so the
    extra gain does not clip. This is the formula in ``composite.py``."""
    try:
        b = float(b)
    except (TypeError, ValueError):
        b = DEFAULT_BRIGHTNESS
    if b != b:
        b = DEFAULT_BRIGHTNESS
    b = min(1.0, max(0.0, b))
    t = min(b * 2.0, 1.0)
    g = 0.4 + 0.6 * t
    u = max(b * 2.0 - 1.0, 0.0)
    return g + (1.3 - g) * u


def _as_rgb(c):
    """'#abc' / '#aabbcc' / (r, g, b) in 0..1 -> float64[3], or None."""
    if isinstance(c, str):
        h = norm_color(c)
        if h is None:
            return None
        return np.array([int(h[i:i + 2], 16) for i in (1, 3, 5)], dtype=np.float64) / 255.0
    if isinstance(c, (list, tuple, np.ndarray)):
        try:
            if len(c) < 3:
                return None
            rgb = np.array([float(c[0]), float(c[1]), float(c[2])], dtype=np.float64)
        except (TypeError, ValueError):
            return None
        if not np.isfinite(rgb).all():
            return None
        return np.clip(rgb, 0.0, 1.0)
    return None


def _luma_of(c):
    return float(c[0] * _LUMA_W[0] + c[1] * _LUMA_W[1] + c[2] * _LUMA_W[2])


def _at_luma(color, target):
    """Move ``color`` toward black or white until its luma is ``target``, keeping its hue."""
    target = float(min(max(target, 0.0), 1.0))
    L = _luma_of(color)
    if abs(L - target) < 1e-7:
        return np.array(color, dtype=np.float64, copy=True)
    if target < L:
        if L < 1e-8:
            return np.full(3, target, dtype=np.float64)
        return np.clip(color * (target / L), 0.0, 1.0)
    if L >= 1.0 - 1e-8:
        return np.full(3, target, dtype=np.float64)
    t = (target - L) / (1.0 - L)
    return np.clip(color * (1.0 - t) + t, 0.0, 1.0)


def palette_ramp(colors):
    """Six-stop grade ramp, dark -> light, for up to four user colours.

    Colours are sorted by luma. The ramp is that sequence extended with a near-black low
    end (the darkest colour's hue) and a light high end (the lightest colour's hue), then
    nudged so luma strictly rises. Stops in between are the colours themselves when they
    already rise, so a four-colour palette shows all four.

    One colour is a monochrome ramp: dark, the colour, light. Two colours are a duotone.
    None when there is no usable colour. Stable: the same colours always build the same ramp.
    """
    cols = []
    for c in colors or []:
        rgb = _as_rgb(c)
        if rgb is not None:
            cols.append(rgb)
        if len(cols) == MAX_COLORS:
            break
    if not cols:
        return None
    cols.sort(key=_luma_of)
    n = len(cols)
    c0, cN = cols[0], cols[-1]
    l0, lN = _luma_of(c0), _luma_of(cN)
    dark_l = min(0.03, max(0.01, l0 * 0.22))
    if dark_l > l0 - 0.012:
        dark_l = l0 * 0.35 if l0 > 0.02 else 0.006
    light_l = max(0.94, lN)
    if light_l < lN + 0.015:
        light_l = min(0.995, lN + 0.025)
    dark, light = _at_luma(c0, dark_l), _at_luma(cN, light_l)
    if n == 1:
        c = cols[0]
        mid = l0 if 0.22 <= l0 <= 0.72 else 0.46
        stops = [dark,
                 _at_luma(c, max(dark_l + 0.03, mid * 0.45)),
                 _at_luma(c, mid),
                 _at_luma(c, mid + (0.80 - mid) * 0.55),
                 _at_luma(c, 0.88),
                 light]
    elif n == 2:
        a, b = cols
        mid_l = (_luma_of(a) + _luma_of(b)) * 0.5
        stops = [dark, a, _at_luma((a + b) * 0.5, mid_l), b,
                 _at_luma(b, (_luma_of(b) + light_l) * 0.5), light]
    elif n == 3:
        a, b, c = cols
        stops = [dark, a, b, c, _at_luma(c, min(0.90, max(_luma_of(c) + 0.08, (_luma_of(c) + light_l) * 0.5))), light]
    else:
        a, b, c, d = cols
        stops = [dark, a, b, c, d, light]
    out = [np.clip(np.asarray(s, dtype=np.float64), 0.0, 1.0) for s in stops]
    if _luma_of(out[0]) >= _luma_of(out[1]) - 1e-4:
        out[0] = _at_luma(out[0], max(0.004, _luma_of(out[1]) * 0.25))
    for i in range(1, RAMP_STOPS):
        prev = _luma_of(out[i - 1])
        # a stop of pure white must not pin every stop after it: leave a little
        # headroom for each one still to come, and let the last stop reach white
        ceiling = 1.0 - 0.012 * (RAMP_STOPS - 1 - i)
        L = _luma_of(out[i])
        if L > ceiling and ceiling > prev + 0.008:
            out[i] = _at_luma(out[i], ceiling)
            L = _luma_of(out[i])
        if L <= prev + 0.012:
            out[i] = _at_luma(out[i], min(prev + 0.02, ceiling))
            if _luma_of(out[i]) <= prev + 1e-4:
                # the previous stop is already at the ceiling: ease it down one step
                pulled = max(0.0, min(prev - 0.014, ceiling - 0.014))
                out[i - 1] = _at_luma(out[i - 1], pulled)
                out[i] = _at_luma(out[i], min(ceiling, pulled + 0.014))
    return np.stack(out, axis=0)


def _sample_ramp(ramp, t):
    """``t`` in 0..1 across the stops. The same mix the shader's ramp6 does."""
    ramp = np.asarray(ramp, dtype=np.float64)
    nseg = ramp.shape[0] - 1
    x = min(max(float(t), 0.0), 1.0) * nseg
    i = int(min(np.floor(x), nseg - 1))
    f = x - i
    return ramp[i] * (1.0 - f) + ramp[i + 1] * f


def _hue_at(hue, l):
    """``composite.py`` hue_at: the hue of ``hue`` at exactly luma ``l``."""
    hue = np.asarray(hue, dtype=np.float64)
    H = _luma_of(hue)
    t = hue * (l / max(H, 0.02))
    m = float(t.max())
    if m > 1.0:
        t = l + (t - l) * ((1.0 - l) / max(m - l, 1e-4))
    return t


def map_pixel(rgb, ramp, strength, hue_keep):
    """One pixel through the user-colour grade. Mirrors the shader (gain already applied).

    Luma picks a colour on ``ramp``. That colour keeps its hue; its luma is pulled part of
    the way (``_LUMA_MATCH``) toward the pixel so the picture's light and dark still read.
    ``hue_keep`` blends back toward the pixel's own hue at the mapped luma. ``strength`` 0
    returns the pixel unchanged. The same colours and the same pixel always give the same
    result: nothing here depends on the frame.
    """
    c = np.asarray(rgb, dtype=np.float64).reshape(3).copy()
    try:
        strength = float(strength)
    except (TypeError, ValueError):
        strength = 0.0
    try:
        hue_keep = float(hue_keep)
    except (TypeError, ValueError):
        hue_keep = 0.0
    if strength != strength:
        strength = 0.0
    if hue_keep != hue_keep:
        hue_keep = 0.0
    strength = min(1.0, max(0.0, strength))
    hue_keep = min(1.0, max(0.0, hue_keep))
    if strength <= 0.0 or ramp is None:
        return c
    l = _luma_of(c)
    t = min(max(l, 0.0), 1.0) ** _RAMP_GAMMA
    pc = _sample_ramp(ramp, t)
    pl = max(_luma_of(pc), 0.02)
    target = pl + (min(l, 1.4) - pl) * _LUMA_MATCH
    mapped = pc * (target / pl)
    kept = _hue_at(c, _luma_of(mapped))
    g = mapped * (1.0 - hue_keep) + kept * hue_keep
    return c * (1.0 - strength) + g * strength
