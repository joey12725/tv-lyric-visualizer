# Home Assistant

Each room is a Home Assistant device that the hub publishes through **MQTT discovery**. Home
Assistant is the authority: the settings live in HA as retained MQTT state on your broker, the
hub applies them, and the TV's side menu changes them by going through the hub to HA. Nothing is
installed in Home Assistant; you need the MQTT integration and a broker (the Mosquitto add-on is
the usual one).

The idea: pick four colours, a visual style and whether you want lyrics. Everything else is
automatic.

## Turning it on

1. In Home Assistant create a user for the hub (Settings > People > Users > Add user; local only,
   not an administrator). The Mosquitto add-on accepts Home Assistant users as MQTT logins.
2. On the hub machine, put that login in `config/mqtt_login`, user name on the first line and
   password on the second:

   ```sh
   printf '%s\n%s\n' 'tv-visualizer' 'the-password' > config/mqtt_login
   chmod 600 config/mqtt_login
   ```

3. In `config/local.json` set:

   ```json
   {"ha": true, "mqtt_host": "homeassistant.local", "mqtt_port": 1883}
   ```

4. Optional, for opening TVs from Home Assistant and for IR wake: create a long-lived access token
   (your HA profile > Security > Long-lived access tokens), save it as `config/ha_token`
   (`chmod 600`), and set `"ha_url": "http://homeassistant.local:8123"`.
5. Restart the hub. The devices appear under Settings > Devices > MQTT.

Only one running hub may be the bridge. `"ha": true` is off by default so a second copy (tests,
a laptop) never fights the real one for the same MQTT client id.

## Devices and entities

One device per room in `config/rooms.json` (named after the room: "Living Room Visualizer"), plus
"TV Visualizer Hub". Per room, shown for `living_room`:

