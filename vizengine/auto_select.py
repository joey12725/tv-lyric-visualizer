"""Auto preset selection.

Scores every preset in the catalogue against a song profile and returns one id,
a plain-language reason, and the state machine (``AutoDirector``) the stage will
own. Nothing in here is per-song artwork and no lyric text is kept: theme words
are consulted only as christmas / not-christmas and then dropped.

Weights live in ``WEIGHTS``. A component whose profile confidence is 0 adds
nothing, so a song we know nothing about is ranked by neutral tags plus a
per-track jitter, and two unknown songs do not have to share a preset.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import threading
from datetime import datetime

from vizengine import CACHE_DIR
from vizengine.looks import lyric_stats
from vizengine.presets import PRESETS

from . import songaudio

# Fit components are in [-1, 1], then multiplied by that dimension's confidence
# and by the weight. The christmas, variety, flash and jitter terms are added
# on their own scale (they are not song-dimension fits).
WEIGHTS = {
    "energy": 2.0,             # song energy inside tags.energy
    "tempo": 1.0,              # bpm inside tags.tempo
    "valence": 0.8,            # mood inside tags.valence
    "warmth": 1.2,             # |profile warmth - tags.warmth|
    "genre": 1.5,              # sum of family weight * tags.genres[family], clamped -1..1
    "lyrics": 1.0,             # dense/sparse match, or stands_alone when lyrics are not showing
    "palette": 1.2,            # user colours set: weight * tags.palette (0..1, not bipolar)
    "universal": 0.3,          # extra when user colours are set and the preset is universal
    "flash_push": 0.6,         # high flash: +weight * aggression * energy * confidence
    "flash_calm": -1.25,       # high flash and energy < 0.35: weight * energy confidence
    "christmas_in": 6.0,       # tags.seasonal == "christmas", likelihood >= 0.5, in season
    "christmas_out": 0.6,      # same preset, out of season: weight * likelihood
    "christmas_season_off": -0.8,  # same preset, out of season, any song (a Christmas song in July:
                                   # still a contender, no longer a certainty)
    "christmas_off": -4.0,     # same preset when the song is not christmas (likelihood < 0.2)
    "variety_same": -1.5,      # repeated preset, times variety_decay ** age (0 = newest)
    "variety_decay": 0.55,
    "variety_window": 6,       # only the last this-many picks are remembered
    "variety_kind": -0.6,      # last variety_kind_run picks share a kind
    "variety_kind_run": 2,
    "variety_album": 0.3,      # opposite kind of the previous pick, same album
    "type_no_words": -1.5,     # kind "type" (the words are the show) when no words are on screen
    "hooks": 1.0,              # tags.hooks (0..1: built for a repeated chorus hook) * repetition
    "jitter": 0.12,            # deterministic [0, jitter) from sha1(track_key + preset id)
    "refine_margin": 0.6,      # a live-audio re-rank must beat the current pick by this much
}

# How far past the edge of a tag range a song has to sit before the fit is -1.
ENERGY_FALLOFF = 0.35
TEMPO_FALLOFF = 40.0
VALENCE_FALLOFF = 0.35

# Used when audio did not measure the dimension. Keys that a family does not
# mention are skipped, so they do not drag the average.
FAMILY_PRIORS = {
    "hip-hop": {"energy": 0.65, "warmth": 0.35, "aggression": 0.50, "valence": 0.45},
    "edm": {"energy": 0.80, "warmth": 0.15, "aggression": 0.45, "valence": 0.60},
    "electronic": {"energy": 0.55, "warmth": 0.25, "aggression": 0.30, "valence": 0.50},
    "pop": {"energy": 0.62, "warmth": 0.45, "aggression": 0.25, "valence": 0.65},
    "rock": {"energy": 0.70, "warmth": 0.40, "aggression": 0.50, "valence": 0.50},
    "hard": {"energy": 0.85, "warmth": 0.25, "aggression": 0.85, "valence": 0.40},
    "indie": {"energy": 0.48, "warmth": 0.55, "aggression": 0.30, "valence": 0.45},
    "folk": {"energy": 0.30, "warmth": 0.90, "aggression": 0.10, "valence": 0.50},
    "soul": {"energy": 0.50, "warmth": 0.85, "aggression": 0.20, "valence": 0.55},
    "jazz": {"energy": 0.40, "warmth": 0.75, "aggression": 0.15, "valence": 0.50},
    "classical": {"energy": 0.30, "warmth": 0.70, "aggression": 0.10, "valence": 0.50},
    "ambient": {"energy": 0.15, "warmth": 0.60, "aggression": 0.05, "valence": 0.45},
    "world": {"energy": 0.55, "warmth": 0.70, "aggression": 0.25, "valence": 0.60},
    "holiday": {"energy": 0.45, "warmth": 0.90, "aggression": 0.10, "valence": 0.80},
}

_FAMILY_LABEL = {
    "hip-hop": "hip-hop", "edm": "edm", "electronic": "electronic", "pop": "pop",
    "rock": "rock", "hard": "hard rock", "indie": "indie", "folk": "folk",
    "soul": "soul", "jazz": "jazz", "classical": "classical", "ambient": "ambient",
    "world": "world", "holiday": "holiday",
}

# First match wins the heaviest weight when a track genre string is all we have.
_GENRE_KEYS = (
    ("holiday", ("christmas", "xmas", "holiday")),
    ("hip-hop", ("hip hop", "hip-hop", "hiphop", "rap", "trap", "grime", "drill")),
    ("edm", ("dubstep", "drum and bass", "drum & bass", "dnb", "edm", "house", "techno", "trance")),
    ("electronic", ("synth-pop", "synthpop", "synth pop", "electropop", "indietronica", "downtempo", "electronica")),
    ("hard", ("metal", "punk", "hard rock", "industrial")),
    ("folk", ("singer-songwriter", "folk", "acoustic", "country", "bluegrass")),
    ("soul", ("r&b", "rnb", "soul", "funk", "disco", "gospel")),
    ("jazz", ("jazz", "blues")),
    ("classical", ("classical", "soundtrack", "orchestral", "score")),
    ("ambient", ("ambient", "new age", "drone", "lo-fi", "lofi")),
    ("world", ("reggae", "latin", "afrobeat", "k-pop", "j-pop", "salsa")),
    ("indie", ("indie", "alternative")),
    ("pop", ("pop",)),
    ("rock", ("rock",)),
)

_XMAS_TITLES = frozenset({
    "last christmas",
    "feliz navidad",
    "rockin around the christmas tree",
    "let it snow",
    "let it snow let it snow let it snow",
    "white christmas",
    "jingle bell rock",
    "silent night",
    "o holy night",
    "sleigh ride",
    "little drummer boy",
    "santa baby",
    "blue christmas",
    "frosty the snowman",
    "rudolph the red nosed reindeer",
    "have yourself a merry little christmas",
    "all i want for christmas is you",
    "its beginning to look a lot like christmas",
    "winter wonderland",
    "the christmas song",
    "carol of the bells",
    "deck the halls",
    "jingle bells",
    "wonderful christmastime",
    "do they know its christmas",
    "happy xmas war is over",
    "underneath the tree",
    "mistletoe",
    "christmas lights",
    "baby its cold outside",
    "here comes santa claus",
    "holly jolly christmas",
    "a holly jolly christmas",
    "run rudolph run",
    "merry christmas everyone",
    "step into christmas",
    "driving home for christmas",
    "fairytale of new york",
    "christmas baby please come home",
    "santa claus is comin to town",
    "santa claus is coming to town",
})

_XMAS_RE = re.compile(
    r"\b(?:christmas|christmastime|xmas|x mas|navidad|noel|sleigh|jingle|mistletoe|yuletide|"
    r"reindeer|nutcracker|santa claus|st nick|saint nick|silent night|winter wonderland|"
    r"snowman|snow man|frosty|rudolph|merry little)\b"
)
# Words that lean Christmas but have everyday uses ("Holiday", "Santa Monica", a girl called
# Carol, "Snow"): on their own they only nudge the likelihood.
_XMAS_WEAK_RE = re.compile(r"\b(?:holiday|holidays|carol|carols|santa|advent|snow|snowfall|winter|sleighbells)\b")

_FLASH_RANK = {"low": 0, "medium": 1, "high": 2}
_OPPOSITE = {"organic": "geometric", "geometric": "organic"}


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    if x < lo:
        return lo
    if x > hi:
        return hi
    return float(x)


def _f(x, default=None):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


def _dim(value, conf: float) -> dict:
    return {"value": value, "conf": float(max(0.0, min(1.0, conf)))}


def track_key(track: dict | None) -> str:
    """``first_artist|title|int(duration)``, lowercased.

    ``first_artist`` is the field of that name, or the artist up to the first comma.
    """
    track = track if isinstance(track, dict) else {}
    first = track.get("first_artist")
    if not isinstance(first, str) or not first.strip():
        artist = track.get("artist") if isinstance(track.get("artist"), str) else ""
        first = artist.split(",", 1)[0]
    title = track.get("title") if isinstance(track.get("title"), str) else ""
    dur = _f(track.get("duration"), 0.0) or 0.0
    return f"{first.strip().lower()}|{title.strip().lower()}|{int(dur)}"


def in_season(now: datetime | None) -> bool:
    """True from 25 November through 6 January, any year, endpoints included."""
    if now is None:
        return False
    try:
        month, day = int(now.month), int(now.day)
    except (AttributeError, TypeError, ValueError):
        return False
    if month == 11 and day >= 25:
        return True
    if month == 12:
        return True
    return month == 1 and day <= 6


def _norm_name(text: str) -> str:
    s = text.lower()
    for ch in ("'", "\u2019", "\u2018", "`", "\u02bc"):
        s = s.replace(ch, "")
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return " ".join(s.split())


def _christmas_phrase(text: str) -> bool:
    n = _norm_name(text)
    if not n:
        return False
    if n in _XMAS_TITLES or any(n == t or n.startswith(t + " ") for t in _XMAS_TITLES):
        return True
    return _XMAS_RE.search(n) is not None


def _as_str_list(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [str(k) for k in value.keys()]
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if isinstance(v, str)]
    return []


def _theme_words(sem) -> list[str]:
    """Christmas-relevant theme tokens, if a semantics block carried any.

    The words are not stored on the profile. ``annotate`` itself keeps counts,
    not the words; a later score may pass ``themes`` / ``theme_words``.
    """
    if not isinstance(sem, dict):
        return []
    out: list[str] = []
    for key in ("themes", "theme_words", "theme", "words"):
        out.extend(_as_str_list(sem.get(key)))
    return out[:32]


def _christmas_likelihood(score: dict, families: dict) -> float:
    signals: list[float] = []
    track = score.get("track") if isinstance(score.get("track"), dict) else {}
    info = score.get("info") if isinstance(score.get("info"), dict) else {}
    blobs = []
    for src in (track.get("title"), track.get("album"), info.get("title"), info.get("album")):
        if isinstance(src, str) and src.strip():
            blobs.append(src)
    if any(_christmas_phrase(b) for b in blobs):
        known = any(_norm_name(b) in _XMAS_TITLES or any(
            _norm_name(b).startswith(t + " ") for t in _XMAS_TITLES) for b in blobs)
        signals.append(0.98 if known else 0.9)
    elif any(_XMAS_WEAK_RE.search(_norm_name(b)) for b in blobs):
        signals.append(0.3)
    # "christmas" in an album or artist description (an artist who once made a holiday record)
    if any(_christmas_phrase(w) for w in _as_str_list(info.get("keywords"))):
        signals.append(0.25)
    holiday = _f(families.get("holiday"), 0.0) or 0.0
    if holiday > 0:
        signals.append(_clamp(0.85 * holiday + 0.15))
    themes = _theme_words(score.get("sem"))
    if any(_christmas_phrase(w) for w in themes):
        signals.append(0.8)
    lik = 0.0
    for s in signals:
        lik = 1.0 - (1.0 - lik) * (1.0 - s)
    return _clamp(lik)


def _families_from_genres(genres) -> dict:
    blob_items = []
    if isinstance(genres, str):
        blob_items = [genres.lower()]
    elif isinstance(genres, (list, tuple, set)):
        blob_items = [str(g).lower() for g in genres]
    found: dict[str, float] = {}
    for name, keys in _GENRE_KEYS:
        if any(k in item for item in blob_items for k in keys):
            found[name] = 0.75 if not found else 0.4
    return found


def _parse_families(info, track) -> tuple[dict, float]:
    raw = info.get("families") if isinstance(info, dict) else None
    out: dict[str, float] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            fv = _f(v)
            if isinstance(k, str) and fv is not None and k in FAMILY_PRIORS:
                out[k] = fv
        if out:
            return out, 0.9
    guessed = _families_from_genres(track.get("genres") if isinstance(track, dict) else None)
    if not guessed and isinstance(info, dict):
        guessed = _families_from_genres(info.get("genres"))
    if guessed:
        return guessed, 0.55
    return {}, 0.0


def _blend(cands, default: float) -> tuple[float, float, str]:
    """(value, confidence, source) from (value, confidence, source) estimates: a mean weighted
    by confidence squared (a sure source dominates), the best confidence, the best source."""
    cands = [c for c in cands if c[1] > 0]
    if not cands:
        return default, 0.0, "none"
    w = sum(c[1] * c[1] for c in cands)
    value = sum(c[0] * c[1] * c[1] for c in cands) / w
    best = max(cands, key=lambda c: c[1])
    src = best[2] if len(cands) == 1 else "+".join(sorted({c[2] for c in cands}))
    return _clamp(value), best[1], src


def _prior(families: dict, key: str):
    num = den = 0.0
    for fam, w in families.items():
        table = FAMILY_PRIORS.get(fam) or {}
        if key not in table:
            continue
        ww = abs(float(w))
        num += ww * table[key]
        den += ww
    if den <= 0:
        return None, 0.0
    return num / den, min(0.72, 0.40 + 0.35 * min(den, 1.0))


def _mood_av(info) -> dict:
    if not isinstance(info, dict):
        return {}
    raw = info.get("mood_av")
    return raw if isinstance(raw, dict) else {}


def _audio_ok(audio) -> bool:
    return isinstance(audio, dict) and (_f(audio.get("seconds"), 0.0) or 0.0) >= 15.0


def _time_of_day(now) -> dict:
    if now is None:
        return _dim(None, 0.0)
    try:
        hour = int(now.hour)
    except (AttributeError, TypeError, ValueError):
        return _dim(None, 0.0)
    if 5 <= hour < 12:
        name = "morning"
    elif 12 <= hour < 17:
        name = "afternoon"
    elif 17 <= hour < 21:
        name = "evening"
    else:
        name = "night"
    return {"value": name, "hour": hour, "conf": 1.0}


def _lyric_profile(score) -> dict:
    if not isinstance(score, dict):
        return {
            "lyrics": {"has": False, "tier": None, "conf": 0.0},
            "density": _dim(0.0, 0.0),
            "repetition": {"value": 0.0, "chorus": 0.0, "conf": 0.0},
        }
    st = None
    try:
        st = lyric_stats(score)
    except Exception:
        st = None
    tier = score.get("tier") if isinstance(score.get("tier"), str) else None
    has = st is not None or tier in ("line", "word")
    if st is None and tier not in ("line", "word"):
        # An explicit empty score still tells us there is nothing to sing.
        has = False
    conf = 1.0 if isinstance(score, dict) else 0.0
    density_v, density_c = 0.0, 0.0
    rep_v, rep_c = 0.0, 0.0
    chorus = 0.0
    if st:
        density_v = float(st.get("wps_sung") or 0.0)
        density_c = 0.9 if (st.get("words") or 0) >= 8 else 0.55
        rep_v = _clamp(float(st.get("repeat") or 0.0))
        rep_c = 0.85
    sections = score.get("sections") if isinstance(score.get("sections"), list) else []
    total = sung_ch = 0.0
    for sec in sections:
        if not isinstance(sec, dict):
            continue
        a, b = _f(sec.get("t")), _f(sec.get("e"))
        if a is None or b is None or b <= a:
            continue
        total += b - a
        if sec.get("type") in ("chorus", "hook", "drop"):
            sung_ch += b - a
    if total > 0:
        chorus = sung_ch / total
        rep_v = max(rep_v, chorus)
        rep_c = max(rep_c, 0.8)
    return {
        "lyrics": {"has": bool(has), "tier": tier if has else (tier or "none"), "conf": conf},
        "density": _dim(density_v, density_c if has else 0.0),
        "repetition": {"value": rep_v, "chorus": chorus, "conf": rep_c if has else 0.0},
    }


def _valence_from_sem(sem) -> tuple[float | None, float]:
    if not isinstance(sem, dict):
        return None, 0.0
    counts = sem.get("counts") if isinstance(sem.get("counts"), dict) else {}
    pos = _f(counts.get("pos"), 0.0) or 0.0
    neg = _f(counts.get("neg"), 0.0) or 0.0
    if pos + neg < 4:
        return None, 0.0
    return pos / (pos + neg), min(0.6, 0.25 + 0.04 * (pos + neg))


def profile(score: dict | None, *, audio: dict | None = None, now: datetime | None = None) -> dict:
    """Song profile. Each dimension is a value plus a confidence in 0..1.

    Priority, where a source actually measures the dimension: heard audio (at
    least 15 s) over ``info.mood_av`` and genre-family priors, over the lyric
    sheet, over a tempo heuristic. Valence is not measured from audio, so a
    mood average or the lyric valence counts beat a guess. Christmas likelihood
    does not depend on the date; ``in_season`` is separate.
    """
    score = score if isinstance(score, dict) else {}
    track = score.get("track") if isinstance(score.get("track"), dict) else {}
    info = score.get("info") if isinstance(score.get("info"), dict) else {}
    mood = score.get("mood") if isinstance(score.get("mood"), dict) else {}
    mav = _mood_av(info)
    families, fam_conf = _parse_families(info, track)
    heard = audio if _audio_ok(audio) else None
    if heard is None and _audio_ok(info.get("audio")):
        heard = info.get("audio")

    # ---- energy: every source that measures it, blended by confidence (audio loudness alone
    # cannot tell a loud ballad from a loud punk song, so mood and genre still count)
    cands: list[tuple[float, float, str]] = []
    if heard and _f(heard.get("energy")) is not None:
        secs = _f(heard.get("seconds"), 15.0) or 15.0
        cands.append((_clamp(_f(heard.get("energy"), 0.5)), 0.7 if secs >= 30 else 0.6, "audio"))
    if _f(mav.get("energy")) is not None:
        n = _f(mav.get("n"), 0.0) or 0.0
        cands.append((_clamp(_f(mav.get("energy"), 0.5)), min(0.8, 0.45 + 0.1 * n) if n else 0.55, "mood_av"))
    prior, pc = _prior(families, "energy")
    if prior is not None and fam_conf:
        cands.append((_clamp(prior), min(pc, fam_conf + 0.1), "family"))
    if not cands and _f(mood.get("energy")) is not None:
        cands.append((_clamp(_f(mood.get("energy"), 0.5)), 0.6, "mood"))
    energy_v, energy_c, energy_src = _blend(cands, 0.5)

    # ---- tempo (needed before the tempo-heuristic energy fallback)
    tempo_v, tempo_c, tempo_src = 0.0, 0.0, "none"
    if heard and (_f(heard.get("tempo_conf"), 0.0) or 0.0) >= 0.45 and _f(heard.get("bpm") or heard.get("tempo")):
        # autocorrelation tempo has octave errors: trust it only when it is confident, and less
        tempo_v = _f(heard.get("bpm") or heard.get("tempo"), 0.0)
        tempo_c = min(0.8, 0.8 * (_f(heard.get("tempo_conf"), 0.0) or 0.0))
        tempo_src = "audio"
    else:
        bpm = _f(score.get("bpm"))
        if bpm is None:
            bpm = _f(info.get("bpm"))
        beats = [b for b in (_f(x) for x in (score.get("beats") or [])) if b is not None]
        if bpm is None and len(beats) > 4:
            gaps = sorted(b2 - b1 for b1, b2 in zip(beats, beats[1:]) if b2 > b1)
            if gaps:
                bpm = 60.0 / gaps[len(gaps) // 2]
                tempo_src = "beats"
        elif bpm is not None:
            tempo_src = "bpm" if _f(score.get("bpm")) is not None else "info"
        if bpm is not None and 30.0 <= bpm <= 300.0:
            tempo_v = float(bpm)
            tempo_c = {"beats": 0.7, "bpm": 0.85, "info": 0.8}.get(tempo_src, 0.75)
        else:
            tempo_v, tempo_c, tempo_src = 0.0, 0.0, "none"

    if energy_src == "none" and tempo_c > 0:
        energy_v = _clamp(((tempo_v - 70.0) / 90.0) * 0.6 + 0.2)
        energy_c, energy_src = 0.28, "tempo"

    # ---- valence. No audio feature measures this, so mood and lyrics win.
    val_v, val_c, val_src = 0.5, 0.0, "none"
    if _f(mav.get("valence")) is not None:
        val_v = _clamp(_f(mav.get("valence"), 0.5))
        n = _f(mav.get("n"), 0.0) or 0.0
        val_c, val_src = (min(0.8, 0.45 + 0.1 * n) if n else 0.55), "mood_av"
    else:
        prior, pc = _prior(families, "valence")
        sem_v, sem_c = _valence_from_sem(score.get("sem"))
        if prior is not None and fam_conf and pc >= sem_c:
            val_v, val_c, val_src = _clamp(prior), min(pc, fam_conf + 0.1), "family"
        elif sem_v is not None:
            val_v, val_c, val_src = sem_v, sem_c, "lyrics"
        elif _f(mood.get("valence")) is not None:
            val_v = _clamp(_f(mood.get("valence"), 0.5))
            val_c, val_src = 0.6, "mood"

    # ---- warmth and aggression
    def _audio_warmth(a) -> float:
        brightness = _clamp(_f(a.get("brightness"), 0.5))
        bass = _clamp(_f(a.get("bass"), 0.3))
        perc = _clamp(_f(a.get("percussive"), 0.3))
        return _clamp(0.20 + 0.55 * (1.0 - brightness) + 0.35 * bass - 0.25 * perc)

    def _audio_aggression(a, energy: float) -> float:
        perc = _clamp(_f(a.get("percussive"), 0.3))
        brightness = _clamp(_f(a.get("brightness"), 0.5))
        return _clamp(0.10 + 0.55 * perc + 0.35 * energy * brightness)

    wc: list[tuple[float, float, str]] = []
    ac: list[tuple[float, float, str]] = []
    pw, pcw = _prior(families, "warmth")
    pa, pca = _prior(families, "aggression")
    if pw is not None and fam_conf:
        wc.append((_clamp(pw), min(pcw, fam_conf + 0.15), "family"))
    elif _f(mood.get("acousticness")) is not None:
        wc.append((_clamp(_f(mood.get("acousticness"), 0.5)), 0.5, "mood"))
    if pa is not None and fam_conf:
        ac.append((_clamp(pa), min(pca, fam_conf + 0.15), "family"))
    if heard:
        wc.append((_audio_warmth(heard), 0.35, "audio"))
        ac.append((_audio_aggression(heard, energy_v), 0.45, "audio"))
    warm_v, warm_c, warm_src = _blend(wc, 0.5)
    agg_v, agg_c, agg_src = _blend(ac, 0.2)

    lyrics = _lyric_profile(score if score else None)
    # A score we were not given is unknown, not "no lyrics".
    if not score:
        lyrics = {
            "lyrics": {"has": False, "tier": None, "conf": 0.0},
            "density": _dim(0.0, 0.0),
            "repetition": {"value": 0.0, "chorus": 0.0, "conf": 0.0},
        }

    year = _f(info.get("year"))
    if year is None:
        year = _f(track.get("year"))
    year_i = int(year) if year and 1900 <= year <= 2100 else None
    decade = (year_i // 10) * 10 if year_i else None
    # a compilation's year is when the compilation came out, not the song: keep it for scoring
    # but too unsure to say out loud ("2010s rock" for a 2003 song)
    era_c = 0.9 if year_i else 0.0
    album_type = str(info.get("album_type") or "").lower()
    blob = " ".join(str(x or "") for x in (track.get("artist"), track.get("album"), info.get("album"))).lower()
    if year_i and (album_type not in ("album", "single", "ep") or "various artists" in blob or re.search(
            r"greatest hits|best of|collection|anthology|essential|hits|compilation|the very best|now that", blob)):
        era_c = 0.3

    lang = None
    for src in (track.get("language"), track.get("lang"), info.get("language"), info.get("lang")):
        if isinstance(src, str) and src.strip():
            lang = src.strip().lower()[:12]
            break
    if lang is None and isinstance(score.get("sem"), dict):
        sem_lang = score["sem"].get("lang")
        if isinstance(sem_lang, str) and sem_lang.strip():
            lang = sem_lang.strip().lower()[:12]

    explicit_v, explicit_c = None, 0.0
    if isinstance(info, dict) and "explicit" in info and info.get("explicit") is not None:
        explicit_v, explicit_c = bool(info.get("explicit")), 1.0
    elif isinstance(track, dict) and "explicit" in track and track.get("explicit") is not None:
        explicit_v, explicit_c = bool(track.get("explicit")), 1.0

    moods = []
    for w in _as_str_list(info.get("moods")) + _as_str_list(info.get("styles")):
        t = " ".join(w.split())
        if t and len(t) <= 24:
            moods.append(t.lower())
        if len(moods) >= 6:
            break

    xmas = _christmas_likelihood(score, families) if score else 0.0
    xmas_c = 1.0 if score else 0.0

    return {
        "energy": {**_dim(energy_v, energy_c), "source": energy_src},
        "tempo_bpm": {**_dim(tempo_v, tempo_c), "source": tempo_src},
        "valence": {**_dim(val_v, val_c), "source": val_src},
        "warmth": {**_dim(warm_v, warm_c), "source": warm_src},
        "aggression": {**_dim(agg_v, agg_c), "source": agg_src},
        "lyrics": lyrics["lyrics"],
        "density": lyrics["density"],
        "repetition": lyrics["repetition"],
        "language": _dim(lang, 0.8 if lang else 0.0),
        "explicit": {"value": explicit_v, "conf": explicit_c},
        "families": {"value": families, "conf": fam_conf},
        "era": {"year": year_i, "decade": decade, "conf": era_c},
        "moods": {"value": moods, "conf": 0.7 if moods else 0.0},
        "christmas": _dim(xmas, xmas_c),
        "in_season": _dim(in_season(now), 1.0 if now is not None else 0.0),
        "time_of_day": _time_of_day(now),
    }


def _neutral_tags(preset: dict) -> dict:
    """Tags implied by the public flags alone. Never looks at the preset id."""
    geometric = bool(preset.get("geometric"))
    universal = bool(preset.get("universal"))
    flash = preset.get("flash") if preset.get("flash") in _FLASH_RANK else "low"
    if flash == "high":
        energy = (0.55, 1.0)
    elif flash == "medium":
        energy = (0.35, 0.85)
    elif geometric:
        energy = (0.25, 0.75)
    else:
        energy = (0.10, 0.60)
    name = preset.get("name") if isinstance(preset.get("name"), str) else str(preset.get("id") or "")
    return {
        "short": name.lower(),
        "kind": "geometric" if geometric else "organic",
        "energy": energy,
        "tempo": (70, 150),
        "valence": (0.25, 0.75),
        "warmth": 0.45 if geometric else 0.60,
        "density": 0.5,
        "lyrics_dense": 0.55,
        "lyrics_sparse": 0.55,
        "stands_alone": 0.75 if universal else 0.5,
        "palette": 1.0 if universal else 0.55,
        "genres": {},
        "seasonal": None,
    }


def tags_of(preset: dict) -> dict:
    base = _neutral_tags(preset)
    raw = preset.get("tags")
    if not isinstance(raw, dict):
        return base
    out = dict(base)
    for key, value in raw.items():
        if key == "seasonal" or value is not None:
            out[key] = value
    return out


def _span(value, default: tuple[float, float]) -> tuple[float, float]:
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        a, b = _f(value[0]), _f(value[1])
        if a is not None and b is not None:
            return (a, b) if a <= b else (b, a)
    one = _f(value)
    if one is not None:
        return one, one
    return default


def _range_fit(value: float, span: tuple[float, float], falloff: float) -> float:
    lo, hi = span
    if hi < lo:
        lo, hi = hi, lo
    if hi == lo:
        return max(-1.0, min(1.0, 1.0 - 2.0 * abs(value - lo) / max(falloff, 1e-6)))
    if lo <= value <= hi:
        mid = 0.5 * (lo + hi)
        half = 0.5 * (hi - lo) or 1.0
        return 0.55 + 0.45 * (1.0 - abs(value - mid) / half)
    dist = (lo - value) if value < lo else (value - hi)
    return max(-1.0, 1.0 - 2.0 * dist / falloff)


def _point_fit(value: float, target: float) -> float:
    return max(-1.0, min(1.0, 1.0 - 2.0 * abs(value - target)))


def _user_colors(settings) -> bool:
    if not isinstance(settings, dict):
        return False
    cols = settings.get("colors")
    return isinstance(cols, (list, tuple)) and any(isinstance(c, str) and c.strip() for c in cols)


def _overlay(settings) -> str:
    ov = settings.get("overlay") if isinstance(settings, dict) else None
    if ov == "icons":
        ov = "icon"
    if ov == "off":
        ov = "none"
    return ov if ov in ("lyrics", "icon", "none") else "lyrics"


def _jitter(key: str, preset_id: str) -> float:
    digest = hashlib.sha1(f"{key}{preset_id}".encode("utf-8")).digest()
    n = int.from_bytes(digest[:4], "big")
    return (n / 4294967296.0) * WEIGHTS["jitter"]


def _genre_affinity(families: dict, genres) -> float:
    if not isinstance(genres, dict) or not families:
        return 0.0
    acc = 0.0
    for fam, w in families.items():
        acc += float(w) * (_f(genres.get(fam), 0.0) or 0.0)
    return max(-1.0, min(1.0, acc))


def _lyrics_component(tags: dict, prof: dict, settings) -> tuple[float, float]:
    """(fit in -1..1, confidence). Density match only when timed lyrics are on screen."""
    lyr = prof["lyrics"]
    showing = _overlay(settings) == "lyrics" and lyr.get("has") and lyr.get("conf", 0) > 0
    if showing and prof["density"]["conf"] > 0:
        wps = prof["density"]["value"]
        # 1.2 words/s is a slow line, 3.2 is a rap verse.
        dense = _clamp((wps - 1.2) / (3.2 - 1.2))
        suit = (1.0 - dense) * (_f(tags.get("lyrics_sparse"), 0.5) or 0.5) + dense * (
            _f(tags.get("lyrics_dense"), 0.5) or 0.5)
        return suit * 2.0 - 1.0, prof["density"]["conf"]
    if lyr.get("conf", 0) <= 0 and _overlay(settings) == "lyrics":
        return 0.0, 0.0
    suit = _f(tags.get("stands_alone"), 0.5) or 0.5
    conf = 1.0 if (lyr.get("conf", 0) > 0 or _overlay(settings) != "lyrics") else 0.0
    return suit * 2.0 - 1.0, conf


def _variety(preset_id: str, kind: str, prof_album: str | None, recent) -> float:
    if not recent:
        return 0.0
    window = [p for p in recent if isinstance(p, dict)][-int(WEIGHTS["variety_window"]):]
    total = 0.0
    n = len(window)
    for i, pick in enumerate(window):
        age = n - 1 - i
        if pick.get("preset") == preset_id:
            total += WEIGHTS["variety_same"] * (WEIGHTS["variety_decay"] ** age)
    run = int(WEIGHTS["variety_kind_run"])
    last = window[-run:]
    if len(last) >= run:
        kinds = [p.get("kind") for p in last]
        if kinds[0] and all(k == kinds[0] for k in kinds) and kind == kinds[0]:
            total += WEIGHTS["variety_kind"]
    prev = window[-1]
    prev_album = prev.get("album") if isinstance(prev.get("album"), str) else None
    if (prof_album and prev_album and prev_album.strip().lower() == prof_album.strip().lower()
            and _OPPOSITE.get(prev.get("kind")) == kind):
        total += WEIGHTS["variety_album"]
    return total


def _flash_term(flash: str, prof: dict) -> float:
    if flash != "high":
        return 0.0
    e, ec = prof["energy"]["value"], prof["energy"]["conf"]
    a, ac = prof["aggression"]["value"], prof["aggression"]["conf"]
    total = 0.0
    if ec > 0 and ac > 0:
        total += WEIGHTS["flash_push"] * a * e * min(ec, ac)
    if ec > 0 and e < 0.35:
        total += WEIGHTS["flash_calm"] * ec
    return total


def _christmas_term(seasonal, prof: dict) -> float:
    if seasonal != "christmas":
        return 0.0
    lik, conf = prof["christmas"]["value"], prof["christmas"]["conf"]
    if conf <= 0:
        return 0.0
    total = 0.0
    if lik < 0.2:
        total += WEIGHTS["christmas_off"] * conf
    if lik >= 0.5 and prof["in_season"]["value"]:
        total += WEIGHTS["christmas_in"]
    elif not prof["in_season"]["value"] and lik >= 0.2:
        total += WEIGHTS["christmas_out"] * lik
    if not prof["in_season"]["value"]:
        total += WEIGHTS["christmas_season_off"]
    return total


def _score_preset(preset, tags, prof, *, settings, key: str, album, recent) -> float:
    e = prof["energy"]
    energy = _range_fit(e["value"], _span(tags.get("energy"), (0.0, 1.0)), ENERGY_FALLOFF) * e["conf"] * WEIGHTS["energy"]
    t = prof["tempo_bpm"]
    tempo = 0.0
    if t["conf"] > 0 and t["value"]:
        tempo = _range_fit(t["value"], _span(tags.get("tempo"), (60, 180)), TEMPO_FALLOFF) * t["conf"] * WEIGHTS["tempo"]
    v = prof["valence"]
    valence = _range_fit(v["value"], _span(tags.get("valence"), (0.0, 1.0)), VALENCE_FALLOFF) * v["conf"] * WEIGHTS["valence"]
    w = prof["warmth"]
    warmth = _point_fit(w["value"], _f(tags.get("warmth"), 0.5) or 0.5) * w["conf"] * WEIGHTS["warmth"]
    fam = prof["families"]
    genre = _genre_affinity(fam["value"], tags.get("genres")) * fam["conf"] * WEIGHTS["genre"]
    lyr_fit, lyr_conf = _lyrics_component(tags, prof, settings)
    lyrics = lyr_fit * lyr_conf * WEIGHTS["lyrics"]
    rep = prof["repetition"]
    hooks = 0.0
    if _overlay(settings) == "lyrics" and rep["conf"] > 0:
        # under 0.4 repetition is an ordinary song; 0.75 and up is a chorus that keeps coming back
        # ...and a hook needs words: a near-instrumental song with one repeated line is not one
        wordy = _clamp((prof["density"]["value"] or 0.0) / 1.5) if prof["density"]["conf"] > 0 else 0.0
        hooks = (_f(tags.get("hooks"), 0.0) or 0.0) * _clamp((rep["value"] - 0.4) / 0.35) * rep["conf"] * wordy * WEIGHTS["hooks"]
    total = energy + tempo + valence + warmth + genre + lyrics + hooks
    lyr = prof["lyrics"]
    if tags.get("kind") == "type" and (_overlay(settings) != "lyrics" or (lyr.get("conf", 0) > 0 and not lyr.get("has"))):
        total += WEIGHTS["type_no_words"]
    if _user_colors(settings):
        palette = _clamp(_f(tags.get("palette"), 0.5) or 0.5)
        total += WEIGHTS["palette"] * palette
        if preset.get("universal"):
            total += WEIGHTS["universal"]
    flash = preset.get("flash") if preset.get("flash") in _FLASH_RANK else "low"
    total += _flash_term(flash, prof)
    total += _christmas_term(tags.get("seasonal"), prof)
    total += _variety(str(preset.get("id")), tags.get("kind") or "organic", album, recent)
    total += _jitter(key, str(preset.get("id")))
    return total


def _eligible(catalogue, room) -> list:
    cap_name = "high"
    if isinstance(room, dict) and isinstance(room.get("flash_max"), str):
        cap_name = room["flash_max"].strip().lower()
    cap = _FLASH_RANK.get(cap_name, _FLASH_RANK["high"])
    rows = []
    for preset in catalogue or []:
        if not isinstance(preset, dict) or not preset.get("id"):
            continue
        flash = preset.get("flash") if preset.get("flash") in _FLASH_RANK else "low"
        if _FLASH_RANK[flash] <= cap:
            rows.append(preset)
    return rows


def _descriptors(prof: dict, *, colours: bool) -> list[str]:
    """Up to four short phrases, highest confidence times distinctiveness, shown
    in a stable order: tempo, mood, lyrics, era, christmas, colours."""
    cands: list[tuple[float, int, str]] = []
    tp = prof["tempo_bpm"]
    if tp["conf"] >= 0.45 and tp["value"]:
        bpm = tp["value"]
        if bpm < 88:
            word, dist = "slow", min(1.5, (88 - bpm) / 30.0)
        elif bpm > 126:
            word, dist = "fast", min(1.5, (bpm - 126) / 30.0)
        else:
            word, dist = "mid-tempo", 0.35
        cands.append((tp["conf"] * (0.45 + dist), 0, word))
    mood = _mood_phrase(prof)
    if mood:
        cands.append((mood[0], 1, mood[1]))
    lyric = _lyric_phrase(prof)
    if lyric:
        cands.append((lyric[0], 2, lyric[1]))
    era = _era_phrase(prof)
    if era:
        cands.append((era[0], 3, era[1]))
    if prof["christmas"]["conf"] >= 0.5 and prof["christmas"]["value"] >= 0.5:
        cands.append((1.0, 4, "Christmas song"))
    if colours:
        cands.append((0.75, 5, "your colours"))
    cands.sort(key=lambda c: -c[0])
    chosen = sorted(cands[:4], key=lambda c: c[1])
    return [c[2] for c in chosen]


def _mood_phrase(prof: dict):
    options = []
    w, wc = prof["warmth"]["value"], prof["warmth"]["conf"]
    v, vc = prof["valence"]["value"], prof["valence"]["conf"]
    a, ac = prof["aggression"]["value"], prof["aggression"]["conf"]
    e, ec = prof["energy"]["value"], prof["energy"]["conf"]
    if wc >= 0.4 and w >= 0.62:
        options.append((wc * (w - 0.45) * 2.0, "warm"))
    if vc >= 0.4 and v <= 0.38:
        options.append((vc * (0.5 - v) * 2.0, "dark"))
    if vc >= 0.4 and v >= 0.68:
        options.append((vc * (v - 0.5) * 2.0, "bright"))
    if ac >= 0.4 and a >= 0.60:
        options.append((ac * (a - 0.4) * 2.0, "aggressive"))
    if ec >= 0.4 and e <= 0.34 and w >= 0.5 and wc >= 0.35:
        options.append((min(wc, ec) * 1.1, "dreamy"))
    if vc >= 0.4 and v <= 0.42 and ec >= 0.35 and e <= 0.55:
        options.append((min(vc, ec) * (0.55 - v) * 2.0, "melancholy"))
    if not options:
        return None
    options.sort(reverse=True)
    return options[0]


def _lyric_phrase(prof: dict):
    lyr = prof["lyrics"]
    if lyr.get("conf", 0) < 0.5:
        return None
    if not lyr.get("has"):
        return (lyr["conf"], "no lyrics")
    options = []
    rep = prof["repetition"]
    den = prof["density"]
    if rep["conf"] >= 0.45 and rep["value"] >= 0.45:
        options.append((rep["conf"] * (0.4 + rep["value"]), "big repeated chorus"))
    if den["conf"] >= 0.45:
        if den["value"] >= 2.6:
            hip = (prof["families"]["value"] or {}).get("hip-hop", 0) or 0
            word = "dense rap verses" if hip >= 0.3 else "dense lyrics"
            options.append((den["conf"] * min(1.4, den["value"] / 3.0), word))
        elif den["value"] <= 1.8:
            options.append((den["conf"] * (1.8 - den["value"] + 0.4), "sparse lyrics"))
    if not options:
        return None
    options.sort(reverse=True)
    return options[0]


def _era_phrase(prof: dict):
    era = prof["era"]
    fams = prof["families"]["value"] or {}
    fam_c = prof["families"]["conf"]
    ranked = sorted(((float(w), name) for name, w in fams.items() if _f(w)), reverse=True)
    names = [n for w, n in ranked if w >= 0.3 and fam_c >= 0.4][:2]
    if "indie" in names and "rock" in names:
        label = "indie rock"
    elif names:
        label = _FAMILY_LABEL.get(names[0], names[0])
    else:
        label = None
    decade = era.get("decade") if era.get("conf", 0) >= 0.4 else None
    if decade and label:
        return (max(era["conf"], fam_c), f"{decade}s {label}")
    if label:
        return (fam_c, label)
    if decade:
        return (era["conf"], f"{decade}s")
    return None


def _reason(descriptors: list[str], tags: dict, preset: dict) -> str:
    short = tags.get("short") if isinstance(tags.get("short"), str) and tags.get("short").strip() else ""
    if not short:
        name = preset.get("name") if isinstance(preset.get("name"), str) else str(preset.get("id") or "")
        short = name.lower()
    short = " ".join(short.split())
    desc = list(descriptors)
    def join(parts):
        return (", ".join(parts) + ": " + short) if parts else short
    text = join(desc)
    while desc and len(text) > 90:
        desc.pop()
        text = join(desc)
    if len(text) > 90:
        text = text[:89].rstrip() + "…"
    return text


def _compact(prof: dict) -> dict:
    def val(dim, ndigits=3):
        if not dim.get("conf"):
            return None
        v = dim.get("value")
        return round(float(v), ndigits) if isinstance(v, (int, float)) else v
    return {
        "energy": val(prof["energy"]),
        "tempo_bpm": round(prof["tempo_bpm"]["value"], 1) if prof["tempo_bpm"]["conf"] else None,
        "valence": val(prof["valence"]),
        "warmth": val(prof["warmth"]),
        "aggression": val(prof["aggression"]),
        "has_lyrics": bool(prof["lyrics"].get("has")) if prof["lyrics"].get("conf") else None,
        "tier": prof["lyrics"].get("tier"),
        "density": val(prof["density"]),
        "repetition": val(prof["repetition"]),
        "families": dict(prof["families"]["value"] or {}),
        "year": prof["era"].get("year"),
        "christmas": round(float(prof["christmas"]["value"]), 3),
        "in_season": bool(prof["in_season"]["value"]) if prof["in_season"]["conf"] else None,
        "explicit": prof["explicit"]["value"] if prof["explicit"]["conf"] else None,
        "language": prof["language"]["value"] if prof["language"]["conf"] else None,
        "time_of_day": prof["time_of_day"].get("value"),
        "moods": list(prof["moods"]["value"] or []),
    }


def _album_of(score) -> str | None:
    track = score.get("track") if isinstance(score, dict) and isinstance(score.get("track"), dict) else {}
    album = track.get("album")
    return album if isinstance(album, str) and album.strip() else None


def _evaluate(score, *, settings, audio, recent, room, now, catalogue):
    catalogue = PRESETS if catalogue is None else catalogue
    settings = settings if isinstance(settings, dict) else {}
    prof = profile(score if isinstance(score, dict) else None, audio=audio, now=now)
    key = track_key(score.get("track") if isinstance(score, dict) else None)
    album = _album_of(score)
    colours = _user_colors(settings)
    desc = _descriptors(prof, colours=colours)
    ranked = []
    for preset in _eligible(catalogue, room):
        tags = tags_of(preset)
        total = _score_preset(preset, tags, prof, settings=settings, key=key, album=album, recent=recent)
        ranked.append((total, str(preset["id"]), preset, tags))
    ranked.sort(key=lambda row: (-row[0], row[1]))
    if not ranked:
        # Every preset was over the flash ceiling. Keep the calmest one so Auto
        # still has something to show.
        fallback = [p for p in (catalogue or []) if isinstance(p, dict) and p.get("id")]
        fallback.sort(key=lambda p: (_FLASH_RANK.get(p.get("flash"), 1), str(p["id"])))
        if fallback:
            preset = fallback[0]
            tags = tags_of(preset)
            ranked = [(0.0, str(preset["id"]), preset, tags)]
    return ranked, prof, desc


def _decision_from(ranked, prof, desc) -> dict:
    if not ranked:
        return {"preset": None, "look": None, "reason": "", "score": 0.0,
                "ranking": [], "profile": _compact(prof)}
    total, pid, preset, tags = ranked[0]
    return {
        "preset": pid,
        "look": preset.get("look") or pid,
        "reason": _reason(desc, tags, preset),
        "score": total,
        "ranking": [(row[1], row[0]) for row in ranked[:5]],
        "profile": _compact(prof),
    }


def choose(score, *, settings=None, audio=None, recent=None, room=None, now=None,
           catalogue=None) -> dict:
    """Pick a preset. ``catalogue`` defaults to ``presets.PRESETS``.

    ``recent`` is the newest-last list of earlier picks in this room, each
    ``{"preset", "album", "kind"}``. ``room["flash_max"]`` drops flashier presets.
    """
    if not score and not (settings or {}).get("colors"):
        # nothing playing: a calm picture that stays attractive for hours (10-minute idle test,
        # docs/presets.md "Nothing playing"), not a song pick, which can be black without music
        ids = {p["id"] for p in (catalogue or _catalogue_default())}
        if IDLE_PRESET in ids:
            return {"preset": IDLE_PRESET, "look": IDLE_PRESET, "reason": "nothing playing", "score": 0.0,
                    "ranking": [], "profile": {}}
    ranked, prof, desc = _evaluate(
        score, settings=settings, audio=audio, recent=recent, room=room, now=now, catalogue=catalogue)
    return _decision_from(ranked, prof, desc)


IDLE_PRESET = "drift"


def _catalogue_default():
    from . import presets
    return presets.PRESETS


def auto_look(score) -> str:
    """Look id for a score, same contract as ``looks.auto_look``.

    A non-empty ``score["colors"]`` is treated as the user palette, which is
    where the current director looks for it.
    """
    settings = None
    if isinstance(score, dict):
        cols = score.get("colors")
        if isinstance(cols, (list, tuple)) and any(isinstance(c, str) and c.strip() for c in cols):
            settings = {"colors": list(cols), "overlay": score.get("overlay") or "lyrics"}
    return choose(score, settings=settings)["look"]


class _Result:
    """A tiny future. ``done`` is True once the worker has finished."""

    def __init__(self):
        self._done = False
        self._result = None
        self._error = None
        self._lock = threading.Lock()

    def done(self) -> bool:
        with self._lock:
            return self._done

    def result(self):
        with self._lock:
            if self._error is not None:
                raise self._error
            return self._result

    def _set(self, result=None, error=None) -> None:
        with self._lock:
            self._result = result
            self._error = error
            self._done = True


class _ThreadExec:
    """One daemon thread per job, so a tick never waits on the analysis."""

    def submit(self, fn, *args):
        fut = _Result()

        def run():
            try:
                fut._set(result=fn(*args))
            except Exception as exc:
                fut._set(error=exc)

        threading.Thread(target=run, name="viz-audiofeat", daemon=True).start()
        return fut


class SyncExecutor:
    """Runs the job before ``submit`` returns. Tests use this; the frame loop does not."""

    def submit(self, fn, *args):
        fut = _Result()
        try:
            fut._set(result=fn(*args))
        except Exception as exc:
            fut._set(error=exc)
        return fut


def _jsonable(obj):
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, bool):
        return obj
    if isinstance(obj, (int, float)):
        x = float(obj) if isinstance(obj, float) else int(obj)
        if isinstance(obj, float) and not math.isfinite(obj):
            return None
        return x
    # numpy scalars
    if hasattr(obj, "item"):
        try:
            return _jsonable(obj.item())
        except Exception:
            return None
    return None


def _write_audio_cache(key: str, feats: dict, cache_dir) -> None:
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        name = hashlib.sha1(key.encode("utf-8")).hexdigest() + ".json"
        path = cache_dir / name
        payload = _jsonable(feats)
        path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    except Exception:
        return


def _real_seconds(store, t0: float, t1: float) -> float:
    """About how many seconds of [t0, t1) the store holds real audio for. Cheap: it counts
    the store's one-second blocks and never copies samples (it runs on the frame thread)."""
    if t1 <= t0:
        return 0.0
    blocks = getattr(store, "_blocks", None)
    if isinstance(blocks, dict):
        try:
            lo, hi = int(math.floor(t0)), int(math.ceil(t1))
            return float(sum(1 for b in list(blocks.keys()) if lo <= b < hi))
        except Exception:
            return 0.0
    try:
        span = store.span()
    except Exception:
        return 0.0
    if not span:
        return 0.0
    return max(0.0, min(t1, float(span[1])) - max(t0, float(span[0])))


