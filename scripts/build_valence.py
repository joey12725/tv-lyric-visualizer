#!/usr/bin/env python3
"""Build portal/data/valence.tsv from VADER plus licence-clean valence norms.

    .venv/bin/python -I scripts/build_valence.py

VADER (MIT) is the base, already on the -1..1 scale used by portal/semantics.py
(raw mean / 4). AFINN-165, labMT 1.0, and the Glasgow Norms are mapped onto that
scale by a least-squares fit on the words they share with VADER. A word VADER
does not already call strong (|v| >= 0.4) is added or raised only when those
sources agree it is clearly emotional. Pleasant everyday words that happiness
norms score high (song, baby, home, play) stay out. Prints the fit and the
words that were added. Reads only the vendored files; no network.
"""
from __future__ import annotations

import ast
import csv
import math
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "portal" / "data"
SRC = DATA / "valence_sources"
OUT = DATA / "valence.tsv"

# A flag is |v| >= 0.4 (portal/semantics.py VALENCE_MIN). Happiness votes use a
# stricter positive cut because labMT and Glasgow sit high on ordinary pleasant
# words, and a looser negative cut because unhappiness is less inflated.
POS_VOTE = 0.58
NEG_VOTE = -0.42
POS_ONLY = 0.60       # both happiness norms, no AFINN, and a low labMT std
NEG_ONLY = -0.495
LAB_SD_VOTE = 1.80
LAB_SD_ONLY = 1.70
LAB_SD_POS_ONLY = 1.50
AFINN_SOLO = 4        # |AFINN| when neither happiness list contains the word
# Same everyday senses as semantics.py's skip of "miss", including the inflections
# VADER scores mildly and lyrics use non-emotionally.
NO_UPGRADE = frozenset({"missing", "missed", "misses"})


def assigned_frozenset(path: Path, name: str) -> frozenset[str]:
    """Evaluate one frozenset(...) assignment in our own source. No imports."""
    text = path.read_text("utf-8")
    tree = ast.parse(text)
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            continue
        segment = ast.get_source_segment(text, node.value)
        if segment is None:
            break
        return eval(segment, {"__builtins__": {}}, {"frozenset": frozenset})  # noqa: S307
    raise SystemExit(f"{name} not found in {path}")


def clip(v: float) -> float:
    return max(-1.0, min(1.0, v))


def pearson(xs: list[float], ys: list[float]) -> float:
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    return num / (dx * dy) if dx and dy else float("nan")


def ols(xs: list[float], ys: list[float]) -> tuple[float, float]:
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    varx = sum((x - mx) ** 2 for x in xs)
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / varx
    return my - b * mx, b


def load_vader() -> dict[str, float]:
    lex: dict[str, float] = {}
    for row in (DATA / "vader_lexicon.txt").read_text("utf-8").splitlines():
        parts = row.split("\t")
        if len(parts) >= 2 and parts[0].isalpha():
            lex[parts[0].lower()] = clip(float(parts[1]) / 4.0)
    return lex


def load_afinn() -> dict[str, int]:
    lex: dict[str, int] = {}
    for row in (SRC / "AFINN-en-165.txt").read_text("utf-8").splitlines():
        if not row.strip():
            continue
        word, score = row.split("\t")
        if word.isalpha():
            lex[word.lower()] = int(score)
    return lex


def load_labmt() -> tuple[dict[str, float], dict[str, float]]:
    lex: dict[str, float] = {}
    std: dict[str, float] = {}
    for row in (SRC / "labMT-1.0.txt").read_text("utf-8").splitlines():
        parts = row.split("\t")
        if len(parts) < 4 or not parts[0].isalpha():
            continue
        try:
            happiness, deviation = float(parts[2]), float(parts[3])
        except ValueError:
            continue
        word = parts[0].lower()
        lex[word] = happiness
        std[word] = deviation
    if not (lex.get("love", 0) > 8 and lex.get("death", 9) < 2):
        raise SystemExit("labMT file does not look like the happiness table")
    return lex, std


def load_glasgow() -> dict[str, float]:
    lex: dict[str, float] = {}
    with (SRC / "glasgow-norms.csv").open(encoding="utf-8-sig", newline="") as fh:
        rows = csv.reader(fh)
        next(rows, None)
        next(rows, None)
        for parts in rows:
            if len(parts) < 6:
                continue
            word = parts[0].strip().lower()
            if not word.isalpha() or word in lex:
                continue
            lex[word] = float(parts[5])
    if not (lex.get("love", 0) > 7 and lex.get("death", 9) < 3):
        raise SystemExit("Glasgow file does not look like the valence table")
    return lex


