# TV protocol (hub <-> TV client)

Protocol version: **4** (the hub also accepts version 1, 2 and 3 clients)

## Changes

- 2026-11-30 v4 (additive; v1-v3 clients keep working): a per-room music source (`settings.values.source`,
  `options.sources`, `state.listening`; 3.6, 3.8), `visible` reports from the client so the HA
  "showing" switch tells the truth (3.13), the decoder output check (`decode_check_request` /
  `decode_check`, 3.14), optional decoder knobs in `config.decoder` (3.2), and the client's
  exported open entry point used by the hub's opener (section 2). `/tv/info` reports `"protocol": 4`.
- 2026-11-30 v3 (additive; v1 and v2 clients keep working): the hub picks codec, size and
  bitrate per room and may change them mid-session (section 5). A `config` with a new `epoch`
  now means "from this epoch's first keyframe on"; a v3 client keeps showing the frames of the
  previous epoch it already has and switches decoders when the new epoch reaches the head of its
  buffer (3.2). The first frame of a stream handover carries no discontinuity flag (3.3). New
  optional `stats` fields (3.9), new `proof_request` / `displayed` exchange and the
  `GET /tv/proof` endpoint (3.12). `/tv/info` reports `"protocol": 3`.
- 2026-11-30 v2 (additive; a v1 client keeps working): new optional client message `now_playing`
  (3.11) so the TV can report what an app on the TV itself plays (the Spotify app), for the
  metadata-only mode; `/tv/info` reports `"protocol": 2, "min_protocol": 1`; hello may say
  `"protocol": 1` or `2`.
- 2026-11-30 v1: first version.

## Overview

The hub is the `tv-lyric-visualizer` process on the render machine (`http://<hub>:8787`). It runs
one render session per room on demand and streams the picture to the room's TVs over one
WebSocket. The TV client decodes with `MediaCodec` onto a `SurfaceView` and shows each frame at
the hub wall-clock time stamped on it. No audio ever goes to the TV.

Settings (preset, overlay, colours, brightness, lyric offset, showing) live in Home Assistant when
the bridge is on, and in the hub otherwise. The hub applies them and tells the TV the current
values and the option lists over the same socket so the TV can draw its side menu. When the user
changes something in the side menu, the TV sends a `set` message; the hub writes it to Home
Assistant, and the change comes back to everyone (hub, TV, HA dashboards). HA is the authority.

Room ids come from the hub's `config/rooms.json` (for example `living_room`, `bedroom`); the hub
also accepts the id with `-` for `_` and any `aliases` listed there.

Must work on Android 7.1 (API 25) to 14, 32-bit, 2 GB RAM.

## Network

The TVs connect directly to the hub over the LAN: `ws://<hub>:8787/tv/stream`. Allow tcp 8787 on
the hub machine's firewall from your LAN. A VPN or mesh route that captures the LAN subnet on the
hub machine breaks this in a way that looks like Wi-Fi isolation; check from the TV first
(`adb shell curl -sS http://<hub>:8787/tv/info`).

## 1. Finding the hub

The client tries, in order, and uses the first that answers `GET <base>/tv/info` with
`{"service":"tv-visualizer", ...}`:

1. **The open command.** When the hub opens the client over ADB it passes `--es hub <url>`; a
   custom launcher that listens for the HA event `tv_visualizer_command` gets `hub` in the event.
2. **The last hub that answered** (remembered on the TV).
3. **The configured hub** (the client's setup screen).
4. Last resort: `http://10.0.2.2:8787` (the host machine, as seen from the Android emulator).

A client may also read `sensor.tv_visualizer_hub` from Home Assistant: its state is the hub's
base URL (also in its `url` attribute).

`GET /tv/info` (JSON, no auth, no secrets):

```json
{"service": "tv-visualizer", "protocol": 2, "min_protocol": 1,
 "rooms": ["living_room", "bedroom"],
 "stream": "/tv/stream", "hub_version": "0.1"}
```

## 2. Opening and closing the visualizer

HA has a per-room switch "Visualizer" (`switch.visualizer_<room>_showing`). Turning it on makes
the hub fire the HA event `tv_visualizer_command` with `{"room", "command": "visualizer", "action":
"open", "hub"}`; turning it off fires the same with `"action": "close"`. A launcher on the TV may
listen for it. The bundled client does not need it: the hub's opener starts it.

**Opening from any state (v4).** A TV whose panel is off often has no network at all. When
someone turns the switch on (not when a retained state is restored), the hub's opener
(`portal/tv_open.py`) also, for a room listed in `config/tvs.json`:

1. fires the event (as above);
2. starts the client. Fire OS accepts one network ADB client, and Home Assistant's androidtv
   integration may already hold it. When the TV's HA entity (`haEntity`, otherwise
   `media_player.fire_tv_<host with dots as underscores>`) exists and is not `unavailable`, the
   hub sends `input keyevent KEYCODE_WAKEUP` and
   `am start -n io.github.tvlyricviz/.VisualizerActivity --es hub <hub url> --es room <room> --es reason ha`
   through the HA service `androidtv.adb_command`. Otherwise it uses direct ADB on `<host>:5555`.
   If direct `adb connect` fails, or `adb devices` shows that serial `offline` or `unauthorized`,
   the hub tries the HA command as well. `activity` in `tvs.json` names another app to start;
   `broadcast` gives an intent the hub sends instead when that activity is not exported;
