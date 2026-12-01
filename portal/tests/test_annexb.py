"""Annex-B conversion, on synthetic boxes and (when present) a real ffmpeg fMP4."""

import re
import shutil
import struct
import subprocess
import time
import unittest

from portal.annexb import AnnexBError, fragment_to_access_units, parse_init
from portal.mp4 import BoxSplitter, FragmentAssembler

SPS = bytes([0x67, 0x64, 0x00, 0x0D, 0xAC, 0x01, 0x02, 0x03])
PPS = bytes([0x68, 0xEE, 0x3C, 0x80])
IDR = bytes([0x65, 0x88, 0x84, 0x11, 0x22, 0x33, 0x44])
SLICE = bytes([0x41, 0x9A, 0x11, 0x22, 0x33, 0x44])

VPS = bytes([0x40, 0x01, 0x0C, 0x01, 0xFF, 0x01])
HEVC_SPS = bytes([0x42, 0x01, 0x01, 0x01, 0x60, 0x00])
HEVC_PPS = bytes([0x44, 0x01, 0xC1, 0x72])
HEVC_IDR = bytes([0x26, 0x01, 0xAF, 0x11, 0x22])
HEVC_SLICE = bytes([0x02, 0x01, 0xAC, 0x11, 0x22])

SYNC = 0x02000000
NON_SYNC = 0x01010000
START = b"\x00\x00\x00\x01"


def box(kind: str, payload: bytes = b"") -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind.encode("ascii")) + payload


def full(kind: str, version: int, flags: int, payload: bytes) -> bytes:
    return box(kind, struct.pack(">I", (version << 24) | flags) + payload)


def visual_prefix(width: int, height: int) -> bytes:
    prefix = bytearray(78)
    struct.pack_into(">H", prefix, 6, 1)
    struct.pack_into(">HH", prefix, 24, width, height)
    return bytes(prefix)


def avcc(sps: bytes = SPS, pps: bytes = PPS, profile: int = 0x64, compat: int = 0x00,
         level: int = 0x1F, nal_length: int = 4) -> bytes:
    def unit(nal: bytes) -> bytes:
        return struct.pack(">H", len(nal)) + nal
    return bytes([1, profile, compat, level, 0xFC | ((nal_length - 1) & 3), 0xE0 | 1]) + unit(sps) + bytes([1]) + unit(pps)


def hvcc(vps: bytes = VPS, sps: bytes = HEVC_SPS, pps: bytes = HEVC_PPS, profile_idc: int = 1) -> bytes:
    header = bytearray(23)
    header[0] = 1
    header[1] = profile_idc & 0x1F
    header[21] = 0x0F  # 4-byte NAL lengths
    header[22] = 3

    def array(nal_type: int, nal: bytes) -> bytes:
        return bytes([nal_type & 0x3F]) + struct.pack(">HH", 1, len(nal)) + nal

    return bytes(header) + array(32, vps) + array(33, sps) + array(34, pps)


def make_init(*, codec: str = "h264", timescale: int = 1000, width: int = 320, height: int = 240,
              profile: int = 0x64, compat: int = 0x00, profile_idc: int = 1,
              trex_duration: int = 1000, trex_flags: int = NON_SYNC) -> bytes:
    if codec == "h264":
        entry = box("avc1", visual_prefix(width, height) + box("avcC", avcc(profile=profile, compat=compat)))
    else:
        entry = box("hev1", visual_prefix(width, height) + box("hvcC", hvcc(profile_idc=profile_idc)))
    stsd = full("stsd", 0, 0, struct.pack(">I", 1) + entry)
    mdhd = full("mdhd", 0, 0, struct.pack(">IIII", 0, 0, timescale, 0) + bytes(4))
    trak = box("trak", box("mdia", mdhd + box("minf", box("stbl", stsd))))
    trex = full("trex", 0, 0, struct.pack(">IIIII", 1, 1, trex_duration, 0, trex_flags))
    return box("ftyp", b"isom\x00\x00\x02\x00isomiso6") + box("moov", trak + box("mvex", trex))


def length_prefixed(*nals: bytes, length_size: int = 4) -> bytes:
    return b"".join(len(nal).to_bytes(length_size, "big") + nal for nal in nals)


def make_fragment(samples: list[tuple[bytes, int]], decode_time: int, duration: int = 1000) -> bytes:
    """One moof+mdat. Each sample is ``(length-prefixed bytes, sample flags)``."""
    tr_flags = 0x000001 | 0x000100 | 0x000200 | 0x000400
    tfhd = full("tfhd", 0, 0x020000, struct.pack(">I", 1))
    tfdt = full("tfdt", 1, 0, struct.pack(">Q", decode_time))
    mfhd = full("mfhd", 0, 0, struct.pack(">I", 1))

    def trun(data_offset: int) -> bytes:
        body = struct.pack(">i", data_offset)
        for sample, flags in samples:
            body += struct.pack(">III", duration, len(sample), flags)
        return full("trun", 0, tr_flags, struct.pack(">I", len(samples)) + body)

    moof = box("moof", mfhd + box("traf", tfhd + tfdt + trun(0)))
    moof = box("moof", mfhd + box("traf", tfhd + tfdt + trun(len(moof) + 8)))
    return moof + box("mdat", b"".join(sample for sample, _ in samples))


