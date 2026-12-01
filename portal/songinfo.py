"""Short, non-lyric facts about a track for automatic preset selection.

``gather`` asks Music Assistant (track, then album, then first artist) and, only when that
yields fewer than two genres, MusicBrainz. Every source is optional. Offline, a missing
token, a failed call and a busy MusicBrainz all return a small JSON-able ``info`` dict
instead of raising. Nothing here stores lyrics or long descriptions.

Cache: ``cache/songinfo/<sha1(key)>.json`` for 30 days (1 day when MusicBrainz failed or
was offline). A sibling ``cache/audiofeat/<sha1(key)>.json``, written by the engine after
a full play, is attached unchanged as ``info["audio"]``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import socket
import time
from pathlib import Path
from typing import Any

import aiohttp

log = logging.getLogger("portal.songinfo")

USER_AGENT = "tv-visualizer/0.1"
MB_ROOT = "https://musicbrainz.org/ws/2/"
MB_INTERVAL = 1.1
MB_TIMEOUT = 5.0
GATHER_BUDGET = 8.0
POSITIVE_TTL = 30 * 24 * 3600
NEGATIVE_TTL = 24 * 3600
# MusicBrainz is asked only when Music Assistant produced fewer than this many genres.
MA_GENRES_BEFORE_SKIP = 2
GENRE_LIMIT = 12

FAMILIES = ("hip-hop", "edm", "electronic", "pop", "rock", "hard", "indie", "folk", "soul",
            "jazz", "classical", "ambient", "world", "holiday")

# Album and artist descriptions are scanned for these words only. The text itself is dropped.
DESCRIPTION_KEYWORDS = ("christmas", "holiday", "soul", "ambient", "acoustic")

# How hard each Music Assistant string pulls on the family mix. Track and album outweigh the artist.
WEIGHT_TRACK_GENRE = 3.0
WEIGHT_ALBUM_GENRE = 2.2
WEIGHT_ARTIST_GENRE = 1.0
WEIGHT_TRACK_STYLE = 1.8
WEIGHT_ALBUM_STYLE = 1.4
WEIGHT_ARTIST_STYLE = 0.7

_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_KEYWORD_RE = {word: re.compile(rf"\b{re.escape(word)}\b") for word in DESCRIPTION_KEYWORDS}

# Process-wide: one MusicBrainz request at a time, at least MB_INTERVAL seconds apart.
_DNS_DOWN = False


class _Limiter:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._next = 0.0

    async def slot(self, deadline: float) -> bool:
        async with self._lock:
            now = time.monotonic()
            wait = self._next - now
            if wait > 0:
                if now + wait > deadline:
                    return False
                await asyncio.sleep(wait)
            self._next = time.monotonic() + MB_INTERVAL
            return time.monotonic() <= deadline + 0.05


_LIMITER = _Limiter()


def _norm(text: str) -> str:
    value = text.lower().replace("&", " and ").replace("/", " ").replace("-", " ").replace("+", " ")
    value = re.sub(r"[^a-z0-9\s]", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def _mood_key(text: str) -> str:
    value = text.lower().replace("/", " ").replace("-", " ")
    value = re.sub(r"[^a-z\s]", "", value)
    return re.sub(r"\s+", " ", value).strip()


def _w(*pairs: tuple[str, float]) -> dict[str, float]:
    return {name: weight for name, weight in pairs}


# AllMusic genres and styles, plus common MusicBrainz genres. Unknown strings are ignored.
# Each entry's weights sum to 1. Longer phrases win over the single words inside them.
_ROWS: list[tuple[dict[str, float], tuple[str, ...]]] = [
    (_w(("hip-hop", 1),), (
        "rap", "hip hop", "hip-hop", "hiphop", "trap", "grime", "drill", "phonk", "crunk",
        "gangsta", "gangsta rap", "boom bap", "cloud rap", "east coast hip hop", "west coast hip hop",
        "southern hip hop", "g-funk", "g funk", "miami bass", "conscious hip hop", "horrorcore",
    )),
    (_w(("hip-hop", 0.7), ("indie", 0.3)), ("alternative rap", "alternative hip hop", "alternative hip-hop", "emo rap")),
    (_w(("hip-hop", 0.5), ("soul", 0.5)), ("hip hop soul",)),
    (_w(("hip-hop", 0.5), ("rock", 0.5)), ("rap rock",)),
    (_w(("hip-hop", 0.4), ("hard", 0.6)), ("rap metal", "nu metal", "nu-metal")),
    (_w(("hip-hop", 0.5), ("electronic", 0.5)), ("trip hop", "trip-hop")),
    (_w(("hip-hop", 0.5), ("ambient", 0.5)), ("chillhop", "lo fi hip hop", "lo-fi hip hop", "jazzhop")),
    (_w(("edm", 1),), (
        "edm", "house", "deep house", "tech house", "progressive house", "electro house", "techno",
        "minimal techno", "trance", "psytrance", "hardstyle", "hard trance", "drum and bass",
        "drum n bass", "drum & bass", "dnb", "d&b", "jungle", "dubstep", "brostep", "uk garage",
        "breakbeat", "breaks", "bassline", "big room", "tropical house", "bass music", "footwork",
        "juke", "acid house", "chicago house", "disco house", "future garage", "garage house",
        "electro", "eurodance", "hi nrg", "hi-nrg",
    )),
    (_w(("edm", 0.6), ("ambient", 0.4)), ("ambient house",)),
    (_w(("edm", 0.6), ("electronic", 0.4)), ("dance", "club", "electronica dance")),
    (_w(("edm", 0.7), ("pop", 0.3)), ("future bass", "dance pop", "dance-pop")),
    (_w(("edm", 0.5), ("hip-hop", 0.5)), ("jersey club", "moombahton")),
    (_w(("electronic", 1),), (
        "electronic", "electronica", "idm", "glitch", "synthwave", "retrowave", "vaporwave",
        "bitpop", "chiptune", "leftfield", "8-bit", "8 bit",
    )),
    (_w(("electronic", 0.7), ("ambient", 0.3)), ("downtempo", "chillout", "chill-out", "chillwave")),
    (_w(("electronic", 0.75), ("pop", 0.25)), ("synth pop", "synth-pop", "synthpop")),
    (_w(("electronic", 0.6), ("pop", 0.4)), ("electropop", "electro pop", "electro-pop", "hyperpop", "europop")),
    (_w(("electronic", 0.6), ("indie", 0.4)), ("indietronica", "alternative dance")),
    (_w(("electronic", 0.5), ("rock", 0.5)), ("new wave", "electroclash", "krautrock")),
    (_w(("electronic", 0.6), ("rock", 0.4)), ("cold wave", "coldwave", "dark wave", "darkwave")),
    (_w(("electronic", 0.5), ("ambient", 0.5)), ("experimental", "experimental electronic")),
    (_w(("electronic", 0.5), ("hard", 0.5)), ("ebm", "industrial", "aggrotech")),
    (_w(("pop", 1),), (
        "pop", "teen pop", "bubblegum", "bubblegum pop", "adult contemporary", "contemporary pop",
        "traditional pop", "sunshine pop",
    )),
    (_w(("pop", 0.5), ("rock", 0.5)), (
        "pop rock", "pop/rock", "contemporary pop/rock", "contemporary pop rock",
    )),
    (_w(("pop", 0.6), ("indie", 0.4)), ("art pop", "alternative pop", "chamber pop")),
    (_w(("pop", 0.6), ("rock", 0.4)), ("power pop", "soft rock")),
    (_w(("pop", 0.5), ("soul", 0.3), ("electronic", 0.2)), ("city pop",)),
    (_w(("pop", 0.5), ("classical", 0.5)), ("baroque pop",)),
    (_w(("pop", 0.6), ("jazz", 0.4)), ("vocal", "vocal pop")),
    (_w(("pop", 0.5), ("ambient", 0.3), ("jazz", 0.2)), ("easy listening", "lounge")),
    (_w(("rock", 1),), (
        "rock", "classic rock", "album rock", "arena rock", "progressive rock", "prog rock",
        "prog", "psychedelic rock", "psychedelic", "art rock", "space rock", "heartland rock",
        "rock and roll", "rock & roll", "rock n roll",
    )),
    (_w(("rock", 0.6), ("hard", 0.4)), ("garage rock", "stoner rock", "stoner", "grunge", "psychobilly")),
    (_w(("rock", 0.6), ("ambient", 0.4)), ("post rock", "post-rock")),
    (_w(("rock", 0.7), ("indie", 0.3)), ("math rock",)),
    (_w(("rock", 0.6), ("jazz", 0.4)), ("blues rock",)),
    (_w(("rock", 0.7), ("folk", 0.3)), ("southern rock",)),
    (_w(("rock", 0.6), ("folk", 0.4)), ("rockabilly",)),
    (_w(("rock", 0.5), ("pop", 0.3), ("soul", 0.2)), ("yacht rock",)),
    (_w(("indie", 1),), ("indie", "alternative", "adult alternative", "indie pop rock")),
    (_w(("indie", 0.5), ("rock", 0.5)), (
        "indie rock", "alternative rock", "alt rock", "college rock", "alternative/indie rock",
        "alternative indie rock", "emo",
    )),
    (_w(("indie", 0.5), ("pop", 0.5)), ("indie pop", "jangle pop", "bedroom pop")),
    (_w(("indie", 0.5), ("folk", 0.5)), ("indie folk",)),
    (_w(("indie", 0.5), ("pop", 0.25), ("rock", 0.25)), ("alternative pop/rock", "alternative pop rock")),
    (_w(("indie", 0.4), ("rock", 0.4), ("ambient", 0.2)), ("shoegaze",)),
    (_w(("indie", 0.4), ("rock", 0.4), ("hard", 0.2)), ("post punk", "post-punk")),
    (_w(("hard", 1),), (
        "metal", "heavy metal", "thrash", "thrash metal", "death metal", "black metal", "doom metal",
        "doom", "metalcore", "deathcore", "hard rock", "punk", "punk rock", "hardcore", "hardcore punk",
        "screamo", "glam metal", "hair metal", "power metal", "nwobhm", "grindcore", "sludge",
        "alternative metal", "industrial metal", "progressive metal", "symphonic metal",
    )),
    (_w(("hard", 0.6), ("folk", 0.4)), ("folk metal",)),
    (_w(("hard", 0.6), ("pop", 0.4)), ("pop punk", "pop-punk")),
    (_w(("hard", 0.5), ("rock", 0.5)), ("gothic rock", "goth", "gothic")),
    (_w(("folk", 1),), (
        "folk", "country", "bluegrass", "americana", "singer songwriter", "singer-songwriter",
        "acoustic", "traditional folk", "honky tonk", "honky-tonk", "outlaw country",
        "contemporary country", "country pop", "traditional country",
    )),
    (_w(("folk", 0.5), ("rock", 0.5)), ("folk rock", "country rock")),
    (_w(("folk", 0.5), ("pop", 0.5)), ("folk pop",)),
    (_w(("folk", 0.6), ("indie", 0.4)), ("alt country", "alt-country", "alternative country")),
    (_w(("folk", 0.6), ("world", 0.4)), ("celtic", "fado")),
    (_w(("soul", 1),), (
        "soul", "r&b", "r and b", "rnb", "rhythm and blues", "rhythm & blues", "funk", "disco",
        "gospel", "neo soul", "neo-soul", "motown", "quiet storm", "contemporary r&b",
        "contemporary r and b", "boogie", "p funk", "p-funk", "philly soul", "northern soul",
        "doo wop", "doo-wop", "rare groove", "contemporary gospel",
    )),
    (_w(("soul", 0.6), ("hip-hop", 0.4)), ("new jack swing",)),
    (_w(("soul", 0.5), ("jazz", 0.5)), ("soul jazz", "jazz funk")),
    (_w(("soul", 0.7), ("indie", 0.3)), ("alternative r&b", "alternative r and b", "alt r&b")),
    (_w(("soul", 0.6), ("electronic", 0.4)), ("post disco", "post-disco", "italo disco")),
    (_w(("soul", 0.6), ("classical", 0.4)), ("religious", "worship", "ccm")),
    (_w(("jazz", 1),), (
        "jazz", "blues", "bebop", "hard bop", "cool jazz", "modal jazz", "free jazz", "swing",
        "big band", "smooth jazz", "vocal jazz", "standards", "dixieland", "ragtime", "stride",
        "gypsy jazz", "delta blues", "chicago blues", "electric blues",
    )),
    (_w(("jazz", 0.7), ("rock", 0.3)), ("fusion", "jazz fusion")),
    (_w(("jazz", 0.6), ("electronic", 0.4)), ("acid jazz", "nu jazz", "nu-jazz")),
    (_w(("jazz", 0.6), ("world", 0.4)), ("latin jazz", "bossa nova", "bossa")),
    (_w(("classical", 1),), (
        "classical", "soundtrack", "film score", "film music", "score", "stage & screen",
        "stage and screen", "opera", "operetta", "orchestral", "symphony", "chamber music",
        "chamber", "choral", "baroque", "romantic", "musical", "show tunes", "broadway",
        "contemporary classical", "minimalism", "art song", "cast recording",
    )),
    (_w(("classical", 0.5), ("electronic", 0.5)), ("video game music", "video game")),
    (_w(("classical", 0.4), ("jazz", 0.3), ("electronic", 0.3)), ("avant-garde", "avant garde")),
    (_w(("ambient", 1),), (
        "ambient", "new age", "drone", "lo-fi", "lo fi", "lofi", "dark ambient", "meditation",
        "soundscape", "ambient music",
    )),
    (_w(("ambient", 0.6), ("pop", 0.4)), ("ambient pop",)),
    (_w(("world", 1),), (
        "world", "international", "reggae", "latin", "afrobeat", "salsa", "cumbia", "samba",
        "bachata", "merengue", "dancehall", "rocksteady", "highlife", "soca", "kompa", "zouk",
        "mpb", "forro", "pagode", "african", "soukous", "roots reggae",
    )),
    (_w(("world", 0.6), ("pop", 0.4)), ("k-pop", "k pop", "kpop", "j-pop", "j pop", "jpop", "latin pop", "afrobeats")),
    (_w(("world", 0.5), ("rock", 0.5)), ("latin rock", "ska", "rock en espanol")),
    (_w(("world", 0.6), ("electronic", 0.4)), ("dub",)),
    (_w(("world", 0.5), ("edm", 0.5)), ("amapiano", "kuduro", "gqom")),
    (_w(("world", 0.5), ("hip-hop", 0.5)), ("reggaeton", "baile funk", "funk carioca", "dembow")),
    (_w(("holiday", 1),), (
        "holiday", "christmas", "xmas", "yuletide", "carol", "christmas music", "holiday music", "noel",
    )),
    (_w(("pop", 0.7), ("electronic", 0.3)), ("children's", "childrens", "children s", "children")),
]

GENRE_MAP: dict[str, dict[str, float]] = {}
for _weights, _names in _ROWS:
    for _name in _names:
        GENRE_MAP[_norm(_name)] = _weights
_PHRASES = tuple(sorted(GENRE_MAP, key=lambda phrase: (-len(phrase), phrase)))

# Common AllMusic moods -> (energy 0 still .. 1 full-tilt, valence 0 dark .. 1 bright).
_MOOD_ROWS: dict[str, tuple[float, float]] = {
    "Aggressive": (0.92, 0.18), "Agreeable": (0.40, 0.72), "Ambitious": (0.66, 0.62),
    "Angry": (0.88, 0.12), "Angst-Ridden": (0.70, 0.22),
    "Anguished": (0.62, 0.15), "Anxious": (0.66, 0.28), "Atmospheric": (0.30, 0.50),
    "Autumnal": (0.28, 0.40), "Bittersweet": (0.40, 0.42),     "Bitter": (0.55, 0.22),
    "Bleak": (0.32, 0.12), "Boisterous": (0.84, 0.72), "Brash": (0.80, 0.48),
    "Bravado": (0.72, 0.55),
    "Bright": (0.62, 0.84), "Brooding": (0.38, 0.24), "Calm": (0.18, 0.62),
    "Carefree": (0.58, 0.86), "Cathartic": (0.72, 0.48), "Celebratory": (0.80, 0.90),
    "Cerebral": (0.32, 0.48), "Cheerful": (0.68, 0.88), "Cold": (0.30, 0.28),
    "Comforting": (0.24, 0.70), "Complex": (0.48, 0.46), "Confident": (0.70, 0.72),
    "Confrontational": (0.86, 0.30), "Cynical": (0.48, 0.28), "Dark": (0.46, 0.18),
    "Defiant": (0.82, 0.40), "Dramatic": (0.70, 0.46), "Dreamy": (0.28, 0.62),
    "Driving": (0.86, 0.55), "Earnest": (0.48, 0.58), "Eerie": (0.36, 0.26),
    "Elegant": (0.34, 0.64), "Energetic": (0.88, 0.70), "Enigmatic": (0.40, 0.42),
    "Epic": (0.78, 0.58),
    "Ethereal": (0.26, 0.60), "Exciting": (0.86, 0.80), "Exuberant": (0.88, 0.88),
    "Festive": (0.74, 0.86), "Fiery": (0.90, 0.42), "Fun": (0.74, 0.86),
    "Gentle": (0.20, 0.68), "Giddy": (0.76, 0.90), "Gleeful": (0.78, 0.92),
    "Gloomy": (0.28, 0.18), "Gritty": (0.72, 0.32), "Groovy": (0.66, 0.70),
    "Happy": (0.72, 0.92), "Harsh": (0.84, 0.20), "Hazy": (0.30, 0.48),
    "Heartfelt": (0.42, 0.64), "Heavy": (0.78, 0.30), "Heroic": (0.76, 0.66),
    "Hopeful": (0.50, 0.74), "Humorous": (0.58, 0.78), "Hypnotic": (0.32, 0.48),
    "Intense": (0.88, 0.36), "Intimate": (0.26, 0.58), "Introspective": (0.30, 0.40),
    "Ironic": (0.46, 0.44), "Joyous": (0.80, 0.94), "Laid-Back": (0.28, 0.66),
    "Light": (0.40, 0.74), "Lively": (0.78, 0.80), "Lonely": (0.26, 0.20),
    "Lyrical": (0.36, 0.60),
    "Lush": (0.36, 0.66), "Melancholy": (0.30, 0.22), "Melancholic": (0.30, 0.22),
    "Mellow": (0.24, 0.60), "Menacing": (0.70, 0.16), "Mysterious": (0.40, 0.36),
    "Nocturnal": (0.36, 0.34), "Nostalgic": (0.32, 0.52), "Ominous": (0.48, 0.18),
    "Optimistic": (0.58, 0.80), "Passionate": (0.74, 0.60), "Peaceful": (0.14, 0.72),
    "Pessimistic": (0.34, 0.22), "Plaintive": (0.32, 0.28), "Playful": (0.66, 0.82),
    "Poignant": (0.36, 0.38), "Quirky": (0.60, 0.68), "Raucous": (0.88, 0.58),
    "Reckless": (0.86, 0.48),
    "Rebellious": (0.84, 0.46), "Reflective": (0.28, 0.42), "Relaxed": (0.18, 0.68),
    "Restless": (0.70, 0.40), "Romantic": (0.34, 0.70), "Rousing": (0.84, 0.72),
    "Rowdy": (0.90, 0.60), "Sad": (0.28, 0.16), "Sensual": (0.40, 0.62),
    "Sentimental": (0.30, 0.56), "Sexy": (0.52, 0.66), "Smooth": (0.32, 0.64),
    "Soft": (0.18, 0.66), "Solemn": (0.30, 0.32), "Somber": (0.28, 0.20),
    "Soothing": (0.16, 0.70), "Sophisticated": (0.36, 0.58), "Sparse": (0.18, 0.46),
    "Spiritual": (0.34, 0.60), "Spooky": (0.44, 0.30), "Sultry": (0.38, 0.58),
    "Summery": (0.55, 0.78),
    "Swaggering": (0.74, 0.64), "Sweet": (0.36, 0.78), "Tender": (0.22, 0.68),
    "Tense": (0.74, 0.24), "Theatrical": (0.62, 0.58), "Thoughtful": (0.28, 0.50),
    "Thrilling": (0.90, 0.70), "Trippy": (0.48, 0.52), "Triumphant": (0.82, 0.78),
    "Turbulent": (0.78, 0.32),
    "Uplifting": (0.70, 0.86), "Urgent": (0.86, 0.40), "Visceral": (0.88, 0.34),
    "Volatile": (0.90, 0.28), "Warm": (0.30, 0.72), "Whimsical": (0.52, 0.74),
    "Wistful": (0.28, 0.40), "Witty": (0.50, 0.70), "Yearning": (0.46, 0.36),
    "Chill": (0.20, 0.64), "Hedonistic": (0.72, 0.70), "Lazy": (0.12, 0.55),
    "Manic": (0.94, 0.46), "Meditative": (0.12, 0.58), "Nightmarish": (0.70, 0.10),
    "Outrageous": (0.84, 0.55), "Rollicking": (0.82, 0.78), "Rustic": (0.34, 0.56),
    "Searching": (0.48, 0.42), "Spacey": (0.30, 0.50), "Sprightly": (0.70, 0.82),
    "Street-Smart": (0.66, 0.48), "Suspenseful": (0.64, 0.32), "Tragic": (0.40, 0.14),
    "Unsettling": (0.58, 0.22), "Vulnerable": (0.30, 0.34), "Weary": (0.22, 0.30),
    "Wintry": (0.26, 0.36),
}
MOODS: dict[str, tuple[float, float]] = {}
for _label, _pair in _MOOD_ROWS.items():
    MOODS[_mood_key(_label)] = _pair


def matched_keywords(*texts: Any) -> list[str]:
    """The description keywords that occur as whole words. Order follows DESCRIPTION_KEYWORDS."""
    blob = " ".join(text.lower() for text in texts if isinstance(text, str))
    if not blob:
        return []
    return [word for word in DESCRIPTION_KEYWORDS if _KEYWORD_RE[word].search(blob)]


def map_genre(text: str) -> dict[str, float]:
    """Family weights for one genre or style string. Empty when nothing in the table matches."""
    key = _norm(text or "")
    if not key:
        return {}
    exact = GENRE_MAP.get(key)
    if exact is not None:
        return dict(exact)
    padded = f" {key} "
    found: list[dict[str, float]] = []
    for phrase in _PHRASES:
        needle = f" {phrase} "
        if needle in padded:
            found.append(GENRE_MAP[phrase])
            padded = padded.replace(needle, " ", 1)
            padded = re.sub(r"\s+", " ", padded)
    if not found:
        return {}
    totals: dict[str, float] = {}
    for dist in found:
        for family, weight in dist.items():
            totals[family] = totals.get(family, 0.0) + weight
    count = float(len(found))
    return {family: weight / count for family, weight in totals.items()}


def track_key(track: dict[str, Any] | None) -> str:
    """``first_artist|title|int(duration)``, lowercased. Exported for the audio-feature cache."""
    track = track or {}
    artist = str(track.get("first_artist") or "").strip().lower()
    if not artist:
        artist = str(track.get("artist") or "").split(",")[0].strip().lower()
    title = str(track.get("title") or track.get("name") or "").strip().lower()
    try:
        duration = int(float(track.get("duration")))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        duration = 0
    if duration < 0:
        duration = 0
    return f"{artist}|{title}|{duration}"


def _digest(key: str) -> str:
    return hashlib.sha1(key.encode("utf-8")).hexdigest()


def _song_path(cache_dir: Path, key: str) -> Path:
    return Path(cache_dir) / f"{_digest(key)}.json"


def _audio_path(cache_dir: Path, key: str) -> Path:
    # cache/audiofeat sits beside cache/songinfo.
    return Path(cache_dir).parent / "audiofeat" / f"{_digest(key)}.json"


def _ttl(info: dict[str, Any]) -> float:
    sources = info.get("sources") if isinstance(info.get("sources"), dict) else {}
    mb = str((sources or {}).get("musicbrainz") or "")
    if mb in {"error", "offline"}:
        return NEGATIVE_TTL
    return POSITIVE_TTL


def _fresh(info: dict[str, Any], now: float | None = None) -> bool:
    now = time.time() if now is None else now
    try:
        fetched = float(info.get("fetched"))
    except (TypeError, ValueError):
        return False
    return now - fetched < _ttl(info)


def _read_audio(cache_dir: Path, key: str) -> Any:
    path = _audio_path(cache_dir, key)
    try:
        return json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return None


def _attach_audio(info: dict[str, Any], cache_dir: Path, key: str) -> dict[str, Any]:
    audio = _read_audio(cache_dir, key)
    if audio is None:
        return info
    out = dict(info)
    out["audio"] = audio
    return out


def load_cached(track: dict[str, Any] | None, cache_dir: Path) -> dict[str, Any] | None:
    """A fresh cached ``info``, or None. Attaches ``audio`` when that file exists."""
    key = track_key(track)
    try:
        raw = json.loads(_song_path(cache_dir, key).read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("v") != 1 or not _fresh(raw):
        return None
    info = dict(raw)
    info.pop("audio", None)
    # Mood numbers are derived from the stored words, so a newer table applies without a refetch.
    info["mood_av"] = _mood_average([str(name) for name in info.get("moods") or [] if isinstance(name, str)])
    return _attach_audio(info, cache_dir, str(info.get("key") or key))


def _write_cache(cache_dir: Path, info: dict[str, Any]) -> None:
    stored = {key: value for key, value in info.items() if key != "audio"}
    try:
        path = _song_path(cache_dir, str(info.get("key") or ""))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(stored, ensure_ascii=False, separators=(",", ":")), "utf-8")
    except OSError:
        log.debug("songinfo cache write failed", exc_info=True)


def _blank(track: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "v": 1,
        "key": track_key(track),
        "genres": [],
        "styles": [],
        "moods": [],
        "families": {},
        "year": None,
        "album_type": None,
        "album": None,
        "popularity": None,
        "explicit": None,
        "bpm": None,
        "keywords": [],
        "mood_av": {"energy": None, "valence": None, "n": 0},
        "sources": {"ma": "none", "musicbrainz": "skipped"},
        "fetched": int(time.time()),
    }


def _as_strings(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            if isinstance(item, str) and item.strip():
                out.append(item.strip())
        return out
    return []


def _dedupe(values: list[str], limit: int) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        key = value.strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(key)
        if len(out) >= limit:
            break
    return out


def _year_of(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        year = int(value)
    elif isinstance(value, str):
        digits: list[str] = []
        for ch in value.strip():
            if ch.isdigit() and len(digits) < 4:
                digits.append(ch)
            elif digits:
                break
        if len(digits) < 4:
            return None
        year = int("".join(digits))
    else:
        return None
    return year if 1800 <= year <= 2100 else None


def _add_families(scores: dict[str, float], text: str, weight: float) -> None:
    if weight <= 0:
        return
    for family, fraction in map_genre(text).items():
        if family in FAMILIES:
            scores[family] = scores.get(family, 0.0) + weight * fraction


def _sum_to_one(scores: dict[str, float]) -> dict[str, float]:
    total = sum(scores.values())
    if total <= 0:
        return {}
    raw = {family: (weight / total) * 1000.0 for family, weight in scores.items()}
    base = {family: int(math.floor(mills + 1e-9)) for family, mills in raw.items()}
    leftover = 1000 - sum(base.values())
    if leftover < 0:
        for family in sorted(base, key=lambda name: base[name], reverse=True):
            if leftover >= 0:
                break
            step = min(base[family], -leftover)
            base[family] -= step
            leftover += step
    order = sorted(raw, key=lambda name: (raw[name] - base[name], raw[name], name), reverse=True)
    for family in order:
        if leftover <= 0:
            break
        base[family] += 1
        leftover -= 1
    ranked = sorted(((name, mills / 1000.0) for name, mills in base.items() if mills > 0),
                    key=lambda item: (-item[1], item[0]))
    return {name: round(weight, 3) for name, weight in ranked}


def _mood_pair(name: str) -> tuple[float, float] | None:
    """One mood label. A slash compound uses the parts that are in the table."""
    key = _mood_key(name)
    if key in MOODS:
        return MOODS[key]
    parts = [part for part in name.split("/") if part.strip()]
    if len(parts) < 2:
        return None
    found = [MOODS[part_key] for part_key in (_mood_key(part) for part in parts) if part_key in MOODS]
    if not found:
        return None
    return (sum(pair[0] for pair in found) / len(found), sum(pair[1] for pair in found) / len(found))


def _mood_average(names: list[str]) -> dict[str, Any]:
    energy = 0.0
    valence = 0.0
    count = 0
    for name in names:
        pair = _mood_pair(name)
        if pair is None:
            continue
        energy += pair[0]
        valence += pair[1]
        count += 1
    if count == 0:
        return {"energy": None, "valence": None, "n": 0}
    return {"energy": round(energy / count, 3), "valence": round(valence / count, 3), "n": count}


def _offline_requested(offline: bool) -> bool:
    if offline:
        return True
    return os.environ.get("VIZ_OFFLINE", "").strip().lower() in {"1", "true", "yes"}


def _uuid(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    return text if _UUID.match(text) else None


def _quote(value: str) -> str:
    cleaned = re.sub(r'["\\]', " ", value)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:200]


def _dns_error(err: BaseException) -> bool:
    dns_type = getattr(aiohttp, "ClientConnectorDNSError", ())
    if dns_type and isinstance(err, dns_type):
        return True
    seen: set[int] = set()
    current: BaseException | None = err
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, socket.gaierror):
            return True
        current = current.__cause__ or current.__context__
    text = str(err).lower()
    return "name or service not known" in text or "nodename nor servname" in text or "temporary failure in name resolution" in text


def _mb_votes(obj: Any) -> list[tuple[str, int]]:
    """Genre names with vote counts. Prefer the genres list; tags are the search-result fallback."""
    if not isinstance(obj, dict):
        return []
    genres = obj.get("genres")
    source = genres if isinstance(genres, list) and genres else obj.get("tags")
    if not isinstance(source, list):
        return []
    best: dict[str, tuple[str, int]] = {}
    for entry in source:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        try:
            count = int(entry.get("count") or 0)
        except (TypeError, ValueError):
            count = 0
        if count <= 0:
            continue
        key = name.lower()
        if key not in best or count > best[key][1]:
            best[key] = (name, count)
    return sorted(best.values(), key=lambda item: (-item[1], item[0].lower()))


def _mb_year(obj: Any) -> int | None:
    if not isinstance(obj, dict):
        return None
    for key in ("first-release-date", "first_release_date"):
        year = _year_of(obj.get(key))
        if year is not None:
            return year
    return None


def _unwrap(kind: str, data: Any) -> Any:
    if not isinstance(data, dict):
        return None
    if kind == "artist" and isinstance(data.get("artists"), list):
        return data["artists"][0] if data["artists"] else None
    if kind == "recording" and isinstance(data.get("recordings"), list):
        return data["recordings"][0] if data["recordings"] else None
    return data


async def _mb_get(session: Any, path: str, params: dict[str, str], timeout_s: float) -> Any:
    timeout = aiohttp.ClientTimeout(total=max(0.2, timeout_s))
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    try:
        async with session.get(MB_ROOT + path, params=params, headers=headers, timeout=timeout) as resp:
            status = getattr(resp, "status", 0)
            if status in {429, 503}:
                return "busy"
            if status == 404:
                return {}
            if status >= 400:
                try:
                    snippet = str(await resp.text())[:300].lower()
                except Exception:
                    snippet = ""
                return "busy" if "busy" in snippet else "error"
            try:
                data = await resp.json(content_type=None)
            except Exception:
                return "error"
            if isinstance(data, dict) and isinstance(data.get("error"), str) and "busy" in data["error"].lower():
                return "busy"
            return data
    except asyncio.CancelledError:
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError, TimeoutError, OSError) as err:
        if _dns_error(err):
            return "dns"
        return "busy"


async def _query_musicbrainz(session: Any, track: dict[str, Any], facts: dict[str, Any],
                             deadline: float) -> tuple[str, list[tuple[str, int]], int | None]:
    """At most an artist request and a recording request. A busy/network failure stops the rest."""
    global _DNS_DOWN
    if _DNS_DOWN:
        return "offline", [], None
    track_ids = (facts.get("track") or {}).get("external_ids") or {}
    artist_ids = (facts.get("artist") or {}).get("external_ids") or {}
    if not isinstance(track_ids, dict):
        track_ids = {}
    if not isinstance(artist_ids, dict):
        artist_ids = {}
    artist_id = _uuid(artist_ids.get("musicbrainz_artistid") or artist_ids.get("musicbrainz"))
    recording_id = _uuid(track_ids.get("musicbrainz_recordingid") or track.get("mbid"))
    artist = str(track.get("first_artist") or "").strip()
    title = str(track.get("title") or track.get("name") or "").strip()
    album = str(track.get("album") or (facts.get("album") or {}).get("name") or "").strip()
    jobs: list[tuple[str, str, dict[str, str]]] = []
    if artist_id:
        jobs.append(("artist", f"artist/{artist_id}", {"fmt": "json", "inc": "genres+tags"}))
    elif artist:
        jobs.append(("artist", "artist", {"fmt": "json", "query": f'artist:"{_quote(artist)}"', "limit": "1"}))
    if recording_id:
        jobs.append(("recording", f"recording/{recording_id}", {"fmt": "json", "inc": "genres+tags"}))
    elif title and artist:
        query = f'recording:"{_quote(title)}" AND artist:"{_quote(artist)}"'
        if album:
            query += f' AND release:"{_quote(album)}"'
        jobs.append(("recording", "recording", {"fmt": "json", "query": query, "limit": "1"}))
    if not jobs:
        return "none", [], None
    votes: list[tuple[str, int]] = []
    year: int | None = None
    responded = False
    failed = False
    for kind, path, params in jobs:
        if time.monotonic() > deadline - 0.3:
            failed = True
            break
        if not await _LIMITER.slot(deadline):
            failed = True
            break
        remaining = deadline - time.monotonic()
        result = await _mb_get(session, path, params, min(MB_TIMEOUT, remaining))
        if result == "dns":
            _DNS_DOWN = True
            return "offline", votes, year
        if result == "busy" or result == "error":
            failed = True
            break
        responded = True
        obj = _unwrap(kind, result)
        votes.extend(_mb_votes(obj))
        if year is None:
            year = _mb_year(obj)
    merged: dict[str, tuple[str, int]] = {}
    for name, count in votes:
        key = name.lower()
        if key not in merged or count > merged[key][1]:
            merged[key] = (name, count)
    ordered = sorted(merged.values(), key=lambda item: (-item[1], item[0].lower()))
    if failed and not ordered and year is None:
        return "error", [], None
    if failed and (ordered or year is not None):
        # A later request failed; keep what already arrived and don't ask again this track.
        return "ok", ordered, year
    if ordered or year is not None:
        return "ok", ordered, year
    return "none" if responded else "error", [], None


def _apply_mb(info: dict[str, Any], scores: dict[str, float], votes: list[tuple[str, int]], year: int | None) -> None:
    extra: list[str] = []
    for name, count in votes:
        if map_genre(name):
            extra.append(name)
            _add_families(scores, name, float(count))
    have = set(info["genres"])
    for name in extra:
        key = name.strip().lower()
        if key and key not in have:
            info["genres"].append(key)
            have.add(key)
        if len(info["genres"]) >= GENRE_LIMIT:
            break
    info["genres"] = info["genres"][:GENRE_LIMIT]
    if info["year"] is None and year is not None:
        info["year"] = year


async def _gather(track: dict[str, Any] | None, ma: Any, *, cache_dir: Path, session: Any,
                  offline: bool, deadline: float) -> dict[str, Any]:
    info = _blank(track)
    track = track or {}
    cached = load_cached(track, cache_dir)
    if cached is not None:
        return cached
    facts: dict[str, Any] = {}
    if ma is None:
        info["sources"]["ma"] = "off"
    else:
        getter = getattr(ma, "get_item_facts", None)
        if getter is None:
            info["sources"]["ma"] = "error"
        else:
            try:
                remaining = max(0.1, deadline - time.monotonic())
                facts = await asyncio.wait_for(getter(track), timeout=remaining)
            except Exception:
                log.debug("music assistant facts failed", exc_info=True)
                facts = {"status": "error"}
            status = facts.get("status") if isinstance(facts, dict) else "error"
            info["sources"]["ma"] = status if status in {"ok", "none", "error", "off"} else "error"
            if not isinstance(facts, dict):
                facts = {}
    track_side = facts.get("track") if isinstance(facts.get("track"), dict) else {}
    album_side = facts.get("album") if isinstance(facts.get("album"), dict) else {}
    artist_side = facts.get("artist") if isinstance(facts.get("artist"), dict) else {}
    genres = _dedupe(
        _as_strings(track_side.get("genres")) + _as_strings(album_side.get("genres")) + _as_strings(artist_side.get("genres")),
        GENRE_LIMIT)
    styles = _dedupe(
        _as_strings(track_side.get("styles")) + _as_strings(album_side.get("styles")) + _as_strings(artist_side.get("styles")),
        GENRE_LIMIT)
    moods = _dedupe(
        _as_strings(track_side.get("moods")) + _as_strings(album_side.get("moods")) + _as_strings(artist_side.get("moods")),
        GENRE_LIMIT)
    info["genres"] = list(genres)
    info["styles"] = styles
    info["moods"] = moods
    album_name = album_side.get("name") if isinstance(album_side.get("name"), str) else None
    if not album_name and isinstance(track.get("album"), str) and track.get("album").strip():
        album_name = track["album"].strip()[:300]
    info["album"] = album_name
    album_type = album_side.get("album_type")
    info["album_type"] = album_type.strip().lower()[:40] if isinstance(album_type, str) and album_type.strip() else None
    info["year"] = _year_of(album_side.get("year")) or _year_of(album_side.get("release_date"))
    popularity = track_side.get("popularity")
    info["popularity"] = int(popularity) if isinstance(popularity, int) and not isinstance(popularity, bool) else None
    explicit = track_side.get("explicit")
    info["explicit"] = explicit if isinstance(explicit, bool) else None
    bpm = track_side.get("bpm")
    if isinstance(bpm, (int, float)) and not isinstance(bpm, bool) and bpm > 0:
        info["bpm"] = round(float(bpm), 3)
    keywords: list[str] = []
    raw_keywords = facts.get("keywords") if isinstance(facts.get("keywords"), list) else []
    for word in raw_keywords + matched_keywords(*info["genres"], *info["styles"], *info["moods"]):
        if isinstance(word, str) and word in DESCRIPTION_KEYWORDS and word not in keywords:
            keywords.append(word)
    info["keywords"] = keywords
    scores: dict[str, float] = {}
    for text in _as_strings(track_side.get("genres")):
        _add_families(scores, text, WEIGHT_TRACK_GENRE)
    for text in _as_strings(album_side.get("genres")):
        _add_families(scores, text, WEIGHT_ALBUM_GENRE)
    for text in _as_strings(artist_side.get("genres")):
        _add_families(scores, text, WEIGHT_ARTIST_GENRE)
    for text in _as_strings(track_side.get("styles")):
        _add_families(scores, text, WEIGHT_TRACK_STYLE)
    for text in _as_strings(album_side.get("styles")):
        _add_families(scores, text, WEIGHT_ALBUM_STYLE)
    for text in _as_strings(artist_side.get("styles")):
        _add_families(scores, text, WEIGHT_ARTIST_STYLE)
    unique_genres = {_norm(text) for text in genres if _norm(text)}
    if len(unique_genres) >= MA_GENRES_BEFORE_SKIP:
        info["sources"]["musicbrainz"] = "skipped"
    elif _offline_requested(offline) or _DNS_DOWN:
        info["sources"]["musicbrainz"] = "offline"
    else:
        own_session = session is None
        mb_session = session
        try:
            if own_session:
                mb_session = aiohttp.ClientSession(headers={"User-Agent": USER_AGENT},
                                                   timeout=aiohttp.ClientTimeout(total=MB_TIMEOUT))
            status, votes, year = await _query_musicbrainz(mb_session, track, facts, deadline)
        except Exception:
            log.debug("musicbrainz failed", exc_info=True)
            status, votes, year = "error", [], None
        finally:
            if own_session and mb_session is not None:
                try:
                    await mb_session.close()
                except Exception:
                    log.debug("musicbrainz session close failed", exc_info=True)
        info["sources"]["musicbrainz"] = status
        _apply_mb(info, scores, votes, year)
        if status == "ok":
            info["keywords"] = []
            for word in keywords + matched_keywords(*info["genres"]):
                if word in DESCRIPTION_KEYWORDS and word not in info["keywords"]:
                    info["keywords"].append(word)
    info["families"] = _sum_to_one(scores)
    info["mood_av"] = _mood_average(info["moods"])
    info["fetched"] = int(time.time())
    _write_cache(cache_dir, info)
    return _attach_audio(info, cache_dir, info["key"])


async def gather(track: dict[str, Any] | None, ma: Any, *, cache_dir: Path, session: Any = None,
                 offline: bool = False) -> dict[str, Any]:
    """``info`` for ``track``. Never raises. Worst case returns within about 8 seconds.

    ``cache_dir`` is the ``cache/songinfo`` directory. ``session`` is an aiohttp-like session
    used for MusicBrainz; when omitted one is opened only if MusicBrainz is needed.
    ``offline`` (or ``VIZ_OFFLINE=1``) skips MusicBrainz.
    """
    deadline = time.monotonic() + GATHER_BUDGET
    try:
        return await asyncio.wait_for(
            _gather(track, ma, cache_dir=cache_dir, session=session, offline=offline, deadline=deadline),
            timeout=GATHER_BUDGET,
        )
    except Exception:
        log.debug("gather failed", exc_info=True)
        info = _blank(track)
        info["sources"] = {"ma": "error" if ma is not None else "off", "musicbrainz": "error"}
        return _attach_audio(info, cache_dir, info["key"])
