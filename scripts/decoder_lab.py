#!/usr/bin/env python3
"""Lab hub for TV decoder checks. Speaks protocol v4 on port 8792.

It never binds 8787, so the real hub is left alone. One ffmpeg process paints
a picture (a file via ``--source``, or the built-in pattern) and the TV (or
scripts/decoder_lab_client.py) answers ``decode_check_request``. Each variant
is a new epoch, the same way a stream switch works. ``--switch`` is the hub's
mid-session 2160p HEVC to 1440p HEVC and back, adaptive in place.

    .venv/bin/python scripts/decoder_lab.py --list
    .venv/bin/python scripts/decoder_lab.py --variant baseline --source out/decoder_lab/source.mkv
    .venv/bin/python scripts/decoder_lab.py --matrix br12,br16,level51 --seconds 12
    .venv/bin/python scripts/decoder_lab.py --switch --seconds 8 --source out/decoder_lab/source.mkv
    .venv/bin/python scripts/decoder_lab.py --record-source out/decoder_lab/source.mkv --seconds 60 --song out/livecache/kpop
    .venv/bin/python scripts/decoder_lab.py --selftest

``baseline`` is vizengine.encode._nvenc_args for hevc_nvenc, unchanged.
Point a TV at it with:

    am start ... --es hub http://<this-machine>:8792
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from portal.annexb import fragment_to_access_units, parse_init  # noqa: E402
from portal.decode_check import check_message  # noqa: E402
from portal.mp4 import BoxSplitter, FragmentAssembler, Mp4Error  # noqa: E402
from portal.proof import FrameRing, KeptAU  # noqa: E402

OUT_DIR = ROOT / "out" / "decoder_lab"
REPORT = ROOT / "out" / "reports" / "decoder-lab.md"
HEADER_LEN = 24
FLAG_KEY = 0x01
FLAG_DISCONTINUITY = 0x02
REAL_HUB_PORT = 8787
DEFAULT_PORT = 8792
# The engine has no constqp switch. A high VBR cap is the near-lossless master
# the lab then re-encodes with each variant. qp 16 at 2160p30 is in this range.
RECORD_BITRATE_K = 80000
DEFAULT_SONG = ROOT / "out" / "livecache" / "kpop"
TABLE_HEAD = (
    "| when | variant | size | bitrate | ok | psnr | bad_blocks | reason | "
    "send_fps | recv_fps | shown | late_drop | rendered_late | dec_p50 | dec_p95 | "
    "resets | decoder | model |"
)
FONT_CANDIDATES = (
    "/usr/share/fonts/noto/NotoSansMono-Regular.ttf",
    "/usr/share/fonts/liberation/LiberationMono-Regular.ttf",
    "/usr/share/fonts/TTF/DejaVuSansMono.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
)


@dataclass(frozen=True)
class Variant:
    name: str
    blurb: str
    width: int
    height: int
    codec: str
    bitrate_k: int
    family: str
    seconds: float = 12.0
    checks: int = 3
    level: str | None = None
    tier: str | None = None
    refs: str | None = None
    aud: str | None = None
    repeat_headers: bool = False
    max_slice: str | None = None
    rc: str | None = None
    qp: str | None = None
    buf_mult: float | None = None
    drop_bsf: bool = False
    colorspace: bool = False
    decoder: tuple[tuple[str, Any], ...] = ()
    # Ask for a decode check one GOP after the epoch starts (a resolution switch).
    check_early: bool = False


def _nvenc(codec: str, fps: int, bitrate_k: int, gop: int) -> list[str]:
    from vizengine.encode import _nvenc_args
    return list(_nvenc_args(codec, fps, bitrate_k, gop))


def _x265(fps: int, bitrate_k: int, gop: int) -> list[str]:
    return [
        "-c:v", "libx265", "-preset", "ultrafast", "-tune", "zerolatency",
        "-profile:v", "main", "-pix_fmt", "yuv420p",
        "-x265-params",
        f"bframes=0:open-gop=0:keyint={gop}:min-keyint={gop}:scenecut=0:repeat-headers=1",
        "-b:v", f"{bitrate_k}k", "-maxrate", f"{bitrate_k}k", "-bufsize", f"{bitrate_k}k",
        "-g", str(gop), "-bf", "0", "-tag:v", "hvc1",
        "-force_key_frames", f"expr:eq(mod(n,{gop}),0)",
        "-bsf:v",
        "hevc_metadata=colour_primaries=1:transfer_characteristics=1:"
        "matrix_coefficients=1:video_full_range_flag=0",
    ]


def _x264(fps: int, bitrate_k: int, gop: int) -> list[str]:
    return [
        "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
        "-profile:v", "high", "-pix_fmt", "yuv420p",
        "-b:v", f"{bitrate_k}k", "-maxrate", f"{bitrate_k}k", "-bufsize", f"{bitrate_k}k",
        "-bf", "0", "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0",
        "-x264-params", "open-gop=0:repeat-headers=1",
        "-force_key_frames", f"expr:eq(mod(n,{gop}),0)",
        "-bsf:v",
        "h264_metadata=colour_primaries=1:transfer_characteristics=1:"
        "matrix_coefficients=1:video_full_range_flag=0",
    ]


def _set_option(args: list[str], key: str, value: str | None) -> list[str]:
    out: list[str] = []
    index = 0
    found = False
    while index < len(args):
        if args[index] == key and index + 1 < len(args):
            found = True
            if value is not None:
                out.extend([key, value])
            index += 2
            continue
        out.append(args[index])
        index += 1
    if value is not None and not found:
        out.extend([key, value])
    return out


def _chain_bsf(args: list[str], extra: str) -> list[str]:
    out = list(args)
    if "-bsf:v" in out:
        slot = out.index("-bsf:v") + 1
        out[slot] = out[slot] + "," + extra
    else:
        out.extend(["-bsf:v", extra])
    return out


def variant_args(variant: Variant, fps: int = 30) -> list[str]:
    gop = fps
    if variant.family == "nvenc-hevc":
        args = _nvenc("hevc_nvenc", fps, variant.bitrate_k, gop)
    elif variant.family == "nvenc-h264":
        args = _nvenc("h264_nvenc", fps, variant.bitrate_k, gop)
    elif variant.family == "x265":
        args = _x265(fps, variant.bitrate_k, gop)
    else:
        args = _x264(fps, variant.bitrate_k, gop)
    if variant.drop_bsf:
        args = _set_option(args, "-bsf:v", None)
    if variant.level:
        args = _set_option(args, "-level", variant.level)
    if variant.tier:
        args = _set_option(args, "-tier", variant.tier)
    if variant.refs:
        args = _set_option(args, "-refs", variant.refs)
    if variant.aud:
        args = _set_option(args, "-aud", variant.aud)
    if variant.max_slice is not None:
        args = _set_option(args, "-max_slice_size", variant.max_slice)
    if variant.rc:
        args = _set_option(args, "-rc", variant.rc)
    if variant.qp:
        args = _set_option(args, "-qp", variant.qp)
    if variant.rc == "constqp":
        for key in ("-b:v", "-maxrate", "-bufsize"):
            args = _set_option(args, key, None)
    if variant.buf_mult:
        args = _set_option(args, "-bufsize", f"{int(variant.bitrate_k * variant.buf_mult)}k")
    if variant.repeat_headers:
        args = _chain_bsf(args, "dump_extra=freq=keyframe")
    if variant.colorspace:
        args += [
            "-colorspace", "bt709", "-color_primaries", "bt709",
            "-color_trc", "bt709", "-color_range", "tv",
        ]
    return args


def catalog() -> list[Variant]:
    """Every named encoder setup. ``baseline`` matches the engine's HEVC line."""
    hevc = "nvenc-hevc"
    base = dict(width=3840, height=2160, codec="hevc", bitrate_k=25000, family=hevc)
    return [
        Variant("baseline", "vizengine hevc_nvenc p4 ll VBR 25 Mbit, no B-frames, GOP 30, BT.709 metadata", **base),
        Variant("level51", "baseline plus explicit -level 5.1 -tier main", level="5.1", tier="main", **base),
        Variant("refs1", "baseline plus -refs 1", refs="1", **base),
        Variant("aud", "baseline plus access-unit delimiters (-aud 1)", aud="1", **base),
        Variant("repeat-headers", "baseline plus dump_extra=freq=keyframe (parameter sets on every keyframe)",
                repeat_headers=True, **base),
        Variant("slice-single", "baseline, one slice (-max_slice_size 0)", max_slice="0", **base),
        Variant("slice-multi", "baseline with -max_slice_size 1200 so a picture is several slices",
                max_slice="1200", **base),
        Variant("cqp", "constant QP 28 instead of VBR", rc="constqp", qp="28", **base),
        Variant("cbr-buf2x", "CBR with a 2x rate-control buffer", rc="cbr", buf_mult=2, **base),
        Variant("vbr-buf2x", "baseline VBR but bufsize is 2x the cap (the engine uses 1x)", buf_mult=2, **base),
        Variant("br12", "2160p HEVC VBR capped at 12 Mbit/s", bitrate_k=12000, width=3840, height=2160,
                codec="hevc", family=hevc),
        Variant("br16", "2160p HEVC VBR capped at 16 Mbit/s", bitrate_k=16000, width=3840, height=2160,
                codec="hevc", family=hevc),
        Variant("br25", "2160p HEVC VBR capped at 25 Mbit/s (same rate as baseline)", **base),
        Variant("size-2160", "3840x2160 HEVC 25 Mbit/s", **base),
        Variant("size-1440", "2560x1440 HEVC 16 Mbit/s", width=2560, height=1440, codec="hevc",
                bitrate_k=16000, family=hevc),
        Variant("size-1080", "1920x1080 HEVC 9 Mbit/s", width=1920, height=1080, codec="hevc",
                bitrate_k=9000, family=hevc),
        Variant("size-1088", "1920x1088 alignment check, HEVC 9 Mbit/s", width=1920, height=1088,
                codec="hevc", bitrate_k=9000, family=hevc),
        Variant("x265", "libx265 ultrafast zerolatency 8-bit Main, 1080p, non-NVENC reference",
                width=1920, height=1080, codec="hevc", bitrate_k=9000, family="x265"),
        Variant("h264-1080", "H.264 High 1080p via the engine's h264_nvenc line (the control)",
                width=1920, height=1080, codec="h264", bitrate_k=10000, family="nvenc-h264"),
        Variant("colorspace-on", "baseline plus -colorspace bt709 (and the metadata bsf the engine already sets)",
                colorspace=True, **base),
        Variant("colorspace-off", "baseline with the BT.709 metadata bsf removed and no -colorspace",
                drop_bsf=True, **base),
        Variant("view-texture", "baseline, config.decoder.view=texture (screencap can see it)",
                decoder=(("view", "texture"),), **base),
        Variant("adaptive-off", "baseline, config.decoder.adaptive=false",
                decoder=(("adaptive", False),), **base),
        Variant("low-latency", "baseline, config.decoder.low_latency=true",
                decoder=(("low_latency", True),), **base),
        Variant("operating-rate", "baseline, config.decoder.operating_rate=30",
                decoder=(("operating_rate", 30),), **base),
        Variant("switch-2160", "2160p HEVC, adaptive in place; decode check one GOP after the epoch",
                decoder=(("adaptive", True),), check_early=True, seconds=8.0, **base),
        Variant("switch-1440", "1440p HEVC new epoch, same decoder, adaptive true; check right after the switch",
                width=2560, height=1440, codec="hevc", bitrate_k=16000, family=hevc,
                decoder=(("adaptive", True),), check_early=True, seconds=8.0),
        Variant("switch-2160-back", "back to 2160p HEVC, new epoch, adaptive true; check right after the switch",
                decoder=(("adaptive", True),), check_early=True, seconds=8.0, **base),
        # The same move seen through the texture path, so the check can read the decoder's output
        # on TVs whose surface detour reads back black (Fire OS 6).
        Variant("switch-2160-tex", "switch-2160 through config.decoder.view=texture",
                decoder=(("adaptive", True), ("view", "texture")), check_early=True, seconds=8.0, **base),
        Variant("switch-1440-tex", "switch-1440 through config.decoder.view=texture",
                width=2560, height=1440, codec="hevc", bitrate_k=16000, family=hevc,
                decoder=(("adaptive", True), ("view", "texture")), check_early=True, seconds=8.0),
        Variant("switch-2160-back-tex", "switch-2160-back through config.decoder.view=texture",
                decoder=(("adaptive", True), ("view", "texture")), check_early=True, seconds=8.0, **base),
        Variant("selftest", "libx264 640x360, local stand-in, not a TV result",
                width=640, height=360, codec="h264", bitrate_k=2000, family="x264",
                seconds=6.0, checks=2),
    ]


