# Assistants (Hermes or any agent)

There is no assistant inside the visualizer, and nothing calls a language model. An assistant can
drive it from outside in two ways. Pick whichever your assistant already has.

## Through Home Assistant

If your assistant can call Home Assistant services (Hermes's Home Assistant tools, Assist, a
voice satellite), it already can control the visualizer: every room is a set of ordinary entities
([home-assistant.md](home-assistant.md)). Examples:

- "Put the visualizer on in the living room": `switch.turn_on` on
  `switch.visualizer_living_room_showing`.
- "Make it calmer": `select.select_option` on `select.visualizer_living_room_preset` with
  `option: "Drift"`.
- "Use sunset colours": `light.turn_on` on `light.visualizer_living_room_color_1` … `_4` with
  `rgb_color`.

The devices have no area, so area-wide commands ("turn off the bedroom lights") never touch them.
Expose the entities you want to Assist or your agent explicitly.

## Through the hub's API

For an agent without Home Assistant, the hub has a small JSON API, off until you create a token:

```sh
openssl rand -hex 24 > config/api_token && chmod 600 config/api_token
systemctl --user restart tv-lyric-visualizer
TOKEN=$(cat config/api_token) HUB=http://<hub>:8787
```

| Call | What it does |
|---|---|
| `GET /api/v1/rooms` | Rooms, their settings and what is playing (title, artist, status, preset on screen). |
| `GET /api/v1/presets` | The preset catalogue: id, name, description, tags. |
| `POST /api/v1/rooms/<room>/settings` | Change settings. Keys: `preset`, `overlay`, `no_lyrics_icon`, `colors`, `brightness`, `lyric_offset_ms`, `showing`, `source`. |

```sh
curl -s -H "Authorization: Bearer $TOKEN" $HUB/api/v1/rooms
curl -s -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"preset": "ink-marble", "colors": ["#1b1f3b", "#3e5c76", "#c0607a", "#f0ebd8"]}' \
  $HUB/api/v1/rooms/living_room/settings
curl -s -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"showing": true}' $HUB/api/v1/rooms/living_room/settings     # opens the TV, as HA's switch does
```

Values: `preset` is a preset id or `auto`; `overlay` is `auto`, `lyrics`, `icon` or `none`;
`colors` is up to four `#rrggbb` (empty for the preset's own); `brightness` is 0 to 1 (0.5 is the
preset as designed); `lyric_offset_ms` is -2000 to 2000; `source` is `auto` or a Music Assistant
player id. With the Home Assistant bridge on, a change goes through Home Assistant like any other,
so dashboards and TVs follow it.

The API never returns lyric text, tokens or the Music Assistant address. Keep the hub on your LAN;
the token is the only protection.

## A Hermes skill

`integrations/hermes/tv-visualizer/SKILL.md` teaches a [Hermes](https://github.com/NousResearch/hermes-agent)
agent (or any agent that reads Agent Skills) to use the API above. Copy the folder into the
agent's skills directory (for Hermes, `~/.hermes/skills/`) and give the agent `TV_VIZ_URL` and
`TV_VIZ_TOKEN` in its environment.
