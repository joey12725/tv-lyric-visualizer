"""Lyric sources and parsers.

Sources, in order: Music Assistant's own metadata for the track, then LRCLIB.
LRCLIB answers are cached on disk (cache/lyrics) for a week, including misses,
and requests are spaced at least a second apart.

Lyric text is kept in memory and in the cache directory only.  Nothing in this
module logs lyric text.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiohttp
import yaml

log = logging.getLogger("portal.lyrics")

USER_AGENT = "tv-visualizer/0.1"
LRCLIB = "https://lrclib.net/api"
CACHE_TTL = 7 * 24 * 3600

_TIME_TAG = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")
_META_TAG = re.compile(r"^\[([A-Za-z#]+):(.*)\]\s*$")
_WORD_TAG = re.compile(r"<(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?>")


@dataclass
class LyricLine:
    t: float
    text: str
    e: float | None = None
    # word timings when the source has them: [{"w": str, "t": float, "e": float | None}]
    words: list[dict[str, Any]] | None = None


@dataclass
class Lyrics:
    source: str  # "ma", "lrclib:<id>", ...
    tier: str  # "word" | "line" | "none"
    lines: list[LyricLine] = field(default_factory=list)
    word_conf: float = 0.3

    def to_json(self) -> dict[str, Any]:
        return {
            "source": self.source, "tier": self.tier, "word_conf": self.word_conf,
            "lines": [{"t": l.t, "e": l.e, "text": l.text, "words": l.words} for l in self.lines],
        }

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> "Lyrics":
        return cls(d["source"], d["tier"],
                   [LyricLine(l["t"], l["text"], l.get("e"), l.get("words")) for l in d.get("lines", [])],
                   d.get("word_conf", 0.3))


def _tag_seconds(minutes: str, seconds: str, frac: str | None) -> float:
    value = int(minutes) * 60 + int(seconds)
    if frac:
        value += int(frac) / (10 ** len(frac))
    return float(value)


def parse_lrc(text: str) -> Lyrics:
    """Parse LRC, including enhanced (A2) LRC with ``<mm:ss.xx>`` word tags.

    Handles several time tags on one line, ``[offset:ms]`` (positive = lyrics
    earlier, as in the de-facto spec) and ignores other metadata tags.
    """
    lines: list[LyricLine] = []
    offset = 0.0
    any_words = False
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        meta = _META_TAG.match(raw)
        if meta and not _TIME_TAG.match(raw):
            if meta.group(1).lower() == "offset":
                try:
                    offset = float(meta.group(2).strip()) / 1000.0
                except ValueError:
                    pass
            continue
        times: list[float] = []
        pos = 0
        while True:
            m = _TIME_TAG.match(raw, pos)
            if not m:
                break
            times.append(_tag_seconds(*m.groups()))
            pos = m.end()
            while pos < len(raw) and raw[pos] == " ":
                pos += 1
        if not times:
            continue
        body = raw[pos:].strip()
        words: list[dict[str, Any]] | None = None
        line_end: float | None = None
        if _WORD_TAG.search(body):
            words = []
            parts = _WORD_TAG.split(body)
            # parts: [leading text, mm, ss, frac, text, mm, ss, frac, text, ...]
            lead = parts[0].strip()
            tagged: list[tuple[float, str]] = []
            for i in range(1, len(parts), 4):
                tagged.append((_tag_seconds(parts[i], parts[i + 1], parts[i + 2]), parts[i + 3]))
            for j, (wt, wtext) in enumerate(tagged):
                nxt = tagged[j + 1][0] if j + 1 < len(tagged) else None
                if not wtext.strip():
                    if nxt is None:
                        line_end = wt  # trailing tag marks the end of the line
                    continue
                words.append({"w": wtext, "t": wt, "e": nxt})
            if lead and words:
                words.insert(0, {"w": lead + " ", "t": times[0], "e": words[0]["t"]})
            body = _WORD_TAG.sub("", body)
            body = re.sub(r"\s+", " ", body).strip()
            words = _merge_syllables(words)
            if not words:
                words = None
        for t in times:
            if words is not None and len(times) == 1:
                any_words = True
                lines.append(LyricLine(t, body, line_end, words))
            else:
                lines.append(LyricLine(t, body))
    lines.sort(key=lambda l: l.t)
    if offset:
        for l in lines:
            l.t = max(0.0, l.t - offset)
            if l.e is not None:
                l.e = max(0.0, l.e - offset)
            for w in l.words or []:
                w["t"] = max(0.0, w["t"] - offset)
                if w.get("e") is not None:
                    w["e"] = max(0.0, w["e"] - offset)
    tier = "none" if not any(l.text for l in lines) else ("word" if any_words else "line")
    return Lyrics("lrc", tier, lines, 0.8 if any_words else 0.3)


def _merge_syllables(tokens: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Join tokens that are syllables of one word (no whitespace between them)."""
    out: list[dict[str, Any]] = []
    glue = False
    for tok in tokens:
        text = tok["w"]
        if glue and out and not text[:1].isspace():
            out[-1]["w"] += text.strip()
            if tok.get("e") is not None:
                out[-1]["e"] = tok["e"]
        else:
            out.append({"w": text.strip(), "t": tok["t"], "e": tok.get("e")})
        glue = not text[-1:].isspace()
    return [w for w in out if w["w"]]


