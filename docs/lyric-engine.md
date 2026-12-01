# Lyric engine

How the lyrics are timed, placed and drawn on top of the projectM picture. This started as a
design document and is kept as the reference for how the stage works; sections note where the
build differs.

## Rules

- **Procedural.** Every motion is a function of the song score, the audio, the current visual and
  the room. Nothing is keyframed per song.
- **The text does not take a chunk out of the picture.** No plates, boxes or dimming. A testable
  form: mean brightness near the text changes by no more than 2% with lyrics on versus off.
- **It goes both ways.** The text bleeds into the visual, and the visual flows around the text.
- **Letters can be a window** onto a second, alternate visual.
- **Automatic first.** HA exposes a few biases, not a control panel.
- **Optional.** One switch turns lyrics off.

## What the reference videos do

Twenty-six videos were studied frame by frame: the three linked ones, four by Bill Wurtz and
nineteen from the playlist. Audio was not analysed, so timing against the vocal is inferred.

| Finding | What the engine takes from it |
|---|---|
| Words pop in fast (0 to 200 ms); the flowing feel comes from the exit and from outlines that never sit still | Entrances are quick. Liquidity lives in joins, holds and exits. |
| Words build up into a phrase, then the phrase leaves as one unit (12 of 19 playlist videos) | The phrase is the unit of composition. |
| One payoff word per phrase is 2 to 3 times larger; setup words are small and plain | An emphasis score per word and three size classes. |
| Liquid collective exit: the phrase smears into a blob, splats and throws droplets in about 375 ms | The Release primitive. |
| Bill Wurtz: a fresh composition every 1.5 to 2.7 s, hard pops, colour that never rests on the payoff word, a second font as punctuation, asides small and rotated in a corner | A "composition per phrase" policy with a seeded palette and placement. |
| Fast rap: 2 to 4 word cards replaced in place at about 3 per second, never accumulated | Card mode above about 3.5 words per second. |
| Instrumental gaps show no text | An idle drop, or nothing. |
| Text placed inside the picture (labels, imagery inside letters, a faint distorted echo of the lyric in the background) | Burn-in, Window and Deflect. |
| Mid-size text over busy imagery appears nowhere. Text is either small on a dark field or huge over a darkened one | The hard case. Huge words here must be see-through (filled with the second visual), because darkening is ruled out. |

Things the studies flag as dated, which the engine avoids by default: a new font for every line,
whip-pans and 90-degree turns all song, random tilts, rainbow per-word colour, typewriter effects,
clip-art, full-screen flashes per word.

## Pipeline

1. **Planner (CPU, two bars ahead).** Splits the lyric into phrases (a gap under one beat joins
   words; at most 8 words), scores emphasis, assigns size classes, and places each phrase by
   searching an 8×8 grid for the quietest cells of the visual. Layout templates: Line, Stack, Card,
   Hero.
2. **Glyphs.** HarfBuzz shaping and FreeType rasterising with a variable font, every frame.
   *Measured:* 0.05 ms for 11 glyphs at 200 px, so weight and width can animate freely. A distance
   field is rebuilt only when the phrase changes.
3. **Field texture (960×540):** distance to the nearest letter edge, age, emphasis, mask weight.
   Everything downstream reads this one texture.
4. **Visual A** (the main preset) at output resolution. Its warp shader samples the field, so the
   flow parts around the words, and the letter edges are burned into its feedback buffer.
5. **Visual B** (the alternate). By default an album-art gradient or a delayed, hue-rotated copy
   of A. A second projectM instance at 640×360 only where the machine has measured headroom.
6. **One composite pass:** B through the mask, the letter core and rim, the room colour grade,
   then conversion for the encoder.

## Primitives

Eight parameterised behaviours. Named looks are settings of these, not separate code.

