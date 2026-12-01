"""The portal: aiohttp server that runs the engine and serves the web app.

    python -m portal --host 0.0.0.0 --port 8787 [--engine real|fake]

/        static web app (web/)
/ws      control and state (JSON)
/video   fragmented MP4 (binary), preceded by a JSON "init" message
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from aiohttp import WSMsgType, web

from .align import AlignService, SongAlignment, alignable, lyrics_key, merge
from .audio_tap import AudioTap
from .autopick import AutoPick
from .engine import EngineManager, VideoClient
from .hub_api import PREVIEW_ROOM, canonical_room
from .lyrics import Lyrics, LyricsFetcher, lyrics_from_ma
from .ma import MAClient, MAError, track_from_queue
from .score import ScoreCache, build_score
from .sendspin_player import NAME as PREVIEW_NAME, SendspinPlayer, find_ma_player, sendspin_url
from vizengine.presets import normalize

log = logging.getLogger("portal")

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
_HEX_COLOR = re.compile(r"#[0-9a-fA-F]{6}\Z")
ICON_CORNER_EFFECTS = ("flood", "shockwave", "burst", "off")   # as vizengine/stage/icons.py
ICON_COLOR_MODES = ("random", "cycle", "room", "off")
_LOOK_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,39}\Z")
DIALS = ("liquid", "punch", "size", "mask", "bleed", "variety", "presence")
DEFAULT_CONFIG: dict[str, Any] = {
    "ma_url": "http://music-assistant.local:8095",
    "ma_token_file": "config/ma_token",
    "default_look": "auto",
    "width": 1920,
    "height": 1080,
    "fps": 30,
    "lrclib": True,
    "align": True,          # word times from the live audio for line-timed lyrics (portal/align.py)
    "align_device": "cpu",  # the alignment worker's device: cpu, cuda, or auto (CUDA when present)
    "align_threads": 8,     # CPU threads for the alignment worker
    "sendspin": True,       # register the silent "Visualizer Preview" player with Music Assistant
    "sendspin_url": None,   # default: ws://<ma host>:8927/sendspin
    # None: the 1920x1080 ladder (9 / 4.5 / 1.8 Mbit/s). A "WxH@KBPS,..." string overrides it.
    "renditions": None,
    "codec": None,          # passed to the engine when set; the hub uses this per room
}
BEATS_INTERVAL = 3.0  # seconds between beat-grid updates sent to the engine
TOKEN_HELP = ("No Music Assistant token: showing the demo. To follow what is playing, open the Music Assistant "
              "web UI, go to your profile, create a long-lived token and save it to config/ma_token.")
PLUGIN_HELP = ("For visuals driven by the real audio, enable the experimental \"MilkDrop Visualizer\" plugin in "
               "Music Assistant (Settings, Plugins). Until then motion is synthesised from the beat.")
PREVIEW_HELP = (f"For visuals driven by the real audio, add the \"{PREVIEW_NAME}\" player to this room's group in "
                "Music Assistant (it is silent), or play on it directly. Until then motion is synthesised from the beat.")


def load_config(path: Path | None = None) -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    path = path or ROOT / "config" / "local.json"
    if path.exists():
        try:
            loaded = json.loads(path.read_text("utf-8"))
            if isinstance(loaded, dict):
                cfg.update({k: v for k, v in loaded.items() if not k.startswith("_")})
        except (OSError, ValueError) as err:
            log.warning("could not read %s: %s", path, err)
    return cfg


def read_token(cfg: dict[str, Any]) -> str | None:
    path = Path(cfg["ma_token_file"])
    if not path.is_absolute():
        path = ROOT / path
    try:
        token = path.read_text("utf-8").strip()
    except OSError:
        return None
    return token or None


class Portal:
    def __init__(self, cfg: dict[str, Any], engine_mode: str) -> None:
        self.cfg = cfg
        self.room = PREVIEW_ROOM
        self.hub = None
        self.mapping = None
        self.display_offset_ms = 0.0
        self._viewers: set[str] = set()
        self._listeners: set[Any] = set()
        self.client_stats: dict[str, Any] = {}
        self._showing = False
        self.engine_info: dict[str, Any] = {}
        self._watched_queue: str | None = None
        self.active = False
        self.token = read_token(cfg)
        self.control: dict[str, Any] = {
            "source": "live" if self.token else "demo",
            "look": cfg["default_look"],
            "dials": {name: None for name in DIALS},
            "palette": {"name": "auto", "colors": None, "amount": 0.6},
            "lyrics": True,
            # what is drawn over the visual: lyrics, bouncing icons, or nothing (see docs/lyric-engine.md)
            # icon None = the engine's default: config/icons/default.png (or .svg/.webp), else the badge.
            # corner: what a corner hit does; color: what a side hit does to the icon's colour.
            "overlay": {"mode": "auto", "icon": None, "count": 1, "distort": 0.35,
                        "corner": "flood", "color": "random"},
            "calm": True,  # the engine's flash limiter
            "offset_ms": 0.0,
            "player_pick": None,  # None = follow whichever player is playing
        }
        self.control["settings"] = normalize({"preset": cfg.get("default_look") or "auto", "overlay": "auto"})
        self.presets: list[dict[str, Any]] = []
        self._engine_echoes_settings = False  # set once the engine reports a settings status
        self.looks: list[dict[str, Any]] = []
        self.stats: dict[str, Any] = {}
        # Auto: song facts and context for the engine's pick, and the picks it reported (autopick.py)
        self.autopick = AutoPick(ROOT)
        self._auto_info: tuple[str, dict[str, Any] | None] | None = None
        self.ws_clients: set[web.WebSocketResponse] = set()
        self.engine = EngineManager(
            mode=engine_mode, width=int(cfg["width"]), height=int(cfg["height"]), fps=int(cfg["fps"]),
            look=self.control["look"], demo=not self.token,
            on_status=self._engine_status, on_start=self._engine_started, on_change=self.state_changed,
            renditions=cfg.get("renditions"), codec=cfg.get("codec"),
        )
        self.ma: MAClient | None = None
        self.tap: AudioTap | None = None
        self.sendspin: SendspinPlayer | None = None
        self.preview_id: str | None = None   # Music Assistant's id for our silent player, while it exists
        self.use_preview_audio = False       # the followed queue is the one the silent player hears
        self.position_at = 0.0               # local time of the MA position report the anchor rests on
        self._preview_stream = False
        self.lyrics = LyricsFetcher(ROOT / "cache" / "lyrics", enabled=bool(cfg.get("lrclib", True)))
        self.scores = ScoreCache(ROOT / "cache" / "scores")
        self.aligner = AlignService(ROOT, cfg)       # the hub replaces this with its shared one
        self._alignment: SongAlignment | None = None
        # live transport
        self.player_id: str | None = None
        self.track: dict[str, Any] | None = None
        self.playing = False
        self.anchor: float | None = None  # local wall time at which song time was zero
        self.paused_position = 0.0
        self.score: dict[str, Any] | None = None
        self.score_state = "none"  # none | searching | ready
        self.lyrics_source: str | None = None
        self.album_palette: list[str] | None = None
        self._score_task: asyncio.Task | None = None
        self._beats: tuple[str, list[float], list[float]] | None = None
        self._beats_handle: asyncio.TimerHandle | None = None
        self._state_dirty = False
        self._tasks: list[asyncio.Task] = []
        self.position_jitter = 0.0

    # -- lifecycle ----------------------------------------------------------
    async def start(self, app: web.Application) -> None:
        self._tasks.append(asyncio.create_task(self.engine.run()))
        self._tasks.append(asyncio.create_task(self._transport_ticker()))
        if self.token:
            self._start_ma()
        else:
            log.warning(TOKEN_HELP)
            self._tasks.append(asyncio.create_task(self._wait_for_token()))

    def _start_ma(self) -> None:
        self.ma = MAClient(self.cfg["ma_url"], self.token, self._ma_changed)
        self.tap = AudioTap(self.cfg["ma_url"], self.token, self._tap_anchor, self._audio_out(self.engine.send),
                            on_status=self.state_changed, on_beats=self._tap_beats, on_palette=self._tap_palette)
        self._tasks.append(asyncio.create_task(self.ma.run()))
        self._tasks.append(asyncio.create_task(self.tap.run()))
        if self.cfg.get("sendspin", True):
            self.sendspin = SendspinPlayer(sendspin_url(self.cfg["ma_url"], self.cfg.get("sendspin_url")),
                                           ROOT / "config" / "sendspin", self._preview_anchor,
                                           self._audio_out(self.engine.send),
                                           on_change=self._preview_changed)
            self._tasks.append(asyncio.create_task(self.sendspin.run()))

    async def _wait_for_token(self) -> None:
        while not self.token:
            await asyncio.sleep(10)
            self.token = read_token(self.cfg)
        log.info("Music Assistant token found; connecting")
        self._start_ma()
        self.set_source("live")
        self.state_changed()

    async def shutting_down(self, app: web.Application) -> None:
        """First step of a shutdown, before aiohttp waits for open connections to finish.

        Viewers keep their sockets open for ever, so without this every stop waited out the whole
        shutdown timeout; and systemd signals the engine along with the portal, which the engine
        manager took for a crash and answered by starting a new engine."""
        self.engine.stopping()
        for ws in list(self.ws_clients):
            try:
                await ws.close(code=1001, message=b"portal stopping")
            except (ConnectionError, RuntimeError):
                pass

    async def stop(self, app: web.Application) -> None:
        if self.sendspin:
            await self.sendspin.close()   # says goodbye: the player leaves Music Assistant now
        for task in self._tasks:
            task.cancel()
        if self._score_task:
            self._score_task.cancel()
        await self.engine.stop()
        if self.ma:
            await self.ma.stop()
        await self.lyrics.close()
        self._end_alignment()
        await self.aligner.close()
        for ws in list(self.ws_clients):
            await ws.close()

    # -- engine side --------------------------------------------------------
    def _engine_status(self, msg: dict[str, Any]) -> None:
        self._note_engine_capabilities(msg)
        kind = msg.get("type")
        if kind == "looks":
            self.looks = msg.get("looks") or []
            if isinstance(msg.get("presets"), list):
                self.presets = msg["presets"]
                self.broadcast({"type": "presets", "presets": self.presets})
            self.state_changed()
        elif kind == "hello":
            if isinstance(msg.get("presets"), list):
                self.presets = msg["presets"]
                self.broadcast({"type": "presets", "presets": self.presets})
                self.state_changed()
        elif kind == "settings":
            self.apply_settings(msg, from_engine=True)
        elif kind == "icons":
            self.icons = msg.get("icons") or []
            # until an icon has been picked, the page shows the engine's default as the choice
            ov = self.control["overlay"]
            ids = {i.get("id") for i in self.icons if isinstance(i, dict)}
            default = msg.get("default")
            if ov.get("icon") not in ids and default in ids:
                ov["icon"] = default
            self.state_changed()
        elif kind == "stats":
            self.stats = msg
            if self.autopick.note_engine(msg, self.track if self.effective_source() == "live" else None):
                self.state_changed()
            self.broadcast({"type": "stats", "engine": msg, "relay": self.engine.describe(),
                            "audio": self._audio_state()})
        elif kind == "sync":
            self.broadcast({"type": "sync", "media_time": msg.get("media_time"), "show_wall": msg.get("show_wall"),
                            "epoch": self.engine.epoch})

    def _engine_started(self) -> None:
        """A fresh engine knows nothing: replay the whole control state."""
        c = self.control
        send = self.engine.send
        self._engine_echoes_settings = False
        info = getattr(self, "engine_info", None)
        if isinstance(info, dict):
            info.pop("settings", None)
            info.pop("catalogue", None)
        send({"type": "source", "mode": self.effective_source()})
        send({"type": "look", "id": c["look"]})
        send({"type": "dials", "values": c["dials"]})
        send({"type": "palette", "colors": c["palette"]["colors"], "amount": c["palette"]["amount"]})
        send({"type": "offset", "ms": c["offset_ms"]})
        send({"type": "lyrics", "enabled": c["lyrics"]})
        send({"type": "overlay", **c["overlay"]})
        send({"type": "calm", "enabled": c["calm"]})
        s = c.get("settings") or normalize({})
        send({"type": "settings", "preset": s["preset"], "overlay": s["overlay"],
              "no_lyrics_icon": bool(s.get("no_lyrics_icon", True)),
              "colors": list(s.get("colors") or []), "brightness": s.get("brightness", 0.5)})
        if self.effective_source() == "live":
            self.send_transport()
            if self.track:
                send({"type": "score", "track_id": self.track["id"], "score": self.score})

    def effective_source(self) -> str:
        if self.control["source"] == "live" and self.token:
            return "live"
        return "demo"

    def send_transport(self) -> None:
        if self.effective_source() != "live":
            return
        now = time.time()
        if self.track is None or self.anchor is None:
            self.engine.send({"type": "transport", "playing": False, "position": 0.0, "at": now, "track_id": None})
            return
        position = (now - self.anchor) if self.playing else self.paused_position
        self.engine.send({"type": "transport", "playing": self.playing, "position": round(position, 4),
                          "at": round(now, 4), "track_id": self.track["id"]})

    async def _transport_ticker(self) -> None:
        while True:
            await asyncio.sleep(5.0)
            self.send_transport()

    # -- Music Assistant side -----------------------------------------------
    def _ma_changed(self, kind: str, object_id: str | None) -> None:
        ma = self.ma
        if ma is None:
            return
        if ma.status != "connected":
            self.state_changed()
            return
        players = ma.player_list()
        pick = self.control["player_pick"]
        picked = pick if pick and any(p["id"] == pick for p in players) else None
        self.preview_id = find_ma_player(ma.players, self.sendspin.client_id) if self.sendspin else None
        chosen = self._choose_player(players, picked)
        if chosen != self.player_id:
            self.player_id = chosen
            log.info("following player %s", chosen)
        queue = ma.queue_for_player(chosen) if chosen else None
        self._remember_watch(queue.get("queue_id") if queue else None)
        # The silent player's audio belongs to the queue it plays from: its own, or its group's.
        preview_queue = ma.queue_for_player(self.preview_id) if self.preview_id else None
        self.use_preview_audio = bool(queue and preview_queue and queue.get("queue_id") == preview_queue.get("queue_id"))
        if self.tap:
            self.tap.set_player(queue.get("queue_id") if queue and not self.use_preview_audio else None)
        self._apply_queue(queue, seek_event=(kind == "queue_time"))
        if self.sendspin:
            self.sendspin.poke()
        self._after_ma_change()
        self.state_changed()

    def _choose_player(self, players: list[dict[str, Any]], chosen: str | None) -> str | None:
        """Who this session follows. Rooms other than preview use their configured player list."""
        if self.room != PREVIEW_ROOM and self.hub is not None and self.mapping is not None:
            return self._choose_configured(players)
        if chosen is not None:
            return chosen
        playing = [p for p in players if p["state"] == "playing"]
        if self.preview_id and any(p["id"] == self.preview_id for p in playing):
            return self.preview_id    # the silent player hears this music: follow it, with its audio
        if playing and (self.player_id is None or not any(p["id"] == self.player_id for p in playing)):
            return playing[0]["id"]
        if self.player_id and any(p["id"] == self.player_id for p in players):
            return self.player_id
        if players:
            return players[0]["id"]
        return None

    def _choose_configured(self, players: list[dict[str, Any]]) -> str | None:
        ids = list(getattr(self.mapping, "players", None) or [])
        by_id = {p.get("id"): p for p in players}
        for pid in ids:
            player = by_id.get(pid)
            if player and player.get("state") in ("playing", "paused"):
                return pid
        return ids[0] if ids else None

    def _remember_watch(self, queue_id: str | None) -> None:
        self._watched_queue = queue_id
        ma = self.ma
        if ma is None:
            return
        if hasattr(ma, "set_watch"):
            ma.set_watch(self.room, queue_id)
        else:
            ma.watch_queue = queue_id

    def _after_ma_change(self) -> None:
        """Rooms with a silent player register it and group from here. The preview page does not."""
        return

    def _apply_queue(self, queue: dict[str, Any] | None, seek_event: bool = False) -> None:
        assert self.ma is not None
        track = track_from_queue(queue)
        if queue is not None and queue.get("state") not in ("playing", "paused"):
            track = None  # a stopped queue still names its last item; that is not "now playing"
        if track is None or queue is None:
            if self.track is not None:
                self.track = None
                self.playing = False
                self.anchor = None
                self._set_score(None, "none", None)
                self.send_transport()
                # The engine must forget the lyrics too: a stopped transport sits at song time
                # zero, and a song that opens on a word left that word on screen for good.
                self.engine.send({"type": "score", "track_id": None, "score": None})
                if self._score_task:
                    self._score_task.cancel()
            return
        playing, position, at, _speed = self.ma.position(queue)
        self.position_at = at
        new_anchor = at - position
        changed_track = self.track is None or self.track["id"] != track["id"]
        was_playing = self.playing
        was_position = self.paused_position
        self.playing = playing
        self.paused_position = position
        send = False
        if changed_track:
            self.track = track
            self.anchor = new_anchor
            self.album_palette = None
            self._beats = None
            log.info("track changed: %s", _track_label(track))
            self._set_score(None, "searching", None)
            self.send_transport()
            self.engine.send({"type": "score", "track_id": track["id"], "score": None})
            if self._score_task:
                self._score_task.cancel()
            self._score_task = asyncio.create_task(self._build_score(track))
            return
        self.track.update({k: v for k, v in track.items() if v is not None})
        if self.anchor is None or playing != was_playing or seek_event:
            self.anchor = new_anchor
            send = True
        elif playing:
            diff = new_anchor - self.anchor
            self.position_jitter = 0.9 * self.position_jitter + 0.1 * abs(diff)
            if abs(diff) > 1.0:
                self.anchor = new_anchor  # a seek
                send = True
            elif self.use_preview_audio:
                # a Sendspin position comes off the audio timeline itself: take it as it is
                if abs(diff) > 0.002:
                    self.anchor = new_anchor
                    send = abs(diff) > 0.01
            elif abs(diff) > 0.004:
                # players report position with jitter; follow slowly instead of jumping
                self.anchor += 0.3 * diff
                send = abs(diff) > 0.05
        else:
            self.anchor = new_anchor
            send = abs(position - was_position) > 0.05  # a seek while paused
        if send:
            self.send_transport()

    def _audio_out(self, send: Any) -> Any:
        """The engine's audio, also handed to the alignment of the song being shown."""
        def out(msg: dict[str, Any]) -> None:
            send(msg)
            al = self._alignment
            if (al is not None and msg.get("type") == "pcm" and self.track is not None
                    and self.track["id"] == al.track_id and msg.get("track_id", al.track_id) == al.track_id):
                al.feed(msg)
        return out

    def _end_alignment(self) -> None:
        if self._alignment is not None:
            self._alignment.close()
            self._alignment = None

    def _begin_alignment(self, track: dict[str, Any], public: dict[str, Any], lyrics: Lyrics,
                         bpm: float | None, track_key: str) -> None:
        """Word times for line-timed lyrics: from the cache at once, else from the audio as it plays."""
        self._end_alignment()
        if not alignable(lyrics) or not self.aligner.enabled:
            return
        akey = lyrics_key(track_key, lyrics)

        def publish(merged: Lyrics) -> None:
            if self.track is None or self.track["id"] != track["id"]:
                return
            self._publish_score(track, build_score(public, merged, bpm), merged.source)

        cached = self.aligner.cache.get(akey)
        if cached:
            log.info("word times from an earlier play: %d lines", len(cached))
            publish(merge(lyrics, cached))
            return
        self._alignment = SongAlignment(self.aligner, track["id"], akey, lyrics, track.get("duration"), publish)

    def _set_score(self, score: dict[str, Any] | None, state: str, source: str | None) -> None:
        if score is None:
            self._end_alignment()
        self.score = score
        self.score_state = state
        self.lyrics_source = source
        self.state_changed()

    def _publish_score(self, track: dict[str, Any], score: dict[str, Any], source: str | None) -> None:
        if self.track is None or self.track["id"] != track["id"]:
            return
        if self._beats and self._beats[0] == track["id"] and not score.get("beats"):
            score["beats"], score["downbeats"] = self._beats[1], self._beats[2]
        info = self._auto_info[1] if self._auto_info and self._auto_info[0] == track["id"] else \
            self.autopick.info_now(track)
        self.autopick.room = getattr(self, "room", None)
        self.autopick.decorate(score, track, info)       # score["info"], score["context"] for Auto
        self._set_score(score, "ready", source)
        self.engine.send({"type": "score", "track_id": track["id"], "score": score})
        log.info("score sent: tier %s, %d lines, %d sections, %d beats (source %s)", score["tier"],
                 len(score["lines"]), len(score["sections"]), len(score["beats"]), source)

    async def _build_score(self, track: dict[str, Any]) -> None:
        """Find lyrics for a track and send scores as they improve."""
        public = {"id": track["id"], "title": track["title"], "artist": track["artist"],
                  "first_artist": track.get("first_artist") or track["artist"],
                  "album": track["album"], "duration": track["duration"],
                  "genres": track.get("genres") or []}
        # song facts for Auto (genres live on MA's album and artist items, see portal/songinfo.py)
        self._auto_info = None
        self.autopick.start(track, self.ma)
        key = f"{track.get('first_artist')}|{track['title']}|{int(track.get('duration') or 0)}"
        try:
            bpm = None
            best: Lyrics | None = None
            if self.ma is not None:
                try:
                    plain, lrc = await self.ma.get_lyrics(track)
                    best = lyrics_from_ma(lrc, plain)
                except (MAError, ConnectionError, asyncio.TimeoutError) as err:
                    log.info("MA lyrics lookup failed: %s", type(err).__name__)
                try:
                    bpm = await self.ma.get_bpm(track)
                except (MAError, ConnectionError, asyncio.TimeoutError):
                    bpm = None
            self._auto_info = (track["id"], await self.autopick.info(track))
            if best is not None:
                self._publish_score(track, build_score(public, best, bpm), best.source)
            # LRCLIB can add word timing that MA strips, so ask it unless we already have words
            is_music = track.get("media_type") in (None, "track") and track.get("duration")
            if (best is None or best.tier != "word") and is_music:
                found = await self.lyrics.lrclib(track.get("first_artist") or track["artist"], track["title"],
                                                 track.get("album"), track.get("duration"))
                if found is not None and (best is None or found.tier == "word"):
                    best = found
                    cached = self.scores.get(key, found.source)
                    score = cached or build_score(public, found, bpm)
                    score["track"] = public
                    score["bpm"] = bpm or score.get("bpm")
                    if not cached:
                        self.scores.put(key, found.source, score)
                    self._publish_score(track, score, found.source)
            if best is None:
                self._publish_score(track, build_score(public, None, bpm), None)
            else:
                self._begin_alignment(track, public, best, bpm, key)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("score build failed")
            if self.track is not None and self.track["id"] == track["id"]:
                self._set_score(None, "none", None)

    # -- silent player side ---------------------------------------------------
    def _preview_anchor(self) -> tuple | None:
        """Where the song is, for placing the silent player's audio. None: its audio is not wanted."""
        if not self.use_preview_audio or self.track is None or self.anchor is None or self.effective_source() != "live":
            return None
        return self.track["id"], self.anchor, self.playing, self.position_at, self.track.get("duration")

    def _preview_changed(self) -> None:
        if self.ma is not None and self.ma.status == "connected":
            self._ma_changed("preview", None)   # the player may just have appeared in, or left, MA's list
        else:
            self.state_changed()
        sp = self.sendspin
        if sp is not None and sp.stream_active and not self._preview_stream:
            # A stream just started. MA's first exact position follows about a second later and is
            # not pushed, so ask for it instead of waiting for the five-second poll.
            for delay in (1.3, 2.5):
                asyncio.get_running_loop().call_later(delay, lambda: asyncio.ensure_future(self._refresh_queue()))
        self._preview_stream = bool(sp and sp.stream_active)

    async def _refresh_queue(self) -> None:
        ma = self.ma
        if ma is None or ma.status != "connected":
            return
        watched = self._watched_queue
        if not watched and isinstance(getattr(ma, "watch_queue", None), str):
            watched = ma.watch_queue
        if not watched:
            return
        try:
            queue = await ma.command("player_queues/get", queue_id=watched)
        except (MAError, ConnectionError, asyncio.TimeoutError):
            return
        if queue and queue.get("queue_id"):
            ma.queues[queue["queue_id"]] = queue
            self._ma_changed("queue", queue["queue_id"])

    # -- audio tap side -----------------------------------------------------
    def _tap_anchor(self) -> tuple | None:
        if self.track is None or self.anchor is None or self.effective_source() != "live":
            return None
        return self.track["id"], self.anchor, self.playing, time.time() - self.anchor

    def _tap_beats(self, track_id: str, beats: list[float], downbeats: list[float]) -> None:
        self._beats = (track_id, beats, downbeats)
        # Throttled, not debounced: beats arrive one at a time for the whole song, so a timer that
        # restarts on every beat would never fire while music plays.
        if self._beats_handle is None:
            self._beats_handle = asyncio.get_running_loop().call_later(BEATS_INTERVAL, self._apply_beats)

    def _apply_beats(self) -> None:
        self._beats_handle = None
        if not self._beats or self.track is None or self._beats[0] != self.track["id"] or self.score is None:
            return
        self.score["beats"], self.score["downbeats"] = self._beats[1], self._beats[2]
        self.engine.send({"type": "score", "track_id": self.track["id"], "score": self.score})
        self.state_changed()

    def _tap_palette(self, colors: list[str] | None) -> None:
        self.album_palette = colors
        if self.control["palette"]["name"] == "album":
            self.control["palette"]["colors"] = colors
            self._send_palette()
        self.state_changed()

    def _audio_state(self) -> dict[str, Any]:
        if self.effective_source() == "demo":
            return {"mode": "demo", "label": "Demo audio", "hint": None, "tap": None}
        tap = self.tap.describe() if self.tap else {"status": "no_token", "live": False}
        preview = self.sendspin.describe() if self.sendspin else None
        if preview and preview.get("live") and self.use_preview_audio:
            return {"mode": "live", "label": f"Real audio ({PREVIEW_NAME})", "hint": None, "tap": tap, "preview": preview}
        if tap.get("live"):
            return {"mode": "live", "label": "Real audio", "hint": None, "tap": tap, "preview": preview}
        if preview and self.preview_id:
            hint = None if self.use_preview_audio else PREVIEW_HELP
        else:
            hint = PLUGIN_HELP if tap.get("status") == "plugin_missing" else tap.get("detail")
        return {"mode": "synthetic", "label": "Synthetic (beat-driven)", "hint": hint, "tap": tap, "preview": preview}

    # -- browser side -------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        ma = self.ma
        track = None
        if self.track and self.effective_source() == "live":
            track = {k: v for k, v in self.track.items() if not k.startswith("_")}
            now = time.time()
            track["position"] = (now - self.anchor) if (self.playing and self.anchor is not None) else self.paused_position
            track["position_at"] = now
        score = self.score or {}
        return {
            "type": "state",
            "control": self.control,
            "source": self.effective_source(),
            "looks": self.looks,
            "presets": self._presets_for_pages(),
            "icons": getattr(self, "icons", []),
            "dial_names": list(DIALS),
            "engine": self.engine.describe(),
            "ma": {
                "status": ma.status if ma else "no_token",
                "error": ma.error if ma else None,
                "url_configured": bool(self.cfg.get("ma_url")),
                "version": (ma.server_info.get("server_version") if ma else None),
                "clock_offset_ms": round(ma.clock.offset * 1000, 1) if ma and ma.clock.rtt is not None else None,
                "clock_rtt_ms": round(ma.clock.rtt * 1000, 1) if ma and ma.clock.rtt is not None else None,
                "position_jitter_ms": round(self.position_jitter * 1000, 1),
                "events": dict(ma.event_counts) if ma else {},
                "help": TOKEN_HELP if not self.token else None,
            },
            "players": ma.player_list() if ma and ma.status == "connected" else [],
            "player_id": self.player_id,
            "preview_player": {"id": self.preview_id, "name": PREVIEW_NAME, "in_use": self.use_preview_audio,
                               "status": self.sendspin.status if self.sendspin else "off"},
            "playing": self.playing if self.effective_source() == "live" else True,
            "track": track,
            "lyrics": {
                "tier": score.get("tier", "none") if self.effective_source() == "live" else self.stats.get("tier"),
                "state": self.score_state, "source": self.lyrics_source,
                "lines": len(score.get("lines") or []), "sections": len(score.get("sections") or []),
                "beats": len(score.get("beats") or []), "bpm": score.get("bpm"),
            },
            "audio": self._audio_state(),
            "album_palette": self.album_palette,
            # Auto's pick for this song and why ({preset, name, reason, refined, source}), else None
            "auto": self.autopick.describe(self.track if self.effective_source() == "live" else None),
        }

    def _note_engine_capabilities(self, msg: dict[str, Any]) -> None:
        """Remember when the engine says it accepts a settings message (hello/looks)."""
        if msg.get("settings") is True or "catalogue" in msg:
            self.engine_info["settings"] = True
            self._engine_echoes_settings = True
        if "catalogue" in msg:
            self.engine_info["catalogue"] = msg.get("catalogue")

    def state_changed(self) -> None:
        if self._state_dirty:
            return
        self._state_dirty = True
        try:
            asyncio.get_running_loop().call_later(0.05, self._flush_state)
        except RuntimeError:
            self._state_dirty = False

    def _flush_state(self) -> None:
        self._state_dirty = False
        self.broadcast(self.snapshot())
        publish = getattr(self, "_publish_bridge", None)
        if publish is not None:
            try:
                publish()
            except Exception:
                log.exception("status publish failed")

    def broadcast(self, msg: dict[str, Any]) -> None:
        if not self.ws_clients:
            return
        text = json.dumps(msg, separators=(",", ":"))
        for ws in list(self.ws_clients):
            if ws.closed:
                self.ws_clients.discard(ws)
                continue
            asyncio.create_task(_safe_send(ws, text))

    def set_source(self, mode: str) -> None:
        if mode not in ("live", "demo"):
            return
        self.control["source"] = mode
        self.engine.send({"type": "source", "mode": self.effective_source()})
        if self.effective_source() == "live":
            self.send_transport()
            if self.track:
                self.engine.send({"type": "score", "track_id": self.track["id"], "score": self.score})

    def _presets_for_pages(self) -> list[dict[str, Any]]:
        """The engine's preset catalogue, or the looks list while it has not sent one."""
        if self.presets:
            return self.presets
        out = []
        for look in self.looks:
            if not isinstance(look, dict) or not isinstance(look.get("id"), str):
                continue
            overlays = look.get("overlays")
            if not isinstance(overlays, list) or not overlays:
                overlays = ["lyrics", "icon", "none", "auto"]
            flash = look.get("flash") if look.get("flash") in ("low", "medium", "high") else "low"
            out.append({
                "id": look["id"],
                "name": look.get("name") or look["id"],
                "description": look.get("description") or "",
                "universal": bool(look.get("universal")),
                "flash": flash,
                "overlays": list(overlays),
                "geometric": bool(look.get("geometric")),
            })
        return out

    def apply_settings(self, msg: dict[str, Any], *, from_engine: bool = False) -> None:
        """The one adapter between the simple settings message and the older engine messages.

        A page's ``settings`` is stored, normalised and forwarded. Until the engine echoes a
        settings status, the same change is also sent as look / overlay / palette. An echo
        (``from_engine``) is stored and relayed, and is not sent back."""
        if from_engine:
            self._engine_echoes_settings = True
        settings = normalize(msg, self.control.get("settings"))
        wanted = msg.get("preset") if isinstance(msg, dict) else None
        known = {entry.get("id") for entry in (*self.presets, *self.looks)
                 if isinstance(entry, dict) and isinstance(entry.get("id"), str)}
        if isinstance(wanted, str) and wanted in known:
            settings["preset"] = wanted
        self.control["settings"] = settings
        preset, overlay = settings["preset"], settings["overlay"]
        colors = list(settings["colors"])
        c = self.control
        echoed_look = msg.get("look") if from_engine and isinstance(msg.get("look"), str) and msg.get("look") else ""
        c["look"] = echoed_look or preset
        self.engine.look = c["look"]
        mode = {"icon": "icons", "none": "off", "auto": "auto"}.get(overlay, "lyrics")
        ov = c["overlay"]
        ov["mode"] = mode
        c["lyrics"] = mode in ("lyrics", "auto")
        if isinstance(msg, dict) and "colors" in msg:
            amount = c["palette"].get("amount", 0.6)
            if colors:
                c["palette"] = {"name": "custom", "colors": colors, "amount": amount}
            else:
                c["palette"] = {"name": "auto", "colors": None, "amount": amount}
        if not from_engine:
            self.engine.send({"type": "settings", "preset": preset, "overlay": overlay,
                              "no_lyrics_icon": settings["no_lyrics_icon"],
                              "colors": colors, "brightness": settings["brightness"]})
            if not self._engine_echoes_settings:
                self.engine.send({"type": "look", "id": preset})
                self.engine.send({"type": "lyrics", "enabled": c["lyrics"]})
                self.engine.send({"type": "overlay", **ov})
                pal = c["palette"]
                self.engine.send({"type": "palette", "colors": pal["colors"], "amount": pal["amount"]})
            self.broadcast({"type": "settings", "preset": preset, "overlay": overlay,
                            "no_lyrics_icon": settings["no_lyrics_icon"],
                            "colors": colors, "brightness": settings["brightness"], "look": c["look"]})
        else:
            self.broadcast(msg)
        self.state_changed()

    def _send_palette(self) -> None:
        pal = self.control["palette"]
        self.engine.send({"type": "palette", "colors": pal["colors"], "amount": pal["amount"]})

    def handle_command(self, msg: dict[str, Any], *, remote: str | None = None) -> None:
        kind = msg.get("type")
        c = self.control
        if kind == "set_look":
            look = str(msg.get("id") or "")
            # The id becomes an argument of the engine's command line at its next start: before the
            # engine has listed its looks, accept only something shaped like an id.
            if any(l.get("id") == look for l in self.looks) or (not self.looks and _LOOK_ID.match(look)):
                c["look"] = look
                self.engine.look = look
                self.engine.send({"type": "look", "id": look})
                if getattr(self, "_engine_echoes_settings", False):
                    self.apply_settings({"preset": look})
                else:
                    c.setdefault("settings", normalize({}))["preset"] = look
        elif kind == "set_dials":
            values = msg.get("values") or {}
            clean: dict[str, float | None] = {}
            for name in DIALS:
                if name in values:
                    v = values[name]
                    clean[name] = None if v is None else max(0.0, min(1.0, float(v)))
            c["dials"].update(clean)
            self.engine.send({"type": "dials", "values": clean})
        elif kind == "set_palette":
            colors = msg.get("colors")
            if colors is not None:
                colors = [x.lower() for x in colors if isinstance(x, str) and _HEX_COLOR.match(x)][:6] or None
            name = str(msg.get("name") or ("custom" if colors else "auto"))
            if name == "album":
                colors = self.album_palette
            c["palette"] = {"name": name, "colors": colors,
                            "amount": max(0.0, min(1.0, float(msg.get("amount", c["palette"]["amount"]))))}
            self._send_palette()
            mapped_colors = list(c["palette"]["colors"] or [])[:4]
            if getattr(self, "_engine_echoes_settings", False):
                self.apply_settings({"colors": mapped_colors})
            else:
                c.setdefault("settings", normalize({}))["colors"] = mapped_colors
        elif kind == "set_lyrics":
            c["lyrics"] = bool(msg.get("enabled"))
            if c["lyrics"] or c["overlay"]["mode"] in ("lyrics", "auto"):
                c["overlay"]["mode"] = "lyrics" if c["lyrics"] else "off"
            self.engine.send({"type": "lyrics", "enabled": c["lyrics"]})
            mapped = {"lyrics": "lyrics", "icons": "icon", "off": "none"}.get(c["overlay"]["mode"], "lyrics")
            if getattr(self, "_engine_echoes_settings", False):
                self.apply_settings({"overlay": mapped})
            else:
                c.setdefault("settings", normalize({}))["overlay"] = mapped
        elif kind == "set_overlay":
            ov = c["overlay"]
            mapped = None
            if msg.get("mode") in ("lyrics", "icons", "off", "auto"):
                ov["mode"] = msg["mode"]
                c["lyrics"] = ov["mode"] in ("lyrics", "auto")
                mapped = {"lyrics": "lyrics", "icons": "icon", "off": "none", "auto": "auto"}[ov["mode"]]
                if not getattr(self, "_engine_echoes_settings", False):
                    c.setdefault("settings", normalize({}))["overlay"] = mapped
            if isinstance(msg.get("icon"), str) and len(msg["icon"]) <= 80:
                ov["icon"] = msg["icon"]
            if msg.get("count") is not None:
                ov["count"] = max(1, min(6, int(msg["count"])))
            if msg.get("distort") is not None:
                ov["distort"] = max(0.0, min(1.0, float(msg["distort"])))
            if msg.get("corner") in ICON_CORNER_EFFECTS:
                ov["corner"] = msg["corner"]
            if msg.get("color") in ICON_COLOR_MODES:
                ov["color"] = msg["color"]
            self.engine.send({"type": "overlay", **ov})
            if mapped is not None and getattr(self, "_engine_echoes_settings", False):
                self.apply_settings({"overlay": mapped})
        elif kind == "icon_test":
            # the "corner test" button: steer an icon into a corner so the corner effect can be seen
            if c["overlay"]["mode"] == "icons":
                self.engine.send({"type": "icon_test", "what": "corner"})
        elif kind == "set_calm":
            c["calm"] = bool(msg.get("enabled", True))
            self.engine.send({"type": "calm", "enabled": c["calm"]})
        elif kind == "set_offset":
            c["offset_ms"] = max(-2000.0, min(2000.0, float(msg.get("ms") or 0)))
            self.engine.send({"type": "offset", "ms": c["offset_ms"]})
        elif kind == "next_preset":
            self.engine.send({"type": "next_preset"})
            return
        elif kind == "set_source":
            self.set_source(str(msg.get("mode")))
        elif kind == "set_player":
            pick = msg.get("id")
            c["player_pick"] = str(pick) if pick else None
            if c["player_pick"] is None:
                self.player_id = None
            self._ma_changed("pick", None)
        elif kind == "set_quality":
            # per viewer, remembered by the browser; not one of the shared controls
            self.engine.set_viewer_quality(str(msg.get("mode") or ""), remote)
            return
        elif kind == "engine":
            mode = msg.get("kind")
            if mode in ("real", "fake"):
                self.engine.use(mode)
        elif kind == "settings":
            self.apply_settings(msg)
        else:
            return
        self.state_changed()


