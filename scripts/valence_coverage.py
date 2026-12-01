#!/usr/bin/env python3
"""Coverage of lyric content words by VADER and by portal/data/valence.tsv.

    .venv/bin/python -I scripts/valence_coverage.py

Content word: the letters of a score word, lowercased, length >= 3, not in
portal/score.py STOP_WORDS. Prints counts and percentages only.

Captured songs: out/livecache/*/score.json, lines[].words[].w.
Song vocabulary: labMT 1.0 words that have a lyrics rank (the top 5,000 from
the 1960–2007 lyrics corpus used to build that list), same content filter.
VADER is column two divided by 4, and semantics.py's _VALENCE_SKIP words count
as 0, which is how portal/semantics.py uses the list. valence.tsv is used as
written (those skip words are absent).
"""
from __future__ import annotations

import ast
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "portal" / "data"


def assigned_frozenset(path: Path, name: str) -> frozenset[str]:
    text = path.read_text("utf-8")
    tree = ast.parse(text)
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            return eval(ast.get_source_segment(text, node.value), {"__builtins__": {}}, {"frozenset": frozenset})  # noqa: S307
    raise SystemExit(f"{name} not found in {path}")


def letters(raw: str) -> str:
    return "".join(ch for ch in raw.lower() if ch.isalpha())


def content(word: str, stop: frozenset[str]) -> bool:
    return word.isalpha() and len(word) >= 3 and word not in stop


def load_vader(skip: frozenset[str]) -> dict[str, float]:
    lex: dict[str, float] = {}
    for row in (DATA / "vader_lexicon.txt").read_text("utf-8").splitlines():
        parts = row.split("\t")
        if len(parts) >= 2 and parts[0].isalpha():
            word = parts[0].lower()
            if word in skip:
                continue
            lex[word] = max(-1.0, min(1.0, float(parts[1]) / 4.0))
    return lex


def load_valence() -> dict[str, float]:
    path = DATA / "valence.tsv"
    lex: dict[str, float] = {}
    for row in path.read_text("utf-8").splitlines():
        if not row or row.startswith("#"):
            continue
        word, value, _src = row.split("\t")
        lex[word] = float(value)
    return lex


def song_tokens(stop: frozenset[str]) -> Counter[str]:
    counts: Counter[str] = Counter()
    paths = sorted((ROOT / "out" / "livecache").glob("*/score.json"))
    if not paths:
        raise SystemExit("no out/livecache/*/score.json")
    for path in paths:
        data = json.loads(path.read_text("utf-8"))
        for line in data.get("lines", []):
            for word in line.get("words", []):
                token = letters(str(word.get("w", "")))
                if content(token, stop):
                    counts[token] += 1
    return counts


def lyrics_vocab(stop: frozenset[str]) -> Counter[str]:
    """labMT words with a lyrics rank, unweighted (each type once)."""
    counts: Counter[str] = Counter()
    path = DATA / "valence_sources" / "labMT-1.0.txt"
    for row in path.read_text("utf-8").splitlines():
        parts = row.split("\t")
        if len(parts) < 8 or not parts[0].isalpha() or parts[7] == "--":
            continue
        try:
            float(parts[2])
        except ValueError:
            continue
        word = parts[0].lower()
        if content(word, stop):
            counts[word] += 1
    return counts


def report(label: str, counts: Counter[str], lex: dict[str, float]) -> None:
    types = len(counts)
    tokens = sum(counts.values())
    strong_types = strong_tokens = nonzero_types = nonzero_tokens = 0
    for word, n in counts.items():
        value = lex.get(word, 0.0)
        if value != 0.0:
            nonzero_types += 1
            nonzero_tokens += n
        if abs(value) >= 0.40:
            strong_types += 1
            strong_tokens += n
    def pct(part: int, whole: int) -> str:
        return f"{100.0 * part / whole:.1f}%" if whole else "n/a"

    print(
        f"{label}: types {types} tokens {tokens} | "
        f"|v|>=0.4 types {strong_types} ({pct(strong_types, types)}) "
        f"tokens {strong_tokens} ({pct(strong_tokens, tokens)}) | "
        f"nonzero types {nonzero_types} ({pct(nonzero_types, types)}) "
        f"tokens {nonzero_tokens} ({pct(nonzero_tokens, tokens)})"
    )


def main() -> None:
    stop = assigned_frozenset(ROOT / "portal" / "score.py", "STOP_WORDS")
    skip = assigned_frozenset(ROOT / "portal" / "semantics.py", "_VALENCE_SKIP")
    vader = load_vader(skip)
    valence = load_valence()
    songs = song_tokens(stop)
    lyrics = lyrics_vocab(stop)
    print(f"vader entries used {len(vader)}  valence.tsv entries {len(valence)}")
    report("songs  vader", songs, vader)
    report("songs  valence.tsv", songs, valence)
    report("lyrics-rank vader", lyrics, vader)
    report("lyrics-rank valence.tsv", lyrics, valence)


if __name__ == "__main__":
    sys.exit(main())