| Primitive | What it does | Driven by |
|---|---|---|
| **Appear** | A spring timed to arrive on the sung onset. One dial runs from hard pop to condensing out of the picture. | Onset time, timing confidence, beat length |
| **Join** | Consecutive words merge through a neck, like droplets touching. | How legato the gap between words is |
| **Stretch** | A held word widens along the font's width axis; with pitch data it lifts and wavers. | Word duration, sustain, pitch |
| **Emphasise** | Size class, a short slam, fill from visual B. | Emphasis score, downbeats, energy |
| **Release** | The phrase lets go: springs release, the letters are handed to the visual's own motion and burned in. Blob collapse and slow melt are the two ends of one dial. | Phrase end, gap to the next phrase, arousal |
| **Window** | Letters reveal visual B. The mask radius runs from nothing, to the payoff word, to the full screen, so a chorus reveal is the same primitive. | Mask amount, section, how different A and B are |
| **Deflect** | The visual's flow bends around the letters. | Distance field, preset motion |
| **Idle** | A drop that drifts on the flow during instrumental gaps and re-forms where the next phrase will start. | Vocal gaps longer than two bars |

Continuity rules that make it read as flowing:

- Every value is a spring that restarts from its current position and velocity. Nothing resets to
  zero.
- One "caret" spring per line carries momentum from word to word; the next word inherits it.
- Letters shared between consecutive phrases slide to their new places instead of disappearing.
  (Not built.)
- A phrase that is followed closely by the next one releases in the time it has; a slow release is
  compressed, not cut off.
- A payoff word landing sends one displacement ring through the picture (no added light, so the
  brightness rule holds).
- One vocabulary per song. It changes only at section boundaries.
- A repeated chorus keeps its treatment, slightly stronger each time.

## Staying legible without a plate

In the order the engine spends them:

1. **Placement.** Put the phrase where the visual is quietest.
2. **Polarity.** Light text on dark regions, dark on light, with hysteresis so it does not flicker.
3. **A thin rim of the opposite polarity.** Any background has at least about 4.6:1 contrast
   against either white or black, so fill plus opposite rim is readable on a flat field. This says
   nothing yet about textured, moving, encoded video.
4. **Deflection.** The visual's motion goes around the letters.
5. **Local detail suppression, capped.** Within a narrow band around the letters the picture is
   swapped for its own blur. Mean brightness is unchanged, so nothing is dimmed. At full strength
   over a five-line stack this becomes a frosted rectangle, so it is capped at half strength and
   used last. Whether it is acceptable at all is an open question.

Colour is decoration; contrast comes from brightness. *Measured:* a 4-pixel stroke that differs
from its background only in hue keeps 60% of its contrast at 15 Mbps, while a white one keeps 88%
even when moving fast.

Limits that follow from encoding at 4K: moving strokes at least 4 px wide, coloured rims 6 to 8 px
and always with a brightness difference, text slower than about 20 px per frame, no entrance on the
frame of a preset change.

## Automatic direction

Each of the three inputs owns one kind of decision:

- **The song** sets structure: phrase rhythm, how liquid or punchy, which vocabulary.
- **The visual** sets size, placement and how much burn-in it can carry, from measured brightness,
  busyness and how long it retains a burned mark.
- **The room** sets colour and intensity, from the HA lights.

Six dials are computed from features: liquid, punch, size contrast, mask, bleed, variety. For
example, slow acoustic songs with low speechiness raise liquid; high arousal and danceability raise
punch. The seed is the track, so a song looks the same each time it plays. An optional language
model pass, cached per lyric, returns tags only (themes, shouted words, tone), never numbers.

Full-screen events need two signals: a section label and a repeated-lyric match. Section detection
alone is not reliable enough.

As built (2026-11-30), the preset itself is chosen by `vizengine/auto_select.py` when the preset
is "auto" (the default): every preset in the catalogue is scored against a song profile built from
Music Assistant's genres, moods and year (album and artist level), MusicBrainz where MA has none,
the lyric sheet, the tempo, the audio itself (one refinement, early in the song, at a section
boundary), the season (a Christmas preset for Christmas songs) and the room's recent picks, and it
says why in plain words. The model, its weights and the no-flapping rule are in `docs/presets.md`
(Auto).