def fit_report(name: str, pairs: list[tuple[float, float]], neutral: float, away: float, strong_away: float) -> tuple[float, float]:
    xs = [p[0] for p in pairs]
    ys = [p[1] for p in pairs]
    a, b = ols(xs, ys)
    r = pearson(xs, ys)
    sign_n = sign_ok = strong_n = strong_ok = 0
    for x, y in pairs:
        if abs(y) >= 0.40 and abs(x - neutral) >= strong_away:
            strong_n += 1
            if (y > 0) == (x > neutral):
                strong_ok += 1
    for x, y in pairs:
        if abs(y) >= 0.10 and abs(x - neutral) >= away:
            sign_n += 1
            if (y > 0) == (x > neutral):
                sign_ok += 1
    print(
        f"fit {name}: overlap {len(pairs)} pearson {r:.3f} "
        f"v = {a:.4f} + {b:.4f}*raw "
        f"sign {sign_ok}/{sign_n} ({100 * sign_ok / sign_n:.1f}%) "
        f"strong-sign {strong_ok}/{strong_n} ({100 * strong_ok / strong_n:.1f}%)"
    )
    return a, b


def addition(
    word: str,
    afinn: dict[str, int],
    lab: dict[str, float],
    lab_sd: dict[str, float],
    gla: dict[str, float],
    coef: dict[str, tuple[float, float]],
) -> tuple[float, str] | None:
    """A strong valence for a word VADER does not already flag, or None."""
    if len(word) < 3 or word in NO_UPGRADE:
        return None

    def aff(score: int) -> float:
        a, b = coef["afinn"]
        return clip(a + b * score)

    def hap(which: str, raw: float) -> float:
        a, b = coef[which]
        return clip(a + b * raw)

    votes: list[tuple[str, float, bool]] = []
    score = afinn.get(word)
    if score:
        mapped = aff(score)
        strong = abs(mapped) >= 0.40
        if strong or abs(score) >= 2:
            votes.append(("afinn", mapped, strong))
    h = lab.get(word)
    if h is not None and lab_sd.get(word, 9) <= LAB_SD_VOTE:
        mapped = hap("labmt", h)
        if mapped >= POS_VOTE or mapped <= NEG_VOTE:
            votes.append(("labmt", mapped, True))
    g = gla.get(word)
    if g is not None:
        mapped = hap("glasgow", g)
        if mapped >= POS_VOTE or mapped <= NEG_VOTE:
            votes.append(("glasgow", mapped, True))
    if not votes:
        return None
    if len({1 if v > 0 else -1 for _, v, _ in votes}) != 1:
        return None

    strong_votes = [(n, v) for n, v, s in votes if s]
    support = [(n, v) for n, v, s in votes if not s]
    hap_known = word in lab or word in gla
    names = list(dict.fromkeys(n for n, _, _ in votes))

    # Without AFINN, two mild happiness votes are not enough: pleasant nouns sit
    # well above the neutral point of 5. Require the stricter cuts below.
    take: list[tuple[str, float]] | None = None
    if score and len(strong_votes) >= 2:
        take = strong_votes
    elif score and len(strong_votes) == 1 and support and strong_votes[0][0] != "afinn":
        take = strong_votes
    elif (
        score
        and len(strong_votes) == 1
        and strong_votes[0][0] == "afinn"
        and not hap_known
        and abs(score) >= AFINN_SOLO
    ):
        take = strong_votes
    elif not score and h is not None and g is not None:
        vh, vg = hap("labmt", h), hap("glasgow", g)
        sd = lab_sd.get(word, 9)
        if vh <= NEG_ONLY and vg <= NEG_ONLY and sd <= LAB_SD_ONLY:
            take = [("labmt", vh), ("glasgow", vg)]
            names = ["labmt", "glasgow"]
        elif vh >= POS_ONLY and vg >= POS_ONLY and sd <= LAB_SD_POS_ONLY:
            take = [("labmt", vh), ("glasgow", vg)]
            names = ["labmt", "glasgow"]
    if not take:
        return None
    value = min(take, key=lambda nv: abs(nv[1]))[1]
    if abs(value) < 0.40:
        return None
    return value, "+".join(names)


