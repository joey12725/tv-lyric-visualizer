

import os as _os

_os.environ.setdefault("PORTAL_ALIGN", "0")   # tests never start the alignment worker (portal/align.py)

# The tests run against a fixed three-room house, whatever config/rooms.json says.
_os.environ["TVLV_ROOMS_FILE"] = _os.devnull
from portal.hub_api import configure_rooms as _configure_rooms  # noqa: E402

TEST_ROOMS = {
    "living_room": {"name": "Living Room"},
    "bedroom": {"name": "Bedroom"},
    "patio": {"name": "Back Patio", "words": ["backyard", "patio"], "aliases": ["backyard"]},
}
_configure_rooms(TEST_ROOMS)
