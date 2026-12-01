"""A silent Sendspin player: real audio for the visuals, straight from Music Assistant.

Music Assistant (2.10+) is a Sendspin server (``ws://<ma-host>:8927/sendspin``).  This module
registers there as a player called "Visualizer Preview" through the ``aiosendspin`` client that MA
itself uses (same version, 11.0).  Like any other speaker it is sent the decoded audio of whatever
its queue, or the group it has been added to, is playing.  Unlike a speaker it has no audio device:
the samples are only forwarded to the render engine as ``pcm`` control messages.  Nothing is ever
played, and nothing is sent to a browser.

What the protocol gives us (checked against MA 2.10.14):

* ``client/hello`` with the single role ``player@v1`` and one supported format, PCM 44.1 kHz /
  16 bit / stereo, so MA decodes and resamples for us.
* The client offers *unpaired (guest) access*.  MA approves a guest that only wants playback by
  itself, so no pairing step and no MA setting is needed.  The link is still encrypted (Noise).
* Binary audio chunks, each stamped with the server-clock microsecond at which its first sample
  must sound.  Chunks arrive ahead of time, as far as ``buffer_capacity`` allows (12 s here),
  never faster than that; this lead is what lets the engine render ahead.
* ``stream/start``, ``stream/clear`` (a seek: drop what is buffered) and ``stream/end`` (pause,
  stop).  A queue that moves on to the next track keeps the same stream running.
* NTP-style time sync (done by aiosendspin) turns a server timestamp into local time.

Song time.  A chunk says when it sounds, not where in the song it is.  The portal already knows
the wall time at which the song was at zero (its transport anchor, from Music Assistant's queue
position), so the song time of a chunk is ``wall(chunk) - anchor``, exactly as in ``audio_tap``.
After a stream starts (new track, seek, resume) audio waits for the first position report that
Music Assistant makes after that start: the report made at the moment of the command is early by
the time the stream took to start.
Measured on MA 2.10.14: with that rule the first chunk of a freshly started track lands at song
time 0.04 s, of a seek to 60 s at 60.04 s, of a resume within 0.03 s of the resume point.  The
Sendspin ``metadata`` role also reports progress, but its first report after a start, seek or
resume is extrapolated from the moment of the command and runs 90 to 140 ms ahead of the audio,
and it is not corrected afterwards; it is not used.

The anchor is locked per stretch of audio so that small corrections of the transport do not tear
the waveform; it is re-taken when the transport moves by more than 25 ms.  Audio that lies beyond
the end of the current track (the next track arrives up to 12 s before it starts) waits here
until the portal's transport has moved on to that track.

``required_lead_time_ms`` is reported as 0: there is no output device to warm up.  With the
library default of 250 ms MA withholds the first quarter second of every stream.

The player exists in Music Assistant only while this object is connected; on shutdown it says
goodbye and MA removes it.  MA 2.10 shows it as a "universal player" (id ``up...``) wrapped around
the Sendspin client; ``find_ma_player`` picks that out of MA's player list.  The identity (a key
pair, so the ids are stable) and the pairing store live in ``config/sendspin/`` and are not in
version control.
"""

from __future__ import annotations

import asyncio
import base64
import fcntl
import logging
import os
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import aiohttp

log = logging.getLogger("portal.sendspin")

NAME = "Visualizer Preview"
USER_AGENT = "tv-visualizer/0.1"
SENDSPIN_PORT = 8927
RATE = 44100
CHANNELS = 2
BIT_DEPTH = 16
FRAME_BYTES = CHANNELS * BIT_DEPTH // 8
BUFFER_SECONDS = 12.0          # how far ahead of "now" MA may send audio
BATCH_FRAMES = 4410            # ~100 ms of audio per control message
HOLD_PAST_SECONDS = 6.0        # audio that could not be placed is dropped once it is this far in the past
MAX_PENDING_SECONDS = 60.0
RELOCK_SECONDS = 0.025         # transport moved by more than this: place later audio by the new anchor
RELOCK_PATIENCE = 1.5          # ... once it has stayed there this long (at once just after a stream starts)
SETTLE_SECONDS = 3.0           # after a start or seek MA's position takes a moment to become exact


