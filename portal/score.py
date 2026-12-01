"""Build the song score (the engine's input) from lyrics and track facts.

Everything here is derived from the lyric text and timings; nothing is authored
per song.  Scores are cached under cache/scores.  They contain lyric text, so
they stay in the cache directory and are never logged.
"""

from __future__ import annotations

import hashlib
import json
import re
import statistics
from pathlib import Path
from typing import Any

from . import semantics
from .lyrics import Lyrics

SCORE_VERSION = 4          # 4: meaning flags, "sal", "val", "run" on words and "sem" on the score

semantics.warm()           # the word vectors load on a background thread, before the first song

STOP_WORDS = frozenset("""
a an the and or but so if then than that this these those there here of in on at to for from by with
without into onto over under up down out off as is am are was were be been being do does did done
have has had having i me my mine you your yours he him his she her hers it its we us our ours they
them their theirs who whom whose which what when where why how not no nor yes oh ah uh mm la na
just only very too also can could will would shall should may might must got get gets gonna wanna
gotta im ive ill id youre youve youll hes shes its were theyre dont doesnt didnt cant wont isnt
aint let lets about all some any each every more most much many one like yeah
""".split())

_VOWEL_GROUPS = re.compile(r"[aeiouyàâäáãåæèéêëìíîïòóôöõøùúûüœ]+", re.I)
_STRIP = re.compile(r"^[^\w']+|[^\w']+$", re.U)
_ELONGATED = re.compile(r"(\w)\1{2,}", re.U)


def bare(word: str) -> str:
    return _STRIP.sub("", word).lower().replace("'", "").replace("’", "")


def syllables(word: str) -> int:
    """A rough syllable count, good enough to share out a line's time."""
    core = bare(word)
    if not core:
        return 1
    wide = sum(1 for ch in core if ord(ch) >= 0x2E80)  # CJK and kana: one beat each
    groups = len(_VOWEL_GROUPS.findall(core))
    if core.endswith("e") and groups > 1 and not core.endswith(("le", "ee")):
        groups -= 1
    return max(1, groups + wide)


def _norm_line(text: str) -> str:
    return " ".join(b for b in (bare(w) for w in text.split()) if b)


def _split_roles(text: str, words: list[dict[str, Any]] | None) -> list[tuple[str, list[str], list[dict[str, Any]] | None]]:
    """Split a line into lead and background (parenthesised) parts.

    Returns [(role, word_texts, timed_words or None)].
    """
    tokens = text.split()
    timed = words if words and len(words) == len(tokens) else None
    if words and timed is None:
        # the source's own tokenisation wins when it disagrees with whitespace splitting
        tokens = [w["w"] for w in words]
        timed = words
    parts: list[tuple[str, list[str], list[dict[str, Any]] | None]] = []
    depth = 0
    cur_role = "lead"
    cur_tokens: list[str] = []
    cur_timed: list[dict[str, Any]] = []

    def flush() -> None:
        nonlocal cur_tokens, cur_timed
        if cur_tokens:
            parts.append((cur_role, cur_tokens, cur_timed if timed is not None else None))
        cur_tokens, cur_timed = [], []

    for i, tok in enumerate(tokens):
        opens = tok.count("(") + tok.count("（")
        closes = tok.count(")") + tok.count("）")
        role = "bg" if (depth > 0 or opens > 0) else "lead"
        if role != cur_role:
            flush()
            cur_role = role
        clean = tok.replace("(", "").replace(")", "").replace("（", "").replace("）", "")
        if clean:
            cur_tokens.append(clean)
            if timed is not None:
                cur_timed.append(timed[i])
        depth = max(0, depth + opens - closes)
    flush()
    return parts


def _estimate_span(texts: list[str]) -> float:
    return max(0.6, 0.30 * sum(syllables(t) for t in texts) + 0.25)


def _interpolate(texts: list[str], start: float, end: float) -> list[tuple[float, float]]:
    """Share [start, end] between words in proportion to their syllable-ish weight."""
    weights = []
    for t in texts:
        w = float(syllables(t))
        if t[-1:] in ",;:":
            w += 0.5  # a comma is a breath
        elif t[-1:] in ".!?":
            w += 0.8
        weights.append(w)
    total = sum(weights) or 1.0
    spans = []
    pos = start
    for w in weights:
        dur = (end - start) * w / total
        spans.append((pos, pos + dur))
        pos += dur
    return spans