3. if ping answers, the hub never sends IR (an IR power command is usually a toggle). If the TV
   has no network: calls that room's `wake` service through HA **once**, then waits up to 60 s for
   the HA entity to leave `off` / `unavailable` or for the ADB port, whichever comes first, and
   does step 2.

The client runs in its own task (`taskAffinity`), so leaving it (switch off, Back) returns the TV
to the app that was in front before, or to the home screen. If no TV of the room becomes visible
within 75 s the hub turns the switch back off and says why in the status sensor (`open_failed`).
The hub button `button.tv_visualizer_open_all` (and `..._close_all`) does the same for every room.

If the client is connected and the switch is turned off, the hub also sends
`{"type":"stop","reason":"off"}` before closing the socket with code 4010.
When the user leaves the visualizer on the TV (Back/Home), the client sends
`{"type":"set","showing":false}` before closing, so HA shows it as off.

## 3. The stream socket

    ws://<hub>/tv/stream?room=<room>&v=2

- One socket per TV. Text messages are UTF-8 JSON objects with a `type`. Binary messages are video.
- The client must send `hello` as its first message within 5 s, or the hub closes with 4001.
- No `Origin` header is required (Android clients send none). Browser origins other than the
  hub's own are refused (close 4003).
- WebSocket ping/pong: the hub pings every 10 s (OkHttp answers automatically). The hub also
  sends `state` at least every 2 s, so a client that hears nothing for 6 s should treat the
  connection as dead and reconnect.
- Per-message compression is off.

### 3.1 hello (client -> hub, first message)

```json
{"type": "hello", "protocol": 2, "room": "living_room",
 "client": {"app": "tv-lyric-visualizer-android", "version": "0.1.0", "model": "AFTMM", "sdk": 25, "abi": "armeabi-v7a"},
 "display": {"width": 1920, "height": 1080, "refresh_hz": 60.0,
             "modes": [[3840, 2160, 60.0], [1920, 1080, 60.0]]},
 "decoders": [
   {"mime": "video/avc",  "name": "OMX.MTK.VIDEO.DECODER.AVC", "hw": true,
    "max_width": 1920, "max_height": 1088, "max_fps": 60,
    "profiles": ["baseline", "main", "high"], "max_level": "4.2"},
   {"mime": "video/hevc", "name": "OMX.MTK.VIDEO.DECODER.HEVC", "hw": true,
    "max_width": 3840, "max_height": 2160, "max_fps": 60,
    "profiles": ["main"], "max_level": "5.1"}
 ],
 "max_bitrate_mbps": null,
 "network": "wifi"}
```

- `display`: the physical panel mode when known (`Display.getMode()` / `getSupportedModes()` on
  API 23+), not the 1080p UI size. Report the UI size if nothing better is known.
- `decoders`: from `MediaCodecList(REGULAR_CODECS)`, hardware decoders only when any exist.
  `max_width`/`max_height` from `VideoCapabilities.getSupportedWidths/Heights()`, `max_fps` from
  `getSupportedFrameRatesFor(max_width, max_height)` (upper), profiles mapped from
  `CodecProfileLevel` (`AVCProfileBaseline`->"baseline", `AVCProfileConstrainedBaseline`
  ->"constrained_baseline", `AVCProfileMain`->"main", `AVCProfileHigh`->"high",
  `HEVCProfileMain`->"main", `HEVCProfileMain10`->"main10"), `max_level` as "4.1", "5.1"...
- Unknown fields are ignored by both sides. Missing fields mean "unknown".

### 3.2 config (hub -> client)

Sent after `hello`, and again whenever the stream changes (new codec, size, engine restart). The
client must (re)configure its decoder on every `config` with a new `epoch`.

```json
{"type": "config", "protocol": 2, "room": "living_room", "session": "living_room",
 "epoch": 3, "codec": "h264", "mime": "video/avc", "profile": "high",
 "width": 1920, "height": 1080, "fps": 30,
 "csd": ["AAAAAWdkACis...", "AAAAAWjrjyw="],
 "lead_ms": 400, "display_offset_ms": 0}
```

