"""MP4 box splitter and fragment parser, on synthetic boxes."""

import struct
import unittest

from portal.mp4 import BoxSplitter, FragmentAssembler, Mp4Error, parse_init, parse_moof


def box(kind: str, payload: bytes = b"", large: bool = False) -> bytes:
    if large:
        return struct.pack(">I4sQ", 1, kind.encode(), 16 + len(payload)) + payload
    return struct.pack(">I4s", 8 + len(payload), kind.encode()) + payload


def full(kind: str, version: int, flags: int, payload: bytes) -> bytes:
    return box(kind, struct.pack(">I", (version << 24) | flags) + payload)


def make_init(timescale: int = 15360, trex_flags: int = 0x01010000) -> bytes:
    avcc = box("avcC", bytes([1, 0x64, 0x00, 0x28, 0xFF]))
    avc1 = box("avc1", bytes(24) + struct.pack(">HH", 1920, 1080) + bytes(50) + avcc)
    stsd = full("stsd", 0, 0, struct.pack(">I", 1) + avc1)
    mdhd = full("mdhd", 0, 0, struct.pack(">IIII", 0, 0, timescale, 0) + bytes(4))
    trak = box("trak", box("mdia", mdhd + box("minf", box("stbl", stsd))))
    trex = full("trex", 0, 0, struct.pack(">IIIII", 1, 1, 512, 0, trex_flags))
    return box("ftyp", b"isom\x00\x00\x02\x00isomiso6") + box("moov", trak + box("mvex", trex))


def make_moof(decode_time: int, *, first_flags=None, tfhd_flags=None, per_sample=None, v1=True) -> bytes:
    tf = 0x020000
    tfhd_payload = struct.pack(">I", 1)
    if tfhd_flags is not None:
        tf |= 0x20
        tfhd_payload += struct.pack(">I", tfhd_flags)
    tfhd = full("tfhd", 0, tf, tfhd_payload)
    tfdt = full("tfdt", 1, 0, struct.pack(">Q", decode_time)) if v1 else full("tfdt", 0, 0, struct.pack(">I", decode_time))
    tr = 0x000001 | 0x000200
    body = struct.pack(">Ii", 1, 100)
    if first_flags is not None:
        tr |= 0x000004
        body += struct.pack(">I", first_flags)
    if per_sample is not None:
        tr |= 0x000400
        body += struct.pack(">II", 4000, per_sample)
    else:
        body += struct.pack(">I", 4000)
    trun = full("trun", 0, tr, body)
    return box("moof", full("mfhd", 0, 0, struct.pack(">I", 1)) + box("traf", tfhd + tfdt + trun))


SYNC = 0x02000000
NON_SYNC = 0x01010000


class SplitterTest(unittest.TestCase):
    def test_splits_across_arbitrary_chunk_boundaries(self):
        boxes = [box("ftyp", b"abcd"), box("moov", bytes(300)), box("moof", bytes(40)), box("mdat", bytes(5000)),
                 box("moof", bytes(41), large=True), box("mdat", bytes(7))]
        data = b"".join(boxes)
        for step in (1, 3, 7, 64, 4096, len(data)):
            sp = BoxSplitter()
            got = []
            for i in range(0, len(data), step):
                got.extend(sp.feed(data[i:i + step]))
            self.assertEqual([k for k, _ in got], ["ftyp", "moov", "moof", "mdat", "moof", "mdat"], step)
            self.assertEqual([b for _, b in got], boxes, step)

    def test_garbage_raises(self):
        sp = BoxSplitter()
        with self.assertRaises(Mp4Error):
            list(sp.feed(struct.pack(">I4s", 3, b"moof") + bytes(20)))
        with self.assertRaises(Mp4Error):
            list(BoxSplitter().feed(struct.pack(">I4s", 0, b"mdat")))

    def test_incomplete_box_is_held(self):
        sp = BoxSplitter()
        data = box("mdat", bytes(100))
        self.assertEqual(list(sp.feed(data[:50])), [])
        self.assertEqual(len(list(sp.feed(data[50:]))), 1)


class InitTest(unittest.TestCase):
    def test_codec_timescale_and_defaults(self):
        info = parse_init(make_init())
        self.assertEqual(info.codec, "avc1.640028")
        self.assertEqual(info.timescale, 15360)
        self.assertEqual((info.width, info.height), (1920, 1080))
        self.assertEqual(info.default_sample_flags, NON_SYNC)


class MoofTest(unittest.TestCase):
    def test_first_sample_flags(self):
        self.assertTrue(parse_moof(make_moof(0, first_flags=SYNC), NON_SYNC).keyframe)
        self.assertFalse(parse_moof(make_moof(0, first_flags=NON_SYNC), SYNC).keyframe)

    def test_tfhd_default_flags(self):
        self.assertTrue(parse_moof(make_moof(0, tfhd_flags=SYNC), NON_SYNC).keyframe)
        self.assertFalse(parse_moof(make_moof(0, tfhd_flags=NON_SYNC), SYNC).keyframe)

    def test_per_sample_flags(self):
        self.assertTrue(parse_moof(make_moof(0, per_sample=SYNC, tfhd_flags=NON_SYNC)).keyframe)
        self.assertFalse(parse_moof(make_moof(0, per_sample=NON_SYNC, tfhd_flags=SYNC)).keyframe)

    def test_trex_fallback_and_unknown(self):
        self.assertTrue(parse_moof(make_moof(0), SYNC).keyframe)
        self.assertFalse(parse_moof(make_moof(0), NON_SYNC).keyframe)
        self.assertFalse(parse_moof(make_moof(0), None).keyframe)

    def test_decode_time_versions(self):
        self.assertEqual(parse_moof(make_moof(2 ** 33, first_flags=SYNC)).decode_time, 2 ** 33)
        self.assertEqual(parse_moof(make_moof(1234, first_flags=SYNC, v1=False)).decode_time, 1234)


class AssemblerTest(unittest.TestCase):
    def test_init_then_fragments(self):
        stream = make_init()
        for n in range(6):
            flags = SYNC if n % 3 == 0 else NON_SYNC
            stream += make_moof(n * 512, first_flags=flags) + box("mdat", bytes([n]) * 50)
        sp, asm = BoxSplitter(), FragmentAssembler()
        frags = []
        for i in range(0, len(stream), 13):
            for kind, data in sp.feed(stream[i:i + 13]):
                frag = asm.push(kind, data)
                if frag:
                    frags.append(frag)
        self.assertEqual(asm.init, make_init())
        self.assertEqual([f.keyframe for f in frags], [True, False, False, True, False, False])
        self.assertAlmostEqual(frags[4].media_time, 4 * 512 / 15360)
        self.assertTrue(all(f.data[4:8] == b"moof" and f.data.endswith(bytes([i]) * 50) for i, f in enumerate(frags)))
        self.assertEqual([f.seq for f in frags], [1, 2, 3, 4, 5, 6])

    def test_styp_is_kept_with_its_fragment(self):
        asm = FragmentAssembler()
        for kind, data in BoxSplitter().feed(make_init()):
            asm.push(kind, data)
        self.assertIsNone(asm.push("styp", box("styp", b"msdh")))
        self.assertIsNone(asm.push("moof", make_moof(0, first_flags=SYNC)))
        frag = asm.push("mdat", box("mdat", b"x"))
        self.assertTrue(frag.data.startswith(box("styp", b"msdh")))


if __name__ == "__main__":
    unittest.main()
