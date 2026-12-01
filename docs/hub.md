# The hub and the browser preview

## What this is

A render engine plus a small server (the hub, Python package `portal`). The engine draws MilkDrop
visuals (libprojectM) with lyrics set in moving type on top, encodes the picture and hands it to
the hub, which serves a web page, the TV streams and the Home Assistant bridge. Open the hub's page
on a laptop and you see the visuals for whatever Music Assistant is playing.

The page shows the picture only. No audio is sent to the browser; the music plays wherever Music
Assistant is playing it.

## Setup (once)

    scripts/setup.sh

This builds the pinned libprojectM, and fetches the preset pack, textures, fonts and the theme
tables used for lyric emphasis (about 185 MB, optional) into `third_party/`. It needs git, cmake, a C++ compiler, ffmpeg and an OpenGL 3.3 GPU with headless
EGL. Running it again does nothing if everything is in place (`FORCE=1` rebuilds projectM).
`KEEP_SEMANTICS_SRC=1` keeps the raw Numberbatch, ConceptNet and WordNet downloads after the
tables are built; otherwise they are deleted.

The Python environment is `.venv` (Python 3.12). If it is missing:

    uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -e .

## Run

    scripts/run.sh

Then open `http://<this-machine>:8787`. `PORT=9000 scripts/run.sh` changes the port.
Stop it with Ctrl-C; the engine and ffmpeg stop with it.

Without a Music Assistant token the page plays a built-in demo song (synthetic music, made-up
lyrics with word timings) on a loop.

## Music Assistant

1. In the Music Assistant web UI, open your profile and create a long-lived token.
2. Save it as the only line of `config/ma_token`. The portal picks it up within 10 seconds.

The portal only reads from Music Assistant: players, queues, position, lyrics, tempo. It never
sends a player or queue command (the only thing in the project that does is
`scripts/play_test.py`, and only to the silent player below). It does add one thing: while it
runs, a silent player called **Visualizer Preview** is registered with Music Assistant (see Live
audio).

It follows whichever player is playing; the Source panel has a player picker. When the Visualizer
Preview player is playing, alone or in a group, the portal follows that music and uses its audio.
Lyrics come from Music Assistant first, then LRCLIB (cached under `cache/`, at most one request a
second).
Word-timed lyrics are used when a source has them; otherwise word times are spread across each line.

