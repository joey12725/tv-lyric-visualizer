"""TV stream endpoint: docs/tv-protocol.md, protocol 4 (accepts 1, 2, 3 and 4).

``add_routes`` mounts ``GET /tv/info``, ``GET /tv/stream``, ``GET /tv/proof`` and
``GET /tv/proof/{room}/{name}.png``. The hub behind ``app[provider_key]`` is a
:class:`portal.hub_api.RoomProvider`. Video bytes are the same queue the browser
``/video`` socket reads (a JSON ``init`` or ``reset``, then fMP4 bytes, or ``None``
when the viewer is cut loose). This module does not touch the portal app; the hub
lead wires the routes in.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import struct
import time
import uuid
from typing import Any
from urllib.parse import urlsplit

from aiohttp import WSMsgType, web

from . import proof as proof_mod
from .annexb import AnnexBError, StreamConfig, fragment_to_access_units, parse_init
from .decode_check import check_message
from .hub_api import (
    CHANGE_CONFIG,
    CHANGE_OPTIONS,
    CHANGE_SETTINGS,
    CHANGE_STATE,
    ROOMS,
    canonical_room,
)
from .proof import KeptAU, decode_annexb

log = logging.getLogger("portal.tv")

PROTOCOL = 4
MIN_PROTOCOL = 1
HUB_VERSION = "0.1"
# Patched in tests. Five seconds is the protocol's hello deadline.
HELLO_TIMEOUT = 5.0
STATE_INTERVAL = 2.0
HEARTBEAT = 10.0
LEAD_MS = 400
# How long GET /tv/proof waits for the TV to name the picture on screen. Patched in tests.
PROOF_WAIT_S = 2.0

CLOSE_TOO_SLOW = 4000
CLOSE_HELLO = 4001
CLOSE_PROTOCOL = 4002
CLOSE_ORIGIN = 4003
CLOSE_ROOM = 4004
CLOSE_OFF = 4010

_GONE = (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR)
# viewer id -> live socket. The proof endpoint picks one of these.
_sessions: dict[str, _Session] = {}


def live_sessions(room: str, viewer_prefix: str | None = None) -> list[_Session]:
    """Open sockets for ``room``, newest first. ``viewer_prefix`` matches the id's start."""
    rows = [session for session in _sessions.values() if session.room == room and not session.ws.closed]
    if viewer_prefix:
        prefix = viewer_prefix.strip().lower()
        if prefix:
            rows = [session for session in rows if session.viewer.lower().startswith(prefix)]
    rows.sort(key=lambda session: session.connected_at, reverse=True)
    return rows


def add_routes(app: web.Application, provider_key: str = "hub") -> None:
    """Mount the TV discovery, stream and frame-proof routes. ``app[provider_key]`` is the hub."""

    async def info(request: web.Request) -> web.Response:
        return await tv_info(request)

    async def stream(request: web.Request) -> web.WebSocketResponse:
        return await tv_stream(request, provider_key)

    async def proof(request: web.Request) -> web.Response:
        return await tv_proof(request)

    async def proof_png(request: web.Request) -> web.Response:
        return await tv_proof_png(request)

    app.router.add_get("/tv/info", info)
    app.router.add_get("/tv/stream", stream)
    app.router.add_get("/tv/proof", proof)
    app.router.add_get("/tv/proof/{room}/{name}", proof_png)


async def tv_info(_request: web.Request) -> web.Response:
    return web.json_response({
        "service": "tv-visualizer",
        "protocol": PROTOCOL,
        "min_protocol": MIN_PROTOCOL,
        "rooms": list(ROOMS),
        "stream": "/tv/stream",
        "hub_version": HUB_VERSION,
    })


def _short_id(viewer: str) -> str:
    return viewer[:8]


