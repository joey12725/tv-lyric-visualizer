"""Room mapping: config file plus detection from a Music Assistant player list."""

import json
import tempfile
import unittest
from pathlib import Path

from portal.rooms import load_room_file, resolve_rooms

# The players on this installation (MA 2.10.14), as named in the hub brief.
INSTALLATION = [
    {"player_id": "syncgroup_aypqnzqs", "display_name": "Living Room", "type": "group",
     "available": True, "can_group_with": [], "group_members": []},
    {"player_id": "up00a1b2c3", "display_name": "Living Room Speaker", "available": True,
     "can_group_with": ["up32ac7c62"], "supported_features": ["set_members"]},
    {"player_id": "syncgroup_bw6ekc6v", "display_name": "Bedroom", "type": "group",
     "available": True, "can_group_with": [], "group_members": ["bedroom_tv"]},
    {"player_id": "bedroom_tv", "display_name": "Bedroom TV", "provider": "snapcast",
     "available": True, "can_group_with": []},
    {"player_id": "up00d4e5f6", "display_name": "Bedroom Speaker", "available": True,
     "can_group_with": ["up32ac7c62"], "supported_features": ["set_members"]},
    {"player_id": "up00778899", "display_name": "Backyard", "available": True, "can_group_with": []},
    {"player_id": "patio_tv", "display_name": "patio tv", "available": False, "can_group_with": []},
    {"player_id": "up32ac7c62", "display_name": "Visualizer Preview", "available": True,
     "can_group_with": ["up00a1b2c3", "up00d4e5f6"]},
]
SILENT = {"up32ac7c62"}


class RoomDetectionTest(unittest.TestCase):
    def test_installation_players_map_to_the_three_rooms(self):
        rooms = resolve_rooms({}, INSTALLATION, SILENT)
        living = rooms["living_room"]
        self.assertEqual(living.players, ["syncgroup_aypqnzqs", "up00a1b2c3"])
        self.assertEqual(living.group_with, "up00a1b2c3")
        self.assertEqual(living.grouping, "auto")
        bed = rooms["bedroom"]
        self.assertEqual(bed.players, ["syncgroup_bw6ekc6v", "bedroom_tv", "up00d4e5f6"])
        self.assertEqual(bed.group_with, "up00d4e5f6")
        self.assertEqual(bed.grouping, "auto")
        patio = rooms["patio"]
        self.assertEqual(patio.players, ["up00778899"])
        self.assertIsNone(patio.group_with)
        self.assertEqual(patio.grouping, "off")
        self.assertEqual(patio.max_height, 2160)
        self.assertEqual(patio.codec, "auto")
        self.assertIsNone(patio.max_bitrate_k)
        self.assertTrue(patio.group_while_playing)  # default: join at once
        preview = rooms["preview"]
        self.assertEqual(preview.players, [])
        self.assertEqual(preview.grouping, "auto")
        self.assertIsNone(preview.group_with)

    def test_a_file_overrides_detection_and_a_missing_file_does_not(self):
        self.assertEqual(load_room_file(Path("/nonexistent/rooms.json")), {})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rooms.json"
            path.write_text(json.dumps({
                "_comment": "ignored",
                "rooms": {
                    "patio": {"players": ["up00778899"], "grouping": "off", "display_offset_ms": -80,
                              "codec": "hevc", "max_height": 720, "group_while_playing": False},
                    "living_room": {"group_with": "up00a1b2c3"},
                },
            }), "utf-8")
            file_rooms = load_room_file(path)
        rooms = resolve_rooms(file_rooms, INSTALLATION, SILENT)
        self.assertEqual(rooms["patio"].grouping, "off")
        self.assertEqual(rooms["patio"].codec, "hevc")
        self.assertEqual(rooms["patio"].max_height, 720)
        self.assertEqual(rooms["patio"].display_offset_ms, -80)
        self.assertFalse(rooms["patio"].group_while_playing)
        self.assertEqual(rooms["living_room"].group_with, "up00a1b2c3")
        self.assertEqual(rooms["living_room"].players, ["syncgroup_aypqnzqs", "up00a1b2c3"])
        self.assertEqual(rooms["bedroom"].group_with, "up00d4e5f6")

    def test_without_a_known_silent_player_nothing_is_groupable(self):
        rooms = resolve_rooms({}, INSTALLATION, set())
        self.assertEqual(rooms["living_room"].grouping, "off")
        self.assertIsNone(rooms["living_room"].group_with)
        self.assertEqual(rooms["living_room"].players[0], "syncgroup_aypqnzqs")


if __name__ == "__main__":
    unittest.main()
