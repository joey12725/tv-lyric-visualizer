---
name: tv-visualizer
description: Control the TV lyric visualizer (tv-lyric-visualizer hub) - put it on or off a TV, change the visual preset, colours, brightness, overlay and lyric offset per room, and say what is playing. Use when the user asks about the music visualizer on the TV.
---

# TV lyric visualizer

The hub runs at `$TV_VIZ_URL` (for example `http://192.0.2.10:8787`). Every call sends
`Authorization: Bearer $TV_VIZ_TOKEN`. Never print the token.

## Look first

```sh
curl -s -H "Authorization: Bearer $TV_VIZ_TOKEN" "$TV_VIZ_URL/api/v1/rooms"
curl -s -H "Authorization: Bearer $TV_VIZ_TOKEN" "$TV_VIZ_URL/api/v1/presets"
```

Rooms have an `id` (use it in URLs) and a `name` (use it when talking). `settings.showing` says
whether the visualizer is meant to be on that room's TV; `now_playing` says what plays.

## Change something

```sh
curl -s -X POST -H "Authorization: Bearer $TV_VIZ_TOKEN" -H 'Content-Type: application/json' \
  -d '{"preset": "drift"}' "$TV_VIZ_URL/api/v1/rooms/<room id>/settings"
```

Keys (send only what changes):

- `showing`: true puts the visualizer on the room's TV (it may wake the TV), false takes it off.
- `preset`: an id from `/api/v1/presets`, or `auto` (picks one per song). Match the user's words
  to a preset's `name` or `description` ("something calm" -> a preset whose description says calm).
- `colors`: up to four `#rrggbb` strings; `[]` means the preset's own colours.
- `brightness`: 0 to 1; 0.5 is as designed.
- `overlay`: `auto` (lyrics while playing, icon when idle), `lyrics`, `icon` or `none`.
- `lyric_offset_ms`: -2000 to 2000; negative shows lyrics later.

Turning a TV on is visible to everyone in the room: do it only when the user asked. If a room is
not named and there is more than one, ask which. Report what changed in one short sentence.
