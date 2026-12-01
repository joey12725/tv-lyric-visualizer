"""Video output: raw frames -> one ffmpeg -> fragmented MP4 on stdout (and extra fds).

The engine never writes anything else to stdout. ffmpeg inherits file descriptor 1, so rendition 0
IS the engine's stdout: ftyp + empty moov, then one moof+mdat pair per frame. Further renditions
are the same stream scaled, written to inherited fds (``pipe:N``).

Pixels are top-down NV12, already BT.709 limited-range, so ffmpeg does not run swscale's RGB
conversion. (On this ffmpeg, an untagged rgb0 -> yuv420p conversion is BT.601, while the stream is
tagged BT.709. The previous command line happened to set ``-colorspace bt709``, which this ffmpeg
honours, so solid colours already round-tripped. The GPU conversion makes that explicit and drops
the CPU convert.)
"""

from __future__ import annotations

import fcntl
import os
import queue
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .control import log

FFMPEG = os.environ.get("VIZ_FFMPEG", "ffmpeg")
_F_SETPIPE_SZ = 1031
_PIPE_CAP = 16 << 20

# Largest rung whose pixel count is within 15% below the picture, else the smallest rung.
_LADDER = (
    (3840 * 2160, 16000),
    (2560 * 1440, 12000),
    (1920 * 1080, 9000),
    (1280 * 720, 4000),
    (854 * 480, 1600),
)


def ladder_bitrate(width: int, height: int) -> int:
    """Default kbit/s for a picture of this size. VBR target and max, not a padded CBR."""
    pixels = int(width) * int(height)
    for min_px, rate in _LADDER:
        if pixels >= int(min_px * 0.85):
            return rate
    return _LADDER[-1][1]


def parse_renditions(spec: str) -> list[tuple[int, int, int]]:
    """``1920x1080@9000,1280x720@4000`` -> [(1920, 1080, 9000), ...]. Even sizes only."""
    out: list[tuple[int, int, int]] = []
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            wh, kbps_s = part.lower().split("@")
            w_s, h_s = wh.split("x")
            w, h, kbps = int(w_s), int(h_s), int(kbps_s)
        except ValueError as exc:
            raise ValueError(f"rendition {part!r} is not WxH@KBPS") from exc
        if w < 2 or h < 2 or w % 2 or h % 2 or kbps < 1:
            raise ValueError(f"rendition {part!r} needs even size and a positive bitrate")
        out.append((w, h, kbps))
    if not out:
        raise ValueError("empty rendition list")
    return out


def parse_fds(spec: str) -> list[int]:
    out: list[int] = []
    for part in (spec or "").split(","):
        part = part.strip()
        if part:
            out.append(int(part))
    return out


@dataclass
class Rendition:
    index: int
    width: int
    height: int
    bitrate_k: int
    fd: int


def _fd_ok(fd: int) -> bool:
    try:
        os.fstat(fd)
    except OSError:
        return False
    return True


def _grow_pipe(fd: int, want: int) -> None:
    """Make the pipe big enough for a couple of frames, up to the kernel's cap.

    Not essential: frames are written from their own thread, so a small pipe only means that
    thread waits for ffmpeg. (On this desktop fs.pipe-max-size was raised to 16 MB by hand; the
    default is 1 MB.)
    """
    want = max(1 << 20, min(int(want), _PIPE_CAP))
    try:
        cap = int(Path("/proc/sys/fs/pipe-max-size").read_text())
    except (OSError, ValueError):
        cap = 1 << 20
    try:
        fcntl.fcntl(fd, _F_SETPIPE_SZ, min(want, cap))
    except OSError:
        pass


def _nvenc_args(codec: str, fps: int, bitrate_k: int, gop: int) -> list[str]:
    # p4 + ll is the measured default: lookahead 0, no B-frames, VBR capped
    # at the ladder rate so a still picture is not padded to CBR.
    profile = "high" if codec.startswith("h264") else "main"
    args = [
        "-c:v", codec, "-preset", "p4", "-tune", "ll", "-rc", "vbr",
        "-b:v", f"{bitrate_k}k", "-maxrate", f"{bitrate_k}k", "-bufsize", f"{bitrate_k}k",
        "-bf", "0", "-g", str(gop), "-rc-lookahead", "0", "-zerolatency", "1",
        "-strict_gop", "1", "-forced-idr", "1", "-no-scenecut", "1",
        "-profile:v", profile, "-pix_fmt", "nv12",
        "-force_key_frames", f"expr:eq(mod(n,{gop}),0)",
    ]
    if codec == "hevc_nvenc":
        args += ["-tag:v", "hvc1"]
    # nvenc records the matrix and not the primaries; put all four BT.709 limited-range fields
    # into the bitstream so a decoder that trusts the tags does not guess BT.601.
    meta = "colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1:video_full_range_flag=0"
    filt = "hevc_metadata" if codec == "hevc_nvenc" else "h264_metadata"
    args += ["-bsf:v", f"{filt}={meta}"]
    return args


