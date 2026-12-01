"""Stand-in for ``vizengine.render`` that honours the same process contract.

stdout  : fragmented MP4 (written directly by ffmpeg, which inherits our stdout)
stdin   : JSON control lines
stderr  : log text, plus status JSON lines prefixed with "@@ "

The picture is ffmpeg's testsrc2 with a small status patch in the corner that
this process draws and paces in real time, so every output frame has a known
intended show time (frame i is written at t0 + i/fps and is meant to be shown
LEAD seconds later).  The patch flashes white for the frames whose show time
falls in the first tenth of each wall-clock second, which makes it possible to
check browser sync by eye or with a camera.
"""

from __future__ import annotations

import argparse
import colorsys
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time

LEAD = 0.6
PW, PH = 64, 36  # status patch size before upscaling

LOOKS = [
    ("auto", "Auto", "Picks one of the eight looks for each song, from its lyrics and tempo.", True),
    ("tidewater", "Tidewater", "Dream-pop and ballads: words condense, pour into each other and drift off downstream.", True),
    ("pressure-drop", "Pressure Drop", "Dance: huge letters are windows onto a second visual; the hook floods the screen.", True),
    ("rapids", "Rapids", "Hip-hop: tight word cards replaced in place, each leaving a ghost the visual shreds.", True),
    ("marquee", "Marquee", "Bright quirky pop: a new little composition per phrase with one loud payoff word.", True),
    ("glasswork", "Glasswork", "Letters of refractive glass; the flow visibly parts around the words.", True),
    ("low-lamp", "Low Lamp", "Late night: one small quiet line that forms and evaporates.", True),
    ("drift", "Drift", "No lyrics. Calm, slow, dark-to-jewel ambient visuals.", False),
    ("portal", "Portal", "No lyrics. A beat-reactive liquid window onto a second visual.", False),
]
LOOK_IDS = [l[0] for l in LOOKS]


def status(obj: dict) -> None:
    sys.stderr.write("@@ " + json.dumps(obj, separators=(",", ":")) + "\n")
    sys.stderr.flush()


def log(msg: str) -> None:
    sys.stderr.write(f"fake-engine: {msg}\n")
    sys.stderr.flush()


class State:
    def __init__(self, look: str, demo: bool) -> None:
        self.lock = threading.Lock()
        self.look = look
        self.source = "demo" if demo else "live"
        self.dials: dict = {}
        self.palette = None
        self.lyrics = True
        self.overlay = {"mode": "lyrics", "icon": "badge", "count": 1, "distort": 0.35,
                        "corner": "flood", "color": "random"}
        self.icon_tests = 0
        self.offset_ms = 0.0
        self.transport = {"playing": False, "position": 0.0, "at": time.time(), "track_id": None}
        self.score = None
        self.tier = "none"
        self.pcm_last = 0.0
        self.pcm_msgs = 0
        self.preset_n = 0
        self.quit = False

    def song_time(self, show_wall: float) -> float:
        if self.source == "demo":
            return show_wall % 180.0
        tr = self.transport
        if not tr.get("playing"):
            return float(tr.get("position") or 0.0)
        return float(tr.get("position") or 0.0) + (show_wall - float(tr.get("at") or show_wall)) + self.offset_ms / 1000.0


