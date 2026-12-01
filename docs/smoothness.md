# Smoothness: keeping the picture from stuttering

What makes the visualizer's picture move unevenly, how each part is kept even, how to measure it,
and what is left.

## The path of a frame

1. **Engine** (`vizengine/render.py`): frame *n* is drawn for show time `anchor + n / fps`, 0.6 s
   before it is due, with the song time of that show time. One slow frame is not visible by itself
   (the next frames catch up inside the 0.6 s); it becomes visible when the engine falls more than
   0.35 s behind and **re-anchors** (the picture jumps forward).
2. **Song clock** (`vizengine/control.py` `Transport`): the song time drawn is `wall - anchor`. Music
   Assistant's position reports move the anchor; a correction under 0.25 s of the same playing track
   is eased in (the song clock runs at most 5 % fast or slow until it has caught up), so the lyrics
   and the audio response never jump between two frames. Seeks, new tracks, pause and resume are
   taken at once. projectM's own time is the frame's media time, which is always even.
3. **Encoder** (`vizengine/encode.py`): NVENC, constant frame rate, timestamps `n / fps`, no
   B-frames, no look-ahead, a keyframe every second, VBR capped at the rung's rate with a one-second
   buffer. Measured: timestamps never irregular; a keyframe is 1.5-2x a normal frame, so there are
   no periodic bitrate spikes worth the name on the TVs' Wi-Fi (the slowest link tested, an onn 4K box, has
   258 Mbit/s).
4. **Hub** (`portal/engine.py`, `portal/tv_stream.py`): each frame carries its hub-clock show time.
   A viewer that falls behind loses whole GOPs (queued non-keyframes are dropped and it resumes at
   the next keyframe); the socket is never stalled. A rung change is a handover at a keyframe.
5. **TV** (Android client `VisualizerSession`): frames are decoded ahead and released with
   `releaseOutputBuffer(index, t)` where `t` is the show time mapped to the TV's monotonic clock by
   a smoothed hub clock (`HubClock.kt`: the best ping sets the target, the mapping slews toward it
   by at most 0.5 %), then snapped to the display's vsync phase (`VsyncAligner.kt`, Choreographer;
   the release is aimed at the nearest vsync, 80 % of a period early, as ExoPlayer does). With an
   exact 30 fps against a 60 Hz panel every frame stays up exactly two vsyncs.
