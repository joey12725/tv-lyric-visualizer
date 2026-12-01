"""Turn the engine's fragmented MP4 into Annex-B access units for the TV.

The engine writes ``ftyp+moov`` once, then one ``moof+mdat`` per picture (sometimes
several pictures in one fragment). NALs in the sample are length-prefixed. The TV
wants start codes (``00 00 00 01``), and every keyframe must carry its parameter
sets even when the encoder left them only in ``avcC`` / ``hvcC``.

Malformed input raises :class:`AnnexBError`. Parsers bound every loop, so a hostile
length cannot spin forever.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

from .mp4 import MAX_BOX, InitInfo, find_box, iter_boxes, parse_init as mp4_parse_init

START_CODE = b"\x00\x00\x00\x01"

# ISO/IEC 14496-15 / 14496-10 NAL unit types we care about.
_H264_SPS = 7
_H264_PPS = 8
_H264_IDR = 5
_HEVC_VPS = 32
_HEVC_SPS = 33
_HEVC_PPS = 34
_HEVC_IRAP = range(16, 24)  # BLA, IDR, CRA

_MAX_NALS = 8192
_MAX_SAMPLES = 10_000
_MAX_ARRAYS = 64

_AVC_PROFILES = {
    66: "baseline",
    77: "main",
    88: "extended",
    100: "high",
    110: "high10",
    122: "high422",
    144: "high444",
    244: "high444",
}
_HEVC_PROFILES = {1: "main", 2: "main10", 3: "mainstill", 4: "rext", 9: "scc"}

# sample_is_non_sync_sample, ISO/IEC 14496-12
_NON_SYNC = 0x00010000


class AnnexBError(ValueError):
    """The fMP4 bytes are not a stream we can turn into Annex-B."""


@dataclass(frozen=True)
class StreamConfig:
    """What a TV ``config`` message needs, plus the values used to split samples."""

    codec: str                       # "h264" | "hevc"
    mime: str                        # "video/avc" | "video/hevc"
    profile: str                     # "baseline" | "main" | "high" | "main10" | ...
    width: int
    height: int
    timescale: int
    nal_length_size: int
    csd: tuple[bytes, ...]           # Annex-B parameter sets, as tv-protocol 3.2
    parameter_sets: tuple[tuple[int, bytes], ...]  # (nal_type, raw NAL)
    default_sample_duration: int = 0
    default_sample_size: int = 0
    default_sample_flags: int | None = None


@dataclass(frozen=True)
class AccessUnit:
    """One picture. ``payload`` is Annex-B, including parameter sets on keyframes."""

    keyframe: bool
    media_us: int
    payload: bytes


def parse_init(data: bytes | bytearray | memoryview) -> StreamConfig:
    """Read codec, profile, parameter sets and timing defaults from ``ftyp+moov``."""
    buf = _as_bytes(data)
    try:
        return _parse_init(buf)
    except AnnexBError:
        raise
    except (struct.error, IndexError, OverflowError, UnicodeError) as exc:
        raise AnnexBError(f"malformed init segment: {exc}") from exc


def fragment_to_access_units(data: bytes | bytearray | memoryview, config: StreamConfig) -> list[AccessUnit]:
    """Convert one ``moof+mdat`` (optionally prefixed by ``styp``) into access units.

    One sample is one picture. Media time is ``tfdt`` plus each sample's duration,
    in microseconds. Keyframes gain in-band parameter sets when the sample omitted them.
    """
    buf = _as_bytes(data)
    try:
        return _fragment_to_access_units(buf, config)
    except AnnexBError:
        raise
    except (struct.error, IndexError, OverflowError, UnicodeError) as exc:
        raise AnnexBError(f"malformed fragment: {exc}") from exc


def _as_bytes(data: bytes | bytearray | memoryview) -> bytes:
    if isinstance(data, bytes):
        buf = data
    elif isinstance(data, (bytearray, memoryview)):
        buf = bytes(data)
    else:
        raise AnnexBError("expected bytes")
    if len(buf) > MAX_BOX:
        raise AnnexBError(f"input is {len(buf)} bytes, over the {MAX_BOX} box limit")
    return buf


def _parse_init(data: bytes) -> StreamConfig:
    if len(data) < 8:
        raise AnnexBError("init segment is too short")
    info = mp4_parse_init(data)
    if not info.timescale:
        raise AnnexBError("init segment has no track timescale")
    entry = _sample_entry(data)
    if entry is None:
        raise AnnexBError("init segment has no avc1/avc3/hvc1/hev1 sample entry")
    kind, payload_start, payload_end = entry
    if kind in ("avc1", "avc3"):
        codec, mime = "h264", "video/avc"
        raw = _child_box(data, payload_start, payload_end, "avcC")
        if raw is None:
            raise AnnexBError("avc1 sample entry has no avcC")
        profile, nal_length, sets = _parse_avcc(raw)
    elif kind in ("hvc1", "hev1"):
        codec, mime = "hevc", "video/hevc"
        raw = _child_box(data, payload_start, payload_end, "hvcC")
        if raw is None:
            raise AnnexBError("hev1 sample entry has no hvcC")
        profile, nal_length, sets = _parse_hvcc(raw)
    else:
        raise AnnexBError(f"unsupported sample entry {kind}")
    if not sets:
        raise AnnexBError("parameter sets are missing from the decoder config")
    duration, size, flags = _trex_defaults(data, info)
    return StreamConfig(
        codec=codec, mime=mime, profile=profile,
        width=info.width, height=info.height, timescale=info.timescale,
        nal_length_size=nal_length, csd=_csd(codec, sets), parameter_sets=tuple(sets),
        default_sample_duration=duration, default_sample_size=size,
        default_sample_flags=flags if flags is not None else info.default_sample_flags,
    )


def _sample_entry(data: bytes) -> tuple[str, int, int] | None:
    stsd = find_box(data, ["moov", "trak", "mdia", "minf", "stbl", "stsd"])
    if not stsd:
        return None
    ps, be = stsd
    # full box (4) + entry_count (4), then sample entries. Take the first visual one.
    for kind, eps, ebe in iter_boxes(data, ps + 8, be):
        if kind in ("avc1", "avc3", "hvc1", "hev1"):
            return kind, eps, ebe
        break
    return None


def _child_box(data: bytes, entry_start: int, entry_end: int, kind: str) -> bytes | None:
    """Payload of a child box sitting after the 78-byte VisualSampleEntry prefix."""
    if entry_start + 78 > entry_end:
        raise AnnexBError("visual sample entry is truncated")
    found = find_box(data, [kind], entry_start + 78, entry_end)
    if not found:
        return None
    cps, cbe = found
    return data[cps:cbe]


def _trex_defaults(data: bytes, info: InitInfo) -> tuple[int, int, int | None]:
    trex = find_box(data, ["moov", "mvex", "trex"])
    if not trex:
        return 0, 0, info.default_sample_flags
    ps, be = trex
    # version/flags, track_ID, default_description_index, duration, size, flags
    if be - ps < 24:
        return 0, 0, info.default_sample_flags
    duration, size, flags = struct.unpack_from(">III", data, ps + 12)
    return duration, size, flags


def _parse_avcc(raw: bytes) -> tuple[str, int, list[tuple[int, bytes]]]:
    if len(raw) < 7 or raw[0] != 1:
        raise AnnexBError("avcC is truncated or has a bad version")
    profile_idc = raw[1]
    compat = raw[2]
    if profile_idc == 66 and (compat & 0x40):
        profile = "constrained_baseline"
    else:
        profile = _AVC_PROFILES.get(profile_idc, f"profile_{profile_idc}")
    nal_length = (raw[4] & 0x03) + 1
    if nal_length not in (1, 2, 3, 4):
        raise AnnexBError(f"impossible NAL length size {nal_length}")
    pos = 5
    num_sps = raw[pos] & 0x1F
    pos += 1
    if num_sps > 32:
        raise AnnexBError("too many SPS")
    sets: list[tuple[int, bytes]] = []
    pos = _read_nal_array(raw, pos, num_sps, _H264_SPS, sets)
    if pos >= len(raw):
        raise AnnexBError("avcC ends before the PPS count")
    num_pps = raw[pos]
    pos += 1
    if num_pps > 32:
        raise AnnexBError("too many PPS")
    pos = _read_nal_array(raw, pos, num_pps, _H264_PPS, sets)
    if not any(t == _H264_SPS for t, _ in sets) or not any(t == _H264_PPS for t, _ in sets):
        raise AnnexBError("avcC is missing SPS or PPS")
    return profile, nal_length, sets


def _parse_hvcc(raw: bytes) -> tuple[str, int, list[tuple[int, bytes]]]:
    # HEVCDecoderConfigurationRecord fixed header is 23 bytes (ISO/IEC 14496-15).
    if len(raw) < 23 or raw[0] != 1:
        raise AnnexBError("hvcC is truncated or has a bad version")
    profile_idc = raw[1] & 0x1F
    if profile_idc == 0:
        # Compatibility flags are stored MSB-first: bit 31 is profile 0.
        compat = struct.unpack_from(">I", raw, 2)[0]
        if compat & (1 << 30):
            profile_idc = 1
        elif compat & (1 << 29):
            profile_idc = 2
    profile = _HEVC_PROFILES.get(profile_idc, f"profile_{profile_idc}")
    nal_length = (raw[21] & 0x03) + 1
    num_arrays = raw[22]
    if num_arrays > _MAX_ARRAYS:
        raise AnnexBError("too many hvcC arrays")
    pos = 23
    sets: list[tuple[int, bytes]] = []
    for _ in range(num_arrays):
        if pos + 3 > len(raw):
            raise AnnexBError("hvcC array header is truncated")
        nal_type = raw[pos] & 0x3F
        num_nalus = struct.unpack_from(">H", raw, pos + 1)[0]
        pos += 3
        if num_nalus > 32:
            raise AnnexBError("too many NALs in one hvcC array")
        pos = _read_nal_array(raw, pos, num_nalus, nal_type, sets)
    order = {_HEVC_VPS: 0, _HEVC_SPS: 1, _HEVC_PPS: 2}
    sets = [s for s in sets if s[0] in order]
    sets.sort(key=lambda s: order[s[0]])
    have = {t for t, _ in sets}
    if {_HEVC_VPS, _HEVC_SPS, _HEVC_PPS} - have:
        raise AnnexBError("hvcC is missing VPS, SPS or PPS")
    return profile, nal_length, sets


def _read_nal_array(raw: bytes, pos: int, count: int, nal_type: int,
                    out: list[tuple[int, bytes]]) -> int:
    for _ in range(count):
        if pos + 2 > len(raw):
            raise AnnexBError("parameter set length is truncated")
        length = struct.unpack_from(">H", raw, pos)[0]
        pos += 2
        if length <= 0 or pos + length > len(raw):
            raise AnnexBError("parameter set extends outside its box")
        out.append((nal_type, raw[pos:pos + length]))
        pos += length
    return pos


def _csd(codec: str, sets: list[tuple[int, bytes]]) -> tuple[bytes, ...]:
    """H.264: ``[SPS, PPS]`` each with a start code. HEVC: one ``VPS+SPS+PPS`` blob."""
    if codec == "h264":
        sps = b"".join(START_CODE + nal for t, nal in sets if t == _H264_SPS)
        pps = b"".join(START_CODE + nal for t, nal in sets if t == _H264_PPS)
        return (sps, pps)
    blob = b"".join(START_CODE + nal for _, nal in sets)
    return (blob,)


def _fragment_to_access_units(data: bytes, config: StreamConfig) -> list[AccessUnit]:
    if config.timescale <= 0:
        raise AnnexBError("timescale is zero")
    if config.nal_length_size not in (1, 2, 3, 4):
        raise AnnexBError("bad NAL length size")
    moof = _top_box(data, "moof")
    if moof is None:
        raise AnnexBError("fragment has no moof")
    moof_start, moof_end = moof
    moof_header = 16 if data[moof_start:moof_start + 4] == b"\x00\x00\x00\x01" else 8
    traf = find_box(data, ["traf"], moof_start + moof_header, moof_end)
    if traf is None:
        raise AnnexBError("moof has no traf")
    mdat_ranges = _mdat_payloads(data)
    if not mdat_ranges:
        raise AnnexBError("fragment has no mdat")
    run = _parse_traf(data, traf[0], traf[1], config)
    units: list[AccessUnit] = []
    cursor: int | None = None
    ticks = run.decode_time
    for trun in run.truns:
        pos = _sample_origin(data, trun.data_offset, moof_start, moof_end, mdat_ranges,
                             cursor, run.base_is_moof)
        for sample in trun.samples:
            if sample.size <= 0:
                raise AnnexBError("sample size is zero")
            if sample.size > len(data) or pos < 0 or pos + sample.size > len(data):
                raise AnnexBError("sample extends outside the fragment")
            media_us = _ticks_to_us(ticks, config.timescale)
            sample_bytes = memoryview(data)[pos:pos + sample.size]
            units.append(_to_access_unit(sample_bytes, config, sample.flags, media_us))
            pos += sample.size
            ticks += sample.duration
            if len(units) > _MAX_SAMPLES:
                raise AnnexBError("too many samples in one fragment")
        cursor = pos
    return units


@dataclass
class _Sample:
    duration: int
    size: int
    flags: int | None


@dataclass
class _Trun:
    data_offset: int | None
    samples: list[_Sample]


@dataclass
class _Run:
    decode_time: int
    base_is_moof: bool
    truns: list[_Trun]


def _parse_traf(data: bytes, start: int, end: int, config: StreamConfig) -> _Run:
    default_duration = config.default_sample_duration
    default_size = config.default_sample_size
    default_flags = config.default_sample_flags
    base_is_moof = False
    decode_time: int | None = None
    truns: list[_Trun] = []
    for kind, ps, be in iter_boxes(data, start, end):
        if kind == "tfhd":
            default_duration, default_size, default_flags, base_is_moof = _parse_tfhd(
                data, ps, be, default_duration, default_size, default_flags)
        elif kind == "tfdt" and decode_time is None:
            decode_time = _parse_tfdt(data, ps, be)
        elif kind == "trun":
            truns.append(_parse_trun(data, ps, be, default_duration, default_size, default_flags))
    if not truns:
        raise AnnexBError("fragment has no trun")
    return _Run(0 if decode_time is None else decode_time, base_is_moof, truns)


def _parse_tfhd(data: bytes, ps: int, be: int, duration: int, size: int,
                flags: int | None) -> tuple[int, int, int | None, bool]:
    if be - ps < 8:
        raise AnnexBError("tfhd is truncated")
    tf = struct.unpack_from(">I", data, ps)[0] & 0xFFFFFF
    pos = ps + 8  # version/flags + track_ID
    if tf & 0x000001:
        pos += 8
    if tf & 0x000002:
        pos += 4
    if pos > be:
        raise AnnexBError("tfhd is truncated")
    if tf & 0x000008:
        if pos + 4 > be:
            raise AnnexBError("tfhd duration is truncated")
        duration = struct.unpack_from(">I", data, pos)[0]
        pos += 4
    if tf & 0x000010:
        if pos + 4 > be:
            raise AnnexBError("tfhd size is truncated")
        size = struct.unpack_from(">I", data, pos)[0]
        pos += 4
    if tf & 0x000020:
        if pos + 4 > be:
            raise AnnexBError("tfhd flags are truncated")
        flags = struct.unpack_from(">I", data, pos)[0]
    return duration, size, flags, bool(tf & 0x020000)


def _parse_tfdt(data: bytes, ps: int, be: int) -> int:
    if be - ps < 8:
        raise AnnexBError("tfdt is truncated")
    version = data[ps]
    if version == 1:
        if be - ps < 12:
            raise AnnexBError("tfdt is truncated")
        return struct.unpack_from(">Q", data, ps + 4)[0]
    return struct.unpack_from(">I", data, ps + 4)[0]


def _parse_trun(data: bytes, ps: int, be: int, default_duration: int, default_size: int,
                default_flags: int | None) -> _Trun:
    if be - ps < 8:
        raise AnnexBError("trun is truncated")
    vf = struct.unpack_from(">I", data, ps)[0]
    flags = vf & 0xFFFFFF
    count = struct.unpack_from(">I", data, ps + 4)[0]
    if count > _MAX_SAMPLES:
        raise AnnexBError("trun sample count is absurd")
    entry = 0
    if flags & 0x000100:
        entry += 4
    if flags & 0x000200:
        entry += 4
    if flags & 0x000400:
        entry += 4
    if flags & 0x000800:
        entry += 4
    pos = ps + 8
    data_offset: int | None = None
    first_flags: int | None = None
    if flags & 0x000001:
        if pos + 4 > be:
            raise AnnexBError("trun data_offset is truncated")
        data_offset = struct.unpack_from(">i", data, pos)[0]
        pos += 4
    if flags & 0x000004:
        if pos + 4 > be:
            raise AnnexBError("trun first_sample_flags is truncated")
        first_flags = struct.unpack_from(">I", data, pos)[0]
        pos += 4
    if pos + count * entry > be:
        raise AnnexBError("trun sample table is truncated")
    samples: list[_Sample] = []
    for index in range(count):
        duration = default_duration
        size = default_size
        sample_flags = default_flags
        if flags & 0x000100:
            duration = struct.unpack_from(">I", data, pos)[0]
            pos += 4
        if flags & 0x000200:
            size = struct.unpack_from(">I", data, pos)[0]
            pos += 4
        if flags & 0x000400:
            sample_flags = struct.unpack_from(">I", data, pos)[0]
            pos += 4
        elif index == 0 and first_flags is not None:
            sample_flags = first_flags
        if flags & 0x000800:
            pos += 4
        if size <= 0:
            raise AnnexBError("sample size is zero")
        samples.append(_Sample(duration, size, sample_flags))
    if not samples:
        raise AnnexBError("trun has no samples")
    return _Trun(data_offset, samples)


def _sample_origin(data: bytes, data_offset: int | None, moof_start: int, moof_end: int,
                   mdats: list[tuple[int, int]], cursor: int | None, base_is_moof: bool) -> int:
    """Byte offset of this run's first sample. Prefers an offset that lands in an mdat."""
    if data_offset is None:
        if cursor is not None:
            return cursor
        return mdats[0][0]
    # default-base-is-moof (what ffmpeg writes) counts from the moof. Without it the
    # implicit base is the first byte after the moof. Try the other readings before failing.
    if base_is_moof:
        candidates = (moof_start + data_offset, moof_end + data_offset, data_offset)
    else:
        candidates = (moof_end + data_offset, moof_start + data_offset, data_offset)
    for pos in candidates:
        if any(a <= pos < b for a, b in mdats):
            return pos
    for pos in candidates:
        if 0 <= pos < len(data):
            return pos
    raise AnnexBError("sample data offset falls outside the fragment")


