# Presets

A **preset** is one selectable visual style. It bundles everything: the visuals it draws from, the
lyric typography and how words arrive and leave, how the bouncing icon looks, how hard a palette
recolours the picture, and how much the flash limiter does. Nothing else needs tuning.

The catalogue lives in `vizengine/presets.py` (names, flags, palette strength, limiter);
the rendering data of each preset is a look in `vizengine/looks.py` (the original eight) or
`vizengine/looks_extra.py` (the rest); the visuals are listed per look in
`vizengine/data/pools.json`, where `@orig/<file>.milk` is one of this project's own presets in
`vizengine/data/milk/` (all original work, see the README there).

## Settings

Four things, sent to the engine as one message (every field optional, missing ones keep their
value):

    {"type": "settings",
     "preset": "<id>" | "auto",
     "overlay": "auto" | "lyrics" | "icon" | "none",
     "no_lyrics_icon": true | false,  // auto only: the icon for a song without lyrics
     "colors": ["#rrggbb", ...],      // 0 to 4; empty = the preset's own colours
     "brightness": 0.0 .. 1.0}        // 0.5 = as designed

- **Preset**: an id from the table below, or `auto`, which picks one per song (see Auto).
- **Overlay**: the song's lyrics, the bouncing icon (the DVD logo by default), nothing, or
  `auto` (the default). Every preset supports all four. Auto shows the lyrics while a song with
  lyrics plays on the room's own speaker and the icon once that has not been true for 2 s:
  paused, stopped, idle, or the room is only following music playing in another room (Music
  source Auto picked it from the house; a chosen player or the TV's own app counts as the room's). For a song
  without lyrics it shows the icon when `no_lyrics_icon` is on (the default), else only the
  visual. Nothing cuts: the words let go softly or join the line being sung, and the icon fades
  in or out over about 1.6 s. Between songs, until the next song's lyrics are known, whatever is
  up stays up.
- **Colours**: up to four. The picture is recoloured through them as a gradient map: each pixel's
  brightness picks a point on a ramp that runs from near-black through the colours (sorted from
  dark to light) to a light end, so a picture keeps its light and shade and takes the palette's
  colours. One colour gives a monochrome ramp, two a duotone. How strongly a preset takes the
  palette (and how much of its own hue it keeps) is part of the preset. Lyric ink, rims and the
  icon's colours are taken from the same palette, so text stays readable. The mapping is fixed for
  a given set of colours (no flicker) and eases over about half a second when they change. With no
  colours the preset shows its own.
- **Brightness**: 0.5 is the preset as designed, 0 about 40 % and 1 about 130 % with a soft
  shoulder. Picture and text scale together.