6. **Display mode** (`DisplayModeMatch.kt`): a panel running at 59.94 Hz (the onn box's default)
   cannot show an exact 30 fps evenly: one frame in ~500 is shown for one vsync, a judder every
   16.7 s. The visualizer asks for the same resolution at an exact multiple of the content rate
   (60.000 Hz) while it is on screen (`preferredDisplayModeId`, plus `Surface.setFrameRate` on
   Android 11+). The TV blanks for a moment when the mode changes, on opening and on leaving.
7. **Browser preview** (`web/app.js` `steer()`): the page keeps `playbackRate` at exactly 1.0 and
   only nudges it (at most 1.5 %) when the sync error passes 25 ms, until it is under 8 ms. A rate
   other than 1 makes a 30 fps video skip or repeat frames against the screen.

## Rung changes

A change of stream size or codec is a handover at a keyframe, but the TV's decoder still has to
adapt or be re-created: measured on a Fire TV, 41-278 ms in the client and freezes of
250-320 ms on the glass. So rung changes are kept rare: a room climbs back only after three quiet
minutes (doubling after a climb that failed). It steps down when its TV drops more than 2 % of its
frames late, or shows more than 2 % of its frame intervals unevenly (`stats.present`), in two
5-second reports in a row: a TV that cannot show a rung evenly does not stay on it.

## The GPU is shared

Every engine (each TV room and the preview) and every offline render (stills, benchmarks, the
reactivity and audit tools) shares the one RTX 3080. Each real-time frame waits for the GPU once
(the flash limiter reads its measurement back), so an offline render drawing flat out stretched
the real-time frames until the engines re-anchored. Now:

- while any real-time engine runs (it leaves `/dev/shm/vizengine-realtime/<pid>`), every engine not
  started as a real-time engine takes one shared turn (a lock all offline engines share), finishes
  its frame and rests as long as it took before passing the turn on, so offline rendering together
  uses about half the GPU however many copies run (`VIZ_OFFLINE_YIELD`, default 1; 0 turns it off
  for a batch job when nobody is watching). Four parallel still renders against a 2160p engine:
  re-anchors 5 -> 0, late frames 289 -> 5;
- real-time engines ask for a high priority GL context and offline ones for a low one
  (`EGL_IMG_context_priority`; `VIZ_GL_PRIORITY=default|low|medium|high` overrides). On this driver
  the priority alone made little difference; the yield does.

The encoder (one NVENC) is shared too and has no priority; that is what the rung budget is for.

## Per-preset cost

A preset whose GPU cost does not fit the frame at the rung it runs at makes every frame late; the
engine re-anchors and its watchdog eventually drops the MilkDrop preset. Measured per preset and
rung with `vizengine.tools.stutter` (below). The two spirograph MilkDrop presets were the only ones
far over budget (100 ms a frame at 2160p) and were rewritten to draw the same picture for an eighth
of that.

## 60 fps

`config/rooms.json` takes `"fps": 60` per room (default 30). The room's engine then runs at 60 fps,
its rungs carry 1.4x the bitrate and count double in the shared encoder budget, and 60 is only used
while every TV in the room reports a decoder and a panel mode that take it. No room uses it:

- 2160p at 60 fps does not fit the encoder (pinned at 100 %, the engine fell behind);
  1080p60 next to a 2160p30 room fits, with the encoder at its limit; 1440p60 alone fits.
- MilkDrop's warp motion and feedback decay, and the envelope smoothers in our own presets, are
  per frame: at 60 fps every preset moves and decays about twice as fast. 60 fps needs a
  per-preset retune before it is a smoothness gain rather than a different look.

## Seeing it live

- `/api/state` -> `rooms.<room>.stream.smoothness`: over the last minute, engine re-anchors and its
  lowest fps, frames the hub dropped, and per TV: late drops, uneven present intervals and the share
  of even ones (from the TV's frame-rendered callbacks), the display refresh rate, arrival jitter,
  buffer depth, clock steps, and a verdict (`smooth`, `slight judder`, `stutters`).
- Home Assistant: the room status sensor's `smoothness` attribute carries the verdict only (it
  changes when the band changes, not every second).
- The TV's own stats (protocol 3.9) carry `present`, `display_hz`, `display_mode`, `mode_switched`,
  `clock_steps`, `clock_slew_us`, `jitter_ms_p95`, `buffer_ms`.

## Measuring

    # engine: every preset x overlay at each rung, 1-3 sessions at once (GPU-heavy; ~25 min for all)
    .venv/bin/python -m vizengine.tools.stutter --rungs 2160p,1440p,1080p,720p --sessions 1,2,3 --dwell 3
    .venv/bin/python -m vizengine.tools.stutter --mix 2160p@30,1080p@60 --overlays lyrics   # mixed rooms
    .venv/bin/python -m vizengine.tools.stutter --report out/stutter/engine.json

    # TV glass: SurfaceFlinger present times of the visualizer layer (read-only, over ADB)
    ADB=/usr/bin/adb .venv/bin/python scripts/tv_cadence.py --serial <tv-ip>:5555 --seconds 90

    # browser preview: repeated/skipped frames, rate changes, seeks (headless Chromium)
    .venv/bin/python scripts/preview_cadence.py --seconds 60

`STUTTER_KEEP=<dir>` keeps the engines' per-frame logs (`--frame-log` columns: work and stage
times, lateness, lead left, GC time, the look and MilkDrop preset on screen).