### Fallback ladder

| Tier | Data available | Behaviour |
|---|---|---|
| L0 | Nothing | No text |
| L1 | Unsynced lyrics | No text (or a static title card) |
| L2 | Line-level timing | As built (2026-11-28): the line is cut into phrases of the look's size and runs on its own clock, a sweep that advances faster while the audio's 250 to 2500 Hz band is loud and slower while it is quiet, clamped to 0.5 s behind and 0.35 s ahead of an even spread. Words arrive as the sweep reaches them ("sweep"), a card lands whole ("card", Rapids), or the line forms at once and a light travels along it ("whole", Low Lamp). Punchy looks hold a due word up to 0.2 s for an audio transient. |
| L3 | Word-level timing, uncertain | Soft entrances at least twice as long as the timing uncertainty |
| L4 | Word-level timing, confident | All primitives |
| L5 | Plus pitch and lyric tags | Pitch-following stretch, literal word behaviours |

**Line timing becomes word timing while the song plays** (2026-11-30, `portal/align.py`,
`aligner/`). For line-timed lyrics the hub hands the lyric text and the room's live audio to an
alignment worker: Demucs (`htdemucs`) takes out the vocal stem, then torchaudio's `MMS_FA`
(wav2vec2, multilingual, 20 ms frames, Hangul and kana romanised with `uroman`) force-aligns each
line in a window from 1.2 s before its stamp to 0.8 s after the next line's stamp. The audio is the
`pcm` the engine already gets (the silent Sendspin player: 16-bit, up to 12 s early; or the
visualizer relay: 8-bit, about 5 s early), so most lines are timed before they are sung; Music
Assistant has no way to fetch a whole track that leaves the queue alone (its preview stops at 30 s).
A line is trusted when at least 60 % of its words are placed, their letters' mean probability is
at least 0.07, and the first word is within -1.0 to +1.5 s of the stamp (0.12 when it is more than
0.6 s off); otherwise it keeps line timing. Trusted words carry confidence 0.8, so the planner gives
them per-word entrances (L4); untrusted lines keep 0.3 and the sweep. The hub re-sends the score at
most once a second with the same words and new times; the engine sees the same words and calls
`Stage.retime`, which plans the rest of the song on the new times and leaves what is on screen
alone. When every line has had its turn and at least half are trusted, the times are cached under
`cache/aligned/` and the next play is word-timed from the first line.

Measured (`python -m aligner.bench`, three captured songs with LRCLIB word timing as reference,
each line given only its text and stamp): a German rock song median 40 ms / p90 100 ms from the
reference (the even spread: 54 / 207 ms); a fast pop song 90 / 170 ms (92 / 286); with stamps
moved at random by up to 0.6 s, as line stamps often are, the aligner holds (47 / 90 and 93 / 200
ms) and the spread does not (195 / 530 and 257 / 555 ms). The aligner lands 40 to 90 ms after the
reference, which is where the voice is measured to be. Several voices at once make the reference
unreliable, and a heavily processed vocal is mostly not trusted, which leaves those lines on the
sweep. Cost: 0.14 s a line on the RTX 3080, 1.5 s on 8 CPU threads; the
worker runs on the CPU by default (`align_device`, `align_threads` in config/local.json) because
the GPU belongs to the real-time engines; streamed in real time on the CPU, all 45 lines of a
fast rap song came back before they were sung. When it falls behind, lines not yet sung go
first. Setup: `scripts/setup_align.sh`; without `.venv-align` (or with `"align": false`) nothing
changes.

### Looks

Auto chooses among these; HA can pin one.

| Look | For | Character |
|---|---|---|
| Tidewater | Dream pop, ballads | Words condense out of the picture, pour into each other, drift off downstream |
| Pressure Drop | Dance, EDM | Huge letters as windows onto the second visual; the chorus hook floods the screen |
| Rapids | Hip-hop | Tight cards replaced in place, each leaving a ghost the visual shreds |
| Marquee | Bill Wurtz flavour: quirky, bright pop | A new placement and palette every phrase, plain setup words, a loud payoff word in a second font, hard pops |
| Low Lamp | Ambient, late night | One small quiet line that forms and evaporates; the room's colour does the work |

