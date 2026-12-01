# Configuration

Everything personal lives in `config/`, and everything in `config/` except the examples is
git-ignored. Restart the hub after editing a file (`systemctl --user restart tv-lyric-visualizer`).

| File | What it is |
|---|---|
| `config/local.json` | Hub settings (below). Start from `config/example.json`. |
| `config/rooms.json` | Your rooms. Start from `config/rooms.example.json`. |
| `config/tvs.json` | Optional: which TV is in which room, for opening it over ADB. Start from `config/tvs.example.json`. |
| `config/ma_token` | Music Assistant long-lived token, one line. |
| `config/mqtt_login` | MQTT user name on line one, password on line two. |
| `config/ha_token` | Home Assistant long-lived access token (plain text, or JSON `{"token": "..."}`). |
| `config/api_token` | A random string of 16+ characters that turns on the [assistant API](assistants.md). |
| `config/icons/` | Your own icons for the bouncing-icon overlay. |
| `config/test_tracks.json` | Optional: tracks for the developer scripts (`scripts/play_test.py builtin`). |

Make secrets readable only by you: `chmod 600 config/ma_token config/mqtt_login config/ha_token config/api_token`.
The hub never logs them and never sends them to a TV or a browser.

## config/local.json

| Key | Default | Meaning |
|---|---|---|
| `ma_url` | `http://music-assistant.local:8095` | Music Assistant's address. |
| `ma_token_file` | `config/ma_token` | Where the token is. |
| `sendspin` | `true` | Register the silent "Visualizer …" Sendspin players for real audio. |
| `sendspin_url` | `ws://<ma host>:8927/sendspin` | Music Assistant's Sendspin server. |
| `default_look` | `auto` | The look the browser preview starts with. |
| `width`, `height`, `fps` | `1920`, `1080`, `30` | The browser preview's stream. TV streams are chosen per TV ([tv-protocol.md](tv-protocol.md#5-codec-and-size-choice-hub-v3)). |
| `renditions` | the 1080p ladder | Preview quality ladder, `"WxH@KBPS,..."`. |
| `lrclib` | `true` | Fetch lyrics from lrclib.net when Music Assistant has none (cached in `cache/lyrics/`, at most one request a second). |
| `align`, `align_device`, `align_threads` | `true`, `cpu`, `8` | Word timing from the audio (needs `scripts/setup_align.sh`; without its virtualenv nothing happens). |
| `ha` | `false` | Be the Home Assistant bridge. Only one running hub should. |
| `mqtt_host`, `mqtt_port` | `homeassistant.local`, `1883` | Your MQTT broker. |
| `mqtt_login_file` | `config/mqtt_login` | The broker login. |
| `ha_url` | `http://<mqtt_host>:8123` | Home Assistant, for the open event, IR wake and HA's ADB link. |
| `ha_token_file` | `config/ha_token` | Home Assistant token. |
| `ha_open_event` | `tv_visualizer_command` | The HA event fired when a room is switched on or off. |
| `hub_url` | `http://<LAN address>:8787` | The address TVs should use, when the detected one is wrong (several interfaces, a container). |
| `tv_open` | `{}` | `{"devices": "config/tvs.json", "adb": true, "ir_wake": true, "scan_lan": false}`; `false` turns the opener off. `scan_lan` lets the hub look for a TV whose address changed by probing tcp 5555 on your /24. |
| `tv_pixel_budget` | `12.5` | Megapixels of TV video encoded at once, shared by the rooms. Lower it for a smaller GPU. |
| `tv_rungs` | | Override a TV rung's bitrate by name, e.g. `{"2160p-hevc": 20000}`. |
| `api_token_file` | `config/api_token` | The assistant API's token file. |

## config/rooms.json

```json
{
  "rooms": {
    "living_room": {"name": "Living Room", "words": ["living room"]},
    "bedroom": {"name": "Bedroom", "max_height": 1080},
    "preview": {"grouping": "auto"}
  }
}
```

Without this file there is one room, `living_room`. Per room:

| Key | Default | Meaning |
|---|---|---|
| `name` | the id in title case | Shown in Home Assistant, on the TV and in Music Assistant ("Visualizer Living Room"). |
| `aliases` | `[]` | Other ids a TV or an event may use (`living-room` always works for `living_room`). |
| `words` | the name, lowercase | A Music Assistant player whose name contains one of these belongs to the room. |
| `players` | detected | Music Assistant player ids this room follows, first match wins. |
| `group_with` | detected | The player the room's silent player joins for real audio, or `null`. |
| `grouping` | detected | `auto` (join `group_with`) or `off`. |
| `group_while_playing` | `true` | Join even while the leader plays (measured not to interrupt it). |
| `display_offset_ms` | `0` | Added to every frame's show time for this room's TVs. |
| `codec` | `auto` | `auto` (HEVC when the TV can), `hevc` or `h264`. |
| `max_height` | `2160` | Never encode taller than this. |
| `max_bitrate_k` | | Cap every rung's bitrate (kbit/s). |
| `fps` | `30` | `60` only while every TV of the room can take it; counts double in the budget. |
| `auto_flash_max` | | Ceiling on how flashy a preset Auto may pick in this room: `low`, `medium` or `high`. |

`preview` is the browser preview; it follows whatever plays and remembers the group you put its
silent player in.

## config/tvs.json

Only needed if Home Assistant should be able to turn a TV on and open the visualizer.

```json
{
  "living_room": {
    "host": "192.0.2.20",
    "haEntity": "media_player.living_room_tv",
    "wake": {"service": "remote.send_command",
             "data": {"entity_id": "remote.living_room_ir", "device": "tv", "command": "power"}}
  }
}
```

| Key | Meaning |
|---|---|
| `host` | The TV's address with network ADB on (Developer options > ADB debugging; accept the hub's key once). |
| `hint` | An address to try when `host` is empty (a TV on DHCP). The last address that worked is remembered in `cache/tv_hosts.json`. |
| `haEntity` | The TV's `androidtv` media player in HA. When it is available the hub sends ADB commands through HA, which matters on Fire TV (one ADB client at a time). |
| `wake` | A Home Assistant service called once when the TV does not answer ping (for example an IR power command). |
| `activity` | Another app to start instead of `io.github.tvlyricviz/.VisualizerActivity`. |
| `broadcast` | `{"action", "receiver"}` of a broadcast to send when that activity is not exported (for a launcher that opens the visualizer itself). |