- `codec`: `h264` or `hevc`; `mime` is the MediaCodec MIME type.
- `csd`: base64 of Annex-B parameter sets, in order: for H.264 `[SPS, PPS]` (put them in
  `MediaFormat` as `csd-0` and `csd-1`); for HEVC one entry `[VPS+SPS+PPS]` (`csd-0`). Every
  keyframe in the stream also carries its parameter sets in-band, so a decoder that ignores `csd`
  still works.
- `lead_ms`: roughly how far ahead of its show time a frame arrives (the decoder buffer to keep).
- `decoder` (v4, optional, every field optional): knobs the client applies when it creates the
  decoder for this epoch: `{"view": "surface" | "texture", "adaptive": true | false,
  "low_latency": true | false, "operating_rate": 30, "priority": 0, "max_input": 4194304,
  "name": "OMX.MS.HEVC.Decoder"}`. `view: texture` renders through a `TextureView` (debug; screencap
  can see it); `adaptive: false` never sets `KEY_MAX_WIDTH/HEIGHT`; `low_latency` sets
  `KEY_LOW_LATENCY` (API 30+); `operating_rate`/`priority` set those keys (API 23+); `name` picks a
  specific decoder. Missing = the client's defaults. The client reports what it applied in
  `stats.decoder_opts`.
- `display_offset_ms`: informational; the hub has already applied the room's display offset to
  every `show` time (section 4). The client applies nothing extra.
- After `config` the hub sends the frames from the most recent keyframe onward (keyframe on
  join), then live frames. Frames already late are still sent so the decoder can be primed.
- **Mid-session changes (v3).** The hub changes a room's stream (size, codec, bitrate) by
  handing the room to a second render process (section 5). The client then receives a `config`
  with a new `epoch`, followed by frames of that epoch starting at a keyframe. Their `show_us`
  continue the same timeline; `media_us` restarts. A v3 client must:
  1. keep `config` and frames in socket order (a frame of the new epoch must never be judged
     against the old config);
  2. keep decoding and showing the frames of the old epoch it already has, at their times;
  3. drop frames of the new epoch until its first keyframe;
  4. when the first frame of the new epoch reaches the head of its queue, reconfigure: create a
     new decoder (new mime, size, `csd`), or keep a decoder configured for adaptive playback
     (`FEATURE_AdaptivePlayback` with `KEY_MAX_WIDTH`/`KEY_MAX_HEIGHT`) when only the size changes
     within that maximum; then feed the keyframe.
  A v1/v2 client resets at once on the new `config` (it loses the ~0.5 s it had buffered and
  shows the new stream from its keyframe). After a reconnect every client resets.

### 3.3 Video frames (hub -> client, binary)

One binary message = one access unit (one picture), Annex-B (start codes `00 00 00 01`),
preceded by a header. All integers are big-endian.