## Bouncing icons (alternative to lyrics)

Status: built 2026-11-28 (`vizengine/stage/icons.py`, the icon block of `vizengine/composite.py`),
checked in offline stills on the demo song and two captured songs and in a browser.
Not seen on a TV. HA entities are not built.

A second overlay mode, chosen instead of lyrics: one or more icons bounce around the screen in the
manner of the DVD screensaver logo, and the visual reacts to them.

- **Same machinery as the letters, plus a sharp outline.** An icon is rasterised into the same
  field texture the letters use, so Deflect (the flow parts around it), the wake and burn-in work
  unchanged. That field is half the size of the picture, which is right for letters that wobble
  and merge but too soft for a logo with small counters. So the icon also carries a fine distance
  field (512 px per em, kept 0.125 em each side of the outline, about 0.15 s to make when an icon
  is first used) which the composite samples at output resolution. Inside and just round an icon
  the fine field replaces the coarse one, and the icon is drawn by its own block of the shader.
  The same texture serves at 4K.
- **Motion.** Straight-line travel with wall bounces. Speed follows tempo, and a beat gives a small
  squash. A wall hit sends a ripple into the visual and changes the icon's colour, as the original
  does. A corner hit is the rare big event.
- **It belongs in the picture.** The icon is drawn in the look's material, in its hit colour:

  | Look | Icon |
  |---|---|
  | Tidewater, Rapids, Low Lamp, Drift | A bead of the colour: lit shoulder upper left, shaded far side, a sheen across the top; brighter where the picture round it is bright; it takes a share of the hue of the picture round it (most in Tidewater and Low Lamp), and the picture shows faintly through where the look's letters do that. |
  | Marquee | The same, grading to the look's accent colour at the foot, with the second luminous rim the payoff words have. |
  | Pressure Drop, Portal | A window onto visual B, stained with the colour, with a bright inner line. During a flood it is a window back onto visual A. In Portal the icons replace the blob. |
  | Glasswork | Thick frosted glass that bends the picture behind it, stained with the colour, with a bevel. |

  Every one has the thin rim of opposite polarity, and turns deep-coloured with a light rim over a
  bright picture. Staining keeps the light and dark of what is seen through the icon but caps its
  brightness at what the colour can carry, so a bright patch goes coloured and not white.
- **Steady distortion** (one dial, default 0.35). The picture is displaced as water is by a hull
  moving through it: pushed on ahead of the icon, swept back along its sides, falling off as
  1/r^2 round an ellipse of the icon's proportion (about 38 px at the icon's edge at the default,
  1080p), plus the field's Deflect hugging the outline, a lens under the icon (seen in the glass
  and window looks), and a wake behind it that is dragged along and wavers from side to side.
- **Ripples add no light.** A wall hit sends out a ring of displacement with a weaker one behind
  it, reaching about one picture height. The colours are bent by different amounts, so edges get
  fringes, and the ring moves light from its inner face to its outer face (zero sum across the
  ring, stronger on a dark picture). On a part of the picture that is black there is nothing to
  move and nothing shows; that is the price of adding no light.
- **Burn-in is turned down for icons** to 16 % of a letter's. An icon is on screen all the time,
  and at a letter's strength its colour piled up in a feedback-heavy visual until the whole
  picture was that colour and over-bright.