def nal_types(payload: bytes, hevc: bool = False) -> list[int]:
    out = []
    for part in payload.split(START):
        if not part:
            continue
        out.append(((part[0] >> 1) & 0x3F) if hevc else (part[0] & 0x1F))
    return out


def ffmpeg_bin() -> str | None:
    return shutil.which("ffmpeg")


def encode_fmp4(codec: str, seconds: float = 1.0) -> bytes | None:
    """A short fragmented MP4, or None when this ffmpeg cannot encode it."""
    if codec == "h264":
        encode = ["-c:v", "libx264", "-bf", "0", "-g", "15"]
    else:
        encode = ["-c:v", "libx265", "-preset", "ultrafast", "-bf", "0", "-g", "15",
                  "-x265-params", "bframes=0:keyint=15:no-open-gop=1"]
    cmd = [ffmpeg_bin() or "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
           "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=30", "-t", str(seconds),
           *encode, "-pix_fmt", "yuv420p",
           "-movflags", "+frag_keyframe+empty_moov+default_base_moof+frag_every_frame",
           "-f", "mp4", "pipe:1"]
    try:
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=40, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0 or len(result.stdout) < 32:
        return None
    return result.stdout


def decode_annexb(payload: bytes, codec: str) -> tuple[int, str]:
    fmt = "hevc" if codec == "hevc" else "h264"
    cmd = [ffmpeg_bin() or "ffmpeg", "-hide_banner", "-loglevel", "info",
           "-f", fmt, "-i", "pipe:0", "-f", "null", "-"]
    result = subprocess.run(cmd, input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=40, check=False)
    text = result.stderr.decode("utf-8", "replace")
    frames = [int(n) for n in re.findall(r"frame=\s*(\d+)", text)]
    return (frames[-1] if frames else 0), text[-500:]


class InitTest(unittest.TestCase):
    def test_h264_profile_and_csd(self):
        cfg = parse_init(make_init())
        self.assertEqual(cfg.codec, "h264")
        self.assertEqual(cfg.mime, "video/avc")
        self.assertEqual(cfg.profile, "high")
        self.assertEqual((cfg.width, cfg.height, cfg.timescale), (320, 240, 1000))
        self.assertEqual(cfg.nal_length_size, 4)
        self.assertEqual(len(cfg.csd), 2)
        self.assertTrue(cfg.csd[0].startswith(START + SPS))
        self.assertTrue(cfg.csd[1].startswith(START + PPS))

    def test_h264_profile_names(self):
        self.assertEqual(parse_init(make_init(profile=66, compat=0x00)).profile, "baseline")
        self.assertEqual(parse_init(make_init(profile=66, compat=0x40)).profile, "constrained_baseline")
        self.assertEqual(parse_init(make_init(profile=77)).profile, "main")
        self.assertEqual(parse_init(make_init(profile=100)).profile, "high")

    def test_hevc_csd_is_one_blob(self):
        cfg = parse_init(make_init(codec="hevc", profile_idc=2))
        self.assertEqual((cfg.codec, cfg.mime, cfg.profile), ("hevc", "video/hevc", "main10"))
        self.assertEqual(len(cfg.csd), 1)
        self.assertEqual(nal_types(cfg.csd[0], hevc=True), [32, 33, 34])

    def test_malformed_init_raises(self):
        with self.assertRaises(AnnexBError):
            parse_init(b"")
        with self.assertRaises(AnnexBError):
            parse_init(box("ftyp", b"isom") + box("moov", b""))
        broken = make_init()
        # Chop the avcC so the SPS length runs off the end of the box.
        cut = broken.replace(box("avcC", avcc()), box("avcC", b"\x01\x64\x00\x1f\xff\xe1\x00\x10"), 1)
        with self.assertRaises(AnnexBError):
            parse_init(cut)


