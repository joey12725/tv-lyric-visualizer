"""Read-only Music Assistant client.

Speaks MA's WebSocket API (checked against server 2.10.14, schema 65):

* on connect the server sends its ServerInfoMessage;
* ``{"message_id", "command": "auth", "args": {"token": ...}}`` authenticates;
  events are forwarded automatically from then on (there is no subscribe command);
* results come back as ``{"message_id", "result", "partial"}`` or
  ``{"message_id", "error_code", "details"}``; events as ``{"event", "object_id", "data"}``;
* ``time`` (no auth needed) returns the server's ``time.time()``.

``command`` only sends the read allow-list below.  The one exception is grouping
this process's own silent players: ``group_silent`` / ``ungroup_silent`` send
MA's group and ungroup commands, and they refuse any other player id.  Nothing
here starts, stops or seeks playback.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from typing import Any, Awaitable, Callable

import aiohttp

log = logging.getLogger("portal.ma")

READ_COMMANDS = frozenset({
    "auth", "time", "info", "players/all", "player_queues/all", "player_queues/get",
    "music/item", "music/tracks/library_items", "music/tracks/count", "music/search",
    "metadata/get_track_lyrics", "providers",
})
# Not part of command()'s allow-list. Only group_silent / ungroup_silent send these,
# and only for a player id in silent_players.
GROUP_COMMANDS = frozenset({"players/cmd/group", "players/cmd/ungroup"})


class MAError(Exception):
    def __init__(self, code: int, details: str) -> None:
        super().__init__(f"{details} (code {code})")
        self.code = code


class ClockOffset:
    """Offset (remote - local) from request/response pairs, keeping the lowest-RTT sample."""

    def __init__(self) -> None:
        self.offset = 0.0
        self.rtt: float | None = None
        self.samples = 0
        self._measured_at = 0.0

    def add(self, t0: float, remote: float, t1: float) -> None:
        rtt = t1 - t0
        self.samples += 1
        # an old best sample ages out so that drift is followed
        stale = time.monotonic() - self._measured_at > 300
        if self.rtt is None or rtt <= self.rtt or stale:
            self.rtt = rtt
            self.offset = remote - (t0 + t1) / 2
            self._measured_at = time.monotonic()


def track_from_queue(queue: dict[str, Any] | None) -> dict[str, Any] | None:
    """Flatten a queue's current item into the facts the portal needs."""
    if not queue:
        return None
    item = queue.get("current_item")
    if not item:
        return None
    media = item.get("media_item") or {}
    title = media.get("name") or item.get("name") or ""
    artists = [a.get("name") for a in media.get("artists") or [] if a.get("name")]
    artist = ", ".join(artists)
    if not media and " - " in title:
        artist, title = (part.strip() for part in title.split(" - ", 1))
    album = (media.get("album") or {}).get("name") if isinstance(media.get("album"), dict) else None
    external: dict[str, str] = {}
    for entry in media.get("external_ids") or []:
        if isinstance(entry, (list, tuple)) and len(entry) == 2:
            external[str(entry[0])] = str(entry[1])
    mappings = [
        {"item_id": m.get("item_id"), "provider_domain": m.get("provider_domain"),
         "provider_instance": m.get("provider_instance")}
        for m in media.get("provider_mappings") or []
    ]
    image = item.get("image") or (media.get("metadata") or {}).get("images", [None])[0] if (
        item.get("image") or (media.get("metadata") or {}).get("images")) else None
    image_url = None
    if isinstance(image, dict) and image.get("remotely_accessible") and str(image.get("path", "")).startswith("http"):
        image_url = image["path"]
    metadata = media.get("metadata") or {}
    duration = media.get("duration") or item.get("duration")
    return {
        "id": item.get("queue_item_id"),
        "queue_id": queue.get("queue_id"),
        "title": title,
        "artist": artist,
        "first_artist": artists[0] if artists else artist,
        "album": album,
        "duration": float(duration) if duration else None,
        "media_type": media.get("media_type"),
        "item_id": media.get("item_id"),
        "provider": media.get("provider"),
        "uri": media.get("uri"),
        "provider_mappings": mappings,
        "isrc": external.get("isrc"),
        "mbid": external.get("musicbrainz_recordingid") or external.get("musicbrainz"),
        "image_url": image_url,
        "bpm": (media.get("audio_metadata") or {}).get("bpm"),
        "genres": sorted(str(g) for g in (metadata.get("genres") or []))[:8],
        "has_ma_lyrics": bool(metadata.get("lrc_lyrics") or metadata.get("lyrics")),
        "_media_item": media or None,  # kept for metadata/get_track_lyrics; never sent to browsers
    }