| Offset | Size | Field |
|---|---|---|
| 0 | 1 | `header_len` (24 in v1; skip `header_len` bytes to reach the payload, for forward compatibility) |
| 1 | 1 | `flags`: bit 0 keyframe (IDR, parameter sets included), bit 1 discontinuity (first frame after a seek, re-anchor or engine restart; flush scheduling, not the decoder; not set on the first frame of a v3 stream handover, whose timeline continues), other bits 0 |
| 2 | 2 | `epoch` (low 16 bits of the config epoch; drop frames whose epoch is not the current config's) |
| 4 | 4 | `seq` (frame counter, +1 per frame within an epoch; a gap means the hub dropped frames for this client: wait for the next keyframe) |
| 8 | 8 | `media_us` (signed; presentation time in the stream's own timeline, microseconds; use as the `presentationTimeUs` passed to `queueInputBuffer`) |
| 16 | 8 | `show_us` (signed; hub wall clock, Unix microseconds, at which the frame should be on screen, room display offset already applied; 0 = unknown, show as soon as decoded) |
| 24 | ... | Annex-B payload |

No B-frames: decode order is presentation order. Keyframes every 1 to 2 s.

### 3.4 Clock sync (both directions)

The client keeps an estimate of `offset = hub_clock - local_clock` with a ping/pong exchange.
All times are Unix microseconds (integers).

    client -> hub   {"type": "ping", "id": 17, "t0": <client send time>}
    hub -> client   {"type": "pong", "id": 17, "t0": <echoed>, "t1": <hub receive>, "t2": <hub send>}

On receiving the pong at local time `t3`: `rtt = (t3 - t0) - (t2 - t1)`,
`offset = ((t1 - t0) + (t2 - t3)) / 2`. Keep the last 16 samples and use the offset of the
sample with the smallest `rtt`. Ping 8 times 100 ms apart after connecting, then every 2 s.
Ignore samples with `rtt` over 200 ms unless nothing better exists. Use
`System.currentTimeMillis()`-based microseconds for `t0`/`t3` and map to `System.nanoTime()`
once per sample when scheduling (wall clocks can step; nanoTime does not).

### 3.5 Frame scheduling (client)

For each decoded output buffer, take the frame's `show_us` (keep a map from `media_us` to
`show_us` for frames in flight):

    local_show_us = show_us - offset
    render_ns     = nanoTime_now + (local_show_us - wall_now_us) * 1000

- Release with `releaseOutputBuffer(index, render_ns)` (API 21+) when the frame is due within
  the next 1 s.
- Late by more than one frame period (33 ms at 30 fps): release without rendering
  (`releaseOutputBuffer(index, false)`), except when nothing has been shown for 250 ms; then show
  it at once (better a late picture than a frozen one).
- More than 2 s early: keep it (the hub's lead is normally 0.2 to 0.6 s). More than 5 s early or
  late for 10 consecutive frames: assume the clock estimate is wrong, re-run the 8 fast pings.
- `show_us == 0`: render as soon as decoded.
- On `discontinuity`: drop scheduled-but-unshown frames and start fresh from this frame.

Keep about 1 s of input buffered at most; if the socket delivers faster than real time (a
keyframe-on-join burst), decode as fast as possible and let the lateness rule discard frames.

### 3.6 settings and options (hub -> client)

Sent after `config`, and whenever they change (an HA change reaches the TV within about a
second).

```json
{"type": "settings", "room": "living_room",
 "values": {"preset": "soft-ribbons", "overlay": "auto", "no_lyrics_icon": true,
            "colors": ["#ff6a00", "#ffd23f", "#3a86ff", "#8338ec"],
            "brightness": 0.85, "lyric_offset_ms": 0, "showing": true}}
```

```json
{"type": "options",
 "presets": [{"id": "soft-ribbons", "name": "Soft Ribbons With Slow Colour Waves",
              "description": "...", "universal": true, "flash": "low",
              "overlays": ["lyrics", "icon", "none"]}],
 "overlays": [{"id": "auto", "name": "Lyrics, bouncing icon when idle"}, {"id": "lyrics", "name": "Lyrics"},
              {"id": "icon", "name": "Bouncing icon"}, {"id": "none", "name": "None"}],
 "colors": {"count": 4, "swatches": [["#ff6a00", "#ffd23f", "#3a86ff", "#8338ec"]]},
 "brightness": {"min": 0.0, "max": 1.0, "step": 0.05},
 "lyric_offset_ms": {"min": -2000, "max": 2000, "step": 50}}
```

- `source` (v4): `"auto"` or a Music Assistant player id. `options.sources` lists the choices:
  `[{"id": "auto", "name": "Auto"}, {"id": "up00d4e5f6", "name": "Bedroom Speaker", "room": true,
  "playing": false}, ...]` (this room's players first, then the rest of the house; the hub's own
  silent players are never listed). Auto follows this room's players when one of them plays (or
  is paused), else whatever plays anywhere in the house, else shows "Nothing playing". The TV menu
  shows a "Music source" row; the HA entity is `select.visualizer_<room>_source`.
- `colors`: up to four `#rrggbb`; an empty list means "the preset's own colours".
  `options.colors.swatches` is a short list of good palettes for the menu (each four colours).
- Option ids are stable; names are what to show. The preset list comes from the engine's
  catalogue and can change when the hub restarts: always draw the menu from the latest `options`.

### 3.7 set (client -> hub)

The side menu changes a setting by sending only the changed fields:

    {"type": "set", "id": 5, "values": {"preset": "neon-grid"}}

The hub validates, writes the value to Home Assistant, and replies

    {"type": "set_result", "id": 5, "ok": true}        or
    {"type": "set_result", "id": 5, "ok": false, "error": "unknown preset"}

`ok: true` means HA accepted it; the new value arrives in a `settings` message once HA reports
it (normally within 0.5 s). The menu should show the pending value until then and fall back to
the `settings` value if `ok` is false. If HA is unreachable the hub applies the change locally
for this session, replies `ok: true, "local_only": true`, and writes it to HA when HA is back.

The TV may instead call HA directly with its own HA client (the entity ids are in `state.ha`
below); the result is the same. Never talk to the engine directly.

### 3.8 state (hub -> client, at least every 2 s and on change)

```json
{"type": "state", "room": "living_room", "status": "playing",
 "track": {"title": "...", "artist": "...", "album": "...", "duration": 215.0, "image": null},
 "position": 63.2, "playing": true,
 "audio_mode": "real", "source": "music_assistant",
 "preset_name": "Soft Ribbons With Slow Colour Waves",
 "lyrics": "word", "viewers": 2,
 "ha": {"preset": "select.visualizer_living_room_preset", "overlay": "select.visualizer_living_room_overlay",
        "colors": ["light.visualizer_living_room_color_1", "...", "...", "..."],
        "brightness": "number.visualizer_living_room_brightness",
        "lyric_offset_ms": "number.visualizer_living_room_lyric_offset",
        "showing": "switch.visualizer_living_room_showing"}}
```

- `status`: `idle` (nothing playing), `playing`, `paused`, `starting`.
- `audio_mode`: `real` (the room's audio reaches the engine), `metadata` (track and position
  only; motion follows tempo), `demo`.
- `listening` (v4): what the room follows right now, so the TV can say it:
  `{"player_id": "up00a1b2c3", "name": "Living Room Speaker", "why": "room" | "house" | "chosen" | "tv" | "none",
  "playing": true}`. `why`: `room` = one of this room's players, `house` = Auto fell back to a
  player elsewhere in the house, `chosen` = the Music source setting names it, `tv` = an app on
  the TV (3.11), `none` = nothing playing anywhere. The TV shows "Listening to <name>" for a few
  seconds when it changes and in the idle hint ("Nothing playing in the house").
- `ha` lists the HA entity ids (informational; exact ids are whatever HA assigned, read them from
  here, do not build them).
- The client may show a small corner hint in `idle` (for example "Nothing playing"), or nothing.

### 3.9 stats (client -> hub, every 5 s)

    {"type": "stats", "received": 1500, "decoded": 1498, "shown": 1490, "dropped_late": 8,
     "late_ms_p50": 4, "late_ms_p95": 21, "offset_us": -1234, "rtt_us": 3100,
     "decoder": "OMX.MTK.VIDEO.DECODER.AVC", "queue": 9}

v3 adds (all optional; the hub uses them to choose the stream, section 5):

    "resets": 0,               decoder failures (a planned switch or reconnect is not counted)
    "decoder_failed": false,   the client gave up on the decoder for now
    "decode_ms_p50": 4, "decode_ms_p95": 9,   queue-to-output time of the decoder
    "rendered": 1480, "rendered_late": 3,     OnFrameRenderedListener counts (API 23+; 0 if the device never calls it)
    "epoch": 4, "width": 3840, "height": 2160, "codec": "hevc",
    "switch_gap_ms": 120,      last epoch switch: last old frame on screen to first new one
    "wifi": {"link_mbps": 866, "rssi": -52, "freq_mhz": 5180}   omitted on Ethernet

`shown`, `dropped_late` and `resets` are cumulative for the connection. The hub shows these in
`/api/state`. They are not Home Assistant attributes: the Pi records every change, and the
counters move on every frame.

### 3.11 now_playing (client -> hub, optional, v2)

When an app on the TV itself plays music (typically the Spotify TV app, which never passes
through Music Assistant), the TV can tell the hub what is playing, so the visualizer still shows
lyrics in time and moves at the song's pace (metadata-only mode). Read it from the active
`MediaSession` (`MediaSessionManager.getActiveSessions` with a `NotificationListenerService`
component, which needs the notification-listener permission; grant it once over ADB with
`cmd notification allow_listener <package>/<service>`). Send it on every metadata or playback
state change and every 10 s while playing; send `{"type":"now_playing","playing":false}` when the
session stops or goes away.

    {"type": "now_playing", "app": "com.spotify.tv.android",
     "title": "...", "artist": "...", "album": "...", "duration_ms": 215000,
     "playing": true, "position_ms": 63200, "position_at_us": <client wall clock, Unix us>,
     "speed": 1.0}

`position_at_us` is the client's clock at which `position_ms` was true (from
`PlaybackState.getLastPositionUpdateTime()`, which is `SystemClock.elapsedRealtime()`-based:
convert to wall time). The hub converts it with the clock offset. The hub uses this only
while Music Assistant has nothing playing for that room. Never send audio.