- **Icons** are any image with transparency dropped into a folder (`config/icons/`), plus a small
  built-in set of shapes. A file named `default` (`config/icons/default.png`, `.webp` or
  `.svg`; that folder's contents are not in git) is the default icon; without one, the built-in
  badge is used. No trademarked logo ships with the project. One icon by default.
- **HA:** the overlay select gains the values Lyrics, Icons and Off; an icon select, a count, and
  the two selects below. Not built.

Options:

- **Corner hit** (`corner`): `flood` (default; visual B floods the screen from the corner and holds
  for two bars, 2.5 to 5 s), `shockwave` (one ring of displacement, three crests, about 100 px
  deep at 1080p and the default distortion, crosses the whole picture in 1.9 s; displacement and
  colour fringes only), `burst` (the icon's colour sweeps the picture from the corner behind a
  soft front, holds, and is gone after 3.4 s; applied after the tone curve as a change of hue at
  exactly the luma each pixel already had), `off` (the ordinary ripple).
- **Side hit colour** (`color`): `random` (default; any of the six icon colours but the present
  one), `cycle` (the six in order), `room` (the colours of the last palette message, in order,
  brightened to read; with fewer than two it behaves as `cycle`), `off`. The six are bright,
  saturated colours in the look's family; the whole icon takes the colour.
- **Corner test**: turns the first icon, from where it is, towards the corner that gives the most
  diagonal run, and adds enough speed to arrive within 3 s. Nothing jumps. It leaves on a diagonal.

As built:

- Control message `{"type":"overlay","mode":"lyrics"|"icons"|"off","icon":id,"count":1..6,
  "distort":0..1,"corner":"flood"|"shockwave"|"burst"|"off","color":"random"|"cycle"|"room"|"off"}`
  (every field optional; a missing or null `icon` keeps the default), and
  `{"type":"icon_test","what":"corner"}`. The old `{"type":"lyrics","enabled":bool}` still works.
  The engine's `icons` status message carries the catalogue and `default`, the id it uses until
  one is chosen. In the page: the Tune panel, key `I` to cycle the overlay, key `C` for the corner
  test.
- Built-in shapes, drawn in code: badge (a disc reading "TV"), star, heart, note, ghost, bolt, moon.
  Files in `config/icons/` (PNG, WebP, SVG) are added to the list; SVG needs `rsvg-convert`.
- One field instance per icon. The larger side of the icon is 14 to 18 % of the width of a 16:9
  picture (by the presence dial), less when there are several.
- Speed is 50 to 190 bpm mapped to about 5 to 15 % of the screen width a second; without a beat
  grid it follows the audio energy and the squash follows onsets.
- Several icons bounce off each other. A corner hit is both walls within 0.16 s; in a ten-minute
  simulation of one icon it happens on a few percent of wall hits. For `flood`, visual B is started
  when a corner hit is a few seconds away.
- Offline: `VIZ_OVERLAY=icons VIZ_ICON=star VIZ_ICON_COUNT=2 VIZ_ICON_DISTORT=0.6
  VIZ_ICON_CORNER=burst VIZ_ICON_COLOR=cycle` in the environment of
  `python -m vizengine.render --stills ...`; `VIZ_ICON_AIM=corner@21` (or `wall@21`) puts an icon
  on course for a corner at that song time, `test@21` presses the corner test, `VIZ_PALETTE`
  stands in for a palette message and `VIZ_ICON_LOG` writes the icon's track.

## Flash limiter ("calm")

On by default; `{"type":"calm","enabled":false}` turns it off. It is the last step of the
composite (`vizengine/composite.py`: `FlashLimiter`, `FlashGuard`, `FineGuard`).

**The rule.** WCAG 2.2 "general flash and red flash thresholds", which is the television rule
(ITU-R BT.1702, Ofcom) adapted for a desk; the definitions were read from the W3C text on
2026-11-28. No more than three flashes in any one second over a large area. A general flash is a
pair of opposing changes in relative luminance of 10 % or more of the maximum, where the darker
state is below 0.80. A red flash is a pair of opposing transitions involving a saturated red; the
older working definition is used (a change of more than 20 in (R - G - B) x 320, linear, negative
taken as zero), which needs no chromaticity and counts more than the newer one.

**The area.** Television: a quarter of the screen. WCAG: a quarter of any 10 degree field, about a
ninth as much on its reference screen, because a monitor is watched from closer. The default here
is the television area, acted on from a fifth of the picture (`FLASH_FIELD = 16`). `FLASH_FIELD =
5` gives the WCAG field for a screen filling 30 degrees. Measured on the pool presets under a loud
capture: with the television area the limiter was on for under a tenth of the frames on 102 of
125 presets, with the WCAG field on 82 of 125. The stricter setting is one constant away; it is
not the default.

**How it measures.** One pass reduces the finished picture to 192 x 108 values of relative
luminance and of the red measure (sRGB decoded, then averaged) and reads them back.
- Large areas: the values are averaged to 16 x 9 cells (1/144 of the picture each; over that area
  motion and texture average out). Each cell counts its transitions by hysteresis from its last
  extreme, for what is offered and for what is shown.
- Fine patterns: each of the 192 x 108 elements is followed the same way. One that made 8
  transitions in 0.35 s is alternating in place (something moving across it does not do that).

**What it does.** Nothing, unless cells over the limit fill a fifth of the picture. Then, for those
cells only: a cell that has shown six transitions in the last second is stopped just short of a
seventh (blended with the previous frame in linear light, by exactly as much as that takes), so a
fourth pulse in a second is muted and the other three show in full. A cell offered a strobe (far
more than six a second) follows its input through a low-pass of up to 0.5 s instead and settles
near its mean. Tiles of alternating fine pattern get the same low-pass. A frame nothing is done
to is copied through bit for bit.

*Measured* 2026-11-28:
- The twelve census presets with the highest `flash_hz` (640 x 360, demo audio, 8 s each, judged
  on the finished picture by a counter that shares no code with the limiter,
  `out/flash/worst12.py`): without the limiter 42 % to 100 % of the picture flashed more than
  three times a second, at 13 to 15 flashes a second. With it, eleven show none (0.5 to 1.5
  flashes a second in the worst cell, mean change per pixel 0.02 a frame, down from 0.36 to 0.84).
  The twelfth is left with 19 % of the picture flashing, under the quarter the rule allows and
  just under where the limiter starts; it still flickers visibly. `out/flash/limiter_worst12.txt`.
- Pool presets under two loud captures (13 s each, 640 x 360, no lyrics;
  `out/flash/pool_flash.py`, `pools_before_*.json`, `pools_after_*.json`). Limiter on for under a
  tenth of the frames on both: 81 of 125 presets before, 100 of 125 with the new limiter, and 103
  of the 110 left after fourteen were dropped from the pools. On for more than half the frames:
  22 before, none after. Per song after: 106, 107 and (a third, less dense song) 109 of 110.
- The old limiter's two known gaps (fine stripes inverting every frame; red against blue of equal
  luminance) are closed; the tests that recorded them now pass without the expected-failure mark.