def control_reader(state: State) -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            log("bad control line")
            continue
        kind = msg.get("type")
        with state.lock:
            if kind == "source":
                state.source = msg.get("mode", "demo")
            elif kind == "transport":
                state.transport = msg
            elif kind == "score":
                state.score = msg.get("score")
                state.tier = (state.score or {}).get("tier", "none")
            elif kind == "pcm":
                state.pcm_last = time.time()
                state.pcm_msgs += 1
            elif kind == "look":
                if msg.get("id") in LOOK_IDS:
                    state.look = msg["id"]
            elif kind == "dials":
                state.dials.update(msg.get("values") or {})
            elif kind == "palette":
                state.palette = msg.get("colors")
            elif kind == "lyrics":
                state.lyrics = bool(msg.get("enabled"))
            elif kind == "overlay":
                # the test pattern draws no overlay; the fields are kept and echoed in the stats
                for key in ("mode", "icon", "count", "distort", "corner", "color"):
                    if msg.get(key) is not None:
                        state.overlay[key] = msg[key]
                if msg.get("mode") in ("lyrics", "icons", "off"):
                    state.lyrics = msg["mode"] == "lyrics"
            elif kind == "icon_test":
                state.icon_tests += 1
            elif kind == "offset":
                state.offset_ms = float(msg.get("ms") or 0)
            elif kind == "next_preset":
                state.preset_n += 1
            elif kind == "quit":
                state.quit = True
        if kind not in ("pcm", "transport", "score"):
            log(f"control {kind}")
    state.quit = True  # stdin closed: parent is gone


def ffmpeg_cmd(width: int, height: int, fps: int, fd: int, encoder: str, out_fd: int = 1,
                bitrate_k: int = 16000, align_gop: bool = False) -> list[str]:
    scale = max(2, width // 6 // PW)
    margin = max(8, width // 48)
    graph = (
        f"[0:v]scale={PW * scale}:{PH * scale}:flags=neighbor[p];"
        f"[1:v][p]overlay=W-w-{margin}:H-h-{margin}:shortest=1,format=yuv420p[v]"
    )
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-fflags", "nobuffer", "-probesize", "32", "-analyzeduration", "0",
        "-f", "rawvideo", "-pix_fmt", "rgb0", "-s", f"{PW}x{PH}", "-framerate", str(fps), "-i", f"pipe:{fd}",
        "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate={fps}",
        "-filter_complex", graph, "-map", "[v]",
    ]
    rate = "16M" if bitrate_k == 16000 else f"{int(bitrate_k)}k"
    if encoder == "h264_nvenc":
        cmd += ["-c:v", "h264_nvenc", "-preset", "p4", "-tune", "ull", "-rc", "cbr", "-b:v", rate,
                "-bf", "0", "-g", str(fps), "-zerolatency", "1"]
    else:
        buf = "8M" if bitrate_k == 16000 else f"{max(int(bitrate_k) // 2, 50)}k"
        cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-b:v", rate,
                "-maxrate", rate, "-bufsize", buf, "-bf", "0", "-g", str(fps)]
    if align_gop:
        cmd += ["-keyint_min", str(fps), "-sc_threshold", "0"]
    cmd += ["-f", "mp4", "-movflags", "+frag_every_frame+empty_moov+default_base_moof",
            "-flush_packets", "1", "pipe:1" if out_fd == 1 else f"pipe:{out_fd}"]
    return cmd


def rendition_list(args: argparse.Namespace) -> list[tuple[int, int, int, int]]:
    """(width, height, bitrate_k, output fd). Fd 1 is this process's stdout."""
    if not args.renditions:
        return [(args.width, args.height, 16000, 1)]
    specs: list[tuple[int, int, int]] = []
    for part in str(args.renditions).split(","):
        match = re.fullmatch(r"(\d+)x(\d+)@(\d+)", part.strip())
        if not match:
            raise SystemExit(f"bad rendition {part!r}; want WxH@KBPS")
        specs.append((int(match.group(1)), int(match.group(2)), int(match.group(3))))
    fds = [int(x) for x in str(args.rendition_fds or "").split(",") if x.strip()]
    if len(fds) != len(specs) - 1:
        raise SystemExit("--rendition-fds must list one fd per rendition after the first")
    listed = [(specs[0][0], specs[0][1], specs[0][2], 1)]
    for spec, fd in zip(specs[1:], fds):
        listed.append((spec[0], spec[1], spec[2], fd))
    return listed