def main() -> None:
    skip = assigned_frozenset(ROOT / "portal" / "semantics.py", "_VALENCE_SKIP")
    stop = assigned_frozenset(ROOT / "portal" / "score.py", "STOP_WORDS")
    vader = load_vader()
    afinn = load_afinn()
    lab, lab_sd = load_labmt()
    gla = load_glasgow()

    coef: dict[str, tuple[float, float]] = {}
    coef["afinn"] = fit_report(
        "afinn",
        [(float(s), vader[w]) for w, s in afinn.items() if w in vader],
        0.0, 1.0, 2.0,
    )
    coef["labmt"] = fit_report(
        "labmt",
        [(h, vader[w]) for w, h in lab.items() if w in vader],
        5.0, 0.5, 1.0,
    )
    coef["glasgow"] = fit_report(
        "glasgow",
        [(g, vader[w]) for w, g in gla.items() if w in vader],
        5.0, 0.5, 1.0,
    )

    out: dict[str, tuple[float, str]] = {}
    for word, value in vader.items():
        if word in skip or not word.isalpha() or value == 0.0:
            continue
        out[word] = (value, "vader")

    added: list[tuple[str, float, str, float]] = []
    for word in set(afinn) | set(lab) | set(gla):
        if word in skip or word in stop or not word.isalpha():
            continue
        base, base_src = out.get(word, (0.0, ""))
        if abs(base) >= 0.40:
            continue
        got = addition(word, afinn, lab, lab_sd, gla, coef)
        if got is None:
            continue
        value, sources = got
        if base_src:
            sources = "vader+" + sources
        out[word] = (value, sources)
        added.append((word, value, sources, base))

    lines = [
        "# valence in [-1, 1]. 0 (neutral) omitted. One lowercase word per line.",
        "# Built by scripts/build_valence.py. A |valence| >= 0.4 is the pos/neg flag.",
        "# vader: C.J. Hutto and Eric Gilbert, VADER lexicon, MIT (portal/data/VADER_LICENSE.txt).",
        "#   Column two of vader_lexicon.txt divided by 4. Strong VADER entries are kept.",
        "# afinn: Finn Årup Nielsen, AFINN-en-165. Repository licence Apache-2.0",
        "#   (portal/data/valence_sources/AFINN-LICENSE.txt). The 2011 AFINN-111 readme",
        "#   stated ODbL 1.0; see portal/data/README.md. Mapped by the fit printed at build.",
        "# labmt: Dodds, Harris, Kloumann, Bliss, and Danforth 2011, PLoS ONE, CC BY.",
        "#   Data Set S1. portal/data/valence_sources/labMT-LICENSE.txt.",
        "# glasgow: Scott, Keitel, Becirspahic, Yao, and Sereno 2019, CC BY 4.0.",
        "#   portal/data/valence_sources/glasgow-LICENSE.txt.",
        "# Words are added only when those sources agree the word is clearly emotional.",
        "# Omitted on purpose (everyday senses): the _VALENCE_SKIP set in portal/semantics.py.",
        "# missing/missed/misses are not raised above VADER.",
    ]
    a, b = coef["afinn"]
    lines.append(f"# fit afinn: v = {a:.4f} + {b:.4f} * score, score in -5..5.")
    a, b = coef["labmt"]
    lines.append(f"# fit labmt: v = {a:.4f} + {b:.4f} * happiness, happiness in 1..9.")
    a, b = coef["glasgow"]
    lines.append(f"# fit glasgow: v = {a:.4f} + {b:.4f} * valence, valence in 1..9.")
    body = [f"{w}\t{v:.4f}\t{src}" for w, (v, src) in sorted(out.items())]
    text = "\n".join(lines + body) + "\n"
    tmp = OUT.with_suffix(".tsv.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, OUT)

    n_strong = sum(1 for v, _ in out.values() if abs(v) >= 0.40)
    print(f"wrote {OUT} words {len(out)} strong {n_strong} bytes {OUT.stat().st_size}")
    print(f"added_or_raised {len(added)}")
    for word, value, sources, base in sorted(added, key=lambda r: (r[1] > 0, r[0])):
        print(f"  {value:+.3f} {word} {sources} was {base:+.3f}")


if __name__ == "__main__":
    main()