async def _safe_send(ws: web.WebSocketResponse, text: str) -> None:
    try:
        await ws.send_str(text)
    except (ConnectionError, RuntimeError):
        pass


def _track_label(track: dict[str, Any]) -> str:
    return f"{track.get('artist') or '?'} - {track.get('title') or '?'} ({track.get('duration') or '?'} s)"


# -- HTTP handlers ----------------------------------------------------------
def _origin_allowed(request: web.Request) -> bool:
    """No Origin is fine (a TV). A browser Origin must be this host."""
    origin = request.headers.get("Origin")
    if not origin:
        return True
    host = request.headers.get("Host") or ""
    try:
        netloc = urlparse(origin).netloc
    except ValueError:
        return False
    return bool(netloc) and netloc.lower() == host.lower()


async def _open_viewer(request: web.Request, kind: str) -> tuple[Any, Any]:
    """The room session for this socket, and a release coroutine (or None)."""
    if not _origin_allowed(request):
        raise web.HTTPForbidden()
    raw = request.query.get("room")
    room = canonical_room(raw) if raw else PREVIEW_ROOM
    if room is None:
        raise web.HTTPBadRequest(text="unknown room")
    hub = request.app.get("hub")
    if hub is None:
        return request.app["portal"], None
    viewer = f"{kind}-{id(request)}"
    session = await hub.acquire(room, viewer, None)

    async def release() -> None:
        await hub.release(room, viewer)

    return session, release