### 3.12 Frame proof (v3)

Fire TV screenshots cannot capture the video plane. To prove what a TV shows, the hub asks it:

    hub -> client  {"type": "proof_request", "id": 3}
    client -> hub  {"type": "displayed", "id": 3, "epoch": 4, "media_us": 47766667,
                    "show_us": <hub wall clock us>, "at_us": <client wall clock us when it reached the screen>,
                    "source": "rendered"|"released", "width": 1920, "height": 1080, "codec": "hevc"}
                   or {"type": "displayed", "id": 3, "none": true}

`source` is `rendered` when the frame-rendered callback reported it, `released` when only the
release for rendering is known. The hub keeps the access units it sent in the last ~4 s (from a
keyframe), decodes from that keyframe through the reported frame and saves the picture:

    GET /tv/proof?room=living_room[&viewer=<id prefix>]
    -> {"room", "viewer", "displayed": {...}, "frame": {"epoch", "media_us", "show_us", "codec",
        "width", "height", "sent_at"}, "lag_ms", "png": "/tv/proof/living_room/<file>.png"}
       or {"error": "no_tv" | "timeout" | "none_shown" | "not_in_ring" | "decode_failed", ...}

`lag_ms` is how old the frame was when the answer was ready (decoding a 2160p GOP takes up to
~3 s). Files go to `out/proof/<room>/` (newest 50 kept) with a JSON sidecar. Same origin rule as
the other endpoints.