Other settings: copy `config/example.json` to `config/local.json`. Keys: `ma_url`,
`ma_token_file`, `default_look`, `width`, `height`, `fps`, `lrclib`, `sendspin` (false switches the
silent player off), `sendspin_url` (default `ws://<ma host>:8927/sendspin`), `renditions` (the
video quality ladder, see Slow networks; leave it out for the default), `codec` (`h264` or `hevc`
for the engine's encoder; browsers need `h264`).

## Live audio

The visuals react to the real sound when the portal can hear it. It hears through the
**Visualizer Preview** player: a Sendspin player that the portal registers with Music Assistant
while it runs. Music Assistant sends it the same audio as any speaker in its group, 12 seconds
before it is heard. The portal passes the samples to the render engine and plays nothing. No audio
goes to the browser. Nothing has to be enabled or paired in Music Assistant.

### Real audio for a room

The TV rooms get their audio by themselves: while a room's visualizer
runs, the hub registers a silent player "Visualizer <Room>" and joins it to the room's speaker
group, and takes it out again when the visualizer stops (see docs/home-assistant.md, "Music, audio
and the rooms"). Measured with silent players: joining a playing Sendspin group gave no gap and no stream restart
for the group's leader, and the joined player had the full 12 s of look-ahead within 2 s. A room
whose player cannot be grouped runs on track metadata.

For the preview room, by hand:

1. In Music Assistant, open the room's player and add **Visualizer Preview** to its group, the
   same way a second speaker is added.
2. Play as usual. The page's audio chip changes from "Synthetic (beat-driven)" to
   "Real audio (Visualizer Preview)" within a couple of seconds.
3. To stop, remove it from the group. The room is not affected either way: the preview player
   makes no sound and has no volume of its own that matters.

Restarting the portal takes the preview player out of whatever group it was in; the hub remembers
the group (`cache/preview_group.json`) and joins it again when it starts.

Or play something on the Visualizer Preview player by itself; nobody hears it, and the page shows
it with real audio.

Without that the page shows "Synthetic (beat-driven)": the visuals move to a made-up signal that
follows the song's tempo. Lyrics are unaffected.

Which players can be grouped with it: the ones that Music Assistant drives over Sendspin (for
example Voice PE speakers, the Music Assistant web and companion players and Sendspin clients). An
AirPlay-only or Snapcast-only player cannot share a group with it.

### Spotify

With Spotify as a Music Assistant **music provider**, music started from the Music Assistant app
or from Home Assistant, including Spotify tracks, is fetched and decoded by Music Assistant
itself, so it has a queue, a position and lyrics, and its audio reaches the silent players like
any other.

Music started in the Spotify app and sent straight to a speaker (Spotify Connect) never passes
through Music Assistant: the portal sees nothing, no track and no audio. Use the Music Assistant
app to start it instead.

### How the timing works

Each piece of audio arrives stamped with the moment it must sound. Music Assistant's queue
position says where the song is at a given moment. The portal combines the two, so audio is filed
under its song time and the engine can read it ahead of the picture. Measured here: the song time
the portal uses is within 3 ms of the position Music Assistant reports, and the first audio of a
freshly started track is filed at 0.02 to 0.04 s (it should be 0.00; see Known limits).

### The older way

`portal/audio_tap.py` reads Music Assistant's experimental **MilkDrop Visualizer** plugin when it
is enabled (mono, 8-bit, 5 seconds ahead) and is still used for players the preview player is not
grouped with. That path has only been tested against a stand-in.

## Test tracks and captured songs

`scripts/play_test.py` plays a library track on the Visualizer Preview player, which nobody can
hear (it lists Plex tracks by default; `--source spotify` for Spotify). It refuses every other player, and refuses the preview player too while it is
grouped with a room. The portal must be running.

    .venv/bin/python scripts/play_test.py builtin        # your list in config/test_tracks.json
    .venv/bin/python scripts/play_test.py play 4         # one of them
    .venv/bin/python scripts/play_test.py list --search "blue"
    .venv/bin/python scripts/play_test.py play 1123      # a track id from "list"
    .venv/bin/python scripts/play_test.py seek 60        # also: pause, resume, add N, status
    .venv/bin/python scripts/play_test.py stop

The script also refuses when any other player or group in Music Assistant lists the preview player
as a member (a member of a sync group that is not playing shows no sign of it in its own record).
The check and the command are two messages, so a group made in the few milliseconds between them
is not seen.

`scripts/capture_song.py` records a track the way the engine receives it, into
`out/livecache/<slug>/` (`audio.wav`, `score.json`, `meta.json`). Only one process at a time can
be the Visualizer Preview player, so a running portal hands the player to the capture and takes it
back afterwards; its page shows synthetic audio in between. Expect a capture to take as long as
the music it records:

    .venv/bin/python scripts/capture_song.py all --seconds 110

A captured song then plays in the engine exactly like the demo song, offline or in real time:

    .venv/bin/python -m vizengine.render --song out/livecache/pop-fast --look marquee \
        --stills out/stills/pop --start 30 --seconds 12 --every 0.5

`out/` is not in version control. Captured audio and lyrics stay there.

## The looks

The engine's visual styles are the 25 **presets** in `docs/presets.md` (names, what each looks
like, flash level, palettes, the settings message). The Presets panel lists them by name; `[` and
`]` step through them, `1`-`8` pick the first eight, `0`/`A` is Auto.

**Auto** picks one preset per song from what is known about it (genre, mood and year from Music
Assistant, the lyric sheet, tempo, the audio, the season, your colours, the room's recent picks)
among every preset, and says why. The bar shows "Auto · <preset>" with the reason beside it (for
example "fast, aggressive, 2020s hard rock: flashy sunburst of lines"); the Auto entry of the
Presets panel repeats it. The model and its rules: `docs/presets.md`, "Auto".

In every lyric look a payoff word landing sends one ripple out through the picture.

**Songs with line timing only** (the common case: 5 of the 8 captured songs with lyrics) get the
same looks, not a fallback. Each line is cut into phrases of the look's size. Words arrive along
the line at a pace that speeds up while the voice band of the audio is loud and slows while it is
quiet, never more than half a second from an even spread. In the punchy looks a word that is due
waits up to 0.2 s for the next transient in the audio, so pops land on a hit. Rapids lands each
card whole.

### Which word stands out

In each phrase at most one word (or the sung title, or a positive/negative pair) is drawn
differently, and in about half the phrases none is. The reason picks the treatment: the song's
title is the look's strongest (largest, its own colour, lingers), a word related to the title is
the look's payoff word, a held last word stretches, a positive and a negative word are drawn as a
mirrored pair, and otherwise the strongest word by position may get the plain recolour. Details
and the table per look: `docs/lyric-engine.md`, "Meaning-aware emphasis".

- It needs nothing from the page: the portal marks the words when it builds the score. Scores
  cached before this (version 3) are rebuilt on the next play.
- The related-word part needs the theme tables in `third_party/models/semantics/` (about 185 MB,
  built by `scripts/setup.sh` from Numberbatch, ConceptNet and WordNet). Without them, title,
  held words, valence and position still work. `VIZ_SEM_MODEL=off` turns the tables off.
- Review sheets: `out/looks/emphasis_<look>.jpg` (one tile per reason, from the demo and the
  captured songs). The demo song's title is sung in its chorus and its pre-chorus holds an
  antonym pair, so `--demo --start 22` and `--start 38` show the pair and the title.
- `.venv/bin/python scripts/calibrate_semantics.py` prints precision and recall of the
  related-word threshold over the hand-made table of titles and words.

## Controls

| Control | Where | Effect |
|---|---|---|
| Preset | keys `0` or `A` (Auto), `1` to `8` (the first eight in catalogue order), `[` and `]` (previous and next through the whole list), or the Presets panel | Auto, or pins a preset. The list uses each preset's literal name. The current phrase reappears in the new preset within about a quarter of a second. With Auto the bar shows "Auto · <preset>". |
| Overlay | `L` (lyrics on or off), `I` (cycle Lyrics, Icon, None), or the Presets panel | What is drawn over the visual. A button the chosen preset does not support is disabled, and `I` skips it. With Icon, the icon options are under Advanced. |
| Colours | `P` (cycles the ready-made palettes and "Preset's own colours"), or the Presets panel | Up to four colours. Empty means the preset's own colours. Eight ready-made palettes are listed; a swatch can be removed to use fewer than four. |
| Brightness | `+` and `-`, or the Presets panel | From 0 to 1. The mark at 0.5 is the preset as designed. |
| Calm | Advanced | The flash limiter: keeps large areas from flashing more than three times a second. On by default. |
| Next visual | `Space` | Changes the visual (and the second visual, if the preset uses one). |
| Fullscreen | `F` or double-click | |
| Dials | Advanced | liquid, punch, size, mask, bleed, variety, presence. Each is automatic until you move it; "all auto" hands them back. They ease over about two seconds. |
| Palette | Advanced | Auto (the preset's own), Album art (when the plugin supplies it), the older named sets, or three custom colours, with an amount slider. |
| Lyric offset | Advanced | -2000 to +2000 ms, for TV or soundbar delay. Negative shows lyrics later. Remembered per browser. |
| Corner test | `C`, or Advanced when the overlay is Icon | Turns the icon towards a corner. |
| Source | Source panel | Demo or Live, and which player to follow. |

The small readout at the top right shows the sync error, buffer and stream rate. `S` shows a
larger one at the top left (see Slow networks).

## Slow networks

The engine encodes the picture three times at once from one render: 1920x1080 at 9 Mbit/s,
1280x720 at 4 Mbit/s and 854x480 at 1.6 Mbit/s (H.264, capped VBR, a keyframe every second, the
keyframes on the same frames in all three). Each browser gets one of them, chosen by itself:

- **Auto** (default) starts on 720p, moves up one step after about 8 s in which nothing queued up
  for it, and moves down as soon as frames start to queue or the page's buffer runs thin. A step
  up that has to come back down is not tried again for 24 s. Changes happen at a keyframe and
  do not reload the player.
- **High / Medium / Low** in the Source panel pin 1080p / 720p / 480p. Remembered per browser.
- A browser that falls behind is never sent more than about a second of video in advance: the
  portal drops the frames it cannot deliver in time and carries on from the next keyframe (a
  short freeze, counted as "drops" in the `S` readout). The connection is only closed if
  nothing at all gets through for 8 s. Earlier versions disconnected a slow browser instead,
  and it reconnected every 10 to 20 s.
- A hidden tab is sent nothing; on return it jumps to the live picture.

The `S` readout shows the rendition, the measured throughput, how much video is buffered ahead,
the sync error and playback rate, seeks, dropped frames (server and browser), stalls, and the
time to the first picture.

`renditions` in the config replaces the ladder: a list of `WIDTHxHEIGHT@KBIT`, highest first,
e.g. `"1920x1080@12000,1280x720@5000"`. One entry means a single stream and no adaptation.

Measured with the real engine and headless Chromium, the link shaped by `tc netem` (30 ms
delay, 10 ms jitter, 0.7 % loss) on loopback, about 20 s a profile (`scripts/perf/stream_bench.py
real`):

| Link | Settled on | Disconnects | Stalls (total) | Sync error mean / p95 |
|---|---|---|---|---|
| Unshaped | 1080p | 0 | 8 (0.14 s), around start-up and the step up | 27 / 21 ms |
| 20 Mbit/s | 1080p | 0 | 3 (0.04 s) | 12 / 8 ms |
| 8 Mbit/s | 720p | 0 | 9 (0.29 s) | 29 / 107 ms |
| 4 Mbit/s | 480p | 0 | 18 (1.5 s) | 98 / 316 ms |
| 20, then 4, then 20 | 480p at the end | 0 | 31 (3.5 s) | 321 ms / 2.2 s |

With the old code the same 8 and 4 Mbit/s links decoded 32 and 8 frames in 20 s (a reconnect
loop) and were 4.6 and 7.1 s off on average. A 4 Mbit/s link with this much loss carries only
about 2.8 Mbit/s of TCP, so even 480p stalls now and then; a sudden drop still costs a few
seconds while the browser falls back. Only Chromium was tested; Safari and a real Wi-Fi link
were not.

Start-up: the first picture appears 0.3 to 0.5 s after the page opens on a running portal. After
a portal restart the picture is back in about 3 s (1.4 s of that is the engine starting: GL,
the encoder check and opening the encoder; 0.6 s is the engine's lead). A look or preset change
is applied to the next frame the engine draws, which is on screen 0.6 s later.

### How many engines one machine runs

Measured on an RTX 3080 (`scripts/perf/capacity.py`), with the preview engine and other work also on
the GPU, so these are lower bounds. Each TV engine is one process with one rendition.

| Engines at once | 1080p | 1440p | 2160p |
|---|---|---|---|
| 1 | 30 fps, H.264 or HEVC | 30 fps | 30 fps (HEVC, worst frame 17 ms) |
| 2 | 30 fps, H.264 or HEVC | not measured | not measured |
| 3 | 30 fps, H.264 or HEVC, worst frame 11 to 13 ms | 30 fps (H.264), worst frame 13 ms | each fell behind once in the window (worst frames 25 to 27 ms) |

Three 4K TVs plus the preview is too much for this GPU; three at 1440p, or 4K for one room, is
fine.

Mixed sizes, HEVC, the busiest lyric look, 45 s each with the preview engine running
(fps is the lowest 1-s figure after warm-up):

| TV engines | Lowest fps | Fell behind | Encoder use (peak) |
|---|---|---|---|
| 2160p alone | 29.96 | no | 64 % |
| 2160p + 1080p | 29.90 | no | 84 to 100 % |
| 2160p + 1080p + 1080p | 29.94 | no | 79 % |
| 2160p + 1440p | 29.93 | no | 100 % |
| 2160p + 2160p | 29.92 | no | 100 % |
| 1440p x 3 | 29.91 | no | 73 % |
| 2160p + 1440p + 1440p (earlier run) | 28.83 | yes, once | 100 % |

The limit is the one NVENC encoder, not rendering (GPU use stayed under 40 % in most runs). The
hub therefore gives the TV rooms a shared budget of 12.5 megapixels (`tv_pixel_budget`):
see "TV streams" below.

Rendering the MilkDrop layer at a lower internal size and drawing the words at full size was
considered for 2160p. It is not worth it: at 2160p projectM takes 1.25 ms of an 8.6 ms frame
(GPU-timed), and the encoder, which a smaller
MilkDrop layer would not relieve, is what runs out.

### TV streams

Each TV room gets its own stream, chosen by the hub (details: `docs/tv-protocol.md`, section 5):

| Rung | Size | Codec | Cap |
|---|---|---|---|
| 2160p-hevc | 3840x2160 | HEVC | 25 Mbit/s |
| 1440p-hevc | 2560x1440 | HEVC | 16 Mbit/s |
| 1080p-hevc | 1920x1080 | HEVC | 9 Mbit/s |
| 720p-hevc | 1280x720 | HEVC | 4 Mbit/s |
| 1080p-h264 | 1920x1080 | H.264 | 10 Mbit/s |
| 720p-h264 | 1280x720 | H.264 | 5 Mbit/s |

- The best rung the TV's decoder and panel take (a 4K Fire TV: 2160p HEVC; a 1080p onn box:
  1080p, its TV is a 1080p panel; a TV without HEVC: H.264), capped per room by `max_height`,
  `codec` and `max_bitrate_k` in `config/rooms.json`.
- Within the 12.5 MP budget: one room 2160p; a 4K room + a 1080p room 2160p + 1080p; two 4K rooms
  2160p + 1440p; three 1440p each.
- Steps down at once when the engine falls behind, the hub has to drop frames for the TV, the
  TV drops late frames, or its decoder fails (HEVC failures switch that TV to H.264); climbs one
  rung after three quiet minutes, and waits twice as long after a climb that failed.
- A change is a handover to a second engine at the next keyframe; the TV keeps its picture.
  Measured on the TVs: 22 to 54 ms without a picture when the decoder adapts in place, 162 to
  283 ms when it is re-created (codec change); the switch lands about 3 s after the decision.
- What each room gets: `/api/state` -> `rooms.<room>.stream`, and the `stream` attribute of the
  room's status sensor in Home Assistant.
- Measured 2026-11-30, five minutes per rung, both TVs streaming at once :

  | TV | Rung | Shown (5 min) | Dropped late | Shown >1 frame late | Decode p50 / worst p95 | Mbit/s sent (mean / max) |
  |---|---|---|---|---|---|---|
  | Fire TV Edition TV (3840x2160 panel, Wi-Fi 866 Mbit/s link, -53 dBm) | 2160p-hevc | 9,002 | 0 | 1 | 9 / 14 ms | 24.4 / 31.0 |
  | | 1440p-hevc | 8,841 | 11 (the switch) | 3 | 6 / 9 ms | 15.2 / 16.8 |
  | | 1080p-hevc | 9,002 | 0 | 1 | 3 / 8 ms | 8.8 / 9.9 |
  | | 1080p-h264 | 8,685 | 0 | 807 | 42 / 58 ms | 9.7 / 10.9 |
  | onn 4K Plus on a 1080p TV ( Wi-Fi 258 Mbit/s link, -63 dBm) | 1080p-hevc | 8,851 | 0 | 0 | 4 / 6 ms | 8.8 / 9.4 |
  | | 720p-hevc | 8,845 | 6 (the switch) | 0 | 3 / 6 ms | 4.1 / 4.5 |
  | | 2160p-hevc (forced) | 8,852 | 0 | 0 | 10 / 13 ms | 24.1 / 31.9 |
  | | 1080p-h264 (forced) | 8,683 | 0 | 0 | 7 / 11 ms | 9.6 / 11.1 |

  The hub never had to queue or drop a frame for either TV. On top of the running stream the
  the 4K TV's link carried another 116 to 134 Mbit/s and the onn box another 192 to 241 Mbit/s
  (60 MB bursts) without a dropped frame, so 25 Mbit/s 4K is far inside the Wi-Fi. The 4K TV
  room TV's H.264 decoder is slow (42 ms a frame against 3 ms for HEVC at the same size, and many
  frames shown late), another reason it gets HEVC. During the H.264 run the hub machine was busy
  with other work and every engine re-anchored 12 times; the TVs still dropped nothing. The
  Fire TV Stick 4K (Fire OS 6) was not in this run; its hello decides.
- Testing: `curl -X POST localhost:8787/api/tv/rung -d '{"room":"living_room","rung":"1440p-hevc"}'`
  pins a rung (`"force": true` allows any rung the TV can decode; `"rung": null` unpins; a hub
  restart clears it). `curl 'localhost:8787/tv/proof?room=living_room'` returns the frame the TV
  says is on screen, decoded by the hub (`out/proof/<room>/`). The driver opened eight NVENC sessions at once (the test stopped there), so encoder
sessions are not the limit. The NV12 path also cut the work per frame at 2160p from 12.7 to
8.5 ms (median).

## Bouncing icons

Overlay "Icons" (key `I`, or the Tune panel) replaces the lyrics with an icon that bounces round
the screen like the DVD screensaver logo. The picture flows round it, a hit on a side sends a
ripple out from the wall and changes the icon's colour, and a hit in a corner is the rare big
event. The icon takes the material of the look: a glossy bead of its colour in the ink looks, a
stained window onto the second visual in Pressure Drop and Portal, stained glass in Glasswork.

| Option | Values | Notes |
|---|---|---|
| Icon | the built-in shapes, then your files | The default is `config/icons/default.png` (or `.svg`, `.webp`) when that file exists (the folder is not in git), otherwise the built-in "TV badge". Any PNG, WebP or SVG with transparency in `config/icons/` is listed (see the README there). The larger side of the icon is 14 to 18 % of the picture's width, by the look's presence dial. |
| How many | 1 to 6, default 1 | Several icons bounce off each other and get smaller. |
| Distortion | 0 to 100 %, default 35 % | How hard the picture is pushed round the icon and dragged behind it, and how deep the ripples are. |
| Side hit colour | Random (default), Cycle, Room colours, Off | Random: any colour of the look's six but the one it has, as the original did. Cycle: the six in order. Room colours: the colours of the Palette panel (album art, a preset or your three), in order; with the palette on Auto it behaves as Cycle. Off: the colour stays. The whole icon takes the colour. |
| Corner hit | Flood (default), Shockwave, Colour burst, Off | Flood: the second visual floods the picture from the corner for two bars. Shockwave: one deep ring of displacement crosses the whole picture in about two seconds; no light is added. Colour burst: the icon's colour sweeps across the picture and fades over about three seconds; the brightness of every point stays as it was, so it is a change of hue only. Off: an ordinary ripple. |
| Corner test | button, or key `C` | Turns the icon towards a corner from where it is and hurries it there within three seconds, to show the corner effect. |

A natural corner hit is rare (a few percent of wall hits), which is what the corner test is for.
The colour burst passes through the flash limiter like everything else, and is built as one slow
change (a quarter of a second or more to arrive at any point, once) so that it never counts as a
flash; the limiter measures brightness, which the burst does not change.

## Offline stills

For looking at a look without the browser. No ffmpeg, runs as fast as it can, same timing as live.

    .venv/bin/python -m vizengine.render --demo --look marquee --stills out/stills/marquee \
        --start 20 --seconds 12 --every 0.5 --strip 8 --at 31.2

`--stills DIR` writes a PNG every `--every` seconds of song time from `--start`. `--strip N --at T`
also writes N consecutive frames in one PNG, for checking a word transition.
`--preset FILE.milk` pins the visual, `--seed N` picks different presets, `--no-lyrics` hides text.
`--song DIR` in place of `--demo` uses a captured real song (see Test tracks and captured songs).
`--look auto` lets the song choose.

The icons are set up for an offline run in the environment: `VIZ_OVERLAY=icons`, `VIZ_ICON=star`,
`VIZ_ICON_COUNT=2`, `VIZ_ICON_DISTORT=0.6`, `VIZ_ICON_CORNER=shockwave`, `VIZ_ICON_COLOR=cycle`,
`VIZ_PALETTE=#ff3b30,#34c759,#0a84ff` (stands in for the Palette panel), and
`VIZ_ICON_AIM=corner@21` (or `wall@21`), which puts an icon on course for a corner at that song
time; `VIZ_ICON_AIM=test@21` presses "corner test" then. `VIZ_ICON_LOG=file` writes the icon's
position, colour and hits for every frame. Review sheets: `out/looks/icons_<look>.jpg` (wall hit
and the colour modes) and `out/looks/icons_corner_<effect>.jpg`.

A short real-time clip of a passage (H.264, as the browser gets it), starting 62 s into the song:

    .venv/bin/python -m vizengine.render --song out/livecache/dance --look pressure-drop \
        --start 62 --seconds 9 --no-control > out/clips/clip.mp4

`out/looks/<look>.jpg` and `<look>_strip.jpg` are review sheets made this way from the captured
songs (they hold lyric text, so they stay in `out/`).

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Page says "Engine starting" and stays there | Look at the terminal running `scripts/run.sh`; engine messages are prefixed `[engine]`. Usually `scripts/setup.sh` has not been run. |
| A test pattern instead of visuals | The engine failed to start twice and the portal fell back. Fix the cause, then click "retry" in the Source panel. |
| "Nothing playing" while music plays | The followed player is wrong; pick the player in the Source panel. A stopped queue also shows as nothing playing. |
| Visuals do not follow the sound | The audio chip says "Synthetic": the Visualizer Preview player is not in the group that is playing (see Live audio). |
| No "Visualizer Preview" player in Music Assistant | The portal is not running, or two portals are (only one can register), or `"sendspin": false` is set. The portal log says "sendspin player: ..." with the reason. |
| Lyrics vanish when the music is paused | Fixed 2026-11-30: a queue that goes idle with its track kept is shown as paused (portal/transport.py). If it happens, the queue was stopped, not paused. |
| Lyrics early or late against the TV | Use the lyric offset slider. |
| No lyrics | The track has none in Music Assistant or LRCLIB, or the look is Drift or Portal, or lyrics are switched off (`L`). |
| Picture stutters | Press `S`. Frequent "drops" or stalls and a low rendition mean the network is the limit (see Slow networks); pick Low to rule it out. Otherwise "sync" should sit within a few tens of ms; another program using the GPU can push frames late, and the engine log says "timeline re-anchored" when it had to skip ahead. How smoothness is kept and measured (TVs included): `docs/smoothness.md`. |
| `h264_nvenc` cannot open | The engine falls back to libx264 by itself (slower, not exercised much). |

Test pattern only, no render engine: `scripts/run.sh --engine fake`.
All tests (one engine test needs the GPU and the fonts): `.venv/bin/python -m pytest portal/tests vizengine/tests`
(`uv pip install --python .venv/bin/python pytest` if pytest is missing).

## Known limits

- **The flash limiter follows the television rule, not the stricter desk one.** It acts when more
  than a quarter of the picture flashes more than three times a second (it starts at a fifth).
  The accessibility guideline's own area is a quarter of a 10 degree field of view, about a ninth
  of this as much; `FLASH_FIELD = 5` in `vizengine/composite.py` selects that, and then it holds
  the picture far more often on loud music (see docs/lyric-engine.md). A flicker between black and
  dark grey (under a tenth of full luminance) is not a flash by the rule and passes. A flash
  between two colours of equal brightness is caught only when one of them is a saturated red.
  A fine pattern is caught when it alternates every frame; one that alternates every third or
  fourth frame without moving any 1/144 of the picture's mean is not. Anyone on the network can
  switch the limiter off from the page. When the lyric stage fails on a frame the raw visual is
  still passed through it.
- **Your own icons are read on the render thread.** A file over 8 MB or 16 million pixels is
  skipped; an SVG gets three seconds (the picture freezes that long, once) and is drawn by
  `rsvg-convert` only, which runs no scripts and follows no references out of the folder.
- **Preset pools are curated by measurement, not by eye.** Each look has a list in
  `vizengine/data/pools.json`. Twenty-eight presets were dropped on 2026-11-28 after every pool preset
  was rendered under real lyrics and under a loud real song (text hard to read, or strobing); the
  lists of what was dropped and why are in the same file. Some picks are still harsh, and Drift is
  not always calm. `Space` skips one. A preset that cannot be drawn in time is dropped
  automatically after about a second.
- **Some presets still flash more than the limiter allows through.** On two loud captured songs
  it held some part of the picture on a tenth of the frames or more for 7 of the 110 pool presets
  (five of them in Pressure Drop's pools), on over half the frames for none. Fourteen presets it
  had to hold most were taken out of the pools. What it takes off is the excess: a fourth pulse
  in a second is muted where it would flash, the other three show at full depth.
- **A chorus flood still changes the brightness of the whole picture.** Pressure Drop and Portal
  show the second visual full screen for the hook (at most two bars or four seconds, plus the
  drain). A second visual brighter than the picture it replaces is turned down, so the flood lifts
  the picture's mean by about 0.2 of full scale at most (measured on three songs; it was up to
  0.68 and light grey to white). That is still far more than the 2 % the lyric rule allows near
  text; outside floods Pressure Drop was within 2 % around its letters on all but 1 of 150 stills.
- **Word arrival on line-timed songs is an estimate.** It follows the audio's voice band but can
  be up to half a second from the singing, more when a line's real end is far from the next
  line's start.
- **Auto has no genre or mood to go on here**, only the lyric sheet and tempo, and a tempo is
  missing or doubled for some tracks. It does not listen to the audio.
- **Real audio was tested with silent players only**: the preview player by itself (Plex), and on 2026-11-30 a room's silent player in a group led by the
  preview player, with a Plex and a Spotify track (real audio, word-timed lyrics). It has not been
  heard against a real speaker, so the picture-to-sound timing in a room is unmeasured.
- **A portal restart stops the preview player's own music.** Music Assistant sets its queue to
  idle when the player disconnects and does not resume when it returns (the picture is back about
  2 s after the restart command). It also drops the player from a room's group (see Live audio).
- **Music Assistant sometimes fails to start a Plex track** when a play command replaces a track
  that is playing ("Connection aborted", 2 of 13 play commands on 2026-11-28). The queue then says
  "playing" at 0 s with no audio, and the page shows the track with a position that creeps and
  "Synthetic" audio. Stop and play again; `scripts/capture_song.py` and `scripts/play_test.py`
  retry by themselves.
- **The preview player stays listed in Music Assistant's settings when the portal stops.** It is
  marked unavailable and hidden from the player list, but its entry is not removed. Music
  Assistant also offers it to Home Assistant like any other player (its default), so a
  "Visualizer Preview" media player may appear there.
- **Audio may be filed 20 to 40 ms late.** The first audio of a track lands at song time 0.02 to
  0.04 s instead of 0. Whether that is real (Music Assistant withholding one chunk) or an error in
  its reported position is not known; lyrics use the same clock either way.
- **Seeks.** Music Assistant's second position report after a seek is the target plus the time
  since playback last started (seek to 102 s after 6.4 s of playback: 108.4 s), corrected about
  0.3 s later. Fixed 2026-11-30 (`portal/transport.py` drops or corrects that report; a seek from
  18 s to 90 s now shows 90.1 s straight away).
- **The first half second of a track, and 0.2 to 0.4 s after a seek (about 3 s after a resume,
  which is Music Assistant's own delay), have no real audio** in the picture, because the engine
  draws 0.6 s ahead and the audio starts with the music. Since 2026-11-30 these gaps show a calm
  bed (no synthetic beat) and the music fades in without a false hit (measured live with the
  preview player; docs/presets.md, "Nothing playing, paused, gaps, metadata only"). A queue that
  runs on from one track to the next does not have this gap, but the last quarter second or so of
  a track can be filed under the wrong track if its listed length is off.
- **Beat grid.** The silent players take Sendspin's visualizer role, which carries beat times on
  Plex tracks (no downbeats). Without them (Spotify, older captures) the engine tracks the beat
  in the stored audio itself (since 2026-11-30); with no audio at all the phase is unknown and the
  metadata-only drive breathes at the tempo instead of pretending to hit beats.
- **Sync is measured in the browser, not at the screen.** On this machine it settles within
  about 10 ms. Safari is untested.
- **One viewer's settings are everyone's.** Looks, dials and the lyric offset are engine-wide; the
  page has no login, so anyone on the network can change them.
- **Playback speed other than 1.0 is ignored.**
- **Right-to-left and CJK lyrics are untested.**
- **Text can be hard to read on very busy presets**, mostly in Marquee and Low Lamp; the engine
  picks light or dark ink and a quiet spot but does not measure the result.
- **Memory.** The engine's RSS rises to 450 to 570 MB in the first ten minutes (it varies with
  the presets Auto picks) and settles around 330 MB; over 30 minutes it did not grow (2026-11-30,
  demo song, Auto). The portal stayed at about 192 MB over 30 minutes with one browser, and the
  page's buffered video stayed under 3.5 s.
- **Preset changes still compile on the render thread.** projectM compiles a preset in the same
  call that starts its blend, so it cannot be prepared ahead. The engine starts a due change in
  the spare time before a frame; a compile longer than that frame's spare time still delays one
  frame (20 to 60 ms seen, no re-anchors).
- **Stored audio is large.** Live audio is kept as one-second float blocks for up to 15 minutes of
  song, about 0.4 MB a second: roughly 95 MB for a four-minute track, 360 MB at the cap. It is
  dropped on track change.
- **The glyph atlas is one 4096 x 4096 texture and starts over when it fills.** The demo song
  across all six lyric looks fills 44 % of it. A long session, or a couple of songs in Chinese,
  Japanese or Korean, will fill it; the phrase on screen at that moment can show wrong or missing
  letters until it leaves.
- **Right-to-left lines are laid out left to right.** Each word is shaped correctly but the words
  appear in reverse reading order. Most emoji are skipped (no colour font).
- **Two lines with the same timestamp** (a lyric and its translation) get no special handling: both
  are scheduled for the same moment, so one may push the other off or overlap it. Not looked at.
- **Origin check, no login.** Since 2026-11-30 the control and video sockets refuse a browser page
  from another origin; anyone on the LAN can still open the page itself and change settings.
- **Where the audio is filed moves by a few tens of ms.** Against earlier captures of the same
  tracks, live audio sat 1 to 27 ms earlier on fresh starts and 21 to 47 ms earlier in a queue
  that ran on from track to track (Music Assistant's position shifts by about 35 ms a few
  seconds into a track and the audio follows it).
- **If Music Assistant goes away mid-song** the portal keeps counting the song forward from the
  last position it knew, past the end of the track, until the connection returns.

## Running on other GPUs

The project was written and measured on a Linux desktop with an NVIDIA RTX 3080 (Ryzen 9 7900X).
Nothing here has run on an Intel or AMD integrated GPU with Mesa. This is every assumption found
in the code that is tied to NVIDIA or to that machine, with what another machine will need.

| Where | Assumption | On an Intel or AMD GPU with Mesa |
|---|---|---|
| `vizengine/gl.py` `create_context` | `moderngl.create_context(standalone=True, backend="egl")` takes EGL device 0 through `EGL_EXT_platform_device`. On the development machine that is the NVIDIA card. | Mesa supports the same extension, but device 0 can be the software renderer (llvmpipe) when several are listed. Check the "GL:" line the engine logs at start; pass `device_index=` if it names llvmpipe. The user running the engine needs access to `/dev/dri/renderD*` (group `render` or `video`). |
| glcontext EGL backend | Opens `libGL.so` and `libEGL.so` by their unversioned names. | Present on Arch. Debian and Ubuntu only install those names with the `-dev` packages (`libgl-dev`, `libegl-dev`), or pass `libgl=`/`libegl=`. |
| `vizengine/gl.py` raw GL calls | Loads `libOpenGL.so.0` or `libGL.so.1` (libglvnd) and relies on it dispatching to the EGL context. | Works with libglvnd Mesa builds. Not checked. |
| `vizengine/encode.py` | H.264 or HEVC through `h264_nvenc` / `hevc_nvenc` (`-preset p4 -tune ll -rc vbr`, NVIDIA-only options), up to three renditions from one ffmpeg. | No NVENC. The engine falls back to `libx264 -preset ultrafast`, which was only smoke-tested (at 640x360 during this review) and costs CPU: budget one to two cores at 1080p30. There is no VAAPI or Quick Sync path (`h264_vaapi`, `h264_qsv`); one needs writing, with different rate-control and low-latency flags. |
| `vizengine/encode.py`, `vizengine/gl.py` `NV12Convert` | Every frame is converted to BT.709 NV12 on the GPU and read back (3.1 MB at 1080p, 12.4 MB at 2160p, 1.8 ms at 2160p on the 3080), written down a pipe; ffmpeg scales the smaller renditions on the CPU. | At 2160p30 that is still about 370 MB/s of readback; an integrated GPU may want the frame handed to the encoder on the GPU (VAAPI surface or DMA-BUF) instead. |
| `vizengine/encode.py` | Asks for a pipe of two frames with `F_SETPIPE_SZ`, up to `fs.pipe-max-size` (Linux only; 1 MiB by default, raise it with `sysctl fs.pipe-max-size=16777216`). | Fine on Linux; a small pipe only makes the writer thread wait. |
| Output codec | H.264 in fragmented MP4 for browsers; `--codec hevc_nvenc` gives HEVC Main (`hvc1`) for the TVs. | Needs an encoder for each codec on that GPU. |
| `vizengine/stage/field.py` | Four RGBA32F targets drawn with additive blending in one pass (multiple render targets), four RGBA16F targets, and a framebuffer mixing RGBA16F with RGBA8. Linear filtering of the float textures. | All required by OpenGL 3.3 core, so Mesa should accept them. Float blending at half resolution with four targets is the heaviest fill-rate cost in the stage and has only been timed on the RTX 3080. |
| `vizengine/composite.py` | One full-resolution pass with more than 20 texture reads a pixel, `textureLod` on a mip chain rebuilt every frame. | Standard GL 3.3. Cost on an integrated GPU unknown. |
| `patches/0001` (projectM) | The motion texture is RG16F, with an RGB10_A2 fallback in the patch. | Standard. Not exercised on Mesa. |
| `vizengine/render.py` | Two projectM instances in one context, visual A at full output size, mesh 48x32; presets load on the render thread (20 to 400 ms on the 3080). | Shader compiles are slower on Mesa, so preset changes will stall longer; more than 350 ms late re-anchors the timeline (a visible skip). The watchdog that drops presets slower than 85 % of a frame was tuned on the 3080 and stops after four rejections a minute, so on a slow GPU it gives up and the stream runs late. Expect to lower the resolution of A and trim the preset pools. |
| `vizengine/stage/fonts.py` `SYSTEM_FALLBACKS` | Fallback fonts for Chinese, Japanese, Korean, Arabic, Hebrew, Thai and Devanagari at Arch Linux paths. | Other distributions keep them elsewhere (`/usr/share/fonts/truetype/noto/...`); a missing file is skipped silently and those scripts draw as gaps. |
| `config/example.json` | `ma_url` defaults to `http://music-assistant.local:8095`. | On the Music Assistant machine itself use `http://localhost:8095`. |
| `scripts/setup.sh` | Builds libprojectM from source; needs git, cmake, a C++ compiler and network access to GitHub. Python is pinned to 3.12 with `uv`. | Same elsewhere, or copy `third_party/` across from a machine with the same distribution. |
| Performance figures in these docs | Frame times, the 0.6 s lead, the bitrate ladder and the memory figures come from the development machine. | None of them transfer. Measure with `scripts/perf/` before choosing resolution and frame rate. |