def parse_lyricsfile(text: str) -> Lyrics:
    """Parse LRCLIB's "lyricsfile" YAML.

    Verified shape (2026-11): ``{version, metadata{title,artist,album,duration_ms},
    lines:[{text,start_ms,end_ms?,words?:[{text,start_ms,end_ms?}]}], plain?}``.
    Word ``text`` carries its trailing space; a token without one is a syllable
    that continues into the next token.
    """
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        return Lyrics("lyricsfile", "none")
    if not isinstance(doc, dict) or not isinstance(doc.get("lines"), list):
        return Lyrics("lyricsfile", "none")
    lines: list[LyricLine] = []
    any_words = False
    for row in doc["lines"]:
        if not isinstance(row, dict) or row.get("start_ms") is None:
            continue
        body = str(row.get("text") or "").strip()
        t = float(row["start_ms"]) / 1000.0
        e = float(row["end_ms"]) / 1000.0 if row.get("end_ms") is not None else None
        words = None
        if isinstance(row.get("words"), list) and row["words"]:
            toks = []
            for w in row["words"]:
                if not isinstance(w, dict) or w.get("start_ms") is None or w.get("text") is None:
                    continue
                toks.append({
                    "w": str(w["text"]), "t": float(w["start_ms"]) / 1000.0,
                    "e": float(w["end_ms"]) / 1000.0 if w.get("end_ms") is not None else None,
                })
            for j, tok in enumerate(toks):
                if tok["e"] is None and j + 1 < len(toks):
                    tok["e"] = toks[j + 1]["t"]
            words = _merge_syllables(toks) or None
            any_words = any_words or bool(words)
        if body or words:
            lines.append(LyricLine(t, body or " ".join(w["w"] for w in words or []), e, words))
    lines.sort(key=lambda l: l.t)
    tier = "none" if not lines else ("word" if any_words else "line")
    # LRCLIB word timings disagree with its own line timings by a few hundred ms on
    # some records, so they are trusted less than a hand-made enhanced LRC.
    return Lyrics("lyricsfile", tier, lines, 0.7 if any_words else 0.3)


def clean_title(title: str) -> str:
    """Strip the decorations streaming services add to titles."""
    t = re.sub(r"\s*[\(\[](feat\.?|ft\.?|with|from)\b[^\)\]]*[\)\]]", "", title, flags=re.I)
    t = re.sub(r"\s*[\(\[][^\)\]]*(remaster|version|edit|mix|live|mono|stereo|deluxe|bonus)[^\)\]]*[\)\]]", "", t, flags=re.I)
    t = re.sub(r"\s+-\s+.*(remaster|version|edit|mix|live|mono|stereo).*$", "", t, flags=re.I)
    return t.strip() or title.strip()


def cache_key(artist: str, title: str, duration: float | None) -> str:
    basis = f"{artist.strip().lower()}|{title.strip().lower()}|{int(round(duration or 0))}"
    return hashlib.sha1(basis.encode("utf-8")).hexdigest()


def pick_candidate(cands: list[dict[str, Any]], duration: float | None) -> dict[str, Any] | None:
    """Choose the LRCLIB record closest in duration, preferring better timing."""
    usable = [c for c in cands if isinstance(c, dict) and not c.get("instrumental")
              and (c.get("syncedLyrics") or c.get("lyricsfile"))]
    if not usable:
        return None

    def rank(c: dict[str, Any]) -> tuple[float, int]:
        diff = abs(float(c.get("duration") or 0) - duration) if duration else 0.0
        # durations within 2 s are the same recording as far as LRCLIB is concerned
        bucket = 0.0 if diff <= 2.0 else diff
        quality = 0 if c.get("hasWordSync") else 1
        return (bucket, quality)

    best = min(usable, key=rank)
    if duration and abs(float(best.get("duration") or 0) - duration) > 8.0:
        return None  # a different edit; timings would be wrong
    return best


