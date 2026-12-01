<img src="assets/icon.svg" width="64" height="64" alt="">

# TV Lyric Visualizer

A music visualizer for the TVs in your house. A Linux machine with a GPU renders projectM
(MilkDrop) visuals with the song's lyrics set in moving type on top, and streams the picture to
Android TVs, Fire TVs or a browser. It follows what Music Assistant plays, hears the real audio
through a silent Sendspin player, and every room is a Home Assistant device you can put on a
dashboard, a scene or a voice command.

<p>
  <img src="docs/images/demo.gif" width="480" alt="A kaleidoscope preset with the demo song's lyrics, animated">
</p>
<p>
  <img src="docs/images/neon-street.jpg" width="270" alt="A rainy neon street at night with a lyric line across the top">
  <img src="docs/images/ink-marble.jpg" width="270" alt="Marbled ink in indigo and cream with one word in serif type">
  <img src="docs/images/grid-floor.jpg" width="270" alt="A ruled floor under a polygon sun with a lyric line in outline type">
  <img src="docs/images/night-flyover.jpg" width="270" alt="An aerial view of a city at night with a word and a background vocal">
  <img src="docs/images/kaleido-flash.jpg" width="270" alt="Petals around a dark centre with one large word">
  <img src="docs/images/christmas-lights.jpg" width="270" alt="Out-of-focus Christmas lights with one word in warm serif type">
</p>

The pictures above come straight from the engine, rendered with the bundled demo song
(synthesised music, original lyrics) and the presets written for this project.

## Hardware