The engine reports the catalogue in its `hello` status and in `{"type":"looks", ..., "presets":
[...]}` (id, name, description, universal, flash, overlays, geometric; Auto's `tags` stay engine-side), and answers every
settings message with `{"type":"settings", ...current..., "look": <look shown>}`. The older
messages (`look`, `overlay`, `palette`, `calm`, `lyrics`) still work. Offline renders take the
same settings from the environment: `VIZ_SETTINGS='{"preset":"grid-floor","colors":[...]}'`.

In the preview page: the Presets panel lists every preset by name with its badges, Overlay is a
three-way switch, Colours has four swatches, "Preset's own colours" and eight ready-made palettes,
and Brightness is a slider. Keys: `[` and `]` previous/next preset, `1`-`8` the first eight in
the list, `0`/`A` Auto, `P` cycles the ready-made palettes, `+`/`-` brightness, `I` overlay, `L`
lyrics, `Space` next visual, `F` fullscreen.

## Flash

Nobody in the house is sensitive to flashing, so the flash limiter is a per-preset choice:

- **off**: no limiting.
- **gentle** (most presets): only genuine strobes are touched: an area that flashes six or more
  times a second is smoothed toward its average. Ordinary beat pulses pass.
- **calm**: the television rule (no more than three large flashes a second), as before.

The `calm` message on the Advanced panel forces calm on or off until the next settings message.
Flash level in the table is how flashy the preset looks: low, medium, or high. High ones say
"Flashy" in their name.

## The catalogue

In the order the picker lists them: the four line-art universal presets first, then calm full-frame
pictures, then the geometric ones, then the flashy ones, then the presets whose main event is the
type, then the organic presets and the Christmas preset (26 to 34). Every name is at most 60 characters (a Home Assistant select and the TV menu's two lines).

| # | id | Name | Flash | What it looks like |
|---|---|---|---|---|
| 1 | grid-floor | Perspective grid floor with capital labels in its cells | low | **Universal.** A receding floor grid under a dark sky with a polygon sun that rises, sets and changes shape. Capital labels sit in one floor cell. |
| 2 | wire-tunnel | Slow wireframe tunnel with thin outlined words | low | **Universal.** A tunnel of clean lines on black. Thin outlined words hold the middle, then drift outward with the tunnel. |
| 3 | ring-orbit | Orbiting rings of dots with round words in the middle | low | **Universal.** Rings of dots turn at different speeds around a dark centre. Round glossy words sit in that centre. |
| 4 | scope-line | Oscilloscope curves with words that draw on like the beam | low | **Universal.** A glowing figure of thin curves on black. Words are the same stroke and draw on in the dark band below the figure. |
| 5 | poly-spin | Tumbling wireframe solids with capital letters beside them | low | Two wireframe solids, one inside the other, tumble in a dark frame and change shape slowly. Capitals sit beside the cage. |
| 6 | tidewater | Slow flowing liquid light with rounded drifting words | low | Slowly flowing, glowing liquid and smoke. Rounded glossy words bud off one another and drift away downstream. |
| 7 | glasswork | Light glassy letters over slow swirling colour | low | Slow swirling colour fills the frame. Light letters with a thin bright edge sit over it and melt away. |
| 8 | wave-ribbon | Glowing waveform traces with rounded words above them | low | Glowing oscilloscope traces run across a dark frame. Rounded words sit above the brightest trace. |
| 9 | honeycomb | Honeycomb grid that lights up in waves from the centre | medium | A flat honeycomb. Cells light in waves outward from the centre. One outlined line sits over the darker cells. |
| 10 | spiro-petals | Large spirograph flower with a short line in the corner | low | A large glowing spirograph that slowly turns and changes figure. A short line sits in the dark lower corner. |
| 11 | low-lamp | Dim warm glow filling the frame with one quiet line | low | A dim warm glow fills the frame. One quiet line sits low, a light walks along it, and it rises away. |
| 12 | drift | Slow mirrored swirling smoke with one small quiet line | low | Slow mirrored smoke swirls across the frame. One small quiet line sits centre-low and evaporates. |
| 13 | arc-rings | Rotating rings of thick arcs with words in the open centre | low | Thick circular arcs turn at different speeds and directions around an open dark centre. Round words sit in the centre. |
| 14 | poly-field | Outlined triangles and squares drifting in depth | low | Outlined triangles and squares drift, turn and change depth on a dark field. Thin capitals sit in a gap. |
| 15 | line-mandala | Line mandala with a changing fold count and open centre | low | A mandala of thin bars and triangles on black. The fold count changes slowly. One short outlined line sits in the dark centre. |
| 16 | concentric | Nested polygons pulsing on the beat around centred words | low | Nested glowing polygons swell with the kick and change side count. One or two words in the centre slam on the beat. |
| 17 | star-streak | Stars streaking outward with slanted words flying with them | low | Stars streak out from the centre. Light slanted words smear outward with them and disappear. |
| 18 | kaleido-flash | Flashy mirrored kaleidoscope with one big centred word | high | Shapes mirrored into wedges turn round a dark centre and burst on the beat. One big word stays dead centre. |
| 19 | sunburst | Flashy sunburst of lines with words in the dark centre | high | Lines radiate from an open centre and flare with the beat. One or two outlined words sit in the dark hole. |
| 20 | square-tunnel | Flashy glowing square tunnel that pulses on every beat | high | Glowing square rings rush forward and flare toward white on the beat. One or two outlined words sit in the dark middle. |
| 21 | spectrum-bars | Mirrored spectrum bars that jump with the music | low | Rounded bars across the lower frame jump with the music and mirror below a centre line. Bold words sit in the calm space above. |
| 22 | marquee | Bright playful words jumping around with one big fancy word | low | Every phrase is a new small composition somewhere else: plain words, and one loud serif word with a gradient. |
| 23 | rapids | Fast heavy word cards over streaking lines | medium | Tight cards of heavy capitals, replaced in place, over dark pictures with bright streaks. The payoff word lands big and gold. |
| 24 | portal | Thumping liquid blob that opens onto a second picture | medium | A liquid blob thumps with the beat and opens onto a calmer second picture. With words up, the words are windows and the blob stays outside them. |
| 25 | pressure-drop | Giant see-through capitals that flood the screen on choruses | medium | Huge condensed capitals are windows onto a second visual. On a repeated chorus hook that visual floods the screen. |
| 26 | ink-marble | Swirling marbled ink with letters that bleed and melt | low | Ink and paint swirl into marble veins in indigo, teal and plum. Soft serif letters stain the flow and melt away downstream. |
| 27 | silk-ribbons | Glowing silk ribbons with light words drifting sideways | low | Folds of glowing satin wave across a dark ground. One light serif line rides the cloth and stays up a long time. |
| 28 | fire-embers | Flames and rising embers with words that evaporate | medium | Smoky flames surge up from the bottom with the music; the top stays dark. Warm words rest there and lift away like sparks. |
| 29 | nebula-smoke | Soft nebula smoke with thin wide drifting words | low | Violet nebula glow and smoke on a dark field. Thin, wide letters sit in the haze and evaporate. |
| 30 | bokeh | Soft out-of-focus lights with round glowing words | low | **Universal.** Soft out-of-focus discs of light drift at several depths on a dark ground and twinkle. Round glowing words in the middle. |
| 31 | lava-lamp | Rising lava-lamp blobs with wobbling liquid letters | low | Amber wax rises, stretches and pinches off in dark liquid. Chubby letters wobble with it. |
| 32 | liquid-chrome | Grey liquid metal with glass letters that refract it | low | A grey liquid-metal surface with soft folds fills the frame (a palette paints it). Glass letters bend the metal behind them. |
| 33 | dusk-horizon | Glowing dusk horizon with one quiet line in the sky | low | A glowing orange band on a dark horizon, reflected below. One quiet serif line rests in the sky and lifts away. |
| 34 | christmas-lights | Christmas tree and twinkling lights in falling snow | low | **Christmas.** A lit Christmas tree on a snowy night, and strings of out-of-focus Christmas lights, with snow falling through both. Lights twinkle with the beat, snow gusts with the music. Warm serif words in the dark sky. |
| 35 | night-flyover | Slow helicopter glide over a city at night | low | A tilted aerial glide over a night city: lit towers, sodium streets with headlights and tail-lights, blinking roof beacons, a dark river. Light words over the river. |
| 36 | night-drive | Rainy night drive seen through a wet windshield | low | Tail-lights ahead, oncoming headlights, streetlights sweeping overhead, rain beading on the glass and a wiper clearing it. One line in the dark sky. |
| 37 | neon-street | Wet neon city street at night after rain | low | Eye-level street of lit windows and letterless neon signs, all mirrored in the wet asphalt and puddles, light rain falling. Tall condensed capitals in the sky slot. |
| 38 | storm-skyline | City skyline across the water in a thunderstorm | low | A skyline across dark water under rolling storm clouds; lightning lights a patch of cloud on strong hits (local, refractory). Capitals above the towers. |
| 39 | starry-lake | Milky Way over a still mountain lake | low | The Milky Way over a pine ridge, mirrored in a still lake, with a campfire; a shooting star on an onset at most every 8 s, bass ripples the lake. One quiet serif line. |

**Universal** presets look right with any good four-colour palette and with lyrics, the icon or
neither. The first four are line art on a dark ground with several brightness tiers, so a gradient
map lands on every colour, and their ink comes from the palette's light and dark ends. Bokeh is the
one flowing universal: soft discs on a dark ground at several brightnesses, which takes every
palette the same way (it held up in the full matrix, `out/looks/universal_bokeh.jpg`). Review sheet:
`out/looks/universal_<id>.jpg` (own colours and eight palettes: warm, cool, pastel, neon,
earthy, monochrome, complementary, dark jewel; rows lyrics, icon, none).

Every preset takes a user palette (palette strength 0.85 to 1.0, own hue kept 0.15 at most;
`out/looks/palettes_all.jpg`). The geometric presets draw from this project's own presets in
`vizengine/data/milk/`, most with two pictures that alternate at song sections, and each evolves
on its own slow clock (fold count, figure, layout) so a five-minute song does not hold one
figure. The calm presets (low-lamp, drift, marquee, scope-line, star-streak) breathe their
brightness gently with the bass (`pulse` in the look). Presets whose words sit in a hole of the
picture (sunburst, arc-rings, line-mandala, square-tunnel, kaleido-flash, concentric) wrap and
shrink the words to fit the hole (`max_w`).

### The organic presets and the Christmas preset (26 to 34)

Added for variety beside the geometric presets. They are defined in
`vizengine/looks_organic.py` with their pools on the look (not in `pools.json`). Pack members were
found with `vizengine/tools/organic.py` (an organic census of the 3388 presets in the pack's
flowing families: soft gradients, little thin-line content, smooth large-area motion; the tool
writes `vizengine/data/census_organic.json`, which is not in git), viewed in engine renders, and kept only when they also met
the reactivity floor on their own (`python -m vizengine.tools.reactivity --one <id> --milk <file>`).
Three pictures are original (`org-bokeh-drift`, `xmas-snowy-night`, `xmas-string-lights`, see
`vizengine/data/milk/README.md`). Each has its own type: bleeding serif ink on the marble, a light
serif that rides the silk, warm sans words that evaporate over the fire, thin wide letters in the
nebula, round glowing words in the bokeh, chubby wobbling letters in the lava lamp, glass letters
on the chrome, a quiet serif line in the dusk sky, and candle-warm Fraunces words with gold focus
words in the Christmas preset.

The Christmas preset alternates a snowy night with a lit tree and a close-up of Christmas string
lights at song sections. It keeps its own red, green and gold (barely graded) and still takes a
palette. It is tagged `seasonal: "christmas"` for Auto. With nothing playing it stays gently alive
(snow falls, lights twinkle on their own clocks), so it can sit on a TV for hours.

Tried and cut: watercolour paint blooms (the best-looking member ignored the music; the others
showed blocky artefacts), underwater light (posterised, below the reactivity floor), and original
rain-on-glass, underwater caustics, aurora and lava-lamp pictures (not convincing at the time;
later versions of some are in the catalogue).

Flash levels are measured, not guessed: `vizengine/tools/flashmeter.py` counts, on the finished
picture and with no code shared with the limiter, the share of the frame flashing more than three
times a second. The three "Flashy" presets measure 0.42 to 0.43 on real audio; every other preset
is under 0.18. When nothing is playing, every preset runs the calm rule.

### The realistic night scenes (35 to 39)

In the spirit of the pack's aerial city (`martin - city lights`, in `pressure-drop`) and its
rainy window. All five are original procedural pictures (none reuses
martin's code or technique; see `vizengine/data/milk/README.md`), defined in
`vizengine/looks_organic.py` like the organic presets. Each passed the reactivity floor on real
songs, measured flash area 0.00, and at 2160p costs about what `window-rain` does.

## Auto

`auto` chooses a preset for each song from everything known about it, and says why in plain
words: "slow, warm, sparse lyrics, 1970s soul: dim warm glow". The reason is shown next to the
preset name on the preview page, in `/api/state` (`auto` for the preview, `rooms.<room>.auto` for
each room: `{preset, name, reason, refined, source}`), and in Home Assistant as attributes of the
room's *Current preset* sensor (`picked`, `picked_id`, `reason`). The engine reports it in its
`stats` status as `auto`.

**What it knows about a song** (`portal/songinfo.py`, gathered once per track and cached in
`cache/songinfo/`; each source optional, offline skips the network quietly):

- Music Assistant: genres, moods and styles of the track, its album and its artist (for a Plex
  library they live on the album and artist items, from AllMusic via TheAudioDB; the track item
  has almost none), album year and type, Spotify popularity, explicit flag. Read commands only (`music/item` with `allow_update_metadata=False`).
- MusicBrainz, only when MA has fewer than two genres: artist genres and recording tags (one
  request a second, User-Agent `tv-visualizer/0.1`, artist/title/album only).
- The audio: tempo and its confidence, energy, dynamics, brightness, percussiveness, bass and vocal
  share, first 30 s against the rest (`vizengine/songaudio.py`). The engine analyses the first 30 s
  it holds (it is about 12 s ahead of the picture), and after a full play writes the whole track's
  features to `cache/audiofeat/`, which the next play of that song starts from.
- The lyric sheet: whether there are lyrics, timing tier, words per sung second, repetition and
  chorus share, language, lyric valence.
- Context: the date (Christmas season is 25 November to 6 January), time of day, this room's
  recent Auto picks, the room's flash ceiling, and the user's colours and overlay.

Genres and styles are folded into fourteen families (hip-hop, edm, electronic, pop, rock, hard,
indie, folk, soul, jazz, classical, ambient, world, holiday) with weights; AllMusic moods map to
energy and valence.

**How it chooses** (`vizengine/auto_select.py`). The song becomes a profile: energy, tempo,
valence, warmth (acoustic and organic against electronic), aggression, lyric density and
repetition, genre families, era, Christmas likelihood, each with a confidence (heard audio beats
mood tags, which beat genre priors, which beat the lyric sheet, which beat a tempo guess). Every
preset carries descriptive tags (`tags` in `presets.py`: what you see in a few words, kind
organic/geometric/type, the energy, tempo and mood ranges it suits, warmth, visual density, how
well it carries dense or sparse lyrics, how it stands with no text, how well it takes a palette,
genre-family affinities, and `seasonal: "christmas"` for the Christmas preset). Each preset scores
a weighted sum of fits, each fit times the confidence of what it rests on (`WEIGHTS` in
`auto_select.py`, every weight commented): energy 2.0, tempo 1.0, valence 0.8, warmth 1.2, genre
1.5, lyrics 1.0 (dense/sparse match with lyrics showing, otherwise how it stands without text),
a chorus hook 1.0 for presets built on one (tag `hooks`; needs a repetitive song with words on
screen), palette 1.2 and universal +0.3 when the user has set colours, flashy presets helped by
loud aggressive songs and held back on calm ones, and -1.5 for a "type" preset (the words are the
show) when no words are on screen. Energy, warmth and aggression blend every source by confidence
(audio loudness alone cannot tell a loud ballad from a loud punk song). Presets flashier than the room allows
(`config/rooms.json`: `{"rooms": {"<room>": {"auto_flash_max": "low|medium|high"}}}`, default
high) are not considered.

- **Christmas.** The preset tagged `seasonal: "christmas"` wins for a Christmas song (title, album,
  holiday genre, a list of well-known Christmas titles, theme words) from 25 November to 6 January,
  is merely more likely for one outside that window, and is kept off ordinary songs. Words with
  everyday uses ("Holiday", "Santa Monica", "Snow") only nudge, and "christmas" in an artist's
  biography is weak evidence. Out of season the Christmas preset is damped for every song.
- **Era.** The decade appears in the reason only for a real album or single; a compilation's
  year is when the compilation came out.
- **Variety.** A preset picked in the last six songs in this room loses points (most for the
  newest), three picks of one kind in a row push toward the other kind, and within an album the
  kind alternates gently.
- **Deterministic.** The same song, settings and room history give the same pick; ties are broken
  by a fixed per-song hash.
- **No flapping.** The pick follows the best information for the first 8 s of a song (the lyric
  sheet and song facts land within a second or two), then holds. Once 20 s of real audio are in,
  it may change once, at a section boundary between 15 s and 100 s, and only if the audio makes a
  clearly better pick (by 0.6). A song whose whole-track audio is cached decides once at the start.
  The status says how much audio it heard (`heard`, seconds) and whether it refined (`source`:
  metadata, audio or cached-audio).

`scripts/auto_eval.py` runs the selector over your library's tracks and writes a table of track,
features, pick and reason (to `out/`).

## Music reactivity

Every preset follows the music in three ways: beat pulses that land on the onset frame, the
picture's brightness following the song's dynamics (a loud chorus up to 15 % brighter than a quiet
verse; calm presets 22 %), and preset-specific mappings (treble sparkle, bass scale). Measured by
`vizengine/tools/reactivity.py`, which renders a preset exactly as the settings message sets it and
scores the finished picture against the audio:

- **pulse**: correlation of the picture's frame-to-frame change with the music's onsets at a lag of
  0-3 frames; **lag**: the best lag over -6..+12 frames (0-2 is on the beat);
- **follow**: correlation over 2 s windows of loudness with activity or brightness;
- **score** = 100 x (0.6 x min(1, pulse / 0.45) + 0.4 x min(1, follow / 0.7)).

Floor: **35 on each of four real songs** of different character (fast pop, German industrial
rock, fast rap and slow dream pop; 30 s from 25 s; captured locally, not shipped) and **50 on the
bundled test signal** (kick pattern with a quiet verse, loud chorus and a drumless bridge).
`vizengine/tests/test_reactivity_floor.py` fails if any catalogue preset, new ones included,
falls under the test-signal floor or pulses off the beat.

Before and after the reactivity work; real songs per song, then min / mean:

| preset | before min / mean | fast pop | German rock | fast rap | dream pop | after min / mean | best pulse | test signal before → after |
|---|---|---|---|---|---|---|---|---|
| grid-floor | 38 / 51 | 83 | 71 | 74 | 79 | 71 / 77 | 0.49 | 51 → 92 |
| wire-tunnel | 2 / 18 | 58 | 81 | 75 | 92 | 58 / 76 | 0.49 | 28 → 100 |
| ring-orbit | 26 / 37 | 60 | 69 | 67 | 77 | 60 / 68 | 0.63 | 37 → 100 |
| scope-line | 30 / 58 | 67 | 60 | 85 | 61 | 60 / 68 | 0.47 | 81 → 100 |
| poly-spin | 60 / 77 | 60 | 100 | 83 | 94 | 60 / 84 | 0.65 | 60 → 100 |
| tidewater | 46 / 66 | 71 | 81 | 100 | 74 | 71 / 82 | 0.58 | 100 → 100 |
| glasswork | 16 / 38 | 55 | 83 | 68 | 80 | 55 / 72 | 0.52 | 65 → 81 |
| wave-ribbon | 72 / 84 | 72 | 96 | 90 | 78 | 72 / 84 | 0.42 | 100 → 100 |
| honeycomb | 70 / 76 | 60 | 97 | 77 | 72 | 60 / 76 | 0.57 | 96 → 100 |
| spiro-petals | 32 / 50 | 60 | 60 | 78 | 81 | 60 / 70 | 0.71 | 60 → 100 |
| low-lamp | 29 / 47 | 46 | 72 | 74 | 75 | 46 / 67 | 0.46 | 24 → 65 |
| drift | 29 / 48 | 36 | 59 | 59 | 72 | 36 / 56 | 0.44 | 43 → 65 |
| arc-rings | 22 / 40 | 60 | 89 | 88 | 94 | 60 / 83 | 0.71 | 92 → 100 |
| poly-field | 17 / 41 | 60 | 75 | 62 | 59 | 59 / 64 | 0.59 | 91 → 98 |
| line-mandala | 27 / 64 | 60 | 89 | 71 | 72 | 60 / 73 | 0.57 | 82 → 100 |
| concentric | 50 / 62 | 60 | 77 | 81 | 76 | 60 / 74 | 0.59 | 67 → 100 |
| star-streak | 7 / 21 | 62 | 96 | 75 | 86 | 62 / 80 | 0.75 | 38 → 100 |
| kaleido-flash | 15 / 36 | 60 | 85 | 60 | 58 | 58 / 66 | 0.67 | 78 → 100 |
| sunburst | 27 / 54 | 54 | 54 | 77 | 53 | 53 / 60 | 0.51 | 42 → 100 |
| square-tunnel | 13 / 34 | 56 | 97 | 68 | 92 | 56 / 78 | 0.62 | 40 → 100 |
| spectrum-bars | 78 / 85 | 85 | 93 | 77 | 90 | 77 / 86 | 0.64 | 86 → 100 |
| marquee | 25 / 40 | 60 | 69 | 60 | 71 | 60 / 65 | 0.52 | 35 → 66 |
| rapids | 32 / 46 | 51 | 60 | 49 | 41 | 41 / 50 | 0.19 | 41 → 82 |
| portal | 32 / 63 | 76 | 95 | 100 | 65 | 65 / 84 | 0.60 | 89 → 100 |
| pressure-drop | 23 / 44 | 83 | 59 | 74 | 70 | 59 / 72 | 0.53 | 36 → 100 |

Rapids' own cards carry its rhythm; its pictures (dark streaks) pulse weakly, so its score comes
from following the dynamics. Drift and Low Lamp are calm by design and react gently.

    .venv/bin/python -m vizengine.tools.reactivity                      # the table (four songs)
    .venv/bin/python -m vizengine.tools.reactivity --synthetic          # the test signal
    .venv/bin/python -m vizengine.tools.reactivity record --preset ID [--song SLUG] [--mode real|meta|idle|paused] [--milk FILE]
        # per-frame trace (what projectM was fed, its bass/mid/treb, stage features, picture
        # response) and a contact sheet; VIZ_CLOCK_OFFSET=7200 runs it as on a 2-hour-old engine

What was wrong (all fixed):

- projectM resets q1..q32 every frame, so the original presets' smoothing, beat decay and energy
  never worked: the "beat" was an on/off flicker, "energy" raw bass jitter.
- 20 phases were `time x (a rate that follows the music or an evolving stage)`. On an engine that
  has run for hours every small change became a jump (kaleido-flash strobed from it even fresh).
- Pack presets in eight looks' pools that barely react (scores 0-20) were replaced by measured
  look-alikes; members that blow out to white or die to black with nothing playing were dropped.
- projectM's levels are relative to the last ~4 s, so no preset could tell a quiet verse from a
  loud chorus: the engine now measures loudness within the song and scales brightness by it.

## Nothing playing, paused, gaps, metadata only

The engine decides one drive state per frame (`feats["drive"]`):

| State | When | What the picture gets |
|---|---|---|
| real | the frame's audio is stored | the music |
| gap | playing and real audio is expected but not there yet (start of a track, 0.2-0.4 s after a seek, a resume, a dropout) | a calm tone bed, eased from the music's last level; no onsets; real audio cross-fades back in over 0.25 s without a false hit |
| paused | a track is loaded, transport stopped | the calm bed; the lyrics on screen let go at once (soft release) and the phrase being sung re-forms on resume; the picture keeps moving slowly |
| idle | nothing loaded | the calm bed; no lyrics; flashy presets run the calm flash rule; each picture is held at least 150 s |
| meta | playing with no audio at all (a room that cannot be grouped, Spotify played on the TV) | a synthetic drive: tempo from Music Assistant, level from the song's sections and lyric density; a kick on the beat only when the lyric timings agree on a phase, otherwise a smooth swell at the tempo with no onsets |

The calm bed is a deterministic chord of steady partials (no noise), so projectM's levels stay
near 1.0 and change smoothly; it folds its clock every 210 s, so hours of idle cannot drift.
Checked on all 25 presets for 60 s paused and 10 minutes idle (sheets under
`out/reactivity/states/`): no frozen frame, no blow-out to white, no decay to black, no pulsing.
Spectrum bars sit at a low, slowly undulating level when nothing plays.

Beat phase for the stage (portal thump, icon bounce) comes from the score's beat times when the
silent player supplied them, otherwise from a beat tracker on the stored audio (12 s look-ahead
live); on seven captured songs its beats land as well as the best fixed grid at that tempo.

## Review sheets

    .venv/bin/python -m vizengine.tools.catalogue sheets [--only id,id] [--fresh]   # out/looks/<id>.jpg
    .venv/bin/python -m vizengine.tools.catalogue overview                          # out/looks/catalogue.jpg
    .venv/bin/python -m vizengine.tools.catalogue matrix                            # out/looks/universal_<id>.jpg
    .venv/bin/python -m vizengine.tools.catalogue palettes --only <id>              # any preset x 8 palettes

Per-preset sheet rows: lyrics on the demo song and three captured songs, then the icon, then
neither (a different visual from the pool per row).

Motion and liveliness (frames at the engine's frame rate, so springs and entrances are as seen):

    .venv/bin/python -m vizengine.tools.audit suite [--only id,id] [--colors "#a,#b,#c,#d"] [--tag _x]
        # out/audit/suite_<id>.jpg: 8 frames 0.4 s apart across a section change, rows: lyrics on
        # the demo and four real songs, icon, none, metadata-only (no audio), idle
    .venv/bin/python -m vizengine.tools.audit --preset ID --song SLUG --start S --seconds 4 --every 2 [--mp4] [--milk FILE]
    .venv/bin/python -m vizengine.tools.flashmeter [--only id,id] [--audio real|meta|idle]
        # flash area, brightness, motion, how much the picture follows the music

The sheets hold lyric text, so they stay in `out/` and out of version control.

## Known limits

- Judged mostly from offline stills and short real-time clips, then on a few TVs.
- Kaleido-flash measured 0.43 flash area only because of a bug (its spin jumped on every beat);
  fixed, it now flares its shards white on the beat and measures 0.06. Its name still says
  "Flashy"; the catalogue's flash level was not changed by the reactivity work.
- A single very long word in a hole preset (sunburst, line-mandala) can be set small: it cannot
  wrap, and the hole is narrow.
- Marquee phrases larger than the dark margin round its picture still cross the bright surface.
- Palette strength per preset was set by eye on eight palettes; an unusual palette (four near-equal
  greys, two near-identical colours) gives a flat picture, as it should.
- The pastel and earthy palettes show fewer distinct colours on thin line art than on filled
  pictures, because thin lines cover few brightness levels.