def emit_renditions(renditions: list[tuple[int, int, int, int]], encoder: str, fps: int) -> None:
    status({
        "type": "renditions",
        "list": [
            {"index": i, "width": w, "height": h, "bitrate_k": kbps, "codec": encoder, "fd": fd}
            for i, (w, h, kbps, fd) in enumerate(renditions)
        ],
        "gop": fps,
    })


def patch_frame(state: State, show_wall: float) -> bytes:
    with state.lock:
        look_i = LOOK_IDS.index(state.look) if state.look in LOOK_IDS else 0
        song = state.song_time(show_wall)
        lyrics = state.lyrics
        live_audio = time.time() - state.pcm_last < 2.0
        pal = state.palette
    frac = show_wall - int(show_wall)
    if frac < 0.1:
        r, g, b = 255, 255, 255
    elif pal:
        h = pal[int(show_wall) % len(pal)].lstrip("#")
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    else:
        r, g, b = (int(c * 255) for c in colorsys.hsv_to_rgb(look_i / 8.0, 0.75, 0.55))
    row = bytearray(bytes((r, g, b, 0)) * PW)
    frame = bytearray(row * PH)
    # a marker that sweeps once every 4 s of song time
    x = int((song % 4.0) / 4.0 * PW) % PW
    for y in range(PH):
        frame[(y * PW + x) * 4:(y * PW + x) * 4 + 3] = b"\x00\x00\x00"
    # top row: lyrics flag, bottom row: live audio flag
    if lyrics:
        frame[0:PW * 4] = bytes((255, 220, 120, 0)) * PW
    if live_audio:
        frame[(PH - 1) * PW * 4:] = bytes((120, 255, 160, 0)) * PW
    return bytes(frame)


def run(args: argparse.Namespace) -> int:
    state = State(args.look, args.demo)
    threading.Thread(target=control_reader, args=(state,), daemon=True).start()
    renditions = rendition_list(args)
    # One small stream keeps the old nvenc-then-libx264 order. A preview ladder puts
    # NVENC on rendition 0 only (one session, as before) and libx264 on the rest, so
    # the stand-in does not take every encoder the real engine needs. Tiny test
    # ladders stay on libx264 entirely.
    if len(renditions) == 1:
        if args.codec in ("h264_nvenc", "libx264"):
            plans: list[list[str]] = [[args.codec]] if args.codec == "libx264" else [[args.codec], ["libx264"]]
        else:
            plans = [["h264_nvenc"], ["libx264"]]
    elif renditions[0][0] >= 1280 and args.codec != "libx264":
        rest = ["libx264"] * (len(renditions) - 1)
        plans = [["h264_nvenc", *rest], ["libx264"] * len(renditions)]
    else:
        plans = [["libx264"] * len(renditions)]
    status({"type": "looks", "looks": [{"id": i, "name": n, "description": d, "lyrics": ly} for i, n, d, ly in LOOKS]})
    emit_renditions(renditions, plans[0][0], args.fps)
    status({"type": "icons", "icons": [{"id": "badge", "name": "TV badge", "builtin": True}], "default": "badge"})

    for plan in plans:
        encoder = plan[0]
        started = _start_encoders(renditions, plan, args.fps, align=len(renditions) > 1)
        if started is None:
            log(f"{encoder} failed to start; trying next encoder")
            continue
        emit_renditions(renditions, encoder, args.fps)
        log(f"ffmpeg started with {encoder} ({len(renditions)} rendition{'s' if len(renditions) != 1 else ''})")
        ok = pump(state, args, started, encoder)
        _stop_encoders(started)
        if ok or state.quit:
            return 0
        log(f"{encoder} failed to run; trying next encoder")
    return 1