async def ws_control(request: web.Request) -> web.WebSocketResponse:
    portal, release = await _open_viewer(request, "control")
    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(request)
    portal.ws_clients.add(ws)
    try:
        await ws.send_str(json.dumps(portal.snapshot()))
        if portal.engine.sync:
            await ws.send_str(json.dumps({"type": "sync", **portal.engine.sync, "epoch": portal.engine.epoch}))
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            if data.get("type") == "ping":
                # answered inline, with the server clock read as late as possible
                await ws.send_str(json.dumps({"type": "pong", "t0": data.get("t0"), "ts": time.time()}))
                continue
            try:
                portal.handle_command(data, remote=request.remote)
            except (TypeError, ValueError, OverflowError) as err:
                log.info("bad command from browser: %s", type(err).__name__)
    finally:
        portal.ws_clients.discard(ws)
        if release is not None:
            await release()
    return ws


async def ws_video(request: web.Request) -> web.WebSocketResponse:
    portal, release = await _open_viewer(request, "video")
    try:
        return await _ws_video(request, portal)
    finally:
        if release is not None:
            await release()


async def _ws_video(request: web.Request, portal: Any) -> web.WebSocketResponse:
    ws = web.WebSocketResponse(heartbeat=20, compress=False)
    await ws.prepare(request)
    client: VideoClient = portal.engine.attach(remote=request.remote)
    handler = asyncio.current_task()

    def cut_loose() -> None:
        portal.engine.detach(client)
        log.warning("dropping a video viewer that cannot keep up (%s)", request.remote)
        if request.transport is not None:
            request.transport.abort()  # do not wait for a socket that is not being read
        if handler is not None:
            handler.cancel()

    client.on_drop = cut_loose
    portal.state_changed()

    async def reader() -> None:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            kind = data.get("type")
            if kind in ("quality", "set_quality"):
                portal.engine.set_viewer_quality(str(data.get("mode") or ""), request.remote)
            elif kind == "net":
                client.note_client(data)
                client.update_want(portal.engine._bitrates())
            elif kind == "hidden":
                portal.engine.set_viewer_hidden(client, bool(data.get("hidden")))

    async def watchdog() -> None:
        try:
            while not ws.closed and not client.dropped:
                await asyncio.sleep(1.0)
                if client.stalled():
                    client.cut()
                    return
        except asyncio.CancelledError:
            return

    read_task = asyncio.create_task(reader())
    watch_task = asyncio.create_task(watchdog())
    try:
        while not ws.closed:
            get = asyncio.create_task(client.queue.get())
            done, _ = await asyncio.wait({get, read_task}, return_when=asyncio.FIRST_COMPLETED)
            if get not in done:
                get.cancel()
                break
            item = get.result()
            if item is None:
                await ws.close(code=4000, message=b"too slow")
                break
            if isinstance(item, str):
                await ws.send_str(item)
            else:
                await ws.send_bytes(item)
                buffered = request.transport.get_write_buffer_size() if request.transport is not None else 0
                client.note_socket(buffered, len(item))
                client.sent += 1
    except (ConnectionError, RuntimeError, asyncio.CancelledError):
        pass
    finally:
        read_task.cancel()
        watch_task.cancel()
        portal.engine.detach(client)
        portal.state_changed()
    return ws