def _mdat_payloads(data: bytes) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    for kind, start, end in _iter_top(data):
        if kind == "mdat":
            header = 16 if data[start:start + 4] == b"\x00\x00\x00\x01" else 8
            ranges.append((start + header, end))
    return ranges


def _top_box(data: bytes, kind: str) -> tuple[int, int] | None:
    for name, start, end in _iter_top(data):
        if name == kind:
            return start, end
    return None


def _iter_top(data: bytes):
    pos = 0
    end = len(data)
    seen = 0
    while pos + 8 <= end:
        if seen > 64:
            raise AnnexBError("too many top-level boxes")
        seen += 1
        size = struct.unpack_from(">I", data, pos)[0]
        name = data[pos + 4:pos + 8].decode("latin-1")
        header = 8
        if size == 1:
            if pos + 16 > end:
                raise AnnexBError("64-bit box size is truncated")
            size = struct.unpack_from(">Q", data, pos + 8)[0]
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            raise AnnexBError(f"box {name!r} has an implausible size")
        yield name, pos, pos + size
        pos += size


def _to_access_unit(sample: memoryview, config: StreamConfig, flags: int | None,
                    media_us: int) -> AccessUnit:
    nals = _length_prefixed_nals(sample, config.nal_length_size)
    types = [_nal_type(nal, config.codec) for nal in nals]
    keyframe = _flags_say_sync(flags) or _has_idr(types, config.codec)
    chunks: list[bytes | memoryview] = []
    if keyframe:
        present = set(types)
        for nal_type, raw in config.parameter_sets:
            if nal_type not in present and _is_parameter_set(nal_type, config.codec):
                chunks.append(START_CODE)
                chunks.append(raw)
    for nal in nals:
        chunks.append(START_CODE)
        chunks.append(nal)
    return AccessUnit(keyframe, media_us, b"".join(chunks))