### 3.13 visible (client -> hub, v4)

    {"type": "visible", "visible": true | false, "reason": "resumed" | "paused" | "stopped" | "back" | "home"}

Sent after `hello` (`true` once the activity is resumed and the first frame is on screen, or at
once if nothing is decodable yet) and on every change. The hub keeps the room's HA switch
`switch.visualizer_<room>_showing` **on only while at least one TV of the room is connected and
visible**. A v1-v3 client counts as visible while its socket is open. After the socket of the
last visible TV closes the hub waits 8 s (a reconnect keeps it on), then turns the switch off.
`set {"showing": false}` from the client (Back) turns it off at once, as before.

The other direction is the same rule. When a v4 client reports `visible: true`, or a v1–v3 client
connects, and the switch is off, the hub publishes the switch **ON**. That publish is retained
state only: it does not fire `tv_visualizer_command` and it does not run the opener. A visualizer
opened from the TV's remote or by an ADB start still shows as on.

### 3.14 Decoder output check (v4)

Fire TV screenshots cannot see the video plane, and the hub's own proof (3.12) is the hub's
decode, not the TV's. The decoder output check compares what the TV's decoder actually produced
with what the hub sent:

    hub -> client  {"type": "decode_check_request", "id": 9, "count": 3, "spacing_ms": 700,
                    "width": 960, "height": 540, "hold_ms": 3000}
    client -> hub  {"type": "decode_check", "id": 9, "path": "texture",
                    "decoder": "OMX.MS.HEVC.Decoder", "codec": "hevc", "stream_w": 3840, "stream_h": 2160,
                    "frames": [{"epoch": 4, "media_us": 47766667, "width": 960, "height": 540,
                                "jpeg": "<base64 JPEG, quality 92>"}, ...]}
                   or {"type": "decode_check", "id": 9, "error": "unsupported" | "no_frames" | "busy"}

- The client routes the decoder's output to a `SurfaceTexture` it owns (a `TextureView`, or an
  off-screen `SurfaceTexture` + `ImageReader`/GL read-back) for at most `hold_ms`, using
  `MediaCodec.setOutputSurface` (API 23+) so the decoder is not re-created, captures `count`
  frames about `spacing_ms` apart scaled to `width`x`height`, then routes the output back to the
  `SurfaceView`. On API < 23 it may re-create the decoder at the next keyframe instead.
- Each frame is identified exactly: the client keeps a map from the render timestamp it passed
  to `releaseOutputBuffer(index, renderNs)` to `media_us`, and reads `SurfaceTexture.getTimestamp()`
  for the captured frame.
- The hub decodes the same access unit from its ring (the proof ring of 3.12), scales it the same
  way and compares (PSNR on luma, plus a count of 16x16 blocks whose colour is far off, which is
  what green corruption looks like). The result is stored per TV model + decoder + rung (section 5).
- A client may also be told to render through the texture path all the time (`config.decoder.view`)
  for debugging; then `screencap` captures the picture.
- **Only texture-path TVs are checked (measured 2026-11-30).** The detour from a `SurfaceView`
  returned blank frames on a Fire TV Stick 4K (Fire OS 6) and garbage on an onn 4K box
  (Android 14, Amlogic), while the same decoders' output read through the texture path matched the
  hub's frame. So the hub asks only TVs whose `stats.decoder_opts.view` is `texture` and ignores
  any verdict from a surface detour; a blank or flat capture is never a decoder failure
  (`capture_blank`, inconclusive), and a TV whose read-back fails 3 times is no longer asked.
- The compare first fits the TV's global YUV->RGB conversion (a 3x3 colour map + offset; the TVs'
  GPUs do not use the hub's BT.709 limited-range conversion), then judges the residual: luma PSNR,
  and 16x16 blocks far from the fit (green/magenta lines and blocks). A channel swap or lost chroma
  shows in the fitted map itself and fails as `chroma`.