def _x264_args(fps: int, bitrate_k: int, gop: int) -> list[str]:
    return [
        "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
        "-b:v", f"{bitrate_k}k", "-maxrate", f"{bitrate_k}k", "-bufsize", f"{bitrate_k}k",
        "-bf", "0", "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0",
        "-pix_fmt", "yuv420p", "-x264-params", "open-gop=0",
        "-force_key_frames", f"expr:eq(mod(n,{gop}),0)",
        "-bsf:v", "h264_metadata=colour_primaries=1:transfer_characteristics=1:"
                  "matrix_coefficients=1:video_full_range_flag=0",
    ]


def _probe(codec: str, fps: int) -> bool:
    """Open the encoder for three small frames. False if it cannot."""
    enc = _nvenc_args(codec, fps, 2000, fps)
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
           "-i", f"color=c=black:s=256x256:r={fps}", "-frames:v", "3",
           *enc, "-f", "null", "-"]
    try:
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.PIPE, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log(f"{codec} probe failed to run: {exc!r}")
        return False
    if r.returncode != 0:
        tail = r.stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or [f"{codec} unavailable"]
        log(f"{codec} unavailable: {tail[0]}")
        return False
    return True


def nvenc_available(width: int, height: int, fps: int) -> bool:
    """Open h264_nvenc. ``width`` and ``height`` are accepted for callers; the probe is 256x256."""
    del width, height
    return _probe("h264_nvenc", fps)


def resolve_codec(requested: str | None, fps: int) -> str:
    if requested == "libx264":
        return "libx264"
    if requested == "hevc_nvenc":
        if _probe("hevc_nvenc", fps):
            return "hevc_nvenc"
        log("hevc_nvenc unavailable; trying h264_nvenc")
    if requested in (None, "h264_nvenc", "hevc_nvenc") and _probe("h264_nvenc", fps):
        return "h264_nvenc"
    if requested not in (None, "libx264"):
        log(f"{requested} unavailable; using libx264")
    return "libx264"


def _scale_filter(width: int, height: int, rends: list[Rendition]) -> tuple[str | None, list[str]]:
    """Return (filtergraph or None, map labels). CPU scale of NV12; matrices stay BT.709."""
    if len(rends) == 1 and (rends[0].width, rends[0].height) == (width, height):
        return None, ["0:v"]

    def scale(src: str, i: int, r: Rendition) -> str:
        return (f"{src}scale={r.width}:{r.height}:flags=fast_bilinear:"
                f"in_range=tv:out_range=tv:in_color_matrix=bt709:out_color_matrix=bt709,"
                f"format=nv12[v{i}]")

    if len(rends) == 1:
        return scale("[0:v]", 0, rends[0]), ["[v0]"]
    parts = [f"[0:v]split={len(rends)}" + "".join(f"[s{i}]" for i in range(len(rends)))]
    labels: list[str] = []
    for i, r in enumerate(rends):
        if (r.width, r.height) == (width, height):
            labels.append(f"[s{i}]")
        else:
            parts.append(scale(f"[s{i}]", i, r))
            labels.append(f"[v{i}]")
    return ";".join(parts), labels