async def index(request: web.Request) -> web.FileResponse:
    return web.FileResponse(WEB / "index.html", headers={"Cache-Control": "no-cache"})


async def api_state(request: web.Request) -> web.Response:
    hub = request.app.get("hub")
    if hub is not None:
        return web.json_response(hub.api_state())
    return web.json_response(request.app["portal"].snapshot())


async def api_tv_rung(request: web.Request) -> web.Response:
    """Pin a room to a ladder rung, or clear the pin. Memory only; same-origin as the rest."""
    if not _origin_allowed(request):
        raise web.HTTPForbidden()
    hub = request.app.get("hub")
    if hub is None or not hasattr(hub, "set_rung_pin"):
        return web.json_response({"ok": False, "error": "unavailable"}, status=503)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "expected json"}, status=400)
    if not isinstance(body, dict) or "room" not in body or "rung" not in body:
        return web.json_response({"ok": False, "error": "expected room and rung"}, status=400)
    rung = body.get("rung")
    if rung is not None and not isinstance(rung, str):
        return web.json_response({"ok": False, "error": "expected room and rung"}, status=400)
    result = hub.set_rung_pin(body.get("room"), rung, force=body.get("force") is True)
    if result.get("ok"):
        try:
            hub._policy_tick()
        except Exception:
            log.exception("rung pin")
    return web.json_response(result, status=200 if result.get("ok") else 400)