def build_score(track: dict[str, Any], lyrics: Lyrics | None, bpm: float | None = None,
                beats: list[float] | None = None, downbeats: list[float] | None = None,
                mood: dict[str, float] | None = None) -> dict[str, Any]:
    duration = float(track.get("duration") or 0) or None
    score: dict[str, Any] = {
        "track": {k: track.get(k) for k in ("id", "title", "artist", "album", "duration")}
                 | ({"genres": list(track["genres"])} if track.get("genres") else {}),
        "tier": "none", "bpm": bpm, "beats": list(beats or []), "downbeats": list(downbeats or []),
        "sections": [], "mood": mood, "lines": [],
    }
    if lyrics is None or lyrics.tier == "none" or not lyrics.lines:
        if duration:
            score["sections"] = [{"t": 0.0, "e": duration, "type": "instrumental", "rep": 1}]
        return score

    src = sorted(lyrics.lines, key=lambda l: l.t)
    out_lines: list[dict[str, Any]] = []
    norm_of: list[str] = []
    for i, line in enumerate(src):
        if not line.text.strip() and not line.words:
            continue  # an empty timed line only marks where the previous one ends
        nxt = src[i + 1].t if i + 1 < len(src) else None
        hard_end = nxt if nxt is not None else (duration or line.t + 8.0)
        for role, texts, timed in _split_roles(line.text, line.words):
            if not texts:
                continue
            words: list[dict[str, Any]] = []
            if timed is not None:
                for j, (text, tw) in enumerate(zip(texts, timed)):
                    wt = float(tw["t"])
                    we = tw.get("e")
                    if we is None or we <= wt:
                        nxt_w = float(timed[j + 1]["t"]) if j + 1 < len(timed) else None
                        guess = wt + 0.22 * syllables(text) + 0.18
                        we = min(nxt_w, wt + 3.0) if nxt_w is not None and nxt_w > wt else min(
                            max(guess, wt + 0.2), max(line.e or 0, hard_end, wt + 0.2))
                    words.append({"w": text, "t": round(wt, 3), "e": round(float(we), 3),
                                  "conf": lyrics.word_conf, "emph": 0.0, "flags": []})
                start = words[0]["t"]
                end = max(w["e"] for w in words)
            else:
                start = line.t
                natural = _estimate_span(texts)
                end = line.e if line.e and line.e > start else min(hard_end - 0.08, start + natural * 1.6)
                if end <= start:
                    end = start + natural
                sung_end = min(end, start + natural * 1.25)
                for text, (wt, we) in zip(texts, _interpolate(texts, start, sung_end)):
                    words.append({"w": text, "t": round(wt, 3), "e": round(we, 3),
                                  "conf": 0.3, "emph": 0.0, "flags": []})
            out_lines.append({"t": round(start, 3), "e": round(max(end, start + 0.2), 3), "role": role, "words": words})
            norm_of.append(_norm_line(" ".join(texts)))

    order = sorted(range(len(out_lines)), key=lambda k: out_lines[k]["t"])
    out_lines = [out_lines[k] for k in order]
    norm_of = [norm_of[k] for k in order]
    score["lines"] = out_lines
    score["tier"] = "word" if lyrics.tier == "word" else "line"

    sections = _sections(out_lines, norm_of, duration)
    score["sections"] = sections
    _emphasis(out_lines, norm_of, sections, score["tier"])
    try:
        # which words carry the song's meaning (title, theme, valence, held): portal/semantics.py
        semantics.annotate(score)
    except Exception:       # never lose the lyrics over this; the message could quote them
        score.pop("sem", None)
    return score