def visualizer_setup(buffer_bytes: int) -> tuple[Any, Any]:
    """The ``visualizer@v1`` hello for a client that wants the beat grid and nothing else.

    MA 2.10.14 answers this role. Asking for loudness or spectrum as well makes it send
    those too; the hub only needs beats, in song time, via ``on_beats``.
    """
    from aiosendspin.models.visualizer import ClientHelloVisualizerSupport, VisualizerStatePayload

    return (
        ClientHelloVisualizerSupport(buffer_capacity=buffer_bytes),
        VisualizerStatePayload(types=["beat"], rate_max=1),
    )


def sendspin_url(ma_url: str, override: str | None = None) -> str:
    """The Sendspin endpoint of the Music Assistant server at ``ma_url``."""
    if override:
        return override
    host = urlparse(ma_url if "//" in ma_url else "//" + ma_url).hostname or "localhost"
    return f"ws://{host}:{SENDSPIN_PORT}/sendspin"


def find_ma_player(players: dict[str, dict[str, Any]], client_id: str | None) -> str | None:
    """The id of the Music Assistant player that is our Sendspin client, or None."""
    if not client_id:
        return None
    if client_id in players:
        return client_id
    for pid, player in players.items():
        outputs = [o.get("output_protocol_id") for o in player.get("output_protocols") or []]
        if outputs == [client_id]:
            return pid
    return None