@web.middleware
async def no_cache(request: web.Request, handler):
    response = await handler(request)
    if request.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


def make_app(cfg: dict[str, Any], engine_mode: str) -> web.Application:
    from .hub import Hub

    app = web.Application(middlewares=[no_cache])
    hub = Hub(cfg, engine_mode)
    app["hub"] = hub
    app["portal"] = hub.preview
    app.on_startup.append(hub.start)
    app.on_shutdown.append(hub.shutting_down)
    app.on_cleanup.append(hub.stop)
    app.router.add_get("/", index)
    app.router.add_get("/ws", ws_control)
    app.router.add_get("/video", ws_video)
    app.router.add_get("/api/state", api_state)
    app.router.add_post("/api/tv/rung", api_tv_rung)
    app.router.add_static("/static/", WEB, show_index=False)
    try:
        from .tv_stream import add_routes
    except ImportError:
        add_routes = None
    if add_routes is not None:
        add_routes(app, provider_key="hub")
    from .agent_api import add_routes as add_agent_routes
    add_agent_routes(app, ROOT)
    return app


def main() -> None:
    ap = argparse.ArgumentParser(prog="tv-lyric-visualizer", description="Visualizer hub: web preview, TV streams, Home Assistant bridge")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--engine", choices=("real", "fake"), default="real",
                    help="real = vizengine.render (falls back to the fake test-pattern engine if it cannot start)")
    ap.add_argument("--config", type=Path, default=None, help="path to a JSON config (default config/local.json)")
    ap.add_argument("--width", type=int)
    ap.add_argument("--height", type=int)
    ap.add_argument("--fps", type=int)
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname).1s %(name)s: %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    cfg = load_config(args.config)
    cfg["port"] = args.port
    for name in ("width", "height", "fps"):
        if getattr(args, name):
            cfg[name] = getattr(args, name)
    app = make_app(cfg, args.engine)
    web.run_app(app, host=args.host, port=args.port, print=lambda *a: log.info("portal on http://%s:%d", args.host, args.port),
                handle_signals=True, shutdown_timeout=2.0)


if __name__ == "__main__":
    main()