def _start_encoders(renditions: list[tuple[int, int, int, int]], encoder: str | list[str], fps: int,
                    align: bool) -> list[tuple[subprocess.Popen, int]] | None:
    started: list[tuple[subprocess.Popen, int]] = []
    encoders = encoder if isinstance(encoder, list) else [encoder] * len(renditions)
    try:
        for (width, height, bitrate_k, out_fd), enc in zip(renditions, encoders):
            read_fd, write_fd = os.pipe()
            try:
                fcntl.fcntl(write_fd, fcntl.F_SETPIPE_SZ, 1 << 20)
            except OSError:
                pass
            pass_fds = [read_fd] if out_fd == 1 else [read_fd, out_fd]
            proc = subprocess.Popen(
                ffmpeg_cmd(width, height, fps, read_fd, enc, out_fd, bitrate_k, align),
                stdin=subprocess.DEVNULL,
                stdout=sys.stdout.fileno() if out_fd == 1 else subprocess.DEVNULL,
                stderr=sys.stderr.fileno(), pass_fds=tuple(pass_fds),
            )
            os.close(read_fd)
            started.append((proc, write_fd))
    except OSError as err:
        log(f"could not start ffmpeg: {err}")
        _stop_encoders(started)
        return None
    return started


def _stop_encoders(started: list[tuple[subprocess.Popen, int]]) -> None:
    for proc, write_fd in started:
        try:
            os.close(write_fd)
        except OSError:
            pass
        if proc.poll() is None:
            proc.terminate()
    for proc, _write_fd in started:
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()


def pump(state: State, args: argparse.Namespace, started: list[tuple[subprocess.Popen, int]], encoder: str) -> bool:
    """Write paced frames. Returns False when ffmpeg died early (encoder unusable)."""
    fps = args.fps
    t0 = time.time()
    i = 0
    last_status = 0.0
    work = 0.0
    while not state.quit:
        due = t0 + i / fps
        now = time.time()
        if due > now:
            time.sleep(due - now)
        elif now - due > 1.0:
            # fell far behind (machine suspended?): re-base rather than burst
            t0 += now - due
            due = now
        show_wall = t0 + i / fps + LEAD
        t_a = time.perf_counter()
        frame = patch_frame(state, show_wall)
        try:
            for proc, wfd in started:
                os.write(wfd, frame)
                if proc.poll() is not None:
                    return i > fps * 2
        except (BrokenPipeError, OSError):
            return i > fps * 2
        work = 0.9 * work + 0.1 * (time.perf_counter() - t_a)
        if due - last_status >= 1.0:
            last_status = due
            with state.lock:
                st = {
                    "type": "stats", "fps": float(fps), "frame_ms": round(work * 1000, 3),
                    "look": "tidewater" if state.look == "auto" else state.look,
                    "look_mode": "auto" if state.look == "auto" else "pinned",
                    "preset_a": f"testsrc2 #{state.preset_n}", "preset_b": None, "tier": state.tier,
                    "dials": state.dials, "track_id": state.transport.get("track_id"),
                    "engine": "fake", "encoder": encoder, "source": state.source,
                    "song_time": round(state.song_time(show_wall), 3),
                    "pcm": time.time() - state.pcm_last < 2.0,
                    "overlay": state.overlay.get("mode"), "icon": state.overlay.get("icon"),
                    "icon_count": state.overlay.get("count"), "icon_distort": state.overlay.get("distort"),
                    "icon_corner": state.overlay.get("corner"), "icon_color": state.overlay.get("color"),
                    "icon_tests": state.icon_tests,
                }
            status({"type": "sync", "media_time": i / fps, "show_wall": show_wall})
            status(st)
        i += 1
    return True


def main() -> None:
    ap = argparse.ArgumentParser(description="Fake visualizer engine (test pattern)")
    ap.add_argument("--width", type=int, default=1920)
    ap.add_argument("--height", type=int, default=1080)
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--look", default="tidewater")
    ap.add_argument("--renditions", default=None, help="comma-separated WxH@KBPS; rendition 0 is stdout")
    ap.add_argument("--rendition-fds", default=None, help="inherited write fds for renditions after the first")
    ap.add_argument("--codec", default=None, help="h264_nvenc or libx264; extra renditions use libx264")
    args = ap.parse_args()
    sys.exit(run(args))


if __name__ == "__main__":
    main()