def _length_prefixed_nals(sample: memoryview, length_size: int) -> list[memoryview]:
    nals: list[memoryview] = []
    pos = 0
    size = len(sample)
    while pos < size:
        if len(nals) >= _MAX_NALS:
            raise AnnexBError("too many NALs in one sample")
        if pos + length_size > size:
            raise AnnexBError("NAL length is truncated")
        length = int.from_bytes(sample[pos:pos + length_size], "big")
        pos += length_size
        if length <= 0:
            raise AnnexBError("NAL length is zero")
        if pos + length > size:
            raise AnnexBError("NAL extends outside the sample")
        nals.append(sample[pos:pos + length])
        pos += length
    if not nals:
        raise AnnexBError("sample has no NALs")
    return nals


def _nal_type(nal: memoryview, codec: str) -> int:
    if codec == "h264":
        if len(nal) < 1:
            raise AnnexBError("empty NAL")
        return nal[0] & 0x1F
    if len(nal) < 2:
        raise AnnexBError("truncated HEVC NAL")
    return (nal[0] >> 1) & 0x3F


def _is_parameter_set(nal_type: int, codec: str) -> bool:
    if codec == "h264":
        return nal_type in (_H264_SPS, _H264_PPS)
    return nal_type in (_HEVC_VPS, _HEVC_SPS, _HEVC_PPS)


def _has_idr(types: list[int], codec: str) -> bool:
    if codec == "h264":
        return _H264_IDR in types
    return any(t in _HEVC_IRAP for t in types)


def _flags_say_sync(flags: int | None) -> bool:
    """Same rule as ``mp4.parse_moof``: not non-sync, and not predicted (depends_on == 1)."""
    if flags is None:
        return False
    depends_on = (flags >> 24) & 0x3
    return not (flags & _NON_SYNC) and depends_on != 1


def _ticks_to_us(ticks: int, timescale: int) -> int:
    if ticks < 0:
        raise AnnexBError("negative media time")
    us = (ticks * 1_000_000 + timescale // 2) // timescale
    if us >= 2**63:
        raise AnnexBError("media time does not fit in an int64")
    return us