def find_variant(name: str) -> Variant:
    for variant in catalog():
        if variant.name == name:
            return variant
    known = ", ".join(item.name for item in catalog())
    raise SystemExit(f"unknown variant {name!r}. Known: {known}")


def find_font() -> str | None:
    for path in FONT_CANDIDATES:
        if os.path.isfile(path):
            return path
    return None


def source_graph(width: int, height: int, fps: int, font: str | None) -> str:
    """testsrc2, a scaled mandelbrot, a fine grid, a moving bar, and a frame counter.

    ``realtime`` holds the output to ``fps``, so a 12 s variant lasts about 12 s.
    """
    text = ""
    if font:
        size = max(18, height // 18)
        text = (
            f",drawtext=fontfile={font}:text='%{{n}}':fontsize={size}"
            f":x=w-tw-12:y=12:fontcolor=white:box=1:boxcolor=black@0.55"
        )
    return (
        f"testsrc2=size={width}x{height}:rate={fps}[t];"
        f"mandelbrot=size=160x90:rate={fps},scale={width}:{height}:flags=bilinear[m];"
        f"color=c=yellow:s={width}x3:r={fps}[line];"
        f"[t][m]blend=all_mode=average[mix];"
        f"[mix][line]overlay=x=0:y='H/2+H/2*sin(t*2)':format=auto,"
        f"drawgrid=width=8:height=8:thickness=1:color=white@0.28,"
        f"format=yuv420p{text},realtime,format=yuv420p[v]"
    )


def switch_names() -> list[str]:
    """The hub's mid-session ladder move: 2160p HEVC, 1440p HEVC, 2160p HEVC."""
    return ["switch-2160", "switch-1440", "switch-2160-back"]


def cuda_hwaccel() -> bool:
    try:
        proc = subprocess.run(
            ["ffmpeg", "-hide_banner", "-hwaccels"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return "cuda" in (proc.stdout or "")


def ffmpeg_cmd(variant: Variant, fps: int, seconds: float, font: str | None,
               source: Path | None = None, hwaccel: bool = False) -> list[str]:
    tail = [
        *variant_args(variant, fps),
        "-t", f"{seconds:.3f}",
        "-f", "mp4",
        "-movflags", "+frag_every_frame+empty_moov+default_base_moof",
        "-flush_packets", "1",
        "pipe:1",
    ]
    if source is None:
        return [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
            "-filter_complex", source_graph(variant.width, variant.height, fps, font),
            "-map", "[v]", "-an",
            *tail,
        ]
    # -re paces the file at its own rate. -stream_loop repeats it for a short master.
    head = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-re", "-stream_loop", "-1"]
    if hwaccel:
        head += ["-hwaccel", "cuda"]
    head += [
        "-i", str(source),
        "-vf", f"scale={variant.width}:{variant.height}:flags=bicubic,fps={fps},format=yuv420p",
        "-an",
    ]
    return head + tail


def pack_frame(epoch: int, seq: int, media_us: int, show_us: int, keyframe: bool,
               discontinuity: bool, payload: bytes) -> bytes:
    flags = (FLAG_KEY if keyframe else 0) | (FLAG_DISCONTINUITY if discontinuity else 0)
    header = struct.pack(
        ">BBHIqq", HEADER_LEN, flags, epoch & 0xFFFF, seq & 0xFFFFFFFF,
        int(media_us), int(show_us),
    )
    return header + payload


@dataclass
class RunState:
    hello: dict[str, Any]
    room: str
    epoch: int = 0
    seq: int = 0
    sent: int = 0
    ring: FrameRing = field(default_factory=lambda: FrameRing(window_s=8.0))
    picture: tuple[str, int, int] = ("h264", 0, 0)
    stats: dict[str, Any] = field(default_factory=dict)
    checks: list[dict[str, Any]] = field(default_factory=list)
    pending: set[int] = field(default_factory=set)
    next_id: int = 0
    variant: Variant | None = None
    mark_at: list[int] = field(default_factory=list)
    asked: int = 0
    stats_base: dict[str, Any] = field(default_factory=dict)
    stats_base_at: float = 0.0
    stats_during: int = 0
    send_rates: list[float] = field(default_factory=list)
    rate_window_start: float = 0.0
    rate_window_frames: int = 0
    pace_origin: float | None = None


def _cell(value: Any) -> str:
    text = "" if value is None else str(value)
    return text.replace("|", "/").replace("\n", " ")


def append_report(row: dict[str, Any]) -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    path = OUT_DIR / f"{stamp}-{row['variant']}.json"
    path.write_text(json.dumps(row, indent=2, sort_keys=True), encoding="utf-8")
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    if not REPORT.exists() or TABLE_HEAD not in REPORT.read_text(encoding="utf-8"):
        header = REPORT.read_text(encoding="utf-8") if REPORT.exists() else "# Decoder lab\n\n"
        REPORT.write_text(header.rstrip() + "\n\n" + TABLE_HEAD + "\n", encoding="utf-8")
    cells = [
        row.get("when", ""), row.get("variant", ""), row.get("size", ""), row.get("bitrate_k", ""),
        row.get("ok", ""), row.get("psnr", ""), row.get("bad_blocks", ""), row.get("reason", ""),
        row.get("send_fps", ""), row.get("recv_fps", ""), row.get("shown", ""),
        row.get("late_drop", ""), row.get("rendered_late", ""),
        row.get("decode_ms_p50", ""), row.get("decode_ms_p95", ""),
        row.get("resets", ""), row.get("decoder", ""), row.get("model", ""),
    ]
    with REPORT.open("a", encoding="utf-8") as handle:
        handle.write("| " + " | ".join(_cell(item) for item in cells) + " |\n")
    return path


def combine_checks(checks: list[dict[str, Any]]) -> dict[str, Any]:
    verdicts = [item.get("verdict") or {} for item in checks]
    if not verdicts:
        return {"ok": False, "psnr": None, "bad_blocks": 0, "reason": "no_checks", "conclusive": False}
    failures = [item for item in verdicts if item.get("conclusive") and not item.get("ok")]
    if failures:
        return max(failures, key=lambda item: int(item.get("bad_blocks") or 0))
    if all(item.get("ok") for item in verdicts):
        return min(verdicts, key=lambda item: float(item.get("psnr") or 0))
    motions = [item for item in verdicts if item.get("reason") == "motion"]
    return motions[0] if motions else verdicts[0]


class Lab:
    def __init__(self, variants: list[Variant], *, fps: int, seconds: float | None,
                 checks: int | None, font: str | None,
                 source: Path | None = None, hwaccel: bool = False) -> None:
        self.variants = variants
        self.fps = fps
        self.seconds = seconds
        self.checks = checks
        self.font = font
        self.source = source
        self.hwaccel = hwaccel
        self.results: list[dict[str, Any]] = []

    async def serve_socket(self, ws: Any, room: str) -> None:
        hello = await self._hello(ws)
        if hello is None:
            return
        state = RunState(hello=hello, room=room)
        reader = asyncio.create_task(self._read(ws, state), name="lab-read")
        try:
            await self._send(ws, _settings(room))
            await self._send(ws, _options())
            await self._send(ws, _state(room))
            pacer = asyncio.create_task(_state_loop(self, ws, room), name="lab-state")
            try:
                for variant in self.variants:
                    if ws.closed:
                        break
                    seconds = self.seconds if self.seconds is not None else variant.seconds
                    checks = self.checks if self.checks is not None else variant.checks
                    await drive(self, ws, state, variant, seconds, checks)
            finally:
                pacer.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await pacer
            await self._send(ws, {"type": "stop", "reason": "shutdown"})
        finally:
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reader
            if not ws.closed:
                with contextlib.suppress(Exception):
                    await ws.close(code=1001, message=b"lab done")

    async def _hello(self, ws: Any) -> dict[str, Any] | None:
        try:
            msg = await asyncio.wait_for(ws.receive(), timeout=5)
        except asyncio.TimeoutError:
            await ws.close(code=4001, message=b"hello timeout")
            return None
        if msg.type != __import__("aiohttp").WSMsgType.TEXT:
            await ws.close(code=4001, message=b"bad hello")
            return None
        try:
            data = json.loads(msg.data)
        except ValueError:
            await ws.close(code=4001, message=b"bad hello")
            return None
        if not isinstance(data, dict) or data.get("type") != "hello":
            await ws.close(code=4001, message=b"bad hello")
            return None
        protocol = data.get("protocol")
        if isinstance(protocol, int) and (protocol < 1 or protocol > 4):
            await self._send(ws, {
                "type": "error", "code": "unsupported_protocol",
                "message": "decoder lab speaks protocol 1 to 4",
            })
            await ws.close(code=4002, message=b"protocol")
            return None
        return data

    async def _read(self, ws: Any, state: RunState) -> None:
        from aiohttp import WSMsgType
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    await self._on_text(ws, state, msg.data)
                elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR):
                    break
        except asyncio.CancelledError:
            raise
        except Exception:
            return

    async def _on_text(self, ws: Any, state: RunState, raw: str) -> None:
        try:
            data = json.loads(raw)
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        kind = data.get("type")
        if kind == "ping":
            now = time.time_ns() // 1000
            await self._send(ws, {
                "type": "pong", "id": data.get("id"), "t0": data.get("t0"), "t1": now, "t2": now,
            })
        elif kind == "stats":
            state.stats = {key: value for key, value in data.items() if key != "type"}
            state.stats_during += 1
        elif kind == "set":
            await self._send(ws, {"type": "set_result", "id": data.get("id"), "ok": True})
        elif kind == "decode_check":
            await self._on_check(state, data)

    async def _on_check(self, state: RunState, data: dict[str, Any]) -> None:
        try:
            check_id = int(data.get("id"))
        except (TypeError, ValueError):
            check_id = -1
        state.pending.discard(check_id)
        snapshot = FrameRing(window_s=30.0, max_bytes=256 * 1024 * 1024)
        snapshot._aus = list(state.ring.aus)  # noqa: SLF001 — a frozen copy for the worker thread
        try:
            verdict = await asyncio.to_thread(check_message, data, snapshot, state.room, root=OUT_DIR)
        except Exception as exc:
            verdict = {"ok": False, "psnr": None, "bad_blocks": 0, "worst_block": None,
                       "reason": "decode_failed", "conclusive": False, "error": str(exc)}
        state.checks.append({"id": check_id, "verdict": verdict, "error": data.get("error")})
        brief = {k: verdict.get(k) for k in ("ok", "psnr", "bad_blocks", "reason")}
        transform = verdict.get("transform") if isinstance(verdict.get("transform"), dict) else None
        if transform:
            brief["det"] = transform.get("det")
            brief["swap"] = transform.get("channel_swap")
            brief["singular"] = transform.get("singular")
        print(f"CHECK {state.variant.name if state.variant else '?'} {json.dumps(brief)}", flush=True)

    async def _pending_clear(self, state: RunState) -> None:
        while state.pending:
            await asyncio.sleep(0.05)

    async def _send_config(self, ws: Any, state: RunState, config: Any, variant: Variant) -> bool:
        body: dict[str, Any] = {
            "type": "config",
            "protocol": 4,
            "room": state.room,
            "session": state.room,
            "epoch": state.epoch,
            "codec": config.codec,
            "mime": config.mime,
            "profile": config.profile,
            "width": config.width or variant.width,
            "height": config.height or variant.height,
            "fps": self.fps,
            "csd": [base64.b64encode(part).decode("ascii") for part in config.csd],
            "lead_ms": 400,
            "display_offset_ms": 0,
        }
        if variant.decoder:
            body["decoder"] = {key: value for key, value in variant.decoder}
        return await self._send(ws, body)

    async def _send(self, ws: Any, obj: dict[str, Any]) -> bool:
        if ws.closed:
            return False
        try:
            await ws.send_str(json.dumps(obj, separators=(",", ":")))
        except (ConnectionError, RuntimeError):
            return False
        return not ws.closed

    def _row(self, state: RunState, variant: Variant, failed: bool, stderr: bytes,
             elapsed: float) -> dict[str, Any]:
        verdict = combine_checks(state.checks)
        stats = state.stats
        client = state.hello.get("client") if isinstance(state.hello.get("client"), dict) else {}
        tv = _tv_stats(state, elapsed)
        check_keys = ("ok", "psnr", "bad_blocks", "reason", "conclusive", "transform")
        return {
            "when": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "variant": variant.name,
            "blurb": variant.blurb,
            "size": f"{variant.width}x{variant.height}",
            "bitrate_k": variant.bitrate_k,
            "codec": variant.codec,
            "ok": bool(verdict.get("ok")) and not failed,
            "psnr": verdict.get("psnr"),
            "bad_blocks": verdict.get("bad_blocks"),
            "worst_block": verdict.get("worst_block"),
            "reason": "encode_failed" if failed and not state.checks else verdict.get("reason"),
            "conclusive": verdict.get("conclusive"),
            "transform": verdict.get("transform"),
            "checks": [
                {k: (item.get("verdict") or {}).get(k) for k in check_keys}
                for item in state.checks
            ],
            "send_fps": tv["send_fps"],
            "send_fps_per_s": tv["send_fps_per_s"],
            "recv_fps": tv["recv_fps"],
            "shown": tv["shown"],
            "resets": tv["resets"],
            "late_drop": tv["late_drop"],
            "rendered_late": tv["rendered_late"],
            "decode_ms_p50": tv["decode_ms_p50"],
            "decode_ms_p95": tv["decode_ms_p95"],
            "decoder": tv["decoder"] or stats.get("decoder"),
            "model": client.get("model"),
            "sdk": client.get("sdk"),
            "frames_sent": state.sent,
            "encoder_tail": stderr.decode("utf-8", "replace")[-300:],
            "decoder_opts": dict(variant.decoder),
            "stats_samples": tv["stats_samples"],
        }


def _number(blob: dict[str, Any], key: str) -> float | None:
    value = blob.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _tv_stats(state: RunState, elapsed: float) -> dict[str, Any]:
    """Rates from the stats messages that arrived during this variant."""
    latest = state.stats or {}
    base = state.stats_base or {}
    recv_fps = None
    if state.stats_during:
        end = _number(latest, "received")
        start = _number(base, "received")
        span = max(0.001, time.monotonic() - state.stats_base_at) if state.stats_base_at else elapsed
        if end is not None and start is not None and span > 0:
            recv_fps = (end - start) / span
        elif end is not None and elapsed > 0 and not base:
            recv_fps = end / elapsed
    rates = state.send_rates
    return {
        "send_fps": round(sum(rates) / len(rates), 2) if rates else None,
        "send_fps_per_s": list(rates),
        "recv_fps": round(recv_fps, 2) if recv_fps is not None else None,
        "shown": latest.get("shown"),
        "late_drop": latest.get("dropped_late"),
        "rendered_late": latest.get("rendered_late"),
        "decode_ms_p50": latest.get("decode_ms_p50"),
        "decode_ms_p95": latest.get("decode_ms_p95"),
        "resets": latest.get("resets"),
        "decoder": latest.get("decoder"),
        "stats_samples": state.stats_during,
    }


def _marks(frames: int, checks: int, *, early: bool = False, fps: int = 30) -> list[int]:
    if checks <= 0 or frames <= 0:
        return []
    if early:
        # One GOP in, so the check sees the picture from the new epoch.
        first = max(1, min(frames, max(int(fps), 8)))
        if checks == 1:
            return [first]
        later = [max(1, int(frames * (index + 1) / (checks + 1))) for index in range(checks)]
        marks = [first]
        for mark in later:
            if mark > marks[-1]:
                marks.append(mark)
        return marks[:checks]
    if checks == 1:
        return [max(1, frames // 2)]
    return [max(1, int(frames * (index + 1) / (checks + 1))) for index in range(checks)]


def _settings(room: str) -> dict[str, Any]:
    return {
        "type": "settings", "room": room,
        "values": {
            "preset": "soft-ribbons", "overlay": "none", "colors": [],
            "brightness": 0.8, "lyric_offset_ms": 0, "showing": True,
        },
    }


def _options() -> dict[str, Any]:
    return {
        "type": "options",
        "presets": [{
            "id": "soft-ribbons", "name": "Soft Ribbons With Slow Colour Waves",
            "description": "Lab placeholder.", "universal": True, "flash": "low",
            "overlays": ["lyrics", "icon", "none"],
        }],
        "overlays": [{"id": "none", "name": "None"}],
        "colors": {"count": 4, "swatches": []},
        "brightness": {"min": 0.0, "max": 1.0, "step": 0.05},
        "lyric_offset_ms": {"min": -2000, "max": 2000, "step": 50},
    }


def _state(room: str) -> dict[str, Any]:
    return {
        "type": "state", "room": room, "status": "playing",
        "track": {"title": "Decoder lab", "artist": "tv-visualizer", "album": "", "duration": 12.0, "image": None},
        "position": 0.0, "playing": True, "audio_mode": "demo", "source": "decoder-lab",
        "preset_name": "Decoder lab", "lyrics": "none", "viewers": 1,
    }


async def drive(lab: Lab, ws: Any, state: RunState, variant: Variant, seconds: float, checks: int) -> bool:
    """Encode one variant and send it. Returns True when ffmpeg produced nothing usable."""
    state.variant = variant
    state.epoch += 1
    state.seq = 0
    state.sent = 0
    state.asked = 0
    state.checks = []
    state.pending = set()
    frames = max(1, int(round(seconds * lab.fps)))
    state.mark_at = _marks(frames, checks, early=variant.check_early, fps=lab.fps)
    state.stats_base = dict(state.stats)
    state.stats_base_at = time.monotonic()
    state.stats_during = 0
    state.send_rates = []
    state.rate_window_frames = 0
    state.rate_window_start = 0.0
    state.pace_origin = None
    started = time.monotonic()
    use_cuda = bool(lab.hwaccel and lab.source is not None)
    cmd = ffmpeg_cmd(variant, lab.fps, seconds + 0.4, lab.font, lab.source, use_cuda)
    source_note = f" source={lab.source.name}" if lab.source is not None else ""
    print(
        f"VARIANT {variant.name} {variant.width}x{variant.height} {seconds:.0f}s "
        f"epoch={state.epoch}{source_note}",
        flush=True,
    )
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    failed = await _read_ffmpeg(lab, ws, state, proc, variant)
    stderr = await _finish_ffmpeg(proc)
    if failed and state.sent == 0 and use_cuda:
        print(f"ENCODE {variant.name}: cuda decode failed, retrying on the CPU", flush=True)
        cmd = ffmpeg_cmd(variant, lab.fps, seconds + 0.4, lab.font, lab.source, False)
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        failed = await _read_ffmpeg(lab, ws, state, proc, variant)
        stderr += await _finish_ffmpeg(proc)
    if state.pending:
        try:
            await asyncio.wait_for(lab._pending_clear(state), timeout=10)
        except asyncio.TimeoutError:
            pass
    if failed and not state.checks:
        tail = stderr.decode("utf-8", "replace")[-400:]
        print(f"ENCODE {variant.name} failed: {tail}", flush=True)
    if state.rate_window_frames and state.rate_window_start:
        tail_s = time.monotonic() - state.rate_window_start
        if tail_s >= 0.4:
            fps = state.rate_window_frames / tail_s
            state.send_rates.append(round(fps, 2))
            print(f"SEND {variant.name} {fps:.1f} fps", flush=True)
    row = lab._row(state, variant, failed, stderr, time.monotonic() - started)
    path = append_report(row)
    lab.results.append(row)
    print(f"RESULT {path}", flush=True)
    return failed


async def _read_ffmpeg(lab: Lab, ws: Any, state: RunState, proc: asyncio.subprocess.Process,
                       variant: Variant) -> bool:
    splitter = BoxSplitter()
    assembler = FragmentAssembler()
    config = None
    assert proc.stdout is not None
    try:
        while True:
            chunk = await proc.stdout.read(1 << 16)
            if not chunk:
                break
            for kind, box in splitter.feed(chunk):
                fragment = assembler.push(kind, box)
                if config is None and assembler.init is not None:
                    config = parse_init(assembler.init)
                    state.picture = (
                        config.codec, config.width or variant.width, config.height or variant.height,
                    )
                    if not await lab._send_config(ws, state, config, variant):
                        return True
                if fragment is None or config is None:
                    continue
                try:
                    units = fragment_to_access_units(fragment.data, config)
                except Exception as exc:
                    print(f"AU {variant.name}: {exc}", flush=True)
                    continue
                for unit in units:
                    if not await _send_au(lab, ws, state, unit):
                        return True
                    await _maybe_request(lab, ws, state)
    except Mp4Error as exc:
        print(f"MP4 {variant.name}: {exc}", flush=True)
        return True
    return config is None or state.sent == 0


async def _finish_ffmpeg(proc: asyncio.subprocess.Process) -> bytes:
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
    stderr = b""
    if proc.stderr is not None:
        with contextlib.suppress(Exception):
            stderr = await proc.stderr.read()
    with contextlib.suppress(Exception):
        await proc.wait()
    return stderr


async def _note_send_rate(state: RunState) -> None:
    now = time.monotonic()
    if state.rate_window_start <= 0:
        state.rate_window_start = now
        state.rate_window_frames = 0
    state.rate_window_frames += 1
    elapsed = now - state.rate_window_start
    if elapsed < 1.0:
        return
    fps = state.rate_window_frames / elapsed
    state.send_rates.append(round(fps, 2))
    name = state.variant.name if state.variant is not None else "?"
    print(f"SEND {name} {fps:.1f} fps", flush=True)
    state.rate_window_start = now
    state.rate_window_frames = 0


async def _send_au(lab: Lab, ws: Any, state: RunState, unit: Any) -> bool:
    if ws.closed:
        return False
    now = time.monotonic()
    if state.pace_origin is None:
        state.pace_origin = now
    delay = state.pace_origin + (state.sent / float(lab.fps)) - time.monotonic()
    if delay > 0.001:
        await asyncio.sleep(delay)
    show = time.time_ns() // 1000 + 300_000
    first = state.seq == 0 and state.epoch == 1
    # A later epoch is a stream switch: the discontinuity bit stays clear.
    packet = pack_frame(
        state.epoch, state.seq, int(unit.media_us), show, bool(unit.keyframe), first, bytes(unit.payload),
    )
    try:
        await ws.send_bytes(packet)
    except (ConnectionError, RuntimeError):
        return False
    codec, width, height = state.picture
    state.ring.add(KeptAU(
        epoch=state.epoch, media_us=int(unit.media_us), show_us=show, keyframe=bool(unit.keyframe),
        payload=bytes(unit.payload), codec=codec or "h264", width=int(width), height=int(height),
        sent_at=time.time(),
    ))
    state.seq = (state.seq + 1) & 0xFFFFFFFF
    state.sent += 1
    await _note_send_rate(state)
    return True


async def _maybe_request(lab: Lab, ws: Any, state: RunState) -> None:
    if state.asked >= len(state.mark_at):
        return
    if state.sent < state.mark_at[state.asked]:
        return
    state.next_id += 1
    check_id = state.next_id
    state.pending.add(check_id)
    state.asked += 1
    width = state.picture[1] or 960
    height = state.picture[2] or 540
    await lab._send(ws, {
        "type": "decode_check_request",
        "id": check_id,
        "count": 3,
        "spacing_ms": 500,
        "width": min(960, width),
        "height": min(540, height),
        "hold_ms": 3000,
    })


async def _state_loop(lab: Lab, ws: Any, room: str) -> None:
    while not ws.closed:
        await asyncio.sleep(2.0)
        if not await lab._send(ws, _state(room)):
            return


def _bindable(host: str, port: int) -> bool:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


def _port_message(host: str, port: int) -> str:
    return (
        f"port {port} on {host} is already in use. "
        "The decoder lab defaults to 8792 because 8791 is taken by another local service. "
        "Pass --port with a free port. Port 8787 is the real hub and is refused."
    )


def _free_port(start: int = DEFAULT_PORT) -> int | None:
    for port in range(start, start + 16):
        if port == REAL_HUB_PORT:
            continue
        if _bindable("127.0.0.1", port):
            return port
    return None


async def _main_async(args: argparse.Namespace) -> int:
    if args.port == REAL_HUB_PORT:
        print("refusing port 8787; that is the real hub", file=sys.stderr)
        return 2
    if not _bindable(args.host, args.port):
        print(_port_message(args.host, args.port), file=sys.stderr)
        return 2
    if args.switch:
        names = switch_names()
    else:
        names = [part.strip() for part in (args.matrix or args.variant).split(",") if part.strip()]
    variants = [find_variant(name) for name in names]
    source = Path(args.source) if args.source else None
    if source is not None and not source.is_file():
        print(f"source file not found: {source}", file=sys.stderr)
        return 2
    hwaccel = bool(source is not None and cuda_hwaccel())
    lab = Lab(
        variants, fps=args.fps, seconds=args.seconds, checks=args.checks, font=find_font(),
        source=source, hwaccel=hwaccel,
    )
    from aiohttp import web

    async def info(_request: Any) -> Any:
        return web.json_response({
            "service": "tv-visualizer",
            "protocol": 4,
            "min_protocol": 1,
            "rooms": ["living_room", "bedroom", "patio"],
            "stream": "/tv/stream",
            "hub_version": "decoder-lab",
            "lab": True,
        })

    done = asyncio.Event()

    async def stream(request: Any) -> Any:
        ws = web.WebSocketResponse(heartbeat=10.0, autoping=True, max_msg_size=16 * 1024 * 1024)
        await ws.prepare(request)
        room = request.query.get("room") or "bedroom"
        try:
            await lab.serve_socket(ws, room.strip() or "bedroom")
        finally:
            if args.once:
                done.set()
        return ws

    app = web.Application()
    app.router.add_get("/tv/info", info)
    app.router.add_get("/tv/stream", stream)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, args.host, args.port)
    try:
        await site.start()
    except OSError as exc:
        print(_port_message(args.host, args.port), file=sys.stderr)
        print(str(exc), file=sys.stderr)
        await runner.cleanup()
        return 2
    print(f"listening {args.host}:{args.port}", flush=True)
    try:
        if args.once:
            await done.wait()
        else:
            while True:
                await asyncio.sleep(3600)
    finally:
        await runner.cleanup()
    return 0


def _one_selftest(port: int, inject: bool) -> dict[str, Any]:
    """Run one lab session and return its result row. The log is a file, not a pipe."""
    python = sys.executable
    script = str(Path(__file__).resolve())
    client = str(Path(__file__).resolve().parent / "decoder_lab_client.py")
    log_path = OUT_DIR / f"selftest-{int(inject)}.log"
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    log = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [python, script, "--variant", "selftest", "--host", "127.0.0.1", "--port", str(port),
         "--once", "--seconds", "6"],
        stdout=log, stderr=subprocess.STDOUT, text=True,
    )
    started = time.time()
    while time.time() - started < 20:
        text = log_path.read_text(encoding="utf-8")
        if "listening" in text:
            break
        if proc.poll() is not None:
            break
        time.sleep(0.1)
    else:
        proc.kill()
        log.close()
        raise RuntimeError("lab did not start\n" + log_path.read_text(encoding="utf-8")[-800:])
    command = [python, client, "--hub", f"http://127.0.0.1:{port}", "--seconds", "40"]
    if inject:
        command.append("--inject-green")
    ran = subprocess.run(command, capture_output=True, text=True, timeout=50)
    try:
        proc.wait(timeout=25)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
    log.close()
    text = log_path.read_text(encoding="utf-8")
    if ran.returncode != 0:
        raise RuntimeError(f"client exit {ran.returncode}\n{ran.stdout}\n{ran.stderr}\n{text[-800:]}")
    result_path = ""
    for line in text.splitlines():
        if line.startswith("RESULT "):
            result_path = line.split(None, 1)[1].strip()
    if not result_path or not Path(result_path).is_file():
        raise RuntimeError("no result json\n" + text[-800:])
    return json.loads(Path(result_path).read_text(encoding="utf-8"))


def selftest() -> int:
    """Software loopback: a clean client must pass, green lines must fail."""
    port = _free_port(DEFAULT_PORT)
    if port is None:
        print("selftest: no free port from 8792 up", file=sys.stderr)
        return 2
    try:
        clean = _one_selftest(port, inject=False)
        green = _one_selftest(port, inject=True)
    except (RuntimeError, subprocess.TimeoutExpired, OSError) as exc:
        print(f"selftest failed: {exc}", file=sys.stderr)
        return 1
    print(f"selftest clean: ok={clean.get('ok')} reason={clean.get('reason')} psnr={clean.get('psnr')} bad_blocks={clean.get('bad_blocks')}")
    print(f"selftest green: ok={green.get('ok')} reason={green.get('reason')} psnr={green.get('psnr')} bad_blocks={green.get('bad_blocks')}")
    if not clean.get("ok"):
        print("selftest: a clean thumbnail was rejected", file=sys.stderr)
        return 1
    if green.get("ok") or "green" not in str(green.get("reason")):
        print("selftest: green lines were not caught", file=sys.stderr)
        return 1
    print("selftest ok")
    return 0


def _drain(stream: Any, bucket: list[bytes]) -> None:
    try:
        bucket.append(stream.read())
    except Exception:
        bucket.append(b"")


def record_source(dest: Path, seconds: float, song: str, demo: bool, look: str, start: float) -> int:
    """Run vizengine.render the way RoomEngine does, and remux stdout to mkv.

    The engine's encoder has no constant-QP flag, so the master is HEVC VBR at
    ``RECORD_BITRATE_K`` (a near-lossless cap; qp 16 at 2160p30 is this kind of
    rate). Stdin stays open so an EOF does not quit the engine. Nothing binds
    port 8787.
    """
    dest = Path(dest)
    if dest.exists() and dest.is_dir():
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        dest = dest / f"source-{stamp}.mkv"
    if dest.suffix.lower() not in (".mkv", ".mp4"):
        dest = dest.with_suffix(".mkv")
    dest.parent.mkdir(parents=True, exist_ok=True)
    cache = ROOT / "out" / "livecache"
    songs = sorted(path.name for path in cache.iterdir() if path.is_dir()) if cache.is_dir() else []
    print("livecache:", ", ".join(songs) or "(none)", flush=True)
    cmd = [
        sys.executable, "-u", "-m", "vizengine.render",
        "--width", "3840", "--height", "2160", "--fps", "30",
        "--look", look or "tidewater",
        "--codec", "hevc_nvenc",
        "--renditions", f"3840x2160@{RECORD_BITRATE_K}",
        "--seconds", f"{seconds:.3f}",
    ]
    if start > 0:
        cmd += ["--start", f"{start:.3f}"]
    if song and demo:
        print("pass either --song or --demo, not both", file=sys.stderr)
        return 2
    if song:
        cmd += ["--song", song]
    elif demo:
        cmd += ["--demo"]
    elif DEFAULT_SONG.is_dir():
        cmd += ["--song", str(DEFAULT_SONG)]
        print(f"song {DEFAULT_SONG} (lively captured track; pass --song or --demo to override)", flush=True)
    else:
        cmd += ["--demo"]
        print("no default song on disk; recording the demo", flush=True)
    print("RECORD " + " ".join(cmd), flush=True)
    raw = dest.with_suffix(".fmp4")
    stderr: list[bytes] = []
    with raw.open("wb") as out:
        proc = subprocess.Popen(
            cmd, cwd=str(ROOT), stdin=subprocess.PIPE, stdout=out, stderr=subprocess.PIPE,
        )
        thread = threading.Thread(target=_drain, args=(proc.stderr, stderr), daemon=True)
        thread.start()
        try:
            code = proc.wait(timeout=seconds + 180)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
            thread.join(timeout=5)
            print("record: the engine did not exit", file=sys.stderr)
            return 1
        thread.join(timeout=5)
        if proc.stdin is not None:
            with contextlib.suppress(Exception):
                proc.stdin.close()
    tail = (stderr[0] if stderr else b"").decode("utf-8", "replace")
    if code != 0 or raw.stat().st_size < 4096:
        print(f"record failed ({code}): {tail[-600:]}", file=sys.stderr)
        return 1
    remux = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(raw), "-c", "copy", str(dest)],
        capture_output=True, text=True, timeout=120, check=False,
    )
    raw.unlink(missing_ok=True)
    if remux.returncode != 0 or not dest.is_file():
        print(f"remux failed: {remux.stderr[-400:]}", file=sys.stderr)
        return 1
    print(f"RECORDED {dest} ({dest.stat().st_size} bytes)", flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="TV decoder lab hub (port 8792)")
    parser.add_argument("--list", action="store_true", help="print variant names and exit")
    parser.add_argument("--variant", default="baseline")
    parser.add_argument("--matrix", default="", help="comma-separated variant names, one connection")
    parser.add_argument("--switch", action="store_true",
                        help="2160p HEVC, then 1440p HEVC, then 2160p, adaptive in place, check after each")
    parser.add_argument("--source", default="", help="video file to loop (-re, -stream_loop -1) and re-encode")
    parser.add_argument("--record-source", default="", metavar="OUT",
                        help="record the render engine to this mkv and exit (does not bind a port)")
    parser.add_argument("--song", default="", help="with --record-source: out/livecache/<slug>")
    parser.add_argument("--demo", action="store_true", help="with --record-source: the engine's demo song")
    parser.add_argument("--look", default="tidewater", help="with --record-source: engine look id")
    parser.add_argument("--start", type=float, default=0.0, help="with --record-source: song start, seconds")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--seconds", type=float, default=None, help="override each variant's length; record length")
    parser.add_argument("--checks", type=int, default=None)
    parser.add_argument("--fps", type=int, default=30)
    parser.add_argument("--once", action="store_true", help="exit after the first TV disconnects")
    parser.add_argument("--selftest", action="store_true", help="loopback with decoder_lab_client.py")
    args = parser.parse_args()
    if args.list:
        for variant in catalog():
            print(f"{variant.name:16} {variant.width}x{variant.height:<9} {variant.codec:4} {variant.blurb}")
        return 0
    if args.selftest:
        return selftest()
    if args.record_source:
        seconds = 60.0 if args.seconds is None else float(args.seconds)
        return record_source(Path(args.record_source), seconds, args.song, args.demo, args.look, args.start)
    if args.port == REAL_HUB_PORT:
        print("refusing port 8787; that is the real hub", file=sys.stderr)
        return 2
    try:
        return asyncio.run(_main_async(args))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
