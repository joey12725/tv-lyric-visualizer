"""Incremental splitter for a fragmented-MP4 byte stream.

The engine's stdout is ``ftyp moov (moof mdat)*``.  ``BoxSplitter`` cuts the byte
stream into top-level boxes; ``FragmentAssembler`` groups them into one init
segment and a sequence of fragments, and says for each fragment whether it
starts with a sync sample (keyframe) and what its decode time is.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Iterator

MAX_BOX = 64 * 1024 * 1024  # a single box larger than this means we lost framing

# ISO/IEC 14496-12 sample flags
_NON_SYNC = 0x00010000


class Mp4Error(ValueError):
    pass


class BoxSplitter:
    """Feed arbitrary byte chunks, get complete top-level boxes back."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, data: bytes) -> Iterator[tuple[str, bytes]]:
        self._buf += data
        while True:
            n = len(self._buf)
            if n < 8:
                return
            size, kind = struct.unpack_from(">I4s", self._buf, 0)
            header = 8
            if size == 1:
                if n < 16:
                    return
                (size,) = struct.unpack_from(">Q", self._buf, 8)
                header = 16
            elif size == 0:
                raise Mp4Error("box extends to end of stream; cannot split")
            if size < header or size > MAX_BOX:
                raise Mp4Error(f"implausible box size {size} for {kind!r}")
            if n < size:
                return
            box = bytes(self._buf[:size])
            del self._buf[:size]
            yield kind.decode("latin-1"), box


def iter_boxes(data: bytes, start: int = 0, end: int | None = None) -> Iterator[tuple[str, int, int]]:
    """Yield (type, payload_start, box_end) for the boxes inside data[start:end]."""
    end = len(data) if end is None else end
    pos = start
    while pos + 8 <= end:
        size, kind = struct.unpack_from(">I4s", data, pos)
        header = 8
        if size == 1:
            if pos + 16 > end:
                return
            (size,) = struct.unpack_from(">Q", data, pos + 8)
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            return
        yield kind.decode("latin-1"), pos + header, pos + size
        pos += size


def find_box(data: bytes, path: list[str], start: int = 0, end: int | None = None) -> tuple[int, int] | None:
    """Find the first box at a nested path; returns (payload_start, box_end)."""
    for kind, ps, be in iter_boxes(data, start, end):
        if kind == path[0]:
            if len(path) == 1:
                return ps, be
            found = find_box(data, path[1:], ps, be)
            if found:
                return found
    return None


@dataclass
class InitInfo:
    codec: str | None = None  # e.g. "avc1.640028"
    timescale: int = 0
    width: int = 0
    height: int = 0
    default_sample_flags: int | None = None  # from mvex/trex


def parse_init(init: bytes) -> InitInfo:
    """Pull the codec string, track timescale and trex defaults out of ftyp+moov."""
    info = InitInfo()
    moov = find_box(init, ["moov"])
    if not moov:
        return info
    ms, me = moov
    mdhd = find_box(init, ["trak", "mdia", "mdhd"], ms, me)
    if mdhd:
        ps, _ = mdhd
        version = init[ps]
        info.timescale = struct.unpack_from(">I", init, ps + (20 if version == 1 else 12))[0]
    trex = find_box(init, ["mvex", "trex"], ms, me)
    if trex:
        ps, be = trex
        if be - ps >= 24:
            info.default_sample_flags = struct.unpack_from(">I", init, ps + 20)[0]
    stsd = find_box(init, ["trak", "mdia", "minf", "stbl", "stsd"], ms, me)
    if stsd:
        ps, be = stsd
        # full box header (4) + entry count (4), then sample entries
        for kind, eps, ebe in iter_boxes(init, ps + 8, be):
            if kind in ("avc1", "avc3", "hvc1", "hev1"):
                # VisualSampleEntry: 78 bytes of fixed fields before child boxes
                info.width, info.height = struct.unpack_from(">HH", init, eps + 24)
                for ckind, cps, cbe in iter_boxes(init, eps + 78, ebe):
                    if ckind == "avcC" and cbe - cps >= 4:
                        info.codec = "%s.%02x%02x%02x" % (kind, init[cps + 1], init[cps + 2], init[cps + 3])
                if info.codec is None:
                    info.codec = kind
            break
    return info