class FragmentTest(unittest.TestCase):
    def setUp(self):
        self.cfg = parse_init(make_init())

    def test_keyframe_gains_parameter_sets_and_non_key_does_not(self):
        key = make_fragment([(length_prefixed(IDR), SYNC)], 0)
        delta = make_fragment([(length_prefixed(SLICE), NON_SYNC)], 1000)
        key_au, = fragment_to_access_units(key, self.cfg)
        delta_au, = fragment_to_access_units(delta, self.cfg)
        self.assertTrue(key_au.keyframe)
        self.assertEqual(key_au.media_us, 0)
        self.assertEqual(nal_types(key_au.payload), [7, 8, 5])
        self.assertFalse(delta_au.keyframe)
        self.assertEqual(delta_au.media_us, 1_000_000)
        self.assertEqual(nal_types(delta_au.payload), [1])

    def test_parameter_sets_already_in_the_sample_are_not_repeated(self):
        sample = length_prefixed(SPS, PPS, IDR)
        au, = fragment_to_access_units(make_fragment([(sample, SYNC)], 0), self.cfg)
        self.assertEqual(nal_types(au.payload), [7, 8, 5])

    def test_several_samples_are_several_access_units(self):
        frag = make_fragment([
            (length_prefixed(IDR), SYNC),
            (length_prefixed(SLICE), NON_SYNC),
            (length_prefixed(SLICE), NON_SYNC),
        ], 5000, duration=1000)
        units = fragment_to_access_units(frag, self.cfg)
        self.assertEqual([u.keyframe for u in units], [True, False, False])
        self.assertEqual([u.media_us for u in units], [5_000_000, 6_000_000, 7_000_000])

    def test_idr_is_a_keyframe_even_when_the_flags_say_otherwise(self):
        au, = fragment_to_access_units(make_fragment([(length_prefixed(IDR), NON_SYNC)], 0), self.cfg)
        self.assertTrue(au.keyframe)
        self.assertIn(7, nal_types(au.payload))

    def test_bad_samples_raise_and_do_not_spin(self):
        started = time.monotonic()
        with self.assertRaises(AnnexBError):
            fragment_to_access_units(make_fragment([(struct.pack(">I", 0) + b"xx", SYNC)], 0), self.cfg)
        with self.assertRaises(AnnexBError):
            fragment_to_access_units(make_fragment([(struct.pack(">I", 40) + b"abcd", SYNC)], 0), self.cfg)
        with self.assertRaises(AnnexBError):
            fragment_to_access_units(b"not a fragment", self.cfg)
        trun = full("trun", 0, 0, struct.pack(">I", 100_000))
        tfhd = full("tfhd", 0, 0x020000, struct.pack(">I", 1))
        moof = box("moof", box("traf", tfhd + trun))
        with self.assertRaises(AnnexBError):
            fragment_to_access_units(moof + box("mdat", b"\x00" * 8), self.cfg)
        self.assertLess(time.monotonic() - started, 0.5)

    def test_hevc_keyframe_carries_vps_sps_pps(self):
        cfg = parse_init(make_init(codec="hevc", profile_idc=1))
        key, = fragment_to_access_units(make_fragment([(length_prefixed(HEVC_IDR), SYNC)], 0), cfg)
        delta, = fragment_to_access_units(make_fragment([(length_prefixed(HEVC_SLICE), NON_SYNC)], 1000), cfg)
        self.assertEqual(nal_types(key.payload, hevc=True), [32, 33, 34, 19])
        self.assertEqual(nal_types(delta.payload, hevc=True), [1])
        self.assertTrue(key.keyframe)
        self.assertFalse(delta.keyframe)


class FfmpegTest(unittest.TestCase):
    def test_libx264_fragment_decodes_as_annex_b(self):
        data = encode_fmp4("h264", 1.0)
        if data is None:
            self.skipTest("ffmpeg libx264 fMP4 is not available")
        cfg, units = _convert_stream(data)
        self.assertEqual(cfg.codec, "h264")
        self.assertEqual(cfg.profile, "high")
        self.assertEqual((cfg.width, cfg.height), (320, 240))
        self.assertGreaterEqual(len(units), 15)
        self.assertTrue(units[0].keyframe)
        self.assertEqual(nal_types(units[0].payload)[:2], [7, 8])
        self.assertTrue(any(t == 5 for t in nal_types(units[0].payload)))
        # Every keyframe, not only the first, can stand alone.
        for unit in units:
            if unit.keyframe:
                types = nal_types(unit.payload)
                self.assertIn(7, types)
                self.assertIn(8, types)
        decoded, err = decode_annexb(b"".join(u.payload for u in units), "h264")
        self.assertGreaterEqual(decoded, 15, err)

    def test_libx265_fragment_decodes_as_annex_b(self):
        data = encode_fmp4("hevc", 0.4)
        if data is None:
            self.skipTest("ffmpeg libx265 fMP4 is not available")
        cfg, units = _convert_stream(data)
        self.assertEqual(cfg.codec, "hevc")
        self.assertEqual(cfg.profile, "main")
        self.assertEqual(len(cfg.csd), 1)
        self.assertTrue(units[0].keyframe)
        self.assertEqual(nal_types(units[0].payload, hevc=True)[:3], [32, 33, 34])
        decoded, err = decode_annexb(b"".join(u.payload for u in units), "hevc")
        self.assertGreaterEqual(decoded, 8, err)


def _convert_stream(data: bytes):
    splitter, asm = BoxSplitter(), FragmentAssembler()
    frags = []
    for kind, blob in splitter.feed(data):
        frag = asm.push(kind, blob)
        if frag is not None:
            frags.append(frag)
    cfg = parse_init(asm.init)
    units = []
    for frag in frags:
        units.extend(fragment_to_access_units(frag.data, cfg))
    return cfg, units


if __name__ == "__main__":
    unittest.main()