def _span_end(store) -> float | None:
    try:
        span = store.span()
    except Exception:
        return None
    return float(span[1]) if span else None


class AutoDirector:
    """Per-engine pick: follow the score for the first 8 s, then lock.

    One refinement is allowed once 20 s of real audio have been heard. The
    analysis runs off the tick (a background thread, or ``executor`` in tests)
    and the preset changes only at a section boundary between 15 s and 100 s,
    and only when the new best beats the current pick by ``WEIGHTS["refine_margin"]``.
    A whole-track ``info.audio`` from an earlier play skips that refinement.
    """

    def __init__(self, catalogue=None, executor=None, features_fn=None, cache_dir=None):
        self.catalogue = catalogue
        self._executor = executor if executor is not None else _ThreadExec()
        self._features = features_fn or songaudio.features_from_store
        self._cache_dir = cache_dir if cache_dir is not None else (CACHE_DIR / "audiofeat")
        self._reset(None)

    def _reset(self, key) -> None:
        self._track_key = key
        self._score = None
        self._settings = None
        self._room = None
        self._recent = None
        self._now = None
        self._song_t = 0.0
        self._decision = None
        self._source = "metadata"
        self._refined = False
        self._future = None
        self._audio = None
        self._audio_started = False
        self._skip_refine = False
        self._whole_started = False
        self._last_tick = None
        self._probe_t = -1e9
        self._whole_probe = -1e9

    def _cached_audio(self, score):
        info = score.get("info") if isinstance(score, dict) else None
        audio = info.get("audio") if isinstance(info, dict) else None
        return audio if isinstance(audio, dict) else None

    def _choose_now(self):
        cached = self._cached_audio(self._score)
        if cached is not None:
            self._skip_refine = True
        live = self._audio if _audio_ok(self._audio) else None
        audio = live if live is not None else (cached if _audio_ok(cached) else None)
        if live is not None and self._refined:
            self._source = "audio"
        elif live is None and audio is not None:
            self._source = "cached-audio"
        return choose(
            self._score, settings=self._settings, audio=audio, recent=self._recent,
            room=self._room, now=self._now, catalogue=self.catalogue)

    def _publish(self, decision, *, force: bool = False):
        prev = self._decision
        self._decision = decision
        if prev is None or force:
            return decision
        if prev.get("preset") != decision.get("preset") or prev.get("reason") != decision.get("reason"):
            return decision
        return None

    def on_score(self, score, settings, song_t, room=None, recent=None, now=None):
        """A new decision when the pick changes, else None.

        A new track always chooses. Until 8 s the pick follows a richer score.
        After that the choice stays put (settings changes go through ``on_settings``).
        """
        try:
            song_t = float(song_t)
        except (TypeError, ValueError):
            song_t = 0.0
        key = track_key(score.get("track") if isinstance(score, dict) else None)
        new_track = key != self._track_key
        if new_track:
            self._reset(key)
            self._last_tick = song_t
        self._score = score
        self._settings = settings
        self._room = room
        self._recent = recent
        self._now = now
        self._song_t = song_t
        if new_track or song_t < 8.0:
            return self._publish(self._choose_now())
        return None

    def on_settings(self, settings, song_t):
        """Colours or overlay changed: re-choose now. A user action, so it is not flapping."""
        try:
            song_t = float(song_t)
        except (TypeError, ValueError):
            song_t = self._song_t
        self._settings = settings
        self._song_t = song_t
        if self._track_key is None:
            self._track_key = track_key(None)
        return self._publish(self._choose_now(), force=True)

    def _harvest(self) -> None:
        fut = self._future
        if fut is None or not fut.done():
            return
        self._future = None
        try:
            audio = fut.result()
        except Exception:
            audio = None
        if isinstance(audio, dict) and (_f(audio.get("seconds"), 0.0) or 0.0) >= 15.0:
            self._audio = audio
        else:
            self._audio = None

    def _boundary(self, song_t: float) -> bool:
        last = self._last_tick
        if last is None or not isinstance(self._score, dict):
            return False
        sections = self._score.get("sections")
        if not isinstance(sections, list):
            return False
        for sec in sections:
            if not isinstance(sec, dict):
                continue
            t = _f(sec.get("t"))
            if t is None:
                continue
            if last < t <= song_t and 15.0 <= t <= 100.0:
                return True
        return False

    def _maybe_refine(self, song_t: float):
        if self._skip_refine or self._refined or self._audio is None or self._decision is None:
            return None
        if not self._boundary(song_t):
            return None
        ranked, prof, desc = _evaluate(
            self._score, settings=self._settings, audio=self._audio, recent=self._recent,
            room=self._room, now=self._now, catalogue=self.catalogue)
        if not ranked:
            return None
        scores = {row[1]: row[0] for row in ranked}
        best_total, best_id = ranked[0][0], ranked[0][1]
        current = self._decision["preset"]
        if best_id == current or best_total < scores.get(current, -1e9) + WEIGHTS["refine_margin"]:
            return None
        self._refined = True
        self._source = "audio"
        decision = _decision_from(ranked, prof, desc)
        self._decision = decision
        return decision

    def tick(self, song_t, store=None):
        """A few times a second. Returns a new decision only when the audio refinement fires."""
        try:
            song_t = float(song_t)
        except (TypeError, ValueError):
            song_t = self._song_t
        self._song_t = song_t
        self._harvest()
        if (store is not None and not self._audio_started and not self._skip_refine
                and not self._refined and song_t <= 100.0 and song_t - self._probe_t >= 1.0):
            self._probe_t = song_t
            # the engine holds audio about 12 s ahead of the picture: analyse the newest 30 s
            end = min(_span_end(store) or song_t, song_t + 14.0)
            t0 = max(0.0, end - 30.0)
            if _real_seconds(store, t0, end) >= 20.0:
                self._audio_started = True
                try:
                    self._future = self._executor.submit(self._features, store, t0, end)
                except Exception:
                    self._future = None
                self._harvest()
        switched = self._maybe_refine(song_t)
        self._last_tick = song_t
        return switched

    def status(self) -> dict:
        d = self._decision or {}
        return {
            "preset": d.get("preset"),
            "reason": d.get("reason"),
            "refined": bool(self._refined),
            "source": self._source,
            # seconds of real audio analysed for this song (0: none yet, or no real audio)
            "heard": round(float(_f((self._audio or {}).get("seconds"), 0.0) or 0.0), 1),
        }

    def whole_track_done(self, store, duration) -> None:
        """Once 90 % of the track is stored, analyse that span in the background and
        write ``cache/audiofeat/<sha1(track_key)>.json`` for the portal to read next time.
        Errors are ignored. A short store does not consume the one-shot.
        """
        if self._whole_started or store is None:
            return
        dur = _f(duration)
        if dur is None or dur <= 0:
            return
        if self._song_t - self._whole_probe < 2.0:
            return
        self._whole_probe = self._song_t
        span = None
        try:
            span = store.span()
        except Exception:
            return
        if not span or _real_seconds(store, 0.0, dur) < 0.9 * dur:
            return
        self._whole_started = True
        key = self._track_key or track_key(self._score.get("track") if isinstance(self._score, dict) else None)
        t0 = max(0.0, float(span[0]))
        t1 = min(dur, float(span[1]))
        cache_dir = self._cache_dir
        features_fn = self._features

        tid = getattr(store, "track_id", None)

        def job():
            try:
                feats = features_fn(store, t0, t1)
                if getattr(store, "track_id", None) != tid:
                    return      # the track changed while reading: the samples are mixed
                if not isinstance(feats, dict):
                    return
                _write_audio_cache(key, feats, cache_dir)
            except Exception:
                return

        try:
            self._executor.submit(job)
        except Exception:
            return