@dataclass
class FragmentInfo:
    keyframe: bool
    decode_time: int | None  # tfdt baseMediaDecodeTime, in track timescale units
    samples: int


def parse_moof(moof: bytes, default_sample_flags: int | None = None) -> FragmentInfo:
    """Read tfhd/tfdt/trun of the first track fragment.

    The fragment counts as a keyframe when its first sample is a sync sample.
    Flag precedence follows the spec: per-sample flags, then trun
    first-sample-flags, then tfhd default-sample-flags, then trex defaults.
    """
    traf = find_box(moof, ["moof", "traf"])
    if not traf:
        return FragmentInfo(False, None, 0)
    ts, te = traf
    flags_default = default_sample_flags
    decode_time: int | None = None
    first_flags: int | None = None
    samples = 0
    seen_trun = False
    for kind, ps, be in iter_boxes(moof, ts, te):
        if kind == "tfhd":
            tf = struct.unpack_from(">I", moof, ps)[0] & 0xFFFFFF
            pos = ps + 8  # version/flags + track_ID
            if tf & 0x000001:
                pos += 8
            if tf & 0x000002:
                pos += 4
            if tf & 0x000008:
                pos += 4
            if tf & 0x000010:
                pos += 4
            if tf & 0x000020:
                flags_default = struct.unpack_from(">I", moof, pos)[0]
        elif kind == "tfdt":
            version = moof[ps]
            decode_time = struct.unpack_from(">Q" if version == 1 else ">I", moof, ps + 4)[0]
        elif kind == "trun":
            vf = struct.unpack_from(">I", moof, ps)[0]
            tr = vf & 0xFFFFFF
            count = struct.unpack_from(">I", moof, ps + 4)[0]
            samples += count
            if seen_trun or count == 0:
                continue
            seen_trun = True
            pos = ps + 8
            if tr & 0x000001:
                pos += 4
            if tr & 0x000004:
                first_flags = struct.unpack_from(">I", moof, pos)[0]
                pos += 4
            elif tr & 0x000400:
                if tr & 0x000100:
                    pos += 4
                if tr & 0x000200:
                    pos += 4
                first_flags = struct.unpack_from(">I", moof, pos)[0]
    flags = first_flags if first_flags is not None else flags_default
    if flags is None:
        keyframe = False
    else:
        depends_on = (flags >> 24) & 0x3
        keyframe = not (flags & _NON_SYNC) and depends_on != 1
    return FragmentInfo(keyframe, decode_time, samples)


@dataclass
class Fragment:
    data: bytes
    keyframe: bool
    media_time: float | None  # seconds, tfdt / timescale
    seq: int


class FragmentAssembler:
    """Turns top-level boxes into an init segment and moof+mdat fragments."""

    def __init__(self) -> None:
        self.init: bytes | None = None
        self.info = InitInfo()
        self._init_parts: list[bytes] = []
        self._pending: list[bytes] = []
        self._moof: FragmentInfo | None = None
        self._seq = 0

    def push(self, kind: str, box: bytes) -> Fragment | None:
        if self.init is None:
            self._init_parts.append(box)
            if kind == "moov":
                self.init = b"".join(self._init_parts)
                self._init_parts = []
                self.info = parse_init(self.init)
            return None
        if kind in ("mfra", "moov", "ftyp"):
            return None
        self._pending.append(box)
        if kind == "moof":
            self._moof = parse_moof(box, self.info.default_sample_flags)
        elif kind == "mdat" and self._moof is not None:
            info, self._moof = self._moof, None
            data = b"".join(self._pending)
            self._pending = []
            t = None
            if info.decode_time is not None and self.info.timescale:
                t = info.decode_time / self.info.timescale
            self._seq += 1
            return Fragment(data, info.keyframe, t, self._seq)
        return None