| Entity | What it does |
|---|---|
| `switch.visualizer_living_room_showing` ("Living Room Visualizer") | On while a TV of that room shows the visualizer. Turning it on opens the TV (the HA event, then ADB or Home Assistant's own ADB link, and one IR power command if the TV has no network). It also turns on by itself when a TV opens the visualizer from its remote. Off closes it. If nothing is on screen within 75 s, the switch goes back off and the status sensor says `open_failed`. |
| `select.visualizer_living_room_preset` ("Preset") | The visual style, by name. "Auto" picks one per song. |
| `select.visualizer_living_room_overlay` ("Overlay") | "Lyrics, bouncing icon when idle" (default: lyrics while music plays, the icon when it is paused or stopped) / Lyrics / Bouncing icon / None. |
| `switch.visualizer_living_room_no_lyrics_icon` ("Icon for songs without lyrics") | With the first overlay: on (default) shows the bouncing icon during a song without lyrics; off shows only the visual. |
| `select.visualizer_living_room_source` ("Music source") | Auto, or one Music Assistant player by name. Auto follows this room's own players, otherwise whatever is playing. |
| `light.visualizer_living_room_color_1` … `_color_4` ("Colour 1" … "Colour 4") | The four colours. Pick a colour with HA's colour wheel. A light that is off is an unused slot; all four off means the preset's own colours. A light's brightness darkens that colour. |
| `number.visualizer_living_room_brightness` ("Brightness") | 0 to 100 %. 50 % is the preset as designed. |
| `number.visualizer_living_room_lyric_offset` ("Lyric offset") | -2000 to +2000 ms, for a TV or soundbar delay. Negative shows lyrics later. |
| `sensor.visualizer_living_room_status` | off / starting / idle / playing / paused, with attributes (audio mode, viewers, stream, TV stats). |
| `sensor.visualizer_living_room_track` | "Artist - Title" or "Nothing playing". |
| `sensor.visualizer_living_room_current_preset` | The preset on screen (what Auto chose). |
| `sensor.visualizer_living_room_audio_mode` | "Real audio" (the room's music reaches the visualizer) or "Track metadata" (lyrics and pace from the track position only). |

`sensor.tv_visualizer_hub` holds the hub's URL. `button.tv_visualizer_open_all` and
`button.tv_visualizer_close_all` open or close every room.

The devices have no area on purpose, so "turn off the lights in the bedroom" never touches the
colour lights. An action aimed at every light in the house (`entity_id: all`) does reach them;
turning the colour lights off only means "use the preset's colours".

## Example dashboard card

```yaml
type: vertical-stack
cards:
  - type: tile
    entity: switch.visualizer_living_room_showing
    name: Visualizer
    icon: mdi:television-play
  - type: entities
    entities:
      - entity: select.visualizer_living_room_preset
      - entity: select.visualizer_living_room_overlay
      - entity: number.visualizer_living_room_brightness
      - entity: sensor.visualizer_living_room_track
      - entity: sensor.visualizer_living_room_audio_mode
  - type: grid
    columns: 4
    square: false
    cards:
      - {type: light, entity: light.visualizer_living_room_color_1, name: "1"}
      - {type: light, entity: light.visualizer_living_room_color_2, name: "2"}
      - {type: light, entity: light.visualizer_living_room_color_3, name: "3"}
      - {type: light, entity: light.visualizer_living_room_color_4, name: "4"}
```

## Example scene

```yaml
scene:
  - name: Living room sunset visualizer
    entities:
      select.visualizer_living_room_preset: "Auto (picks a preset for each song)"
      select.visualizer_living_room_overlay: Lyrics
      number.visualizer_living_room_brightness: 50
      light.visualizer_living_room_color_1: {state: "on", rgb_color: [255, 106, 0]}
      light.visualizer_living_room_color_2: {state: "on", rgb_color: [255, 210, 63]}
      light.visualizer_living_room_color_3: {state: "on", rgb_color: [58, 134, 255]}
      light.visualizer_living_room_color_4: {state: "on", rgb_color: [131, 56, 236]}
      switch.visualizer_living_room_showing: "on"
```

Scenes store the preset by name. In an automation the same works with actions:
`select.select_option` (option = a preset name), `light.turn_on` with `rgb_color`, and
`switch.turn_on` on the Visualizer switch to put it on the TV.

## How it is wired

- **Topics**: discovery `homeassistant/<component>/tv_visualizer_<room>/<key>/config`; state
  `tv_visualizer/<room>/<key>/state` (retained: this is where the settings live); commands
  `tv_visualizer/<room>/<key>/set`; availability `tv_visualizer/hub/availability`.
- **Restarts**: on start the hub reads its retained state back before it publishes anything, so
  neither a hub restart nor an HA restart loses settings (`homeassistant/status` "online" makes
  the hub publish discovery again). `cache/ha_settings.json` is a fallback for when the broker is
  unreachable at startup.
- **Opening a TV**: turning the Visualizer switch on (or pressing Open all) makes the hub fire the
  HA event `tv_visualizer_command` with `{"room", "command": "visualizer", "action": "open",
  "hub"}` (rename it with `ha_open_event`; a custom launcher on the TV can listen for it) and,
  when the room has an entry in `config/tvs.json`, wake the panel and start the Android client
  over ADB. If that TV also has an `androidtv` entity in HA (`haEntity`) that is not
  `unavailable`, the commands go through HA's `androidtv.adb_command` instead, because Fire OS
  accepts only one network ADB client and the HA integration holds it. A TV with the panel off
  often has no network; the hub then calls the room's `wake` service once (an IR power command
  through a Broadlink, say) and waits up to 60 s for ADB. See [Android TV client](android-client.md).
- **Load on the HA host**: sensors update only on change and at most every 10 s each. Frame
  counters stay on the hub's `/api/state` and are not HA attributes. Discovery is published
  again only when its payload changed. Nothing updates every second, so the recorder stays small.

## Music, audio and the rooms

Which Music Assistant players each room follows, and which one its silent player joins, are
detected from Music Assistant player names (a player whose name contains one of the room's
`words`) and can be set by hand in `config/rooms.json`. Example:

| Room | Follows | Real audio |
|---|---|---|
| Living room | "Living Room" (a sync group), "Living Room Speaker" | Yes: the silent player "Visualizer Living Room" joins the group while the visualizer runs |
| Patio | "Patio" (a player that cannot be grouped) | No: track metadata only |

A silent player is a Sendspin player the hub registers with Music Assistant. It plays nothing; it
receives the same audio as its group and passes it to the engine. Each one also shows up in HA as
a `media_player` while its room runs (Music Assistant's integration does that for every player).

## Undo

- Remove the devices: stop the hub, then publish empty retained messages to every
  `homeassistant/+/tv_visualizer_+/+/config` topic and to
  `homeassistant/sensor/tv_visualizer_hub/hub_url/config` (or delete each device on HA's MQTT
  page), and clear the `tv_visualizer/#` retained states.
- Remove the MQTT user: Settings > People > Users > (the hub's user) > Delete.