def load_identity(state_dir: Path, create: bool = False) -> Any:
    """This player's key pair (``aiosendspin`` Identity). Its public half is the Sendspin client id."""
    from aiosendspin.noise.keys import Identity, b64url_decode

    key_path = Path(state_dir) / "identity.key"
    try:
        return Identity.from_private_bytes(b64url_decode(key_path.read_text().strip()))
    except FileNotFoundError:
        if not create:
            raise
    Path(state_dir).mkdir(parents=True, exist_ok=True)
    identity = Identity.generate()
    fd = os.open(key_path, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(identity.private_b64u)
    return identity


class SendspinPlayer:
    """Registers a silent player with Music Assistant and forwards its audio to the engine.

    ``get_anchor()`` returns ``(track_id, wall_time_of_song_zero, playing, sampled_at, duration)``
    for the track the portal's transport is on, or None when this player's audio is not wanted.
    ``sampled_at`` is the local time of the Music Assistant position report the anchor rests on.
    ``send(msg)`` receives ``{"type": "pcm", "t", "rate", "channels", "format", "b64", "track_id"}``.
    ``on_change()`` is called when the connection or the stream changes state.
    ``stream_edge`` is then ``start``, ``end``, ``clear`` or ``group``, at ``stream_edge_at``.
    The hub passes that to :meth:`portal.transport.Transport.note_stream`.

    ``paused`` is true when the group is halted: playback state ``paused``, or ``stopped``
    while no player stream is active. MA 2.10.14 reports a pause as ``stopped``, never
    ``paused``. A seek ends the stream too, but the group stays ``playing``, so ``paused``
    stays false across it.

    ``on_beats(track_id, beats, downbeats)`` receives song-time seconds, the same meaning
    as :meth:`portal.audio_tap.AudioTap`'s callback. MA 2.10.14 does send ``visualizer@v1``
    beats (and loudness, spectrum, peak and f_peak when asked). This player asks for beats
    only. Downbeats were not marked in the lab run. ``visualizer=False`` leaves the role off.
    """

    def __init__(self, url: str, state_dir: Path, get_anchor: Callable[[], tuple | None],
                 send: Callable[[dict[str, Any]], Any], on_change: Callable[[], None] | None = None,
                 name: str = NAME, buffer_seconds: float = BUFFER_SECONDS, exact_start: bool = False,
                 claim: bool = False, on_beats: Callable[[str, list[float], list[float]], None] | None = None,
                 visualizer: bool = True) -> None:
        self.url = url
        self.state_dir = Path(state_dir)
        self.get_anchor = get_anchor
        self.send = send
        self.on_change = on_change
        self.on_beats = on_beats
        self.visualizer = visualizer
        self.name = name
        self.buffer_seconds = buffer_seconds
        # MA's first position report after a stream starts is taken as the stream is set up and is
        # 20 to 40 ms early; the next one (a second later) is exact. Live, audio is placed by the
        # first and moved when the second arrives. With exact_start it waits for the second.
        self.exact_start = exact_start
        # Only one process can be the player. A capture (claim=True) asks the portal for it by
        # leaving a "claim" file with its pid; the portal lets go until that process is gone.
        self.claim = claim
        self.status = "idle"            # idle | connecting | connected | streaming | error | unavailable
        self.detail: str | None = None
        self.client_id: str | None = None   # Sendspin client id (the public half of our key)
        self.stream_active = False
        self.group_state: str | None = None
        self.stream_edge: str | None = None
        self.stream_edge_at = 0.0
        self.chunks = 0
        self.frames_sent = 0
        self.last_chunk_wall = 0.0
        self.last_sent_wall = 0.0
        self.lead: float | None = None      # seconds between arrival of the newest audio and its play time
        self.stream_first_us: int | None = None  # server time of the first audio after stream start or clear
        self.first_song_time: float | None = None  # measurement: song time that first audio was placed at
        self.relocks = 0
        self.volume = 100
        self.muted = False
        self._client: Any = None
        self._session: aiohttp.ClientSession | None = None
        self._pending: deque[tuple[int, bytes]] = deque()   # (server time of first frame, s16 stereo bytes)
        self._pending_frames = 0
        self._anchor: float | None = None   # wall time of song zero that audio is being placed by
        self._anchor_track: str | None = None
        self._anchor_bad_since: float | None = None
        self._stream_started_wall = 0.0
        self._run_next_us: int | None = None  # server time the next contiguous frame is expected at
        self._run_sample = 0                # song-time sample index of that frame
        self._batch: list[bytes] = []
        self._batch_frames = 0
        self._batch_sample = 0
        self._batch_track: str | None = None
        # Audio already forwarded that has not sounded yet, kept so that it can be placed again
        # when the anchor it was placed by turns out to be wrong (see _lock).
        self._sent: deque[tuple[int, bytes]] = deque()
        self._sent_frames = 0
        self._replace = False
        self.replaced = 0                   # measurement: seconds of audio placed a second time
        self._closed = asyncio.Event()
        self._stop = False
        self._warned_format = False
        self._lock_file: Any = None
        self._beats: list[tuple[int, bool]] = []  # server time of a beat, and whether it is a downbeat

    # -- public ---------------------------------------------------------------
    @property
    def connected(self) -> bool:
        return self._client is not None and self._client.connected

    @property
    def synced(self) -> bool:
        return bool(self._client is not None and self._client.is_time_synchronized())

    @property
    def live(self) -> bool:
        """Audio is arriving and is being placed on the song (or held for the track about to start)."""
        now = time.time()
        return now - self.last_chunk_wall < 2.0 and (now - self.last_sent_wall < 2.0 or self._anchor is not None)

    def describe(self) -> dict[str, Any]:
        return {
            "status": self.status, "detail": self.detail, "live": self.live, "rate": RATE,
            "name": self.name, "chunks": self.chunks, "synced": self.synced,
            "lead": round(self.lead, 2) if self.lead is not None else None,
            "seconds_sent": round(self.frames_sent / RATE, 1), "relocks": self.relocks,
            "first_song_time": self.first_song_time, "replaced": self.replaced,
        }

    def wall(self, server_us: int) -> float:
        """Local unix time at which server time ``server_us`` happens."""
        c = self._client
        return time.time() + (c.compute_play_time(server_us) - c.now_us()) / 1e6

    @property
    def paused(self) -> bool:
        """The group is halted, so audio is not running.

        True for playback state ``paused``, and for ``stopped`` while the player
        stream is down. A seek ends the stream for a moment but leaves the group
        ``playing``, and this stays false.
        """
        if self.group_state == "paused":
            return True
        return self.group_state == "stopped" and not self.stream_active

    def poke(self) -> None:
        """The portal's transport changed: try again to place audio that is waiting."""
        self._pump()

    async def run(self) -> None:
        """Stay registered with the server until cancelled."""
        backoff = 1.0
        try:
            while not self._stop:
                if self.claim:
                    self._write_claim()
                elif self._claimed_by_other():
                    self._release_lock()
                    self._set_status("unavailable", "lent to a capture (scripts/capture_song.py) on this machine")
                    await asyncio.sleep(1.0)
                    continue
                if not self._own_the_player():
                    # Two clients with one identity would throw each other off the server.
                    self._set_status("unavailable", f"another process on this machine is the {self.name} player")
                    await asyncio.sleep(1.0 if self.claim else 5.0)
                    continue
                try:
                    await self._session_once()
                    backoff = 1.0
                except asyncio.CancelledError:
                    raise
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
                    self._set_status("unavailable", f"{type(err).__name__}")
                except RuntimeError as err:
                    self._set_status("error", str(err)[:120])
                except Exception:
                    log.exception("sendspin player failed")
                    self._set_status("error", "internal error")
                finally:
                    self.stream_active = False
                    self._reset_stream()
                if self._stop:
                    break
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 20.0)
        finally:
            await self.close()

    async def close(self) -> None:
        """Say goodbye so the player disappears from Music Assistant."""
        self._stop = True
        await self._teardown()
        self._closed.set()
        self._release_lock()
        if self.claim:
            try:
                (self.state_dir / "claim").unlink()
            except OSError:
                pass

    def _release_lock(self) -> None:
        lock, self._lock_file = self._lock_file, None
        if lock is not None:
            lock.close()

    def _write_claim(self) -> None:
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            (self.state_dir / "claim").write_text(str(os.getpid()))
        except OSError:
            pass

    def _claimed_by_other(self) -> bool:
        """True while a live process other than this one has asked for the player."""
        path = self.state_dir / "claim"
        try:
            pid = int(path.read_text().strip())
        except (OSError, ValueError):
            return False
        if pid == os.getpid():
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            try:
                path.unlink()       # left behind by a capture that died
            except OSError:
                pass
            return False
        except PermissionError:
            pass
        return True

    def _own_the_player(self) -> bool:
        """One process at a time may be the player: an exclusive lock on a file next to the key."""
        if self._lock_file is not None:
            return True
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            handle = open(self.state_dir / "lock", "w")
        except OSError:
            return True     # cannot lock here (read-only directory): carry on without the guard
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self._lock_file = handle
        return True

    # -- connection -----------------------------------------------------------
    async def _make_client(self) -> Any:
        from aiosendspin.noise.trust_store import FileClientPairingStore

        identity = load_identity(self.state_dir, create=True)
        store = await FileClientPairingStore.open(self.state_dir / "pairing_store.json")
        session = aiohttp.ClientSession(headers={"User-Agent": USER_AGENT})
        try:
            client = await self._build_client(identity, store, session)
        except BaseException:
            await session.close()       # a failed attempt must not leave its session open
            raise
        self._session = session
        return client

    async def _build_client(self, identity: Any, store: Any, session: aiohttp.ClientSession) -> Any:
        from aiosendspin.client import SendspinClient
        from aiosendspin.models.core import DeviceInfo
        from aiosendspin.models.player import ClientHelloPlayerSupport, SupportedAudioFormat
        from aiosendspin.models.types import AudioCodec, PlayerCommand, Roles

        roles = [Roles.PLAYER]
        viz_support = viz_state = None
        if self.visualizer:
            roles.append(Roles.VISUALIZER)
            viz_support, viz_state = visualizer_setup(int(self.buffer_seconds * RATE * FRAME_BYTES))
        client = SendspinClient(
            identity, self.name, roles, pairing_store=store,
            device_info=DeviceInfo(product_name="tv-visualizer preview (silent)", software_version="0.1"),
            player_support=ClientHelloPlayerSupport(
                supported_formats=[SupportedAudioFormat(AudioCodec.PCM, CHANNELS, RATE, BIT_DEPTH)],
                buffer_capacity=int(self.buffer_seconds * RATE * FRAME_BYTES)),
            visualizer_support=viz_support, visualizer_state=viz_state,
            session=session, initial_volume=self.volume, initial_muted=self.muted,
            # No audio device to warm up. With the default 250 ms lead MA withholds the first
            # quarter second of every stream from this client.
            required_lead_time_ms=0.0, min_buffer_ms=0.0,
            state_supported_commands=[PlayerCommand.VOLUME, PlayerCommand.MUTE],
        )
        # guest access: MA lets a playback-only client in without a pairing step
        await client.set_unpaired_access(enabled=True)
        self.client_id = identity.peer_id
        client.add_audio_chunk_listener(self._on_chunk)
        client.add_stream_start_listener(self._on_stream_start)
        client.add_stream_end_listener(self._on_stream_end)
        client.add_stream_clear_listener(self._on_stream_clear)
        client.add_group_update_listener(self._on_group)
        if self.visualizer:
            client.add_visualizer_listener(self._on_visualizer)
        client.add_server_command_listener(self._on_command)
        client.add_disconnect_listener(self._closed.set)
        return client

    async def _teardown(self) -> None:
        client, self._client = self._client, None
        session, self._session = self._session, None
        if client is not None:
            try:
                await asyncio.wait_for(client.disconnect(), 3)
            except Exception:  # the link is already gone, or we are shutting down
                pass
        if session is not None:
            await session.close()

    async def _session_once(self) -> None:
        self._set_status("connecting", None)
        self._closed.clear()
        self._client = await self._make_client()
        try:
            await asyncio.wait_for(self._client.connect(self.url), 15)
            log.info("sendspin: registered as %r", self.name)
            self._set_status("connected", None)
            while not self._closed.is_set():
                try:
                    await asyncio.wait_for(self._closed.wait(), 0.25)
                except asyncio.TimeoutError:
                    self._tick()
                    if not self.claim and self._claimed_by_other():
                        break       # hand the player to the capture; run() releases the lock
        finally:
            await self._teardown()
            if not self._stop:
                self._set_status("unavailable", "connection to Music Assistant closed")

    # -- protocol callbacks ---------------------------------------------------
    def _on_group(self, payload: Any) -> None:
        state = getattr(getattr(payload, "playback_state", None), "value", None)
        if state is not None and state != self.group_state:
            self.group_state = state
            self._edge("group")

    def _on_visualizer(self, frames: list[Any]) -> None:
        """Beat frames from ``visualizer@v1``. Other frame kinds are not requested."""
        added = False
        for frame in frames:
            if getattr(frame, "is_downbeat", None) is None:
                continue
            if any(getattr(frame, name, None) is not None
                   for name in ("loudness", "spectrum", "peak_strength", "f_peak_freq", "f_peak_amp")):
                continue
            stamp = int(frame.timestamp_us)
            if any(abs(stamp - old) < 1000 for old, _ in self._beats[-64:]):
                continue
            self._beats.append((stamp, bool(frame.is_downbeat)))
            added = True
        if added:
            self._emit_beats()

    def _emit_beats(self) -> None:
        """Song time of each stored beat: the wall clock of its stamp, minus the anchor."""
        if not self.on_beats or self._anchor is None or not self._beats or not self.synced:
            return
        if not self._anchor_track:
            return
        try:
            beats = [round(self.wall(stamp) - self._anchor, 3) for stamp, _ in self._beats]
            downs = [round(self.wall(stamp) - self._anchor, 3) for stamp, down in self._beats if down]
        except Exception:
            return
        beats = sorted(beat for beat in beats if beat >= -0.05)
        downs = sorted(beat for beat in downs if beat >= -0.05)
        self.on_beats(self._anchor_track, beats, downs)

    def _on_command(self, payload: Any) -> None:
        """Volume and mute are accepted and reported back; there is no output to apply them to."""
        cmd = getattr(payload, "player", None)
        if cmd is None:
            return
        if cmd.volume is not None:
            self.volume = max(0, min(100, int(cmd.volume)))
        if cmd.mute is not None:
            self.muted = bool(cmd.mute)
        client = self._client
        if client is not None and client.connected:
            asyncio.ensure_future(self._report_state(client))

    async def _report_state(self, client: Any) -> None:
        try:
            await client.send_player_state(available=True, volume=self.volume, muted=self.muted)
        except Exception:  # a state report is not worth a reconnect
            pass

    def _on_stream_start(self, _message: Any) -> None:
        self.stream_active = True
        self._reset_stream()
        self._edge("start")

    def _on_stream_end(self, roles: list[str] | None) -> None:
        if roles is None or any(str(r).startswith("player") for r in roles):
            self.stream_active = False
            self._reset_stream()
            self._set_status("connected", None)
            self._edge("end")

    def _on_stream_clear(self, roles: list[str] | None) -> None:
        if roles is None or any(str(r).startswith("player") for r in roles):
            self._reset_stream()   # a seek: what was buffered will never sound
            self._edge("clear")

    def _edge(self, edge: str) -> None:
        self.stream_edge = edge
        self.stream_edge_at = time.time()
        self._changed()

    def _on_chunk(self, ts_us: int, data: bytes, fmt: Any, _send_ahead: int) -> None:
        pcm = fmt.pcm_format
        if (pcm.sample_rate, pcm.channels, pcm.bit_depth) != (RATE, CHANNELS, BIT_DEPTH) or fmt.codec.value != "pcm":
            if not self._warned_format:
                self._warned_format = True
                self._set_status("error", "server sent an audio format that was not offered")
            return
        now = time.time()
        self.chunks += 1
        self.last_chunk_wall = now
        if self.stream_first_us is None:
            self.stream_first_us = ts_us
            self._stream_started_wall = now
        if self.synced:
            self.lead = self.wall(ts_us) - now
        self._pending.append((ts_us, data))
        self._pending_frames += len(data) // FRAME_BYTES
        while self._pending_frames > MAX_PENDING_SECONDS * RATE and self._pending:
            _, old = self._pending.popleft()
            self._pending_frames -= len(old) // FRAME_BYTES
        if self.status != "streaming":
            self.stream_active = True
            self._set_status("streaming", None)
        self._pump()

    # -- placing audio on the song timeline -----------------------------------
    def _lock(self, info: tuple, play_wall: float, now: float) -> bool:
        """Decide which anchor the audio at ``play_wall`` is placed by. False: it has to wait."""
        track_id, anchor, playing, sampled_at, _duration = info
        if not playing:
            return False
        if sampled_at < self._stream_started_wall + (0.5 if self.exact_start else -0.02):
            # The position was reported before this stream started (a new track, a seek, a
            # resume). It describes what was playing before; the next report is the exact one.
            return False
        if self._anchor is not None and self._anchor_track == track_id:
            drift = abs(anchor - self._anchor)
            settling = now - self._stream_started_wall < SETTLE_SECONDS
            if drift > 1.0:
                self._anchor = None     # a seek: what was forwarded belongs to the old position
                self._forget_sent()
            elif drift > RELOCK_SECONDS and settling:
                # MA's position settling after a start. Its first report can be half a second out,
                # and by then the stream's opening burst (up to 12 s of audio) has been forwarded
                # by it: place that audio again, or the start of the song stays out by that much.
                self._anchor = None
                self._replace = True
            elif drift > RELOCK_SECONDS:
                self._anchor_bad_since = self._anchor_bad_since or now
                if now - self._anchor_bad_since > RELOCK_PATIENCE:
                    self._anchor = None
                    self._replace = True
            else:
                self._anchor_bad_since = None
        if self._anchor is None or self._anchor_track != track_id:
            if self._anchor is not None or self._anchor_track is not None:
                self.relocks += 1
            if self._anchor_track != track_id:
                self._forget_sent()     # another track: nothing forwarded so far is its audio
            self._flush()
            self._anchor = anchor
            self._anchor_track = track_id
            self._anchor_bad_since = None
            self._run_next_us = None
            self._emit_beats()
        return True

    def _pump(self) -> None:
        """Forward the audio that can be placed, in order."""
        if not self._pending or not self.synced:
            return
        info = self.get_anchor()
        now = time.time()
        while self._pending:
            ts, data = self._pending[0]
            play_wall = self.wall(ts)
            if info is not None and self._lock(info, play_wall, now):
                if self._replace:
                    # the anchor was just corrected: what was forwarded by the old one and has
                    # not sounded yet goes back to the head of the line (the engine overwrites)
                    self._replace = False
                    again = [(ts2, d2) for ts2, d2 in self._sent if self.wall(ts2) > now - 0.5]
                    self._forget_sent()
                    if again:
                        frames = sum(len(d2) // FRAME_BYTES for _, d2 in again)
                        self._pending.extendleft(reversed(again))
                        self._pending_frames += frames
                        self.replaced = round(self.replaced + frames / RATE, 2)
                        continue
                t = play_wall - self._anchor
                duration = info[4]
                if not (duration and t > float(duration) + 0.25):
                    self._pending.popleft()
                    self._pending_frames -= len(data) // FRAME_BYTES
                    self._emit(info[0], ts, t, data)
                    continue
                # past the end of this track: it is the start of the next one, which the
                # transport is not on yet
            if play_wall >= now - HOLD_PAST_SECONDS:
                break
            self._pending.popleft()     # nobody wanted it and its moment has passed
            self._pending_frames -= len(data) // FRAME_BYTES
        # a part-filled batch waits for more audio; _tick sends it within a quarter second

    def _emit(self, track_id: str | None, ts: int, t: float, data: bytes) -> None:
        frames = len(data) // FRAME_BYTES
        if frames == 0:
            return
        if self._run_next_us is None or abs(ts - self._run_next_us) > 2000 or track_id != self._batch_track:
            # start of a stream, a gap, or a new anchor: place this run on the sample grid.
            # Within a run the samples are laid end to end, so the clock estimate cannot tear it.
            self._flush()
            self._run_sample = int(round(t * RATE))
            if self.first_song_time is None:
                self.first_song_time = round(t, 4)
        if not self._batch:
            self._batch_sample = self._run_sample
            self._batch_track = track_id
        self._batch.append(data[: frames * FRAME_BYTES])
        self._batch_frames += frames
        self._run_sample += frames
        self._run_next_us = ts + frames * 1_000_000 // RATE
        self._sent.append((ts, data))
        self._sent_frames += frames
        while self._sent_frames > (self.buffer_seconds + 3.0) * RATE and self._sent:
            _, old = self._sent.popleft()
            self._sent_frames -= len(old) // FRAME_BYTES
        if self._batch_frames >= BATCH_FRAMES:
            self._flush()

    def _flush(self) -> None:
        if not self._batch:
            return
        pcm = b"".join(self._batch)
        frames, sample = self._batch_frames, self._batch_sample
        self._batch = []
        self._batch_frames = 0
        if sample < 0:                      # before the start of the song: trim to zero
            cut = min(frames, -sample)
            pcm, frames, sample = pcm[cut * FRAME_BYTES:], frames - cut, sample + cut
            if frames <= 0:
                return
        msg = {"type": "pcm", "t": round(sample / RATE, 6), "rate": RATE, "channels": CHANNELS, "format": "s16",
               "b64": base64.b64encode(pcm).decode("ascii")}
        if self._batch_track is not None:
            msg["track_id"] = self._batch_track
        self.frames_sent += frames
        self.last_sent_wall = time.time()
        self.send(msg)

    def _forget_sent(self) -> None:
        self._sent.clear()
        self._sent_frames = 0

    def _reset_stream(self) -> None:
        self._flush()
        self._forget_sent()
        self._replace = False
        self._pending.clear()
        self._pending_frames = 0
        self._anchor = None
        self._anchor_track = None
        self._anchor_bad_since = None
        self._run_next_us = None
        self.lead = None
        self.stream_first_us = None
        self.first_song_time = None
        self._beats.clear()

    def _tick(self) -> None:
        self._pump()
        if self._batch:
            self._flush()
        if self.status == "streaming" and time.time() - self.last_chunk_wall > 3.0:
            self._set_status("connected", None)

    def _changed(self) -> None:
        if self.on_change:
            try:
                self.on_change()
            except Exception:  # an owner bug must not take the connection down
                log.exception("sendspin change handler failed")

    def _set_status(self, status: str, detail: str | None) -> None:
        if (status, detail) != (self.status, self.detail):
            self.status, self.detail = status, detail
            log.info("sendspin player: %s%s", status, f" ({detail})" if detail else "")
            self._changed()
