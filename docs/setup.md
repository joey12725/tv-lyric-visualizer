# Setup

## What you need

| | |
| --- | --- |
| Render machine | Linux with an NVIDIA GPU (OpenGL 3.3 over headless EGL, NVENC for H.264/HEVC). Developed on an RTX 3080. Other GPUs: see [the hub, "Running on other GPUs"](hub.md#running-on-other-gpus). |
| Software | git, cmake, a C++17 compiler, ffmpeg, [uv](https://docs.astral.sh/uv/) (or Python 3.12 and pip). Optional: `rsvg-convert` (SVG icons), `adb` (opening TVs). |
| Music | [Music Assistant](https://music-assistant.io) 2.10 or newer, for what is playing, lyrics and live audio (Sendspin). Without it the hub plays a built-in demo song. |
| TVs | Android TV, Google TV or Fire TV, Android 7.1 (API 25) or newer. Optional: a browser works too. |
| Home Assistant | Optional. Any recent version with the MQTT integration and a broker (the Mosquitto add-on). |

## 1. Build and run the hub

```sh
git clone https://github.com/joey12725/tv-lyric-visualizer
cd tv-lyric-visualizer
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e '.[dev]'
SKIP_SEMANTICS=1 scripts/setup.sh     # builds projectM, fetches presets, textures, fonts (~5 min)
scripts/run.sh
```

Open `http://<this machine>:8787`. You see the demo song: synthesised music with original lyrics,
the visual changing with the sections.

`scripts/setup.sh` is idempotent. `FORCE=1` rebuilds projectM. Without `SKIP_SEMANTICS=1` it also
downloads about 1 GB (ConceptNet, Numberbatch, WordNet) and builds the theme tables that decide
which lyric words stand out by meaning; without them emphasis falls back to the sung title,
valence and held notes.

## 2. Connect Music Assistant

1. In the Music Assistant web UI, open your profile and create a long-lived token.
2. Save it on the hub machine:

   ```sh
   cp config/example.json config/local.json      # then set "ma_url"
   printf '%s\n' 'paste-the-token' > config/ma_token && chmod 600 config/ma_token
   ```

The hub picks the token up within 10 seconds and follows whatever is playing. It registers a
silent Sendspin player, "Visualizer Preview"; add it to a speaker group in Music Assistant and the
page switches from "Synthetic (beat-driven)" to "Real audio". See [the hub](hub.md).

## 3. Rooms

Copy `config/rooms.example.json` to `config/rooms.json` and list your rooms. Each room's `words`
match the names of its Music Assistant players. Restart the hub. Every room gets its own stream,
its own silent player while a TV watches it, and its own Home Assistant device.

## 4. A TV

Build and install the [Android TV client](android-client.md), open it, enter the hub address and
the room, press Start.

## 5. Run it as a service

```sh
scripts/install_service.sh          # systemd user unit tv-lyric-visualizer.service, starts at boot
journalctl --user -u tv-lyric-visualizer -f
```

`deploy/systemd/tv-lyric-visualizer.service` is the unit. `scripts/install_service.sh --remove`
takes it out again.

A container recipe is in `deploy/docker/` (NVIDIA Container Toolkit, host networking). It has not
been tested on hardware yet; the systemd service is the supported way.

## 6. Optional extras

- **Home Assistant**: [home-assistant.md](home-assistant.md).
- **An assistant** (Hermes or any agent that can make HTTP calls): [assistants.md](assistants.md).
- **Your own images** for the bouncing-icon overlay: drop PNG, WebP or SVG files with
  transparency into `config/icons/`; one named `default.*` is used until you pick another
  (`config/icons/README.md`).
- **Word timing from the audio** for songs whose lyrics are timed per line only:
  `scripts/setup_align.sh` (about 6 GB of PyTorch), then `"align": true`. Read the model licence
  note in `THIRD_PARTY_NOTICES.md` first.

## Firewall

The TVs and browsers connect to tcp 8787 on the hub. The hub connects out to Music Assistant (tcp
8095 for the API, 8927 for Sendspin audio), to your MQTT broker (1883) and, for lyrics, to
lrclib.net. On a host firewall, allow your LAN to reach tcp 8787.