- Cost at 1920 x 1080 on the development GPU: 0.79 ms a frame when it does nothing, 1.04 ms when
  it is holding (0.48 and 0.67 ms of that is the decision in numpy); the old one cost 0.31 ms. At
  3840 x 2160: 0.84 ms. Not measured on smaller GPUs.

Limits: a flicker under a tenth of full luminance (black against 30 % grey) is not a flash by the
rule and passes; equal-luminance colour flicker is caught only for saturated red; a fine pattern
alternating every third or fourth frame is not caught unless it moves a cell's mean; the hold is
applied per cell and softened over the cells round it, so a held area drags a little of its
surroundings with it. The numbers above are from offline renders, not from the decoded stream.

## Meaning-aware emphasis

Changed in a later art pass, after viewing both new features on the captured
songs:
- **The title is rationed.** After two title phrases in a row the next sung title is set plain
  (`TITLE_RUN` in `stage/planner.py`). The song that sings its title in most lines went from 37
  title treatments and a 64 % focus share to 25 and 46 %.
- **A collapsing phrase thins as it gathers** (Marquee, Pressure Drop, Portal). It used to be
  pulled together at full weight first, and for a few frames read as a line set without spaces.
- **A released phrase is not burned into the picture as its outline** in Tidewater, Glasswork and
  Low Lamp (`burn_melt` in the look): the outline is displaced and broken up on the way in, so on
  a slow preset it leaves a stain and not a second, readable phrase beside the new one. In
  Glasswork on a preset that feeds back strongly the stain is still a bright patch the shape of
  the text block for two or three seconds.