class Encoder:
    """ffmpeg child fed with top-down NV12 (or RGBX, if asked). Writes happen on a worker thread."""

    def __init__(self, width: int, height: int, fps: int, bitrate_k: int = 0,
                 out_fd: int = 1, codec: str | None = None, gop: int | None = None,
                 renditions: str | None = None, rendition_fds: str | list[int] | None = None,
                 pixel_format: str = "nv12") -> None:
        self.width, self.height, self.fps = width, height, fps
        self.pixel_format = pixel_format
        if pixel_format == "rgb0":
            self.frame_bytes = width * height * 4
        else:
            self.frame_bytes = width * height * 3 // 2
            if width % 2 or height % 2:
                raise ValueError(f"NV12 input needs even dimensions, got {width}x{height}")
        self.gop = int(gop or fps or 30)
        self.codec = codec or "h264_nvenc"
        self.failed = False
        self.frames_written = 0
        self.proc = None
        self._q = None
        self.renditions = []
        fds = rendition_fds if isinstance(rendition_fds, list) else parse_fds(rendition_fds or "")
        if renditions:
            spec = parse_renditions(renditions)
        else:
            rate = int(bitrate_k) if int(bitrate_k or 0) > 0 else ladder_bitrate(width, height)
            spec = [(width, height, rate)]
        opened: list[Rendition] = []
        for i, (w, h, rate) in enumerate(spec):
            if i == 0:
                if not _fd_ok(out_fd):
                    log(f"rendition 0 fd {out_fd} is not open; encoder failed")
                    self.failed = True
                    return
                opened.append(Rendition(0, w, h, rate, out_fd))
                continue
            if i - 1 >= len(fds):
                log(f"rendition {i} ({w}x{h}@{rate}) has no fd; skipping it")
                continue
            fd = fds[i - 1]
            if not _fd_ok(fd):
                log(f"rendition {i} fd {fd} is not open; skipping it")
                continue
            opened.append(Rendition(i, w, h, rate, fd))
        self.renditions = opened
        if not self.renditions:
            self.failed = True
            return
        self.codec = resolve_codec(codec, fps)

        fc, labels = _scale_filter(width, height, self.renditions)
        cmd = [
            FFMPEG, "-hide_banner", "-loglevel", "warning", "-nostats",
            "-fflags", "nobuffer", "-flags", "low_delay",
            "-f", "rawvideo", "-pix_fmt", pixel_format, "-video_size", f"{width}x{height}",
            "-framerate", str(fps), "-i", "pipe:0", "-an",
        ]
        if fc:
            cmd += ["-filter_complex", fc]
        for r, label in zip(self.renditions, labels):
            enc = (_x264_args(fps, r.bitrate_k, self.gop) if self.codec == "libx264"
                   else _nvenc_args(self.codec, fps, r.bitrate_k, self.gop))
            # pipe:1 is ffmpeg's stdout, which we point at rendition 0's fd.
            dest = "pipe:1" if r.index == 0 else f"pipe:{r.fd}"
            cmd += [
                "-map", label, *enc,
                "-color_range", "tv", "-colorspace", "bt709",
                "-color_primaries", "bt709", "-color_trc", "bt709",
                "-fps_mode", "cfr", "-enc_time_base", f"1/{fps}",
                "-video_track_timescale", str(fps),
                "-flush_packets", "1",
                "-f", "mp4", "-movflags", "+frag_every_frame+empty_moov+default_base_moof",
                dest,
            ]
        self.cmd = cmd
        extra = tuple(r.fd for r in self.renditions if r.index != 0)
        self.proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=self.renditions[0].fd, stderr=2,
            bufsize=0, pass_fds=extra,
        )
        for fd in extra:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            _grow_pipe(self.proc.stdin.fileno(), self.frame_bytes * 2)
        except OSError:
            pass
        self._q = queue.Queue(maxsize=3)
        self._free: queue.Queue = queue.Queue()
        self.failed = False
        self.frames_written = 0
        self._thread = threading.Thread(target=self._run, name="encoder-writer", daemon=True)
        self._thread.start()
        desc = ", ".join(f"{r.index}:{r.width}x{r.height}@{r.bitrate_k}k fd={r.fd}" for r in self.renditions)
        log(f"encoder: {self.codec} {pixel_format} gop={self.gop} [{desc}]")

    def describe(self) -> dict:
        return {
            "type": "renditions",
            "list": [
                {"index": r.index, "width": r.width, "height": r.height,
                 "bitrate_k": r.bitrate_k, "codec": self.codec, "fd": r.fd}
                for r in self.renditions
            ],
            "gop": self.gop,
        }

    def buffer(self) -> bytearray:
        """A reusable frame-sized buffer (returned to the pool after it is written)."""
        if self._q is None:
            return bytearray(self.frame_bytes)
        try:
            return self._free.get_nowait()
        except queue.Empty:
            return bytearray(self.frame_bytes)

    def write(self, frame: bytearray) -> float:
        """Queue one frame. Blocks while the encoder is more than 3 frames behind.

        Returns the seconds spent waiting (back-pressure).
        """
        if self.failed or self._q is None:
            return 0.0
        t0 = time.perf_counter()
        while True:
            try:
                self._q.put(frame, timeout=0.5)
                break
            except queue.Full:
                if self.failed or self.proc is None or self.proc.poll() is not None:
                    self.failed = True
                    break
        return time.perf_counter() - t0

    def _run(self) -> None:
        pipe = self.proc.stdin if self.proc is not None else None
        if pipe is None:
            return
        while True:
            frame = self._q.get()
            if frame is None:
                break
            try:
                pipe.write(frame)
                self.frames_written += 1
            except (BrokenPipeError, OSError, ValueError):
                self.failed = True
                break
            self._free.put(frame)
        try:
            pipe.close()
        except OSError:
            pass

    def close(self, timeout: float = 5.0) -> None:
        if self._q is not None:
            try:
                self._q.put(None, timeout=1.0)
            except queue.Full:
                pass
        thread = getattr(self, "_thread", None)
        if thread is not None:
            thread.join(timeout)
        if self.proc is None:
            return
        try:
            self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(2.0)
