#!/usr/bin/env python3
"""Play a Plex track on the silent "Visualizer Preview" player, and stop it. Nothing else.

    .venv/bin/python scripts/play_test.py list [--search TEXT] [--limit N]
    .venv/bin/python scripts/play_test.py builtin            # the built-in varied selection
    .venv/bin/python scripts/play_test.py play 3             # number from the built-in selection
    .venv/bin/python scripts/play_test.py play 1123          # a library track id from "list"
    .venv/bin/python scripts/play_test.py play "bang"        # first Plex track whose title matches
    .venv/bin/python scripts/play_test.py add 5              # queue another one after it
    .venv/bin/python scripts/play_test.py seek 60 | pause | resume | stop | status

The preview player exists only while the portal (scripts/run.sh) is running, so start that first.

Safety. This is the only place in the project that sends Music Assistant a command.  Every command
goes through ``Remote.queue_command``, which refuses anything but the six queue commands below and
any queue id other than the preview player's own.  The preview player is found by its exact name
and by the Sendspin client id of this project's own key (config/sendspin/identity.key), and it is refused while it is grouped with any other player, because
then its queue would be heard in a room.  ``--player`` exists so the refusal can be seen; it does
not widen what is accepted.

Music Assistant sometimes fails to start a Plex track with "Connection aborted" and leaves
the queue at 0 s with no audio. ``play_media`` tries the command up to twice more, two
seconds apart, and says so. The portal itself never sends a playback command (its client
refuses anything but a read), so there is no second place that needs the same retry.

How Plex tracks are listed (MA 2.10.14, schema 65): ``music/tracks/library_items`` takes
``provider`` as a provider *instance id* ("plex--xxxxxxxx", from the ``providers`` command), not the
domain "plex" (which matches nothing).  Tracks are played by their library URI
(``library://track/<id>``); only tracks whose every mapping is on Plex are offered, so Music
Assistant cannot pick another source for them.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
from pathlib import Path
from typing import Any

import aiohttp

ROOT = Path(__file__).resolve().parent.parent
PLAYER_NAME = "Visualizer Preview"
IDENTITY_FILE = ROOT / "config" / "sendspin" / "identity.key"
USER_AGENT = "tv-visualizer/0.1"
QUEUE_COMMANDS = frozenset({"player_queues/play_media", "player_queues/stop", "player_queues/pause",
                            "player_queues/resume", "player_queues/seek", "player_queues/clear"})
READ_COMMANDS = frozenset({"auth", "providers", "players/all", "player_queues/get", "music/tracks/library_items"})

# (what it is for, artist, title). Resolved against the library by name at run time. Your own list
# goes in config/test_tracks.json (git-ignored), e.g. [["dream-pop ballad", "Artist", "Title"], ...]:
# pick tracks of different character (fast rap, a non-English song, an instrumental, sparse lyrics).
def _builtin() -> list[tuple[str, str, str]]:
    path = ROOT / "config" / "test_tracks.json"
    try:
        rows = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return []
    return [tuple(map(str, row))[:3] for row in rows if isinstance(row, list) and len(row) >= 3]


BUILTIN = _builtin()


SOURCE = "plex"   # --source: which music provider's library tracks to offer (plex or spotify)


class Refused(Exception):
    pass


def load_settings() -> tuple[str, str]:
    cfg = {"ma_url": "http://music-assistant.local:8095", "ma_token_file": "config/ma_token"}
    local = ROOT / "config" / "local.json"
    if local.exists():
        try:
            cfg.update({k: v for k, v in json.loads(local.read_text("utf-8")).items() if k in cfg})
        except (OSError, ValueError):
            pass
    path = Path(cfg["ma_token_file"])
    token = (path if path.is_absolute() else ROOT / path).read_text("utf-8").strip()
    return cfg["ma_url"].rstrip("/"), token


def own_client_id() -> str:
    """The Sendspin client id of this project's silent player (the public half of its key)."""
    from aiosendspin.noise.keys import Identity, b64url_decode
    try:
        return Identity.from_private_bytes(b64url_decode(IDENTITY_FILE.read_text().strip())).peer_id
    except (OSError, ValueError) as err:
        raise Refused(f"no preview player identity at {IDENTITY_FILE}; run the portal once first") from err


def is_preview(player: dict[str, Any], client_id: str) -> bool:
    """True only for the player Music Assistant built around OUR Sendspin connection.

    MA 2.10 wraps a Sendspin client in a "universal player" (id "up...") whose only output
    protocol is the client; older builds expose the client itself. Both are matched by the
    client id, which nobody else can have, and by the name.
    """
    if player.get("name") != PLAYER_NAME:
        return False
    if player.get("player_id") == client_id:
        return True
    outputs = [o.get("output_protocol_id") for o in player.get("output_protocols") or []]
    return outputs == [client_id]


