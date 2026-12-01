"""Live audio for the visuals, from Music Assistant's MilkDrop Visualizer plugin relay.

The relay (music_assistant/providers/milkdrop_visualizer in MA 2.10.14) is a
WebSocket at ``/milkdrop_visualizer?player=<id>`` on MA's web port:

* first message from us: ``{"type": "auth", "token": ...}``; reply ``{"type": "auth_ok"}``
  (a failed auth closes with code 4001);
* binary ``[22][ts int64 BE µs][1024 x uint8]``: mono waveform window, 0x80 = zero,
  ``ts`` = the instant the END of the window is audible, on the relay's clock;
* binary ``[17][ts int64 BE µs][flags]``: beat, bit0 = downbeat;
* text ``stream/start``, ``stream/clear`` (new track or seek), ``stream/end``, ``color``;
* ``{"type": "client/time", "payload": {"client_transmitted": x}}`` is answered with
  ``server/time`` carrying ``server_received`` on the relay clock (monotonic, so it
  has no relation to wall time until measured).

Frames are released about 5 s before they are audible, which is what lets the
engine render ahead.  The relay is read-only: it reads PCM that MA has already
decoded and changes nothing about playback.

The plugin is experimental and must be enabled in MA by the owner.  When the
route is missing (HTTP 404) this module reports ``plugin_missing`` and keeps
checking; it never tries to enable anything.

Frames carry no sample rate and no song position.  The rate comes from the
spacing of consecutive timestamps; the song position comes from the portal's
transport (wall time of song zero), which both sides derive from the same MA
queue position.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import statistics
import struct
import time
from typing import Any, Callable

import aiohttp

log = logging.getLogger("portal.tap")

ROUTE = "/milkdrop_visualizer"
WAVE_TAG = 22
BEAT_TAG = 17
WAVE_SAMPLES = 1024
KNOWN_RATES = (8000, 11025, 16000, 22050, 32000, 44100, 48000, 88200, 96000, 176400, 192000)
BATCH_FRAMES = 4  # ~93 ms of audio per control message at 44.1 kHz


def parse_frame(data: bytes) -> tuple[str, int, bytes] | None:
    """Decode one binary relay frame into (kind, timestamp_us, payload)."""
    if len(data) < 9:
        return None
    tag, ts = struct.unpack_from(">Bq", data, 0)
    if tag == WAVE_TAG and len(data) >= 9 + 1:
        return "wave", ts, data[9:]
    if tag == BEAT_TAG and len(data) >= 10:
        return "beat", ts, data[9:10]
    return None


def snap_rate(delta_us: float) -> int | None:
    """Sample rate implied by the spacing between consecutive 1024-sample windows."""
    if delta_us <= 0:
        return None
    raw = WAVE_SAMPLES * 1_000_000 / delta_us
    best = min(KNOWN_RATES, key=lambda r: abs(r - raw))
    return best if abs(best - raw) / best < 0.03 else None


class AudioTap:
    """Follows one player's audio and hands timestamped PCM to the engine.

    ``get_anchor()`` returns ``(track_id, wall_time_of_song_zero, playing, position_now)`` or None.
    ``send(msg)`` receives ready ``{"type": "pcm", ...}`` control messages.
    """

    def __init__(self, url: str, token: str | None, get_anchor: Callable[[], tuple | None],
                 send: Callable[[dict[str, Any]], None],
                 on_status: Callable[[], None] | None = None,
                 on_beats: Callable[[str, list[float], list[float]], None] | None = None,
                 on_palette: Callable[[list[str] | None], None] | None = None) -> None:
        self.url = url.rstrip("/")
        self.token = token
        self.get_anchor = get_anchor
        self.send = send
        self.on_status = on_status
        self.on_beats = on_beats
        self.on_palette = on_palette
        self.player_id: str | None = None
        self.status = "no_token" if not token else "idle"
        self.detail: str | None = None
        self.rate: int | None = None
        self.frames = 0
        self.last_frame_wall = 0.0
        self.lead: float | None = None  # how far ahead of audible the newest frame is
        self._clock_offset_us: float | None = None  # relay clock - local wall clock
        self._clock_rtt: float | None = None
        self._anchor: float | None = None  # local wall time of song zero, locked per stream
        self._anchor_track: str | None = None
        self._anchor_bad_since: float | None = None
        self._prev_ts: int | None = None
        self._deltas: list[int] = []
        self._held: list[tuple[int, bytes]] = []
        self._batch: list[tuple[int, bytes]] = []
        self._beats: list[tuple[float, bool]] = []
        self._beats_dirty = False
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None

    # -- public -------------------------------------------------------------
    @property
    def live(self) -> bool:
        return self.status == "streaming" and time.time() - self.last_frame_wall < 2.0

    def set_player(self, player_id: str | None) -> None:
        if player_id != self.player_id:
            self.player_id = player_id
            self._wake.set()

    def describe(self) -> dict[str, Any]:
        return {
            "status": self.status, "detail": self.detail, "live": self.live, "rate": self.rate,
            "lead": round(self.lead, 2) if self.lead is not None else None, "frames": self.frames,
        }

    async def run(self) -> None:
        if not self.token:
            return
        async with aiohttp.ClientSession() as session:
            while True:
                player = self.player_id
                self._wake.clear()
                if not player:
                    self._set_status("idle", None)
                    await self._wake.wait()
                    continue
                retry = 5.0
                try:
                    retry = await self._session(session, player)
                except asyncio.CancelledError:
                    raise
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
                    self._set_status("error", f"{type(err).__name__}")
                except Exception:
                    log.exception("audio tap failed")
                    self._set_status("error", "internal error")
                try:
                    await asyncio.wait_for(self._wake.wait(), retry)
                except asyncio.TimeoutError:
                    pass

    # -- session ------------------------------------------------------------
    async def _session(self, session: aiohttp.ClientSession, player: str) -> float:
        try:
            ws = await session.ws_connect(self.url + ROUTE, params={"player": player}, heartbeat=25,
                                          max_msg_size=4 * 1024 * 1024)
        except aiohttp.WSServerHandshakeError as err:
            if err.status == 404:
                self._set_status("plugin_missing", "MilkDrop Visualizer plugin is not enabled in Music Assistant")
                return 30.0
            self._set_status("error", f"relay answered HTTP {err.status}")
            return 15.0
        async with ws:
            await ws.send_json({"type": "auth", "token": self.token})
            first = await ws.receive(timeout=10)
            if first.type != aiohttp.WSMsgType.TEXT or json.loads(first.data).get("type") != "auth_ok":
                self._set_status("auth_failed", "relay rejected the token")
                return 30.0
            self._reset_stream()
            self._clock_offset_us = None
            self._clock_rtt = None
            self._set_status("connected", None)
            pinger = asyncio.create_task(self._pinger(ws))
            try:
                while True:
                    if self.player_id != player:
                        return 0.0
                    try:
                        msg = await ws.receive(timeout=1.0)
                    except asyncio.TimeoutError:
                        self._tick()
                        continue
                    if msg.type == aiohttp.WSMsgType.BINARY:
                        self._on_binary(msg.data)
                    elif msg.type == aiohttp.WSMsgType.TEXT:
                        self._on_text(msg.data)
                    elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING,
                                      aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                        self._set_status("idle", "relay closed the connection")
                        return 5.0
                    self._tick()
            finally:
                pinger.cancel()
                if not ws.closed:
                    try:
                        await ws.send_json({"type": "client/goodbye"})
                    except (ConnectionError, RuntimeError):
                        pass

    async def _pinger(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        n = 0
        while True:
            await ws.send_json({"type": "client/time", "payload": {"client_transmitted": int(time.time() * 1e6)}})
            n += 1
            await asyncio.sleep(0.25 if n < 8 else 10.0)

    def _on_text(self, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        kind = msg.get("type")
        if kind == "server/time":
            payload = msg.get("payload") or {}
            t1 = time.time() * 1e6
            t0 = float(payload.get("client_transmitted") or t1)
            rtt = t1 - t0
            if self._clock_rtt is None or rtt <= self._clock_rtt * 1.5:
                # keep to low-RTT samples, but let the estimate follow slow drift
                offset = float(payload["server_received"]) - (t0 + t1) / 2
                previous = self._clock_offset_us
                if self._clock_rtt is None or rtt <= self._clock_rtt:
                    self._clock_rtt = rtt
                    self._clock_offset_us = offset
                else:
                    self._clock_offset_us += 0.2 * (offset - self._clock_offset_us)
                if previous is not None and abs(self._clock_offset_us - previous) > 500:
                    self._beats_dirty = bool(self._beats)  # beat times were computed on a worse estimate
        elif kind == "stream/clear":
            self._reset_stream()
        elif kind == "stream/end":
            self._reset_stream()
            self._set_status("connected", "player is not playing audio that Music Assistant decodes")
        elif kind == "color" and self.on_palette:
            payload = msg.get("payload") or {}
            colors = []
            for name in ("primary", "accent", "secondary", "background_light", "background_dark"):
                value = payload.get(name)
                if isinstance(value, list) and len(value) == 3:
                    colors.append("#%02x%02x%02x" % tuple(int(max(0, min(255, c))) for c in value))
            if not colors:
                colors = ["#%02x%02x%02x" % tuple(int(max(0, min(255, c))) for c in v)
                          for v in payload.values() if isinstance(v, list) and len(v) == 3][:4]
            self.on_palette(colors or None)
        elif kind == "error":
            self._set_status("error", str(msg.get("message") or "relay error"))

    def _reset_stream(self) -> None:
        self._anchor = None
        self._anchor_track = None
        self._anchor_bad_since = None
        self._prev_ts = None
        self._held.clear()
        self._batch.clear()
        self._beats.clear()
        self._beats_dirty = False

    def _on_binary(self, data: bytes) -> None:
        parsed = parse_frame(data)
        if parsed is None:
            return
        kind, ts, payload = parsed
        if kind == "beat":
            self._held_beats_add(ts, bool(payload[0] & 1))
            return
        if len(payload) != WAVE_SAMPLES:
            return
        self.frames += 1
        self.last_frame_wall = time.time()
        if self._prev_ts is not None:
            delta = ts - self._prev_ts
            if 0 < delta < 200_000:
                self._deltas.append(delta)
                if len(self._deltas) > 64:
                    del self._deltas[:32]
                if len(self._deltas) >= 4:
                    rate = snap_rate(statistics.median(self._deltas))
                    if rate and rate != self.rate:
                        self.rate = rate
            else:
                self._flush()  # a jump in the timeline: do not join across it
        self._prev_ts = ts
        if self.rate is None or self._clock_offset_us is None or not self._lock_anchor(ts):
            self._held.append((ts, payload))
            if len(self._held) > 512:
                del self._held[:256]
            return
        if self._held:
            for hts, hpayload in self._held:
                self._emit(hts, hpayload)
            self._held.clear()
        self._emit(ts, payload)
        if self.status != "streaming":
            self._set_status("streaming", None)

    # -- timeline -----------------------------------------------------------
    def _wall(self, ts_us: int) -> float:
        return (ts_us - (self._clock_offset_us or 0.0)) / 1e6

    def _lock_anchor(self, ts: int) -> bool:
        """Fix the song-time origin for this stream from the portal's transport."""
        info = self.get_anchor()
        if info is None:
            return False
        track_id, anchor, playing, position = info
        if not playing:
            return False
        now = time.time()
        if self._anchor is not None and self._anchor_track == track_id:
            drift = abs(anchor - self._anchor)
            if drift > 1.0:
                self._anchor = None  # the transport jumped (seek): take the new origin
            elif drift > 0.08:
                self._anchor_bad_since = self._anchor_bad_since or now
                if now - self._anchor_bad_since > 3.0:
                    self._flush()
                    self._anchor = anchor
                    self._anchor_bad_since = None
            else:
                self._anchor_bad_since = None
        if self._anchor is None or self._anchor_track != track_id:
            # the frame must sit near the playhead (frames run up to ~5 s ahead);
            # otherwise the transport still describes the previous track
            ahead = self._wall(ts) - anchor - position
            if not -2.0 <= ahead <= 8.0:
                return False
            self._flush()
            self._anchor = anchor
            self._anchor_track = track_id
            self._anchor_bad_since = None
            self._beats_dirty = bool(self._beats)
        return True

    def _emit(self, ts: int, payload: bytes) -> None:
        self.lead = self._wall(ts) - time.time()
        if self._batch:
            expected = self._batch[-1][0] + WAVE_SAMPLES * 1_000_000 / (self.rate or 44100)
            if abs(ts - expected) > 2000:
                self._flush()
        self._batch.append((ts, payload))
        if len(self._batch) >= BATCH_FRAMES:
            self._flush()

    def _flush(self) -> None:
        if not self._batch or self._anchor is None or not self.rate:
            self._batch.clear()
            return
        first_ts = self._batch[0][0]
        # the stamp is the end of the window; the first sample is one window earlier
        t = self._wall(first_ts) - self._anchor - WAVE_SAMPLES / self.rate
        pcm = b"".join(p for _, p in self._batch)
        self._batch.clear()
        self.send({"type": "pcm", "t": round(t, 5), "rate": self.rate, "channels": 1, "format": "u8",
                   "b64": base64.b64encode(pcm).decode("ascii")})

    def _held_beats_add(self, ts: int, downbeat: bool) -> None:
        if any(abs(ts - old) < 1000 for old, _ in self._beats[-64:]):
            return  # the relay repeated a beat it already sent
        self._beats.append((ts, downbeat))
        self._beats_dirty = True

    def _tick(self) -> None:
        if self._batch and time.time() - self.last_frame_wall > 0.3:
            self._flush()
        if self._beats_dirty and self._anchor is not None and self._clock_offset_us is not None and self.on_beats:
            self._beats_dirty = False
            beats = sorted(round(self._wall(ts) - self._anchor, 3) for ts, _ in self._beats)
            downs = sorted(round(self._wall(ts) - self._anchor, 3) for ts, d in self._beats if d)
            if self._anchor_track:
                self.on_beats(self._anchor_track, beats, downs)
        if self.status == "streaming" and time.time() - self.last_frame_wall > 3.0:
            self._set_status("connected", "no audio frames arriving")

    def _set_status(self, status: str, detail: str | None) -> None:
        if (status, detail) != (self.status, self.detail):
            self.status, self.detail = status, detail
            log.info("audio tap: %s%s", status, f" ({detail})" if detail else "")
            if self.on_status:
                self.on_status()