async def tv_proof(request: web.Request) -> web.Response:
    """Ask one TV which frame is on screen and return that picture.

    No auth. A browser Origin must be this hub; a TV (no Origin) is allowed.
    ``viewer`` is an id prefix when several TVs are in the room. The newest
    matching socket is the one that is asked.
    """
    if not origin_allowed(request):
        raise web.HTTPForbidden()
    room = canonical_room(request.query.get("room"))
    if room is None:
        return web.json_response({"error": "unknown_room"}, status=400)
    sessions = live_sessions(room, request.query.get("viewer"))
    if not sessions:
        return web.json_response({"error": "no_tv", "room": room})
    try:
        body = await sessions[0].request_proof(PROOF_WAIT_S)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("proof for %s failed", room)
        body = {"error": "decode_failed", "room": room}
    body.setdefault("room", room)
    return web.json_response(body)


async def tv_proof_png(request: web.Request) -> web.Response:
    """Serve one saved proof. The name has to be one this hub generated."""
    if not origin_allowed(request):
        raise web.HTTPForbidden()
    path = proof_mod.proof_file(request.match_info["room"], request.match_info["name"])
    if path is None or not path.is_file():
        raise web.HTTPNotFound()
    return web.FileResponse(path)


def origin_allowed(request: web.Request) -> bool:
    """No Origin (a TV) is allowed. A browser Origin must be this hub's own Host."""
    origin = request.headers.get("Origin")
    if not origin:
        return True
    try:
        netloc = urlsplit(origin).netloc
    except ValueError:
        return False
    if not netloc:
        return False
    host = request.headers.get("Host", "")
    return netloc.lower() == host.lower()


def frame_show_us(media_us: int, sync: dict[str, Any] | None, offset_ms: float) -> int:
    """Hub wall-clock show time in Unix microseconds, or 0 when the mapping is unknown.

    ``show_us = (show_wall + (media_s - media_time)) * 1e6 + display_offset_ms * 1000``.
    """
    if not sync:
        return 0
    try:
        show_wall = float(sync["show_wall"])
        media_time = float(sync["media_time"])
    except (KeyError, TypeError, ValueError):
        return 0
    return int(round(show_wall * 1_000_000 - media_time * 1_000_000 + media_us + float(offset_ms) * 1000))


def _unix_us() -> int:
    return time.time_ns() // 1000


async def _fail(ws: web.WebSocketResponse, code: int, err: str, message: str) -> None:
    payload = json.dumps({"type": "error", "code": err, "message": message}, separators=(",", ":"))
    try:
        if not ws.closed:
            await ws.send_str(payload)
            await ws.close(code=code, message=message.encode("utf-8")[:120])
    except (ConnectionError, RuntimeError):
        pass


async def tv_stream(request: web.Request, provider_key: str = "hub") -> web.WebSocketResponse:
    ws = web.WebSocketResponse(heartbeat=HEARTBEAT, compress=False, max_msg_size=16 * 1024 * 1024)
    await ws.prepare(request)
    if not origin_allowed(request):
        await _fail(ws, CLOSE_ORIGIN, "forbidden_origin", "origin is not this hub")
        return ws
    try:
        provider = request.app[provider_key]
    except KeyError:
        await _fail(ws, 1011, "unavailable", "hub is not running")
        return ws

    hello = await _read_hello(ws)
    if hello is None:
        return ws
    protocol = hello.get("protocol")
    if isinstance(protocol, bool) or not isinstance(protocol, int) or not MIN_PROTOCOL <= protocol <= PROTOCOL:
        await _fail(ws, CLOSE_PROTOCOL, "unsupported_protocol", f"need protocol {MIN_PROTOCOL} to {PROTOCOL}")
        return ws
    raw = hello.get("room")
    if not isinstance(raw, str) or not raw.strip():
        raw = request.query.get("room")
    room = canonical_room(raw if isinstance(raw, str) else None)
    if room is None or not provider.known_room(room):
        shown = raw.strip() if isinstance(raw, str) else ""
        await _fail(ws, CLOSE_ROOM, "unknown_room", f"unknown room {shown}".strip())
        return ws

    viewer = uuid.uuid4().hex
    view = None
    try:
        view = await provider.acquire(room, viewer, hello)
        await _Session(ws, request, view, room, viewer, protocol).run()
    except asyncio.CancelledError:
        raise
    except (ConnectionError, RuntimeError):
        pass
    finally:
        if view is not None:
            try:
                await provider.release(room, viewer)
            except Exception:
                log.warning("release of %s failed", room, exc_info=True)
    return ws