- The hub sends `decode_check_request` only to protocol 4 clients, and only while that TV reports
  visible and the room is staying on its rung. The verdict is stored per model + decoder + sdk +
  rung (`cache/device_rules.json`). A conclusive failure removes that rung for that device; the
  room steps down at once and does not climb back to it. If every HEVC rung has failed, the room
  moves to H.264. Two inconclusive results leave the rung in place and ask again later. The
  sentence is `rooms.<room>.stream.decoder_check` and, once it changes, is appended to the status
  sensor's `stream` attribute.

### 3.10 stop, error

    {"type": "stop", "reason": "off" | "replaced" | "shutdown"}
    {"type": "error", "code": "unsupported_protocol", "message": "..."}

## 4. Timing model

The engine renders each frame for a known song position ahead of time and the hub knows, per
session, the mapping `show_wall = anchor_wall + (media_time - anchor_media)`; it re-anchors on
seeks and when the engine has to skip ahead (then the next frame carries `discontinuity`).
`show_us` = that `show_wall` + the room's `display_offset_ms` (negative shows earlier; use it for
a TV/soundbar whose picture lags the room's speakers). The music itself plays wherever Music
Assistant plays it; the hub's clock is aligned with MA's timeline, so a TV that shows frames at
`show_us` is in step with the room's speakers.

## 5. Codec and size choice (hub, v3)

The hub chooses per room, from the hello, the room's config and the load, and tells the client
in `config`; the client must not assume. Code: `portal/stream_policy.py` (rules),
`portal/handover.py` (changing the stream without a gap), `Hub._policy_tick` in `portal/hub.py`.

**Rungs** (highest first; bitrates are VBR caps, a calm picture uses less; `tv_rungs` in the hub
config overrides a bitrate by name):

| Rung | Size | Codec | Mbit/s |
|---|---|---|---|
| `2160p-hevc` | 3840x2160 | HEVC Main | 25 |
| `1440p-hevc` | 2560x1440 | HEVC Main | 16 |
| `1080p-hevc` | 1920x1080 | HEVC Main | 9 |
| `720p-hevc` | 1280x720 | HEVC Main | 4 |
| `1080p-h264` | 1920x1080 | H.264 High | 10 |
| `720p-h264` | 1280x720 | H.264 High | 5 |

**Which rungs a TV may get** (its ladder): a rung needs a decoder of that mime whose
`max_width`/`max_height` cover it (long side against long side), `max_fps` missing or >= 30, and
for HEVC the `main` profile (or no profile list). Hardware decoders only, when the list has any.
Never taller than the panel (`display.height`, else the tallest mode, else 1080) nor the room's
`max_height` in `config/rooms.json` (default 2160). `codec` there is `auto` (HEVC when the TV can
decode it), `hevc` or `h264`; `max_bitrate_k` caps every rung. A client without capabilities
(v1, a browser) gets H.264 at 1080p at most. Several TVs in one room share the rungs all of them
can take.

**Load.** On a consumer NVIDIA card the single NVENC encoder, not rendering, is the limit (on an
RTX 3080 one 2160p HEVC stream uses about 64 % of it). The TV rooms share a budget of 12.5
megapixels (`tv_pixel_budget`; the always-on preview is not counted): while the active rooms add
up to more, the room with the largest picture steps down one rung (a tie: the room that started
last). So one room gets 2160p; a 4K room plus a 1080p panel get 2160p + 1080p; two 4K rooms get
2160p + 1440p; three get 1440p each. Lower `tv_pixel_budget` on a smaller GPU.

**Health** (fed every second): the first 6 s after a start or a switch are ignored.
- An engine that re-anchors or renders under 28.5 fps in two of five seconds lowers the shared
  budget to 85 % of what is allocated (the largest room steps down); it comes back by +25 % per
  120 quiet seconds.