def _sections(lines: list[dict[str, Any]], norms: list[str], duration: float | None) -> list[dict[str, Any]]:
    lead = [i for i, l in enumerate(lines) if l["role"] == "lead"] or list(range(len(lines)))
    count: dict[str, int] = {}
    for i in lead:
        if norms[i]:
            count[norms[i]] = count.get(norms[i], 0) + 1
    repeated = {i for i in lead if norms[i] and count[norms[i]] >= 2 and len(norms[i].split()) >= 2}

    # runs of lead lines, broken by instrumental gaps (> 8 s) and by chorus/verse changes
    blocks: list[dict[str, Any]] = []
    for pos, i in enumerate(lead):
        kind = "chorus" if i in repeated else "verse"
        prev = lead[pos - 1] if pos else None
        gap = lines[i]["t"] - lines[prev]["e"] if prev is not None else 0.0
        if blocks and blocks[-1]["kind"] == kind and gap <= 8.0:
            blocks[-1]["idx"].append(i)
        else:
            blocks.append({"kind": kind, "idx": [i]})
    # a "chorus" needs some substance; a single short repeated line inside a verse is not one
    for b in blocks:
        if b["kind"] == "chorus":
            span = lines[b["idx"][-1]]["e"] - lines[b["idx"][0]]["t"]
            if len(b["idx"]) < 2 and span < 5.0:
                b["kind"] = "verse"
    merged: list[dict[str, Any]] = []
    for pos, b in enumerate(blocks):
        first = b["idx"][0]
        gap = lines[first]["t"] - lines[merged[-1]["idx"][-1]]["e"] if merged else 0.0
        if merged and merged[-1]["kind"] == b["kind"] and gap <= 8.0:
            merged[-1]["idx"].extend(b["idx"])
        else:
            merged.append(b)

    sections: list[dict[str, Any]] = []
    seen_chorus: list[set[str]] = []
    verse_n = 0
    cursor = 0.0
    for b in merged:
        start = lines[b["idx"][0]]["t"]
        end = lines[b["idx"][-1]]["e"]
        gap = start - cursor
        if not sections:
            if gap > 0.01:
                sections.append({"t": 0.0, "e": round(start, 3), "type": "intro", "rep": 1})
        elif gap > 8.0:
            sections.append({"t": round(cursor, 3), "e": round(start, 3), "type": "instrumental", "rep": 1})
        else:
            sections[-1]["e"] = round(start, 3)
        if b["kind"] == "chorus":
            sig = {norms[i] for i in b["idx"]}
            rep = 1 + sum(1 for s in seen_chorus if len(s & sig) * 2 >= min(len(s), len(sig)))
            seen_chorus.append(sig)
        else:
            verse_n += 1
            rep = verse_n
        sections.append({"t": round(start, 3), "e": round(end, 3), "type": b["kind"], "rep": rep, "_lines": b["idx"]})
        cursor = end
    if duration and duration - cursor > 8.0:
        sections.append({"t": round(cursor, 3), "e": round(duration, 3), "type": "outro", "rep": 1})
    elif duration and sections:
        sections[-1]["e"] = round(max(sections[-1]["e"], min(duration, cursor + 8.0)), 3)
    return sections


def _emphasis(lines: list[dict[str, Any]], norms: list[str], sections: list[dict[str, Any]], tier: str) -> None:
    chorus_lines: set[int] = set()
    for s in sections:
        idx = s.pop("_lines", [])
        if s["type"] == "chorus":
            chorus_lines.update(idx)
    # hook words: content words that keep coming back in chorus lines
    freq: dict[str, int] = {}
    for i in chorus_lines:
        for w in set(norms[i].split()):
            if w not in STOP_WORDS and len(w) > 2:
                freq[w] = freq.get(w, 0) + 1
    hooks = {w for w, n in freq.items() if n >= 3}
    durations = [w["e"] - w["t"] for l in lines for w in l["words"]]
    median = statistics.median(durations) if durations else 0.3

    for i, line in enumerate(lines):
        words = line["words"]
        letters = "".join(ch for w in words for ch in w["w"] if ch.isalpha())
        line_is_caps = bool(letters) and letters.isupper()
        best = None
        for j, w in enumerate(words):
            core = bare(w["w"])
            is_stop = core in STOP_WORDS or not core
            emph = 0.15 if is_stop else 0.40 + 0.20 * min(len(core), 10) / 10.0
            if j == len(words) - 1 and not is_stop:
                emph += 0.20
            alpha = [ch for ch in w["w"] if ch.isalpha()]
            if len(alpha) >= 2 and all(ch.isupper() for ch in alpha) and not line_is_caps:
                emph += 0.25
                w["flags"].append("shout")
            elif w["w"].endswith("!") and not is_stop:
                emph += 0.10
            if core in hooks:
                emph += 0.15
                w["flags"].append("repeat")
            dur = w["e"] - w["t"]
            if (tier == "word" and dur >= max(0.8, 2.2 * median)) or _ELONGATED.search(core):
                w["flags"].append("sustain")
                emph += 0.10
            w["emph"] = round(min(1.0, emph), 3)
            if not is_stop and (best is None or w["emph"] >= words[best]["emph"]):
                best = j
        if best is not None and len(words) >= 3 and line["role"] == "lead":
            words[best]["flags"].append("payoff")
            words[best]["emph"] = round(min(1.0, words[best]["emph"] + 0.15), 3)
        if line["role"] == "bg":
            for w in words:
                w["emph"] = round(w["emph"] * 0.6, 3)


class ScoreCache:
    def __init__(self, cache_dir: Path) -> None:
        self.dir = cache_dir
        self.dir.mkdir(parents=True, exist_ok=True)

    def _path(self, track_key: str, source: str) -> Path:
        digest = hashlib.sha1(f"{SCORE_VERSION}|{track_key}|{source}".encode("utf-8")).hexdigest()
        return self.dir / f"{digest}.json"

    def get(self, track_key: str, source: str) -> dict[str, Any] | None:
        path = self._path(track_key, source)
        try:
            return json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            return None

    def put(self, track_key: str, source: str, score: dict[str, Any]) -> None:
        try:
            self._path(track_key, source).write_text(json.dumps(score, ensure_ascii=False), "utf-8")
        except OSError:
            pass