- **A flood is shorter and no brighter than the picture can take** (see docs/hub.md, Known
  limits).


Status: built. Checked in unit tests and in offline stills of the demo and the captured
songs at 960 x 540 (`out/looks/emphasis_<look>.jpg`). Not seen in the browser or on a TV, and not
judged in motion beyond two short release sequences.

Which word in a phrase is drawn differently depends on meaning as well as position, and often no
word is.

**Where it runs.** `portal/semantics.py` adds flags to the words when the portal builds a score
(score version 4), so the engine only reads them. A score without them (a captured song, an old
cache entry) is annotated by the planner on a copy, once per song. Measured on the development machine: 1 to
15 ms a song for the annotation (80 to 100 ms for the first song after start, while the tables
are paged in; the portal loads them on a background thread at start), and 0.02 to 0.06 ms a phrase
for the planner's choice. Nothing runs per frame.

**What the score gains** (everything older is unchanged):

| Field | Meaning |
|---|---|
| word `flags` | `title`, `theme`, `pos`, `neg`, `held`, beside the older `shout`, `repeat`, `sustain`, `payoff` |
| word `sal` | 0 to 1, how much the word deserves to be the one drawn differently |
| word `val` | valence, -1 to 1, only on words that have one |
| word `run` | a number shared by the words of one sung title run (or one two-word theme match) |
| score `sem` | version, model name or null, whether the lexicon loaded, counts, milliseconds |