def own_silent_ids(players: list[dict[str, Any]]) -> set[str]:
    """MA ids of this project's silent room players: identities in config/sendspin/<room>/."""
    from aiosendspin.noise.keys import Identity, b64url_decode
    ids: set[str] = set()
    for key in (ROOT / "config" / "sendspin").glob("*/identity.key"):
        try:
            cid = Identity.from_private_bytes(b64url_decode(key.read_text().strip())).peer_id
        except (OSError, ValueError):
            continue
        for p in players:
            outputs = [o.get("output_protocol_id") for o in p.get("output_protocols") or []]
            if (p.get("player_id") == cid or outputs == [cid]) and str(p.get("name") or "").startswith("Visualizer "):
                ids.add(p["player_id"])
    return ids


def check_target(players: list[dict[str, Any]], wanted: str | None = None, client_id: str | None = None) -> str:
    """The preview player's id, or Refused. ``wanted`` (from --player) must be that same id."""
    client_id = client_id or own_client_id()
    previews = [p for p in players if is_preview(p, client_id)]
    if wanted is not None and not any(p.get("player_id") == wanted for p in previews):
        raise Refused(f"refusing player id {wanted!r}: this script only controls the {PLAYER_NAME!r} player")
    if not previews:
        raise Refused(f"no {PLAYER_NAME!r} player in Music Assistant; start the portal (scripts/run.sh) first")
    if len(previews) > 1:
        raise Refused(f"more than one {PLAYER_NAME!r} player is registered; stop the extra portal")
    player = previews[0]
    pid = player["player_id"]
    if player.get("available") is False:
        raise Refused(f"the {PLAYER_NAME!r} player is not available")
    silent = own_silent_ids(players)
    # members that are this project's own silent room players ("Visualizer <Room>") are fine:
    # they make no sound either
    others = [m for m in (player.get("group_members") or player.get("group_childs") or [])
              if m != pid and m not in silent]
    if others or player.get("synced_to") or player.get("active_group"):
        raise Refused(f"the {PLAYER_NAME!r} player is grouped with other players; it would be heard in a room. "
                      "Ungroup it in Music Assistant first.")
    if player.get("active_source") not in (None, pid):
        raise Refused(f"the {PLAYER_NAME!r} player is playing another player's queue; ungroup it first")
    # A member of a sync group that is not playing carries no sign of it in its own record
    # (seen on MA 2.10.14); the group's record lists it. Any such listing is a refusal too.
    for other in players:
        if other.get("player_id") in (pid, client_id):
            continue
        listed = list(other.get("group_members") or []) + list(other.get("group_childs") or [])
        if pid in listed or client_id in listed:
            raise Refused(f"the {PLAYER_NAME!r} player is a member of {other.get('name') or 'another player'!r}; "
                          "remove it from that group in Music Assistant first.")
    return pid