| | |
| --- | --- |
| Render machine | Linux with an NVIDIA GPU: OpenGL 3.3 over headless EGL, NVENC for H.264 and HEVC. Developed on an RTX 3080, which streams 2160p to one room plus 1080p to another, or 1440p to three. Other GPUs are untested ([notes](docs/hub.md#running-on-other-gpus)). |
| TVs | Android TV, Google TV or Fire TV, Android 7.1 (API 25) or newer, on the same LAN. Tested on Fire TV Stick 4K, a Fire TV Edition television and an onn 4K Plus box. Any browser also works. |
| Music | [Music Assistant](https://music-assistant.io) 2.10 or newer. Speakers that play over Sendspin (Voice PE, the Music Assistant apps, Sendspin clients) give the visualizer real audio; others give it track metadata. |
| Home Assistant | Optional: the MQTT integration and a broker (the Mosquitto add-on). |

## Quickstart (about 10 minutes)

**1. Build and run the hub** (git, cmake, a C++ compiler, ffmpeg and [uv](https://docs.astral.sh/uv/)):

```sh
git clone https://github.com/joey12725/tv-lyric-visualizer && cd tv-lyric-visualizer
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -e '.[dev]'
SKIP_SEMANTICS=1 scripts/setup.sh      # builds projectM, fetches the preset pack, textures, fonts
scripts/run.sh
```

Open `http://<this machine>:8787`: the demo song plays with lyrics.

**2. Follow Music Assistant:** create a long-lived token in Music Assistant (your profile), then

```sh
cp config/example.json config/local.json                  # set "ma_url"
printf '%s\n' '<token>' > config/ma_token && chmod 600 config/ma_token
cp config/rooms.example.json config/rooms.json            # your rooms
scripts/install_service.sh                                # run it as a systemd user service
```

**3. Put it on a TV** (JDK 17 and the Android SDK):

```sh
echo "sdk.dir=$ANDROID_HOME" > android/local.properties
./android/gradlew -p android assembleDebug
adb connect <tv-ip>:5555 && adb install -r android/app/build/outputs/apk/debug/app-debug.apk
```

Open "TV Lyric Visualizer" on the TV, enter `http://<hub>:8787` and the room, press Start.
Details: [docs/setup.md](docs/setup.md).

## Features

| Area | What you get | Needs |
| --- | --- | --- |
| **Visuals** (core) | 42 presets: line-art geometry, flowing organic pictures, realistic night scenes and a Christmas one, each with four-colour palettes and a brightness dial. Auto picks one per song from genre, mood, tempo and the lyrics. A flash limiter keeps it comfortable to watch. | GPU, `scripts/setup.sh` |
| **Lyrics** (core) | Word-timed lyrics drawn as moving type: phrases placed in the calm parts of the picture, the words that matter set larger, letters burned into the visual's feedback so the picture flows around them. Line-timed lyrics are swept, or timed word by word from the audio. | Music Assistant or LRCLIB; optional alignment model |
| **Real audio** | A silent Sendspin player per room joins the room's speaker group, so the visual moves to the actual sound 12 s before you hear it. Without it, motion follows the beat from track metadata. | Music Assistant with Sendspin speakers |
| **TV streaming** | One stream per room to any number of TVs, H.264 or HEVC up to 2160p, picked per TV from its decoder and panel, stepped down and back up when Wi-Fi or the GPU struggles. TVs in a room show the same frame at the same time. | Android TV client |
| **Home Assistant** | Each room is a device: on/off switch, preset, overlay, four colour lights, brightness, lyric offset, music source, status and track sensors. Scenes and automations work; turning the switch on wakes the TV and opens the client. | MQTT broker; ADB or HA's Android TV integration to open TVs |
| **Your images** | Drop PNG, WebP or SVG files into `config/icons/` and they bounce around the screen when nothing is playing, coloured by the preset. | Nothing |
| **Assistants** | A token-protected JSON API and a ready-made skill, so a Hermes agent (or any agent) can put the visualizer on, change the preset or colours, and say what is playing. Or use the Home Assistant entities. | Optional |
| **Browser preview** | The hub's page shows any room or its own preview room, with live tuning controls. | A browser |

Everything personal is configuration: rooms, which speakers and TVs are in them, addresses and
tokens. See [docs/configuration.md](docs/configuration.md).

## How it fits together

```
Music Assistant ──queue, lyrics, metadata──▶ ┌──────────── hub (portal, Python) ─────────────┐
      │                                       │ per room: render engine (projectM + lyric     │
      └──Sendspin audio (silent players)────▶ │ stage, OpenGL) ─▶ NVENC ─▶ fMP4 / Annex-B     │
                                              └───┬──────────────┬──────────────┬─────────────┘
LRCLIB ──lyrics (cached)─────────────────────────▶│              │              │
                                     WebSocket per TV         browser        MQTT discovery
                                                  ▼              ▼              ▼
                                       Android TV client    web preview    Home Assistant ◀── assistant
                                       (MediaCodec)                         (or the hub's API)
```

The hub runs one render engine per active room and one for the browser preview. Each engine
draws the picture, encodes it, and stamps every frame with the wall-clock moment it should be
seen; the TVs sync their clocks to the hub and show each frame on time. Home Assistant holds the
settings; the hub applies them and the TVs' side menus change them through the hub.

## Documentation

- [Setup](docs/setup.md) and the [configuration reference](docs/configuration.md).
- [Home Assistant](docs/home-assistant.md): entities, dashboard card, scenes, how TVs are opened.
- [Android TV client](docs/android-client.md) and the [TV protocol](docs/tv-protocol.md).
- [Assistants](docs/assistants.md): the API and the Hermes skill.
- [Presets](docs/presets.md): the catalogue, Auto, music reactivity, flash levels.
- [Lyric engine](docs/lyric-engine.md): timing, placement, emphasis, the flash limiter.
- [The hub and the browser preview](docs/hub.md), and [smoothness](docs/smoothness.md) (how the picture stays even).

## Development

```sh
.venv/bin/ruff check .
.venv/bin/python -m pytest -q                 # GPU and projectM tests skip without scripts/setup.sh
./android/gradlew -p android testDebugUnitTest
```

CI runs these on every push: [.github/workflows/ci.yml](.github/workflows/ci.yml). Developer tools
live in `scripts/` and `vizengine/tools/` (offline renders, contact sheets, reactivity and flash
measurements, stutter and capacity benchmarks); they write to `out/`, which is git-ignored.

## Licence and credits

MIT licensed ([LICENSE](LICENSE)), Copyright (c) 2026 Joey Hersh. The original presets in
`vizengine/data/milk/` are part of that.

Built on [projectM](https://github.com/projectM-visualizer/projectm) (LGPL-2.1), which
`scripts/setup.sh` builds from source as a shared library with the small patch in
[patches/](patches/README.md) (also LGPL-2.1). The "Cream of the Crop" preset pack curated by
ISOSCELES and the MilkDrop texture pack are fetched from the projectM project, not redistributed.
Fonts are from Google Fonts (SIL OFL). Lyrics come from Music Assistant and
[LRCLIB](https://lrclib.net). Word valence data: VADER, AFINN, labMT and the Glasgow Norms. Full
list: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

This project is not affiliated with projectM, Music Assistant, Home Assistant, Nous Research,
Amazon or Google.