**Layer 1, the title.** The title is normalised: case and accents folded, punctuation dropped,
"&" spelled out, numerals up to 999 as words, a dropped g restored (runnin'), and bracketed
subtitles, "feat." credits, "- Remastered 2011" tails and "Part 4" removed (each only if something
is left). The lyric is normalised the same way. The whole title in a line is one run. A part of
it counts only if it holds a content word, with function words trimmed off its ends; so a title
made only of function words matches whole or not at all. A plural or possessive of a title word
matches.

**Layer 2, lookup tables, no language model.** `scripts/setup.sh` downloads ConceptNet Numberbatch
19.08 English, the ConceptNet 5.7 assertions and WordNet 3.0, and `scripts/build_semantics_data.py`
turns them into `third_party/models/semantics/` (about 185 MB on disk). The portal memory-maps the
int8 vectors and holds the graph and the vocabulary index in RAM: loading takes about 0.3 s on a
warm cache and adds about 135 MB of process memory, plus up to about 120 MB of file pages from the
memory-mapped vectors as songs touch them (shared and reclaimable). The build is deterministic
(rebuilt bit for bit in 90 s) and the raw downloads (about 830 MB) are deleted afterwards. Nothing is downloaded at run time. `VIZ_SEM_MODEL=off` switches the tables off; a missing
file is skipped and the rest still runs.

A title is folded to ConceptNet keys (`S&M` becomes `s_m`, and `T.N.T.` falls through to `tnt`
when the underscored form is absent). The whole phrase is the anchor. A content word such as
"guy" or "born" is not an anchor of a longer title, because its other sense (a chap, a birth)
would light up the wrong words. Neighbours are added only when their vector actually points with
the title: `s_m` pulls in `bdsm` and `bondage`, and "chains" then sits near bondage. Each lyric
content word, lemmatised, is scored by its best cosine to those concepts, minus a fraction of its
cosine to a centroid of ordinary lyric words, so "love" and "night" do not glow in every song.
A ConceptNet edge (synonym, similar, related, and a few specific relations; not antonym) and a
shared WordNet synset can confirm a word. Edges onto filler words are ignored, and a Numberbatch
row with no ConceptNet edges cannot win on a weak cosine. German and Korean titles and words use
ConceptNet's cross-lingual synonym links into English. Scores carry no language, so the lyric's
language is guessed per song (`guess_lang`: Hangul share, or German function words outnumbering
English ones) and German function words are then not candidates; `sem.lang` records the guess. A small alias file,
`portal/data/title_aliases.tsv`, is there for anything the tables still miss; it is empty, because
`s_m` already reaches whips, chains and sex. Thresholds were chosen on the tune split only.

*Measured* on `portal/tests/semantics_pairs.py` (144 titles; `scripts/calibrate_semantics.py`),
tune and holdout kept apart:

| Split | Titles | Related words | Precision | Recall | F1 | Filler false positives |
|---|---|---|---|---|---|---|
| tune | 105 | 838 | 0.979 | 0.611 | 0.752 | 0.010 |
| holdout | 39 | 312 | 0.949 | 0.535 | 0.684 | 0.013 |

On tune, by kind: plain titles precision 0.979 recall 0.716; abbreviations 1.000 / 0.792;
idioms 0.975 / 0.443; slang 1.000 / 0.425; names 0.949 / 0.514; euphemism 1.000 / 0.450;
German 0.967 / 0.604; Korean 1.000 / 0.075. Vectors alone are 0.956 / 0.623; the graph alone
is 1.000 / 0.116; a WordNet hit is not enough by itself, because the rule still wants the word
near the title. For "S&M" (tune, abbreviation) the cosines are whips 0.317, chains 0.285, sex
0.377, and all three are `theme`; love, baby, night, heart, time, girl and money are not.
The same table scored with the old potion-base-8M rule (z >= 2.8, cosine >= 0.18, against the
candidates plus its fixed background sample) is precision 0.933 recall 0.446 (F1 0.604) on tune and
0.846 / 0.353 (F1 0.498) on holdout, and the S&M cosines are whips 0.037, chains -0.057, sex
0.043. On a further 24 titles the lead wrote and the implementer never saw (mostly literal, a few
slang and idiom), the new method is 0.974 / 0.583 and the old one 0.945 / 0.561: on plain
literal titles the gain is small; it is in abbreviations, names and other languages, and in fewer
false hits on filler. Potion is no longer fetched or loaded.

The hold is skipped when the next phrase arrives within 1.2 s or in the same place. A stretched
word now reserves its room, and an aside that is only lingering gives way to a lead phrase that
lands on it (found while checking a large title word).

**Not done.** Korean titles are mostly missed: ConceptNet has the pieces (`강남`, `스타일`) more
often than the whole title, and there is no segmenter. Coined words with no concept
("Wonderwall") and idioms with no phrase row ("Born to Run") get title matching
only. A title run cut by a phrase break is drawn as two units. A pair across two phrases is in
the planner and its test but was not seen in a still. Hero layouts (Pressure Drop) even out word
sizes, so there the size classes show little and the fill does the work.

## Known weak points

- **Burn-in is untested.** The projectM call takes only a texture and a rectangle, with no
  strength or blend argument. If it cannot be controlled, the engine keeps its own ghost buffer.
- **The motion field** projectM stores covers mesh motion only. Presets that move the picture
  inside shader code need a fallback (noise-driven drift). The share of such presets is unknown.
- **A second projectM instance** costs CPU regardless of its resolution, and CPU is the scarce
  resource. Two instances in one process have not been run.
- **Preset changes hitch** while shaders compile. Anything that swaps presets on a downbeat needs
  pre-warming, and must not happen once per phrase.
- **Word-level coverage is unknown.** Line-level may be the common case.
- **Lead time before the sung onset is unmeasured.** The two video studies disagree (0 to 60 ms
  early versus 100 to 200 ms early).
- **Small text** (around 3% of frame height) may not survive encoding over busy presets.
- **The flash limit** (no more than 3 large flashes per second) was cited from memory and needs
  checking before the calm-mode cap is set.