- Hub drops for the room's TV, its queue at 0.5 s or more for 2 s, a socket that does not drain
  (the link cannot carry it), at least 4 late drops on the TV and over 2 % of an interval in two reports in a row (or the same share of uneven frame intervals in the client's `stats.present`), or a
  decoder failure, step that room down one rung at once (at most one step per 6 s).
- A room climbs one rung after 180 quiet seconds (a rung change freezes the TV picture for 0.05-0.3 s, so climbs are kept rare; docs/smoothness.md). Trouble within 30 s of a climb doubles that wait
  (up to 30 min) for the rest of the connection, so a link that carries only a lower rung settles
  there instead of oscillating.
- Two decoder failures within 30 s on HEVC, or `decoder_failed`, put that TV on H.264.
- A conclusive decoder-output check failure (3.14) removes that rung for that TV. The room steps
  down at once. The rung is not offered again, so a later climb cannot return to it.

**Per-TV decoder rules** (`portal/stream_policy.py` `BUILTIN_DECODER_RULES`, sent as
`config.decoder`; nothing to configure). What the devices tested so far get (decoder lab, real
engine footage at 30 fps; `scripts/decoder_lab.py`):

| TV | Decoder | Rungs | Path | Why |
|---|---|---|---|---|
| Fire TV Stick 4K (AFTKMST12, Fire OS 6) | OMX.MS.HEVC.Decoder | up to 2160p HEVC | **texture** | Its decoder output is clean at 2160p/1440p and across in-place switches (15 checks, 0 bad blocks; ~43-57 ms decode). Through the video plane the same stream decodes ~250 ms late with many late drops: the path that showed green lines and flicker. The hub keeps checking it (texture path) every ~15 min. |
| Fire TV (AFTHA004, Fire OS 7) | OMX.amlogic.hevc.decoder.awesome | up to 2160p HEVC | surface | Output verified clean through the texture path (PSNR 31-41, 0 bad blocks); its video plane decodes in ~10 ms with ~1 late drop per 30 s. |
| onn 4K Plus (Android 14) | c2.amlogic.hevc.decoder | up to 1080p HEVC (1080p panel) | surface | Output verified clean through the texture path (PSNR 39.9); video plane fast (~3 ms). |

The per-device store is `cache/device_rules.json` (verdicts per model + decoder + sdk + rung).

**Changing the stream** is a handover, never a restart: the hub starts a second render process
at the new rung, replays the room's settings, score and the last 15 s of audio into it, waits
until it has 1.5 s of clean video, and moves the room's viewers to it at its next keyframe; then
it stops the old process. Measured 2026-11-30: the switch lands 2.7 to 3.6 s after the decision;
on the TVs the picture is interrupted for 22 to 54 ms when the decoder adapts in place (same
codec, size within its maximum) and 162 to 283 ms when it is re-created (codec change, or larger
than the maximum it was configured for). One handover at a time; step-downs first; one that has not switched within 15 s is
abandoned. `POST /api/tv/rung {"room", "rung"}` pins a room to a rung for testing (`"rung": null`
unpins; memory only).

What each room gets is in `/api/state` (`rooms.<room>.stream`: rung, reason, ladder, health,
history) and in Home Assistant as the `stream` attribute of the room's status sensor (for
example `3840x2160 HEVC 25 Mbit/s 30 fps - one room: best for this TV`).

## 6. Reconnect

- On any close or error, reconnect with backoff 0.5, 1, 2, 4, then every 5 s (plus up to 25%
  random jitter), forever while the visualizer is on screen. Send `hello` again; the hub replies
  with `config` (same or new `epoch`) and a keyframe.
- Close codes from the hub: 4000 too slow (reconnect), 4001 bad or missing hello (do not retry
  with the same hello), 4002 unsupported protocol (show "update needed"), 4003 forbidden origin,
  4004 unknown room (show the room id; retry every 30 s), 4010 visualizer switched off (leave the
  visualizer), 1001 hub shutting down (reconnect).
- While disconnected keep the last picture for up to 2 s, then show a quiet black screen with a
  small "Reconnecting" hint. Never show anything bright or flashing.
- A second client for the same room is allowed (several viewers); `stop` with `replaced` is only
  sent if the hub has a per-room limit configured.

## 7. Security

LAN only. No secrets are sent to clients (no HA or MA tokens; HA entity ids only). The hub
refuses browser `Origin`s other than its own on every control socket. The hub never sends a
playback command to a non-silent Music Assistant player, apart from grouping the room's silent
"Visualizer <Room>" player with it when the room's visualizer starts (configurable per room).

## 8. Reference client

`scripts/tv_client_sim.py` implements this protocol in Python: it connects, sends `hello`, runs
clock sync, decodes the stream with ffmpeg (`ffmpeg -f h264|hevc -i pipe:`), schedules frames by
`show_us`, and reports frame timing, lateness and settings changes. Use it to test the hub
without a TV:

    .venv/bin/python scripts/tv_client_sim.py --hub http://127.0.0.1:8787 --room living_room --seconds 30
    .venv/bin/python scripts/tv_client_sim.py --rooms living_room,bedroom --seconds 60 --json
    .venv/bin/python scripts/tv_client_sim.py --room bedroom --set preset=drift      # menu round-trip
    .venv/bin/python scripts/tv_client_sim.py --room bedroom --snapshot out/tv.png    # save a frame
