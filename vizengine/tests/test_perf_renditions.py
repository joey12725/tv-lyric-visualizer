"""Rendition list, keyframe alignment across renditions, and HEVC output that decodes."""

import os
import subprocess
import threading
import unittest

from portal.mp4 import BoxSplitter, parse_init, parse_moof
from vizengine.encode import Encoder, ladder_bitrate, parse_renditions


class ParseTest(unittest.TestCase):
    def test_spec_and_ladder(self):
        self.assertEqual(
            parse_renditions("1920x1080@9000,1280x720@4000,854x480@1600"),
            [(1920, 1080, 9000), (1280, 720, 4000), (854, 480, 1600)],
        )
        self.assertEqual(ladder_bitrate(1920, 1080), 9000)
        self.assertEqual(ladder_bitrate(2560, 1440), 12000)
        self.assertEqual(ladder_bitrate(3840, 2160), 16000)
        self.assertEqual(ladder_bitrate(1280, 720), 4000)
        self.assertEqual(ladder_bitrate(854, 480), 1600)
        with self.assertRaises(ValueError):
            parse_renditions("1919x1080@1000")
        with self.assertRaises(ValueError):
            parse_renditions("nope")


def _nv12(w, h, y=126):
    frame = bytearray(w * h * 3 // 2)
    frame[:w * h] = bytes([y]) * (w * h)
    frame[w * h:] = bytes([128]) * (w * h // 2)
    return frame


def _read_all(fd):
    chunks = []
    while True:
        chunk = os.read(fd, 1 << 20)
        if not chunk:
            break
        chunks.append(chunk)
    os.close(fd)
    return b"".join(chunks)


def _drain(fd):
    """Read an output pipe on a thread so ffmpeg cannot block on a full pipe."""
    box = []

    def _run():
        box.append(_read_all(fd))

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    return thread, box


def _fragments(data):
    boxes = list(BoxSplitter().feed(data))
    init = b"".join(box for kind, box in boxes if kind in ("ftyp", "moov"))
    info = parse_init(init)
    moofs = [parse_moof(box, info.default_sample_flags) for kind, box in boxes if kind == "moof"]
    kinds = [kind for kind, _ in boxes]
    return kinds, info, moofs


class RenditionEncodeTest(unittest.TestCase):
    def test_keyframes_and_decode_times_match(self):
        r0, w0 = os.pipe()
        r1, w1 = os.pipe()
        gop = 8
        enc = Encoder(256, 256, 30, gop=gop, codec="h264_nvenc", out_fd=w0,
                      renditions="256x256@2000,192x128@800", rendition_fds=[w1])
        if enc.failed or enc.codec != "h264_nvenc":
            enc.close()
            os.close(w0)
            os.close(r0)
            os.close(r1)
            self.skipTest("h264_nvenc did not open")
        os.close(w0)
        t0, b0 = _drain(r0)
        t1, b1 = _drain(r1)
        n = 24
        for i in range(n):
            enc.write(_nv12(256, 256, y=(i * 9) & 255))
        enc.close()
        t0.join(5)
        t1.join(5)
        self.assertGreaterEqual(enc.frames_written, n)
        a = _fragments(b0[0])
        b = _fragments(b1[0])
        for label, (kinds, info, moofs) in (("0", a), ("1", b)):
            self.assertEqual(kinds[0], "ftyp", label)
            self.assertEqual(kinds[1], "moov", label)
            self.assertEqual(kinds[2:6], ["moof", "mdat", "moof", "mdat"], label)
            self.assertEqual(len(moofs), n, label)
            self.assertEqual(info.timescale, 30, label)
            self.assertTrue(str(info.codec).startswith("avc1"), info.codec)
        self.assertEqual(a[1].width, 256)
        self.assertEqual(b[1].width, 192)
        times_a = [m.decode_time for m in a[2]]
        times_b = [m.decode_time for m in b[2]]
        self.assertEqual(times_a, list(range(n)))
        self.assertEqual(times_a, times_b)
        keys_a = [i for i, m in enumerate(a[2]) if m.keyframe]
        keys_b = [i for i, m in enumerate(b[2]) if m.keyframe]
        self.assertEqual(keys_a, list(range(0, n, gop)))
        self.assertEqual(keys_a, keys_b)

    def test_missing_rendition_fd_is_skipped(self):
        r0, w0 = os.pipe()
        enc = Encoder(256, 256, 30, gop=30, codec="libx264", out_fd=w0,
                      renditions="256x256@1500,1280x720@4000", rendition_fds=[])
        self.assertFalse(enc.failed)
        self.assertEqual([r.index for r in enc.renditions], [0])
        os.close(w0)
        t0, b0 = _drain(r0)
        for _ in range(4):
            enc.write(_nv12(256, 256))
        enc.close()
        t0.join(5)
        kinds, info, moofs = _fragments(b0[0])
        self.assertEqual(kinds[:2], ["ftyp", "moov"])
        self.assertEqual(len(moofs), 4)
        self.assertTrue(str(info.codec).startswith("avc1"))

    def test_hevc_decodes(self):
        r0, w0 = os.pipe()
        enc = Encoder(256, 256, 30, gop=15, codec="hevc_nvenc", out_fd=w0, bitrate_k=2000)
        if enc.failed or enc.codec != "hevc_nvenc":
            enc.close()
            os.close(w0)
            os.close(r0)
            self.skipTest("hevc_nvenc did not open")
        os.close(w0)
        for i in range(6):
            enc.write(_nv12(256, 256, y=40 + i * 20))
        enc.close()
        data = _read_all(r0)
        kinds, info, moofs = _fragments(data)
        self.assertEqual(kinds[0], "ftyp")
        self.assertEqual(len(moofs), 6)
        self.assertEqual(info.codec, "hvc1")
        self.assertEqual([m.decode_time for m in moofs], list(range(6)))
        proc = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
             "-f", "null", "-"],
            input=data, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode()[-400:])
        probe = subprocess.run(
            ["ffprobe", "-hide_banner", "-show_streams", "-"],
            input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        text = probe.stdout.decode()
        self.assertIn("codec_name=hevc", text)
        self.assertIn("color_space=bt709", text)
        self.assertIn("color_primaries=bt709", text)
        self.assertIn("color_transfer=bt709", text)