def lyrics_from_lrclib_record(rec: dict[str, Any]) -> Lyrics:
    result = Lyrics("lrclib", "none")
    if rec.get("lyricsfile"):
        result = parse_lyricsfile(rec["lyricsfile"])
    if result.tier != "word" and rec.get("syncedLyrics"):
        alt = parse_lrc(rec["syncedLyrics"])
        if alt.tier != "none" and (result.tier == "none" or alt.tier == "word"):
            result = alt
    result.source = f"lrclib:{rec.get('id')}"
    return result


class LyricsFetcher:
    def __init__(self, cache_dir: Path, session: aiohttp.ClientSession | None = None,
                 base_url: str = LRCLIB, enabled: bool = True) -> None:
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._session = session
        self._own_session = session is None
        self.base_url = base_url.rstrip("/")
        self.enabled = enabled
        self._lock = asyncio.Lock()
        self._last_request = 0.0
        self.requests_made = 0

    async def close(self) -> None:
        if self._own_session and self._session:
            await self._session.close()

    async def _get_json(self, path: str, params: dict[str, str]) -> tuple[int, Any]:
        async with self._lock:  # one request at a time, at most one per second
            wait = self._last_request + 1.05 - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            if self._session is None:
                self._session = aiohttp.ClientSession()
            self._last_request = time.monotonic()
            self.requests_made += 1
            try:
                async with self._session.get(
                    f"{self.base_url}{path}", params=params, headers={"User-Agent": USER_AGENT},
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as resp:
                    if resp.status != 200:
                        return resp.status, None
                    return 200, await resp.json(content_type=None)
            finally:
                self._last_request = time.monotonic()

    def _cache_path(self, artist: str, title: str, duration: float | None) -> Path:
        return self.cache_dir / f"{cache_key(artist, title, duration)}.json"

    async def lrclib(self, artist: str, title: str, album: str | None, duration: float | None) -> Lyrics | None:
        """Look a track up on LRCLIB (cached). Returns None when nothing usable exists."""
        if not artist or not title:
            return None
        path = self._cache_path(artist, title, duration)
        if path.exists():
            try:
                cached = json.loads(path.read_text("utf-8"))
                if time.time() - cached.get("fetched_at", 0) < CACHE_TTL:
                    return Lyrics.from_json(cached["lyrics"]) if cached.get("lyrics") else None
            except (ValueError, KeyError, OSError):
                pass
        if not self.enabled:
            return None
        result: Lyrics | None = None
        ok = True
        try:
            rec = None
            params = {"artist_name": artist, "track_name": title}
            if album:
                params["album_name"] = album
            if duration:
                params["duration"] = str(int(round(duration)))
            status, body = await self._get_json("/get", params)
            if status == 200 and isinstance(body, dict):
                rec = pick_candidate([body], duration)
            elif status not in (200, 404):
                ok = False
            if rec is None:
                status, body = await self._get_json(
                    "/search", {"artist_name": artist, "track_name": clean_title(title)})
                if status == 200 and isinstance(body, list):
                    rec = pick_candidate(body, duration)
                    ok = True
                elif status != 404:
                    ok = False
            if rec is not None:
                result = lyrics_from_lrclib_record(rec)
                if result.tier == "none":
                    result = None
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, TypeError) as err:
            # ValueError/TypeError: a body that is not JSON, or a record with fields of the wrong type
            log.warning("LRCLIB request failed: %s", type(err).__name__)
            result = None
            ok = False
        if ok:  # cache hits and misses, but not network failures
            try:
                path.write_text(json.dumps({
                    "fetched_at": time.time(), "lyrics": result.to_json() if result else None,
                }), "utf-8")
            except OSError:
                pass
        log.info("LRCLIB lookup: %s", f"{result.tier} ({len(result.lines)} lines)" if result else "nothing")
        return result


def lyrics_from_ma(lrc_lyrics: str | None, plain: str | None) -> Lyrics | None:
    """Turn what Music Assistant returns into Lyrics (line level at best: MA strips word tags)."""
    for text in (lrc_lyrics, plain):
        if text and _TIME_TAG.search(text):
            parsed = parse_lrc(text)
            if parsed.tier != "none":
                parsed.source = "ma"
                return parsed
    return None