class Remote:
    def __init__(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        self.ws = ws
        self.n = 0
        self.preview_id: str | None = None

    async def _call(self, command: str, **args: Any) -> Any:
        self.n += 1
        mid = f"t{self.n}"
        await self.ws.send_json({"message_id": mid, "command": command, "args": args})
        parts: list = []
        while True:
            msg = await self.ws.receive_json(timeout=30)
            if msg.get("message_id") != mid:
                continue
            if "error_code" in msg:
                raise RuntimeError(f"{command}: {msg.get('details')}")
            if msg.get("partial"):
                parts.extend(msg.get("result") or [])
                continue
            result = msg.get("result")
            return parts + list(result or []) if parts else result

    async def read(self, command: str, **args: Any) -> Any:
        if command not in READ_COMMANDS:
            raise Refused(f"not a read command: {command}")
        return await self._call(command, **args)

    async def queue_command(self, command: str, queue_id: str, **args: Any) -> Any:
        """The single gate for anything that changes playback."""
        if command not in QUEUE_COMMANDS:
            raise Refused(f"refusing command {command!r}")
        players = await self.read("players/all")
        if queue_id != check_target(players, queue_id):
            raise Refused(f"refusing queue id {queue_id!r}")
        return await self._call(command, queue_id=queue_id, **args)

    async def play_media(self, queue_id: str, media: str, option: str = "replace",
                         attempts: int = 3, pause: float = 2.0) -> Any:
        """``player_queues/play_media``, retried when Plex drops the fetch.

        Up to two further attempts, ``pause`` seconds apart, and only when the error text
        contains "connection aborted". Anything else is raised on the first failure.
        """
        last: BaseException | None = None
        for attempt in range(attempts):
            try:
                return await self.queue_command("player_queues/play_media", queue_id, media=media, option=option)
            except RuntimeError as err:
                last = err
                if "connection aborted" not in str(err).lower() or attempt + 1 == attempts:
                    raise
                print(f"play_media failed ({err}); retrying in {pause:.0f} s "
                      f"({attempt + 1} of {attempts - 1})", file=sys.stderr)
                await asyncio.sleep(pause)
        raise last or RuntimeError("play_media failed")

    async def plex_tracks(self, search: str | None = None, limit: int = 5000) -> list[dict[str, Any]]:
        """Library tracks whose every source is the chosen provider (--source, default plex)."""
        providers = await self.read("providers")
        instances = [p["instance_id"] for p in providers if p.get("domain") == SOURCE and p.get("type") == "music"]
        if not instances:
            raise Refused(f"Music Assistant has no {SOURCE} music provider")
        args: dict[str, Any] = {"provider": instances, "limit": limit, "order_by": "sort_name"}
        if search:
            args["search"] = search
        tracks = await self.read("music/tracks/library_items", **args)
        return [t for t in tracks or [] if t.get("media_type") == "track" and t.get("provider_mappings")
                and all(m.get("provider_domain") == SOURCE for m in t["provider_mappings"])]


@contextlib.asynccontextmanager
async def connect():
    """A short-lived, authenticated connection. Events are only read while a reply is awaited, so
    do not hold one open across a long wait: Music Assistant drops a connection that is not read."""
    url, token = load_settings()
    async with aiohttp.ClientSession(headers={"User-Agent": USER_AGENT}) as session:
        async with session.ws_connect(url + "/ws", max_msg_size=64 * 1024 * 1024) as ws:
            await ws.receive_json(timeout=10)   # server info
            remote = Remote(ws)
            await remote._call("auth", token=token)
            yield remote


def artist_of(track: dict[str, Any]) -> str:
    return ", ".join(a.get("name", "") for a in track.get("artists") or [])


def describe(track: dict[str, Any]) -> str:
    return f"{track['item_id']:>6}  {int(track.get('duration') or 0):>5} s  {artist_of(track)} - {track['name']}"


async def resolve(remote: Remote, what: str) -> dict[str, Any]:
    if what.isdigit() and 1 <= int(what) <= len(BUILTIN):
        _, artist, title = BUILTIN[int(what) - 1]
        found = [t for t in await remote.plex_tracks(search=title)
                 if t["name"].lower() == title.lower() and artist.lower() in artist_of(t).lower()]
        if not found:
            raise Refused(f"built-in track {what} ({artist} - {title}) is not in the Plex library")
        return found[0]
    tracks = await remote.plex_tracks(search=None if what.isdigit() else what)
    for t in tracks:
        if str(t["item_id"]) == what:
            return t
    if what.isdigit() or not tracks:
        raise Refused(f"no Plex track matches {what!r}")
    exact = [t for t in tracks if t["name"].lower() == what.lower()]
    return (exact or tracks)[0]


async def run(args: argparse.Namespace) -> int:
    async with connect() as remote:
        if args.action == "list":
            tracks = await remote.plex_tracks(args.search)
            for t in tracks[: args.limit]:
                print(describe(t))
            print(f"{len(tracks)} {SOURCE} tracks" + (f" matching {args.search!r}" if args.search else ""))
            return 0
        if args.action == "builtin":
            for n, (kind, artist, title) in enumerate(BUILTIN, 1):
                print(f"{n}  {kind:<26} {artist} - {title}")
            return 0
        players = await remote.read("players/all")
        pid = check_target(players, args.player)
        if args.action in ("play", "add"):
            track = await resolve(remote, args.what)
            option = "replace" if args.action == "play" else "add"
            await remote.play_media(pid, track["uri"], option=option)
            print(f"{'playing' if option == 'replace' else 'queued'} on {PLAYER_NAME}: {describe(track).strip()}")
        elif args.action == "stop":
            await remote.queue_command("player_queues/stop", pid)
            await remote.queue_command("player_queues/clear", pid)
            print("stopped")
        elif args.action == "pause":
            await remote.queue_command("player_queues/pause", pid)
        elif args.action == "resume":
            await remote.queue_command("player_queues/resume", pid)
        elif args.action == "seek":
            await remote.queue_command("player_queues/seek", pid, position=int(args.what))
        elif args.action == "status":
            queue = await remote.read("player_queues/get", queue_id=pid) or {}
            item = (queue.get("current_item") or {})
            print(json.dumps({"player_id": pid, "state": queue.get("state"),
                              "elapsed_time": queue.get("elapsed_time"), "item": item.get("name"),
                              "provider": (item.get("streamdetails") or {}).get("provider")}))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=f"Play a Plex track on the silent {PLAYER_NAME!r} player only.")
    ap.add_argument("action", choices=("list", "builtin", "play", "add", "stop", "pause", "resume", "seek", "status"))
    ap.add_argument("what", nargs="?", help="play: built-in number, library track id or title. seek: seconds")
    ap.add_argument("--search")
    ap.add_argument("--source", choices=("plex", "spotify"), default="plex",
                    help="library tracks from this provider only (spotify: Spotify tracks through Music Assistant)")
    ap.add_argument("--limit", type=int, default=60)
    ap.add_argument("--player", help=f"must be the id of the {PLAYER_NAME!r} player; anything else is refused")
    args = ap.parse_args(argv)
    global SOURCE
    SOURCE = args.source
    if args.action in ("play", "add", "seek") and not args.what:
        ap.error(f"{args.action} needs an argument")
    try:
        return asyncio.run(run(args))
    except Refused as err:
        print(f"refused: {err}", file=sys.stderr)
        return 2
    except (aiohttp.ClientError, OSError, RuntimeError, asyncio.TimeoutError) as err:
        print(f"failed: {type(err).__name__}: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