async def _read_hello(ws: web.WebSocketResponse) -> dict[str, Any] | None:
    try:
        msg = await asyncio.wait_for(ws.receive(), HELLO_TIMEOUT)
    except asyncio.TimeoutError:
        await _fail(ws, CLOSE_HELLO, "missing_hello", f"hello required within {HELLO_TIMEOUT:g}s")
        return None
    if msg.type in _GONE:
        return None
    if msg.type != WSMsgType.TEXT:
        await _fail(ws, CLOSE_HELLO, "bad_hello", "first message must be a hello")
        return None
    try:
        data = json.loads(msg.data)
    except ValueError:
        await _fail(ws, CLOSE_HELLO, "bad_hello", "hello is not json")
        return None
    if not isinstance(data, dict) or data.get("type") != "hello":
        await _fail(ws, CLOSE_HELLO, "bad_hello", "first message must be hello")
        return None
    return data


class _Session:
    """One TV socket: control messages one way, Annex-B frames the other."""

    def __init__(self, ws: web.WebSocketResponse, request: web.Request, view: Any,
                 room: str, viewer: str, protocol: int = 1) -> None:
        self.ws = ws
        self.request = request
        self.view = view
        self.protocol = int(protocol)
        try:   # "stop" is sent only when the Visualizer switch turns off during this connection
            self._last_showing = bool((view.settings() or {}).get("showing"))
        except Exception:
            self._last_showing = False
        self.room = room
        self.viewer = viewer
        self.video = view.video
        self.client: Any = None
        self._config: StreamConfig | None = None
        self._sig: tuple | None = None
        self.epoch: int | None = None
        self.seq = 0
        self.fps = 30
        self.frame_period_us = 33_333
        self._seen_keyframe = False
        self._disc = False
        self._waiting_init = False
        self._expect_init = False
        self._init_meta: dict[str, Any] = {}
        self._prev_show: int | None = None
        self._prev_media = 0
        self.connected_at = time.monotonic()
        self.ring = proof_mod.FrameRing()
        self._picture = ("h264", 0, 0)
        self._proof_seq = 0
        self._proof_wait: tuple[int, asyncio.Future[dict[str, Any]]] | None = None
        self._proof_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()

    async def run(self) -> None:
        events: asyncio.Queue[str] = asyncio.Queue()

        def listener(kind: str) -> None:
            events.put_nowait(kind)

        self.client = self.video.attach()
        # The stream policy reads hub-side drops and socket drain for TV viewers only.
        try:
            self.client.tv_viewer = self.viewer
        except Exception:
            pass
        handler = asyncio.current_task()

        def cut_loose() -> None:
            try:
                self.video.detach(self.client)
            except Exception:
                pass
            transport = self.request.transport
            if transport is not None:
                transport.abort()
            if handler is not None:
                handler.cancel()

        if hasattr(self.client, "on_drop"):
            self.client.on_drop = cut_loose
        unsub = self.view.subscribe(listener)
        _sessions[self.viewer] = self
        log.info("tv connected room=%s viewer=%s", self.room, self.viewer[:8])
        try:
            await self._send_settings()
            await self._send_options()
            await self._send_state()
            await self._loop(events)
        finally:
            try:
                unsub()
            except Exception:
                log.debug("unsubscribe failed", exc_info=True)
            if self.client is not None:
                try:
                    self.video.detach(self.client)
                except Exception:
                    log.debug("detach failed", exc_info=True)
            log.info("tv disconnected room=%s", self.room)
            current = _sessions.get(self.viewer)
            if current is self:
                _sessions.pop(self.viewer, None)
            wait = self._proof_wait
            if wait is not None and not wait[1].done():
                wait[1].cancel()

    async def _loop(self, events: asyncio.Queue[str]) -> None:
        ws_task = asyncio.create_task(self.ws.receive(), name="tv-ws")
        vid_task = asyncio.create_task(self.client.queue.get(), name="tv-video")
        ev_task = asyncio.create_task(events.get(), name="tv-event")
        state_task = asyncio.create_task(asyncio.sleep(STATE_INTERVAL), name="tv-state")
        pending = {ws_task, vid_task, ev_task, state_task}
        try:
            while not self.ws.closed:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                stop = False
                for task in done:
                    if task.cancelled():
                        continue
                    exc = task.exception()
                    if exc is not None:
                        raise exc
                    if task is ws_task:
                        if not await self._handle_client(task.result()):
                            stop = True
                            break
                        ws_task = asyncio.create_task(self.ws.receive(), name="tv-ws")
                        pending.add(ws_task)
                    elif task is vid_task:
                        if not await self._handle_video(task.result()):
                            stop = True
                            break
                        vid_task = asyncio.create_task(self.client.queue.get(), name="tv-video")
                        pending.add(vid_task)
                    elif task is ev_task:
                        if not await self._handle_event(task.result()):
                            stop = True
                            break
                        ev_task = asyncio.create_task(events.get(), name="tv-event")
                        pending.add(ev_task)
                    elif task is state_task:
                        if not await self._send_state():
                            stop = True
                            break
                        state_task = asyncio.create_task(asyncio.sleep(STATE_INTERVAL), name="tv-state")
                        pending.add(state_task)
                if stop or self.ws.closed:
                    break
        finally:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def _handle_client(self, msg: Any) -> bool:
        if msg.type in _GONE:
            return False
        if msg.type != WSMsgType.TEXT:
            return True
        t1 = _unix_us()
        try:
            data = json.loads(msg.data)
        except ValueError:
            return True
        if not isinstance(data, dict):
            return True
        kind = data.get("type")
        if kind == "ping":
            return await self._pong(data, t1)
        if kind == "set":
            return await self._set(data)
        if kind == "now_playing":
            self._now_playing(data, t1)
            return not self.ws.closed
        if kind == "visible":
            note = getattr(self.view, "note_visible", None)
            if note is not None:
                try:
                    note(self.viewer, bool(data.get("visible")), str(data.get("reason") or ""))
                except Exception:
                    log.info("visible was rejected")
            return not self.ws.closed
        if kind == "stats":
            stats = {k: v for k, v in data.items() if k != "type"}
            try:
                self.view.note_client_stats(self.viewer, stats)
            except Exception:
                log.info("client stats were rejected")
            return not self.ws.closed
        if kind == "decode_check":
            asyncio.create_task(self._on_decode_check(data))
            return not self.ws.closed
        if kind == "displayed":
            self._on_displayed(data)
        return not self.ws.closed

    async def request_decode_check(self, spec: dict[str, Any]) -> None:
        """Ask a v4 client for JPEG thumbnails of what its decoder produced."""
        if self.protocol < 4 or self.ws.closed:
            return
        self._check_seq = getattr(self, "_check_seq", 0) + 1
        await self._send({
            "type": "decode_check_request",
            "id": self._check_seq,
            "count": int(spec.get("count") or 3),
            "spacing_ms": int(spec.get("spacing_ms") or 700),
            "width": int(spec.get("width") or 960),
            "height": int(spec.get("height") or 540),
            "hold_ms": int(spec.get("hold_ms") or 3000),
        })

    async def _on_decode_check(self, data: dict[str, Any]) -> None:
        note = getattr(self.view, "note_decode_check", None)
        if note is None:
            return
        try:
            verdict = await asyncio.to_thread(check_message, data, self.ring, self.room)
        except Exception:
            log.info("decode check failed", exc_info=True)
            return
        try:
            note(self.viewer, data, verdict)
        except Exception:
            log.info("decode check was rejected", exc_info=True)

    def _on_displayed(self, data: dict[str, Any]) -> None:
        wait = self._proof_wait
        if wait is None:
            return
        pid, fut = wait
        if fut.done() or not _same_id(data.get("id"), pid):
            return
        fut.set_result(data)

    async def request_proof(self, timeout: float = PROOF_WAIT_S) -> dict[str, Any]:
        """Ask this TV which picture is on screen and decode that access unit.

        ``displayed`` with ``none: true`` means the TV had no picture.
        A timestamp the ring does not hold is ``not_in_ring``.
        """
        async with self._proof_lock:
            loop = asyncio.get_running_loop()
            self._proof_seq += 1
            pid = self._proof_seq
            fut: asyncio.Future[dict[str, Any]] = loop.create_future()
            self._proof_wait = (pid, fut)
            short = _short_id(self.viewer)
            try:
                if not await self._send({"type": "proof_request", "id": pid}):
                    return {"error": "no_tv", "room": self.room, "viewer": short}
                try:
                    displayed = await asyncio.wait_for(fut, timeout)
                except asyncio.TimeoutError:
                    return {"error": "timeout", "room": self.room, "viewer": short}
                except asyncio.CancelledError:
                    task = asyncio.current_task()
                    if task is not None and task.cancelling():
                        raise
                    return {"error": "no_tv", "room": self.room, "viewer": short}
            finally:
                if self._proof_wait is not None and self._proof_wait[0] == pid:
                    self._proof_wait = None
        if not isinstance(displayed, dict):
            return {"error": "timeout", "room": self.room, "viewer": short}
        if displayed.get("none") is True:
            return {"error": "none_shown", "room": self.room, "viewer": short, "displayed": displayed}
        epoch = _as_int(displayed.get("epoch"))
        media_us = _as_int(displayed.get("media_us"))
        if epoch is None or media_us is None:
            return {"error": "not_in_ring", "room": self.room, "viewer": short, "displayed": displayed}
        au, gop = self.ring.lookup(epoch, media_us)
        if au is None:
            return {"error": "not_in_ring", "room": self.room, "viewer": short, "displayed": displayed}
        frame = _frame_facts(au)
        if not gop:
            return {
                "error": "decode_failed", "room": self.room, "viewer": short,
                "displayed": displayed, "frame": frame,
            }
        try:
            png = await self._save_proof(gop, au, displayed, frame)
        except Exception:
            log.info("proof decode failed room=%s epoch=%s media_us=%s", self.room, epoch, media_us)
            return {
                "error": "decode_failed", "room": self.room, "viewer": short,
                "displayed": displayed, "frame": frame,
            }
        return {
            "room": self.room,
            "viewer": short,
            "displayed": displayed,
            "frame": frame,
            "lag_ms": _lag_ms(displayed.get("at_us"), getattr(self, "_client_offset_us", None)),
            "png": png,
        }

    async def _save_proof(self, gop: list[KeptAU], au: KeptAU, displayed: dict[str, Any],
                          frame: dict[str, Any]) -> str:
        when = time.time()
        name = proof_mod.proof_filename(when, au.epoch, au.media_us)
        dest = proof_mod.PROOF_ROOT / self.room / name
        blob = b"".join(item.payload for item in gop)
        await asyncio.to_thread(decode_annexb, blob, au.codec, dest, proof_mod.PROOF_DECODE_S)
        body = {
            "room": self.room,
            "viewer": _short_id(self.viewer),
            "displayed": displayed,
            "frame": frame,
            "lag_ms": _lag_ms(displayed.get("at_us"), getattr(self, "_client_offset_us", None)),
            "png": f"/tv/proof/{self.room}/{name}",
        }
        dest.with_suffix(".json").write_text(json.dumps(body, separators=(",", ":")), encoding="utf-8")
        proof_mod.prune_proofs(self.room)
        log.info("proof room=%s viewer=%s file=%s", self.room, _short_id(self.viewer), name)
        return body["png"]

    def _now_playing(self, data: dict[str, Any], t1: int) -> None:
        """v2: what an app on the TV itself plays. Its position time is moved to the hub clock."""
        note = getattr(self.view, "note_now_playing", None)
        if note is None:
            return
        info = {k: data.get(k) for k in ("app", "title", "artist", "album", "duration_ms", "playing",
                                          "position_ms", "speed")}
        at = data.get("position_at_us")
        offset = getattr(self, "_client_offset_us", None)
        if isinstance(at, (int, float)) and not isinstance(at, bool) and offset is not None:
            info["at"] = (at + offset) / 1e6
        else:
            info["at"] = t1 / 1e6
        try:
            note(self.viewer, info)
        except Exception:
            log.info("now_playing was rejected", exc_info=True)

    async def _pong(self, data: dict[str, Any], t1: int) -> bool:
        t0 = data.get("t0")
        if isinstance(t0, (int, float)) and not isinstance(t0, bool):
            # hub minus client, plus the one-way delay; the smallest sample is the best (LAN: < 1 ms)
            sample = t1 - int(t0)
            best = getattr(self, "_client_offset_us", None)
            if best is None or sample < best:
                self._client_offset_us = sample
        t2 = _unix_us()
        return await self._send({
            "type": "pong", "id": data.get("id"), "t0": data.get("t0"), "t1": t1, "t2": t2,
        })

    async def _set(self, data: dict[str, Any]) -> bool:
        values = data.get("values")
        if not isinstance(values, dict):
            result: dict[str, Any] = {"ok": False, "error": "missing values"}
        else:
            try:
                result = await self.view.set_values(values, origin="tv")
            except Exception:
                log.info("set_values failed", exc_info=True)
                result = {"ok": False, "error": "rejected"}
        if not isinstance(result, dict):
            result = {"ok": False, "error": "rejected"}
        msg: dict[str, Any] = {"type": "set_result", "id": data.get("id"), "ok": bool(result.get("ok"))}
        if not msg["ok"]:
            msg["error"] = str(result.get("error") or "rejected")
        elif result.get("local_only"):
            msg["local_only"] = True
        return await self._send(msg)

    async def _handle_event(self, kind: str) -> bool:
        if kind == CHANGE_SETTINGS:
            if not await self._send_settings():
                return False
            values = self.view.settings()
            showing = bool(values.get("showing")) if isinstance(values, dict) else self._last_showing
            turned_off = self._last_showing and not showing
            self._last_showing = showing
            if turned_off:
                await self._send({"type": "stop", "reason": "off"})
                try:
                    await self.ws.close(code=CLOSE_OFF, message=b"off")
                except (ConnectionError, RuntimeError):
                    pass
                return False
            return True
        if kind == CHANGE_OPTIONS:
            return await self._send_options()
        if kind == CHANGE_STATE:
            return await self._send_state()
        if kind == CHANGE_CONFIG:
            init = getattr(self.video, "init", None)
            if init:
                meta = {
                    "epoch": getattr(self.video, "epoch", None),
                    "width": getattr(self.video, "width", None),
                    "height": getattr(self.video, "height", None),
                    "fps": getattr(self.video, "fps", None),
                    "codec": getattr(self.video, "codec", None),
                }
                return await self._on_init(bytes(init), meta)
        return not self.ws.closed

    async def _handle_video(self, item: Any) -> bool:
        if item is None:
            try:
                await self.ws.close(code=CLOSE_TOO_SLOW, message=b"too slow")
            except (ConnectionError, RuntimeError):
                pass
            return False
        if isinstance(item, str):
            return await self._on_text_item(item)
        if isinstance(item, (bytes, bytearray, memoryview)):
            raw = bytes(item)
            self._release_bytes(raw)
            if self._expect_init:
                self._expect_init = False
                return await self._on_init(raw, self._init_meta)
            return await self._on_fragment(raw)
        return not self.ws.closed

    async def _on_text_item(self, item: str) -> bool:
        try:
            msg = json.loads(item)
        except ValueError:
            return True
        if not isinstance(msg, dict):
            return True
        if msg.get("type") == "init":
            self._init_meta = msg
            self._expect_init = True
        elif msg.get("type") == "reset":
            # The engine restarted or seeked. Drop pictures until the next init,
            # and mark the first picture of that init as a discontinuity.
            self._waiting_init = True
            self._expect_init = False
            self._disc = True
            self._seen_keyframe = False
            self._prev_show = None
            self.seq = 0
        return True

    async def _on_init(self, raw: bytes, meta: dict[str, Any]) -> bool:
        try:
            parsed = parse_init(raw)
        except AnnexBError as err:
            log.warning("bad init segment: %s", err)
            await self._send({"type": "error", "code": "bad_video", "message": "unreadable video config"})
            try:
                await self.ws.close(code=1011, message=b"bad video")
            except (ConnectionError, RuntimeError):
                pass
            return False
        epoch = meta.get("epoch")
        if epoch is None:
            epoch = getattr(self.video, "epoch", 0)
        epoch = int(epoch)
        width = parsed.width or _pos_int(meta.get("width")) or _pos_int(getattr(self.video, "width", 0))
        height = parsed.height or _pos_int(meta.get("height")) or _pos_int(getattr(self.video, "height", 0))
        fps = _pos_int(meta.get("fps")) or _pos_int(getattr(self.video, "fps", 0)) or 30
        sig = (epoch, parsed.codec, parsed.profile, width, height, fps, parsed.csd)
        self._waiting_init = False
        if sig == self._sig:
            return True
        if self.epoch is not None and epoch != self.epoch:
            self.seq = 0
            self._seen_keyframe = False
            # A stream handover (portal/handover.py) keeps the show-time timeline: the TV keeps
            # showing the frames it already has and switches decoders at this epoch's keyframe.
            handover = getattr(self.client, "handover_epoch", None) == epoch
            self._disc = not handover
            self._prev_show = None
        self._sig = sig
        self._config = parsed
        self.epoch = epoch
        self.fps = fps
        self.frame_period_us = max(1, int(round(1_000_000 / fps)))
        self._picture = (parsed.codec, int(width), int(height))
        return await self._send_config(parsed, epoch, width, height, fps)

    async def _on_fragment(self, raw: bytes) -> bool:
        if self._waiting_init or self._config is None:
            return True
        try:
            units = fragment_to_access_units(raw, self._config)
        except AnnexBError as err:
            log.warning("bad video fragment: %s", err)
            self._seen_keyframe = False
            self._disc = True
            self.seq = (self.seq + 1) & 0xFFFFFFFF
            return True
        for au in units:
            # attach() replays from the last keyframe, but a long GOP may have
            # dropped its head. Never hand the decoder a prediction before an IDR.
            if not self._seen_keyframe and not au.keyframe:
                continue
            self._seen_keyframe = True
            if not await self._send_au(au):
                return False
        return not self.ws.closed

    async def _send_au(self, au: Any) -> bool:
        offset_ms = float(getattr(self.view, "display_offset_ms", 0) or 0)
        show = frame_show_us(au.media_us, getattr(self.video, "sync", None), offset_ms)
        flags = 1 if au.keyframe else 0
        if self._disc or self._mapping_jumped(au.media_us, show):
            flags |= 2
        self._disc = False
        try:
            header = struct.pack(
                ">BBHIqq", 24, flags, self.epoch & 0xFFFF, self.seq & 0xFFFFFFFF,
                int(au.media_us), int(show),
            )
        except struct.error:
            log.warning("frame timestamp does not fit")
            return True
        self.seq = (self.seq + 1) & 0xFFFFFFFF
        sent = await self._send_bytes(header + au.payload)
        if sent and self.epoch is not None:
            codec, width, height = self._picture
            self.ring.add(KeptAU(
                epoch=int(self.epoch),
                media_us=int(au.media_us),
                show_us=int(show),
                keyframe=bool(au.keyframe),
                payload=bytes(au.payload),
                codec=codec or "h264",
                width=width,
                height=height,
                sent_at=time.time(),
            ))
        return sent

    def _mapping_jumped(self, media_us: int, show_us: int) -> bool:
        """True when the show-wall mapping moved by more than one frame since the last picture."""
        jumped = False
        if show_us and self._prev_show is not None:
            expected = self._prev_show + (media_us - self._prev_media)
            if abs(show_us - expected) > self.frame_period_us:
                jumped = True
        if show_us:
            self._prev_show = show_us
            self._prev_media = media_us
        return jumped

    async def _send_config(self, parsed: StreamConfig, epoch: int, width: int, height: int, fps: int) -> bool:
        offset = int(round(float(getattr(self.view, "display_offset_ms", 0) or 0)))
        session = getattr(self.view, "session", None) or self.room
        extra: dict[str, Any] = {}
        pick = getattr(self.view, "decoder_options", None)
        if self.protocol >= 4 and callable(pick):
            try:
                knobs = pick(self.viewer, parsed.codec, int(height))
            except Exception:
                log.info("decoder options failed", exc_info=True)
                knobs = None
            if knobs:
                extra["decoder"] = knobs
        return await self._send({
            **extra,
            "type": "config",
            "protocol": PROTOCOL,
            "room": self.room,
            "session": session,
            "epoch": epoch,
            "codec": parsed.codec,
            "mime": parsed.mime,
            "profile": parsed.profile,
            "width": width,
            "height": height,
            "fps": fps,
            "csd": [base64.b64encode(part).decode("ascii") for part in parsed.csd],
            "lead_ms": self._lead_ms(),
            "display_offset_ms": offset,
        })

    def _lead_ms(self) -> int:
        margin = getattr(self.video, "margin", None)
        if isinstance(margin, (int, float)) and margin == margin and margin > 0:
            lead = int(round(float(margin) * 1000))
        else:
            lead = LEAD_MS
        return max(0, min(5000, lead))

    async def _send_settings(self) -> bool:
        values = self.view.settings()
        return await self._send({"type": "settings", "room": self.room, "values": values})

    async def _send_options(self) -> bool:
        options = dict(self.view.options())
        options.pop("type", None)
        options["type"] = "options"
        return await self._send(options)

    async def _send_state(self) -> bool:
        state = dict(self.view.state())
        state.pop("type", None)
        state.setdefault("room", self.room)
        state["type"] = "state"
        return await self._send(state)

    async def _send(self, obj: dict[str, Any]) -> bool:
        if self.ws.closed:
            return False
        try:
            async with self._write_lock:
                if self.ws.closed:
                    return False
                await self.ws.send_str(json.dumps(obj, separators=(",", ":")))
        except (ConnectionError, RuntimeError):
            return False
        return not self.ws.closed

    async def _send_bytes(self, payload: bytes) -> bool:
        if self.ws.closed:
            return False
        try:
            async with self._write_lock:
                if self.ws.closed:
                    return False
                await self.ws.send_bytes(payload)
        except (ConnectionError, RuntimeError):
            return False
        self._note_socket(payload)
        return not self.ws.closed

    def _socket_transport(self) -> Any:
        """The asyncio transport under this socket, if it can report its write buffer."""
        writer = getattr(self.ws, "_writer", None)
        candidates = (
            getattr(self.ws, "transport", None),
            getattr(writer, "transport", None) if writer is not None else None,
            getattr(self.request, "transport", None),
        )
        for transport in candidates:
            if getattr(transport, "get_write_buffer_size", None) is not None:
                return transport
        return None

    def _note_socket(self, payload: bytes) -> None:
        """Let the VideoClient see TV-socket backlog, the same way a browser socket does."""
        note = getattr(self.client, "note_socket", None)
        transport = self._socket_transport()
        if note is None or transport is None:
            return
        try:
            note(transport.get_write_buffer_size(), len(payload))
        except Exception:
            log.debug("socket measurement failed", exc_info=True)

    def _release_bytes(self, raw: bytes) -> None:
        held = getattr(self.client, "bytes", None)
        if isinstance(held, int):
            self.client.bytes = held - len(raw) if held > len(raw) else 0


def _pos_int(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _same_id(left: Any, right: Any) -> bool:
    a = _as_int(left)
    b = _as_int(right)
    if a is None or b is None:
        return left == right
    return a == b


def _frame_facts(au: KeptAU) -> dict[str, Any]:
    return {
        "epoch": au.epoch,
        "media_us": au.media_us,
        "show_us": au.show_us,
        "codec": au.codec,
        "width": au.width,
        "height": au.height,
        "sent_at": au.sent_at,
    }


def _lag_ms(at_us: Any, offset_us: Any) -> float | None:
    """Hub clock now, minus the client's display time moved onto the hub clock.

    ``offset_us`` is hub minus client (the session's smallest ping sample).
    Unknown clocks stay null rather than pretending the two clocks match.
    """
    at = _as_int(at_us)
    offset = _as_int(offset_us)
    if at is None or offset is None:
        return None
    return round((_unix_us() - (at + offset)) / 1000.0, 3)