class MAClient:
    def __init__(self, url: str, token: str | None,
                 on_change: Callable[[str, str | None], Awaitable[None] | None]) -> None:
        self.url = url.rstrip("/")
        self.token = token
        self.on_change = on_change
        self.status = "no_token" if not token else "connecting"
        self.error: str | None = None
        self.server_info: dict[str, Any] = {}
        self.user: str | None = None
        self.clock = ClockOffset()
        self.players: dict[str, dict[str, Any]] = {}
        self.queues: dict[str, dict[str, Any]] = {}
        self.event_counts: dict[str, int] = {}
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._pending: dict[str, asyncio.Future] = {}
        self._partial: dict[str, list] = {}
        self._ids = itertools.count(1)
        self._stop = False
        # owner -> queue id. Polled every 5 s. The watch_queue property stays a single id
        # for callers that still assign one queue.
        self._watches: dict[str, str] = {}
        self.silent_players: set[str] = set()

    # -- watched queues -----------------------------------------------------
    def _watch_ids(self) -> set[str]:
        return {qid for qid in self._watches.values() if qid}

    @property
    def watch_queues(self) -> set[str]:
        return self._watch_ids()

    @property
    def watch_queue(self) -> str | None:
        """One watched queue id, for callers that still read a single value.

        Empty when nothing is watched. When several are watched, one of them
        (stable) so an old ``if client.watch_queue`` check stays true.
        """
        ids = self._watch_ids()
        if not ids:
            return None
        if len(ids) == 1:
            return next(iter(ids))
        return sorted(ids)[0]

    @watch_queue.setter
    def watch_queue(self, value: Any) -> None:
        """Replace the legacy single watch. Does not clear watches registered with ``set_watch``."""
        self._watches.pop("", None)
        if isinstance(value, (set, frozenset, list, tuple)):
            self._watches = {f"q{i}": str(item) for i, item in enumerate(value) if item}
            return
        if value:
            self._watches[""] = str(value)

    def set_watch(self, owner: str, queue_id: str | None) -> None:
        """Register the queue one room is following. ``None`` stops watching it."""
        if queue_id:
            self._watches[str(owner)] = str(queue_id)
        else:
            self._watches.pop(str(owner), None)

    # -- time ---------------------------------------------------------------
    def to_local(self, server_time: float) -> float:
        return server_time - self.clock.offset

    # -- connection ---------------------------------------------------------
    async def run(self) -> None:
        if not self.token:
            return
        backoff = 1.0
        async with aiohttp.ClientSession() as session:
            while not self._stop:
                try:
                    await self._session(session)
                    backoff = 1.0
                except asyncio.CancelledError:
                    raise
                except MAError as err:
                    self.error = str(err)
                    self.status = "auth_failed" if err.code in (20, 21, 23) or "token" in str(err).lower() else "error"
                    log.warning("Music Assistant: %s", err)
                    backoff = max(backoff, 15.0)
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
                    self.error = f"{type(err).__name__}: {err}"
                    self.status = "unreachable"
                    log.warning("Music Assistant unreachable: %s", self.error)
                finally:
                    self._ws = None
                    for fut in self._pending.values():
                        if not fut.done():
                            fut.set_exception(ConnectionError("connection closed"))
                    self._pending.clear()
                await self._notify("status", None)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    async def stop(self) -> None:
        self._stop = True
        if self._ws is not None:
            await self._ws.close()

    async def _session(self, session: aiohttp.ClientSession) -> None:
        ws_url = self.url + "/ws"
        async with session.ws_connect(ws_url, heartbeat=25, max_msg_size=32 * 1024 * 1024,
                                      timeout=aiohttp.ClientWSTimeout(ws_close=5)) as ws:
            self._ws = ws
            first = await ws.receive_json(timeout=10)
            if "server_version" not in first:
                raise MAError(0, "unexpected first message from server")
            self.server_info = first
            reader = asyncio.create_task(self._reader(ws))
            poller: asyncio.Task | None = None
            try:
                auth = await self.command("auth", token=self.token)
                self.user = ((auth or {}).get("user") or {}).get("username")
                await self.sync_clock()
                players = await self.command("players/all")
                queues = await self.command("player_queues/all")
                self.players = {p["player_id"]: p for p in players or [] if p.get("player_id")}
                self.queues = {q["queue_id"]: q for q in queues or [] if q.get("queue_id")}
                self.status = "connected"
                self.error = None
                log.info("Music Assistant %s connected as %s: %d players, %d queues, clock offset %+.1f ms (rtt %.1f ms)",
                         first.get("server_version"), self.user, len(self.players), len(self.queues),
                         self.clock.offset * 1000, (self.clock.rtt or 0) * 1000)
                await self._notify("snapshot", None)
                poller = asyncio.create_task(self._poller())
                await reader
            finally:
                reader.cancel()
                if poller:
                    poller.cancel()
            self.status = "connecting"

    async def _reader(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        async for msg in ws:
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            try:
                data = msg.json()
            except ValueError:
                continue
            if "message_id" in data and ("result" in data or "error_code" in data):
                mid = str(data["message_id"])
                fut = self._pending.get(mid)
                if fut is None or fut.done():
                    continue
                if "error_code" in data:
                    self._pending.pop(mid, None)
                    fut.set_exception(MAError(int(data.get("error_code") or 0), str(data.get("details") or "error")))
                elif data.get("partial"):
                    self._partial.setdefault(mid, []).extend(data.get("result") or [])
                else:
                    self._pending.pop(mid, None)
                    result = data.get("result")
                    if mid in self._partial:
                        result = self._partial.pop(mid) + list(result or [])
                    fut.set_result(result)
            elif "event" in data:
                await self._on_event(data)

    async def _send(self, command: str, **args: Any) -> Any:
        ws = self._ws
        if ws is None or ws.closed:
            raise ConnectionError("not connected")
        mid = f"p{next(self._ids)}"
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[mid] = fut
        payload: dict[str, Any] = {"message_id": mid, "command": command}
        if args:
            payload["args"] = args
        await ws.send_json(payload)
        try:
            return await asyncio.wait_for(fut, 20)
        finally:
            self._pending.pop(mid, None)

    async def command(self, command: str, **args: Any) -> Any:
        if command not in READ_COMMANDS:
            raise PermissionError(f"refusing to send non-read command {command!r}")
        return await self._send(command, **args)

    def _require_silent(self, silent_player_id: str) -> None:
        if silent_player_id not in self.silent_players:
            raise PermissionError(
                f"refusing to group {silent_player_id}: not a silent player this process registered")

    async def group_silent(self, silent_player_id: str, leader_id: str) -> Any:
        """Join one of our silent players to ``leader_id``. Refuses every other player."""
        self._require_silent(silent_player_id)
        if not leader_id or leader_id == silent_player_id:
            raise PermissionError("refusing to group without a different leader")
        return await self._send("players/cmd/group", player_id=silent_player_id, target_player=leader_id)

    async def ungroup_silent(self, silent_player_id: str) -> Any:
        """Take one of our silent players back out of its group. Refuses every other player."""
        self._require_silent(silent_player_id)
        return await self._send("players/cmd/ungroup", player_id=silent_player_id)

    async def sync_clock(self, rounds: int = 6) -> None:
        for _ in range(rounds):
            t0 = time.time()
            remote = await self.command("time")
            t1 = time.time()
            if isinstance(remote, (int, float)):
                self.clock.add(t0, float(remote), t1)

    async def _poller(self) -> None:
        """Position is not pushed while it advances normally, so read it back periodically."""
        n = 0
        while True:
            await asyncio.sleep(5.0)
            n += 1
            try:
                if n % 12 == 0:
                    await self.sync_clock(4)
                await self._poll_queues()
            except (ConnectionError, asyncio.TimeoutError, MAError):
                pass

    async def _poll_queues(self) -> None:
        """Read every watched queue. Position is not pushed while it advances normally."""
        for qid in list(self._watch_ids()):
            queue = await self.command("player_queues/get", queue_id=qid)
            if queue and queue.get("queue_id"):
                self.queues[queue["queue_id"]] = queue
                await self._notify("queue", queue["queue_id"])

    async def _on_event(self, ev: dict[str, Any]) -> None:
        kind = ev.get("event")
        oid = ev.get("object_id")
        data = ev.get("data")
        self.event_counts[kind] = self.event_counts.get(kind, 0) + 1
        if kind in ("player_added", "player_updated") and isinstance(data, dict):
            self.players[data.get("player_id") or oid] = data
            await self._notify("player", oid)
        elif kind == "player_removed":
            self.players.pop(oid, None)
            await self._notify("player", oid)
        elif kind in ("queue_added", "queue_updated") and isinstance(data, dict):
            self.queues[data.get("queue_id") or oid] = data
            await self._notify("queue", oid)
        elif kind == "queue_time_updated" and oid in self.queues and isinstance(data, (int, float)):
            # carries only the new elapsed time; stamp it with the server's "now"
            self.queues[oid]["elapsed_time"] = float(data)
            self.queues[oid]["elapsed_time_last_updated"] = time.time() + self.clock.offset
            await self._notify("queue_time", oid)

    async def _notify(self, kind: str, object_id: str | None) -> None:
        try:
            result = self.on_change(kind, object_id)
            if asyncio.iscoroutine(result):
                await result
        except Exception:  # a consumer bug must not kill the connection
            log.exception("change handler failed")

    # -- derived views ------------------------------------------------------
    def queue_for_player(self, player_id: str) -> dict[str, Any] | None:
        player = self.players.get(player_id) or {}
        for candidate in (player.get("active_source"), player.get("synced_to"), player.get("active_group"), player_id):
            if candidate and candidate in self.queues:
                return self.queues[candidate]
        return None

    def player_list(self) -> list[dict[str, Any]]:
        """Players that have a queue, for the picker."""
        out = []
        for pid, p in self.players.items():
            queue = self.queue_for_player(pid)
            if queue is None or pid not in self.queues:
                continue
            if p.get("available") is False or p.get("enabled") is False:
                continue
            out.append({
                "id": pid,
                "name": p.get("display_name") or p.get("name") or pid,
                "state": queue.get("state") or p.get("playback_state") or p.get("state") or "idle",
                "type": p.get("type"),
                "provider": p.get("provider"),
                "items": queue.get("items", 0),
            })
        out.sort(key=lambda x: (x["state"] != "playing", x["name"].lower()))
        return out

    def position(self, queue: dict[str, Any]) -> tuple[bool, float, float, float]:
        """(playing, position, at_local_wall, speed) for a queue."""
        playing = queue.get("state") == "playing"
        position = float(queue.get("elapsed_time") or 0.0)
        at = self.to_local(float(queue.get("elapsed_time_last_updated") or (time.time() + self.clock.offset)))
        return playing, position, at, float(queue.get("playback_speed") or 1.0)

    async def get_lyrics(self, track: dict[str, Any]) -> tuple[str | None, str | None]:
        """(plain, lrc) for a track: from the item if present, else the on-demand command."""
        media = track.get("_media_item") or {}
        meta = media.get("metadata") or {}
        if meta.get("lrc_lyrics") or meta.get("lyrics"):
            return meta.get("lyrics"), meta.get("lrc_lyrics")
        if not media or media.get("media_type") not in (None, "track"):
            return None, None
        result = await self.command("metadata/get_track_lyrics", track=media)
        if isinstance(result, (list, tuple)) and len(result) == 2:
            return result[0], result[1]
        return None, None

    async def get_bpm(self, track: dict[str, Any]) -> float | None:
        """Tempo, when MA has analysed the track (music/item fills audio_metadata.bpm)."""
        if track.get("bpm"):
            return float(track["bpm"])
        if not track.get("item_id") or not track.get("provider") or track.get("media_type") != "track":
            return None
        item = await self.command("music/item", media_type="track", item_id=track["item_id"],
                                  provider_instance_id_or_domain=track["provider"], allow_update_metadata=False)
        bpm = ((item or {}).get("audio_metadata") or {}).get("bpm")
        return float(bpm) if bpm else None

    async def get_item_facts(self, track: dict[str, Any]) -> dict[str, Any]:
        """Genres and other short facts for a track, its album and its first artist.

        Uses ``music/item`` with ``allow_update_metadata=False`` only. Never calls
        ``music/item_by_uri`` (that refreshes metadata on the server). Descriptions are
        scanned for a few keywords and then dropped. Never raises.
        """
        empty: dict[str, Any] = {"status": "none", "track": _empty_side("track"),
                                 "album": _empty_side("album"), "artist": _empty_side("artist"),
                                 "keywords": []}
        try:
            if not isinstance(track, dict):
                return empty
            item_id = track.get("item_id")
            if not item_id:
                return empty
            provider = track.get("provider") or "library"
            media_type = track.get("media_type") or "track"
            if media_type not in ("track", "album", "artist"):
                media_type = "track"
            try:
                item = await asyncio.wait_for(
                    self.command("music/item", media_type=media_type, item_id=item_id,
                                 provider_instance_id_or_domain=provider, allow_update_metadata=False),
                    timeout=_ITEM_TIMEOUT)
            except Exception:
                empty["status"] = "error"
                return empty
            if not isinstance(item, dict) or not item:
                return empty
            track_side = _side(item, "track")
            track_side["external_ids"] = _merge_ids(track_side.get("external_ids"), _external_ids(track))
            if track.get("isrc") and "isrc" not in track_side["external_ids"]:
                track_side["external_ids"]["isrc"] = str(track["isrc"])
            if track.get("mbid") and "musicbrainz_recordingid" not in track_side["external_ids"]:
                track_side["external_ids"]["musicbrainz_recordingid"] = str(track["mbid"])
            album_ref = item.get("album") if isinstance(item.get("album"), dict) else {}
            artists = item.get("artists") if isinstance(item.get("artists"), list) else []
            artist_ref = next((a for a in artists if isinstance(a, dict) and (a.get("item_id") or a.get("metadata"))), {})
            album_item = await _fetch_item(self, album_ref, "album", provider)
            artist_item = await _fetch_item(self, artist_ref, "artist", provider)
            album_side = _side(album_item or (album_ref if album_ref.get("metadata") else None), "album")
            artist_chosen = artist_item or (artist_ref if artist_ref.get("metadata") or artist_ref.get("external_ids") else None)
            artist_side = _side(artist_chosen, "artist")
            artist_side["external_ids"] = _merge_ids(_external_ids(artist_ref), artist_side.get("external_ids"))
            if not album_side.get("name") and isinstance(album_ref.get("name"), str):
                album_side["name"] = album_ref["name"].strip()[:300] or None
            if not artist_side.get("name") and isinstance(artist_ref.get("name"), str):
                artist_side["name"] = artist_ref["name"].strip()[:300] or None
            keywords: list[str] = []
            for word in list(album_side.get("keywords") or []) + list(artist_side.get("keywords") or []):
                if word not in keywords:
                    keywords.append(word)
            return {"status": "ok", "track": track_side, "album": album_side, "artist": artist_side,
                    "keywords": keywords}
        except Exception:
            log.debug("get_item_facts failed", exc_info=True)
            empty["status"] = "error"
            return empty


_ITEM_TIMEOUT = 2.0


def _empty_side(kind: str) -> dict[str, Any]:
    if kind == "track":
        return {"genres": [], "moods": [], "styles": [], "popularity": None, "explicit": None,
                "duration": None, "bpm": None, "audio_metadata": {}, "external_ids": {}, "name": None}
    if kind == "album":
        return {"genres": [], "moods": [], "styles": [], "year": None, "album_type": None,
                "release_date": None, "name": None, "keywords": []}
    return {"genres": [], "moods": [], "styles": [], "artist_entity_type": None, "life_span": None,
            "name": None, "external_ids": {}, "keywords": []}


def _meta(item: dict[str, Any]) -> dict[str, Any]:
    meta = item.get("metadata")
    return meta if isinstance(meta, dict) else {}


def _terms(value: Any) -> list[str]:
    """Strings, or a comma/semicolon separated string. Slashes stay inside one term."""
    if value is None or isinstance(value, bool):
        return []
    if isinstance(value, str):
        out = []
        for chunk in value.replace(";", ",").split(","):
            bit = chunk.strip()
            if bit:
                out.append(bit)
        return out
    if isinstance(value, (list, tuple, set)):
        out = []
        for item in value:
            out.extend(_terms(item))
        return out
    return []


def _external_ids(item: Any) -> dict[str, str]:
    if not isinstance(item, dict):
        return {}
    raw = item.get("external_ids")
    out: dict[str, str] = {}
    if isinstance(raw, dict):
        pairs = raw.items()
    elif isinstance(raw, (list, tuple)):
        pairs = []
        for entry in raw:
            if isinstance(entry, (list, tuple)) and len(entry) == 2:
                pairs.append((entry[0], entry[1]))
            elif isinstance(entry, dict):
                key = entry.get("type") or entry.get("id_type") or entry.get("name")
                val = entry.get("value") or entry.get("id")
                if key and val:
                    pairs.append((key, val))
    else:
        return {}
    for key, val in pairs:
        if key and val not in (None, ""):
            out[str(key)] = str(val)
    return out


def _merge_ids(*parts: Any) -> dict[str, str]:
    merged: dict[str, str] = {}
    for part in parts:
        if isinstance(part, dict):
            for key, val in part.items():
                if val not in (None, ""):
                    merged[str(key)] = str(val)
    return merged


def _year_of(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        year = int(value)
    elif isinstance(value, str):
        digits: list[str] = []
        for ch in value.strip():
            if ch.isdigit() and len(digits) < 4:
                digits.append(ch)
            elif digits:
                break
        if len(digits) < 4:
            return None
        year = int("".join(digits))
    else:
        return None
    return year if 1800 <= year <= 2100 else None


def _short_date(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if "T" in text:
        text = text.split("T", 1)[0]
    return text[:32]


def _life_span(meta: dict[str, Any]) -> dict[str, Any] | None:
    raw = meta.get("life_span")
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for key in ("begin", "end", "ended"):
        val = raw.get(key)
        if val in (None, ""):
            continue
        if isinstance(val, str):
            val = val.strip()[:32]
            if not val:
                continue
        if isinstance(val, (str, bool, int, float)):
            out[key] = val
    return out or None


def _description_keywords(item: dict[str, Any] | None) -> list[str]:
    if not isinstance(item, dict):
        return []
    text = _meta(item).get("description")
    if not isinstance(text, str) or not text.strip():
        return []
    try:
        from .songinfo import matched_keywords
        return matched_keywords(text)
    except Exception:
        return []


def _audio_fields(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for key, val in raw.items():
        if isinstance(val, bool) or val is None or isinstance(val, (int, float)):
            out[str(key)] = val
        elif isinstance(val, str) and len(val) <= 40:
            out[str(key)] = val
    return out


def _side(item: dict[str, Any] | None, kind: str) -> dict[str, Any]:
    side = _empty_side(kind)
    if not isinstance(item, dict):
        return side
    meta = _meta(item)
    side["genres"] = _terms(meta.get("genres"))
    side["moods"] = _terms(meta.get("mood") if meta.get("mood") is not None else meta.get("moods"))
    side["styles"] = _terms(meta.get("style") if meta.get("style") is not None else meta.get("styles"))
    name = item.get("name")
    if isinstance(name, str) and name.strip():
        side["name"] = name.strip()[:300]
    if kind == "track":
        explicit = meta.get("explicit")
        side["explicit"] = explicit if isinstance(explicit, bool) else None
        popularity = meta.get("popularity")
        if isinstance(popularity, bool):
            popularity = None
        if isinstance(popularity, (int, float)):
            side["popularity"] = int(round(popularity))
        duration = item.get("duration")
        if isinstance(duration, (int, float)) and not isinstance(duration, bool):
            side["duration"] = float(duration)
        audio = _audio_fields(item.get("audio_metadata"))
        side["audio_metadata"] = audio
        bpm = audio.get("bpm")
        if isinstance(bpm, (int, float)) and not isinstance(bpm, bool) and bpm > 0:
            side["bpm"] = float(bpm)
        side["external_ids"] = _external_ids(item)
        return side
    if kind == "album":
        side["year"] = _year_of(item.get("year")) or _year_of(meta.get("release_date"))
        album_type = item.get("album_type")
        if isinstance(album_type, str) and album_type.strip():
            side["album_type"] = album_type.strip().lower()[:40]
        side["release_date"] = _short_date(meta.get("release_date"))
        side["keywords"] = _description_keywords(item)
        return side
    entity = meta.get("artist_entity_type") or item.get("artist_entity_type")
    if isinstance(entity, str) and entity.strip():
        side["artist_entity_type"] = entity.strip().lower()[:40]
    side["life_span"] = _life_span(meta)
    side["external_ids"] = _external_ids(item)
    side["keywords"] = _description_keywords(item)
    return side


async def _fetch_item(client: Any, ref: dict[str, Any], default_type: str, fallback_provider: str) -> dict[str, Any] | None:
    """One ``music/item`` read. Timeout and errors become a missing item."""
    if not isinstance(ref, dict) or not ref.get("item_id"):
        return None
    provider = ref.get("provider") or fallback_provider or "library"
    media_type = ref.get("media_type") or default_type
    try:
        got = await asyncio.wait_for(
            client.command("music/item", media_type=media_type, item_id=ref["item_id"],
                           provider_instance_id_or_domain=provider, allow_update_metadata=False),
            timeout=_ITEM_TIMEOUT)
    except Exception:
        return None
    return got if isinstance(got, dict) else None
