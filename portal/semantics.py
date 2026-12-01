"""Meaning-aware emphasis: which words of a lyric carry the song's meaning.

Three layers, each optional, each only adding flags to the words of a song score:

1. Title match (no data needed).  The title is normalised (case, punctuation, "&", numerals,
   bracketed subtitles and "feat." credits removed) and looked for in the lyric as single words
   and as runs.  A matched run is one unit: its words share a ``run`` number.
2. Lookup tables, no language model at run time.  ConceptNet Numberbatch vectors (int8),
   a filtered ConceptNet graph, a WordNet synonym table and a small alias file say which
   content words belong to the title.  A valence lexicon marks clearly positive and negative
   words.  Any missing file is skipped; with none of them this degrades to layer 1.
3. A provider hook, ``theme_words(title, artist, lyric)``, for an optional extra opinion.
   The default provider returns nothing and nothing here makes a network call.

Added to each word of the score (the rest of the schema is unchanged):

    flags   "title" | "theme" | "pos" | "neg" | "held"   (next to the older shout/repeat/...)
    sal     0..1 salience: how much this word deserves to be the one drawn differently
    val     -1..1 valence, only when the word has one
    run     number shared by the words of one matched title run (or one theme pair)

and to the score: ``sem`` = {"v", "model", "lexicon", "title", "provider", "counts", "ms"}.

Lyric text passes through here; nothing in this module logs or prints it.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import os
import re
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Protocol

SEM_VERSION = 2
ROOT = Path(__file__).resolve().parent.parent
MODEL_NAME = "numberbatch-en-19.08+conceptnet-5.7+wordnet"
MODEL_DIR = ROOT / "third_party" / "models" / "semantics"
LEXICON_PATH = Path(__file__).resolve().parent / "data" / "vader_lexicon.txt"
VALENCE_PATH = Path(__file__).resolve().parent / "data" / "valence.tsv"
ALIAS_PATH = Path(__file__).resolve().parent / "data" / "title_aliases.tsv"
THEME_CACHE_DIR = ROOT / "cache" / "themes"

SEM_FLAGS = ("title", "theme", "pos", "neg", "held")

# Decision thresholds.  Chosen on the tune split only; see scripts/calibrate_semantics.py.
# `spec` is cosine-to-title minus ``bg`` times cosine-to-a-generic-lyric centroid, so
# everyday words (love, night, heart) do not light up in every song.
PARAMS: dict[str, float] = {
    "bg": 0.30,
    "spec": 0.18,
    "spec_pair": 0.28,
    "cn": 0.68,
    "cn_soft": 0.42,
    "spec_soft": 0.10,
    "th_spec": 0.08,
    "th_weight": 0.32,
    "cn2_scale": 0.65,
    "generic_bump": 0.08,   # extra specificity everyday filler words must clear (tune split)
    "deg_heavy": 250,
    "deg_penalty": 0.40,
    "lyric_floor": 0.08,
}
# Title-seed expansion.  A neighbour of the title concept becomes another vector to
# compare against only when it is a synonym/similar-to, or a topical neighbour that is
# both specific (degree cap) and actually near the title in the vector space.
EXPAND_COS = 0.42          # a neighbour joins the title only when its vector agrees with the title
EXPAND_DEG = 180
HUB_DEG = 120          # a bare title word above this degree is not used as a vector on its own
QUALIFY = 0.60         # seeds at least this heavy are compared and walked
VALENCE_MIN = 0.40     # |valence| at which a word is flagged pos / neg

# How much a direct edge is worth, before the edge weight and the seed weight.
REL_THEME = {
    "synonym": 1.00, "similar": 0.95, "related": 0.72, "hyponym": 0.64,
    "usedfor": 0.58, "partof": 0.50, "hasa": 0.42, "madeof": 0.40,
    "receives": 0.48, "desires": 0.28, "subevent": 0.28, "context": 0.74,
    "formof": 0.0, "derived": 0.36,
}
_EXPAND_GRAPH = frozenset({"related", "hyponym", "usedfor", "partof", "derived"})
_ALWAYS_EXPAND = frozenset({"synonym", "similar"})
# Content words that are too broad to stand for a multi-word title on their own.
# "born" in "born to run" is the birth sense; the phrase, when the tables have it, is the anchor.
_BROAD = frozenset("""
born run take get make go come give one like good bad big little fast slow hard
long high low new old real time night love baby heart girl boy man guy life world
feel stay hold home yeah want need know look
""".split())
_NUMBER_WORDS = frozenset(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
    "fifteen sixteen seventeen eighteen nineteen twenty thirty forty fifty sixty seventy "
    "eighty ninety hundred thousand million".split())

_STOP: frozenset[str] | None = None


def _stop() -> frozenset[str]:
    global _STOP
    if _STOP is None:
        from .score import STOP_WORDS
        _STOP = frozenset(STOP_WORDS)
    return _STOP


# ============================================================================ normalisation
_ONES = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
         "fifteen sixteen seventeen eighteen nineteen").split()
_TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()
_BRACKETED = re.compile(r"\([^)]*\)|\[[^\]]*\]|\{[^}]*\}|（[^）]*）")
_FEAT = re.compile(r"\b(?:feat|ft|featuring)\b\.?.*$", re.I)
_VERSION_TAIL = re.compile(
    r"\s+[-–—:/]\s+(?:(?:\d{4}\s+)?(?:re-?master(?:ed)?|live|acoustic|demo|mono|stereo|single|album|radio|"
    r"extended|original|bonus|deluxe|instrumental|explicit|clean|edit|mix|remix|version|from|feat|ft)\b.*"
    r"|\d{4}\b.*)$", re.I)
_PART_TAIL = re.compile(r"[\s,:-]+(?:part|pt)\.?\s*(?:\d+|[ivx]+)\s*$", re.I)
_ING = re.compile(r"(\w{2,}in)['’](?!\w)")
_NOT_WORD = re.compile(r"[^\w]+", re.U)


def number_words(n: int) -> list[str]:
    """0..999 as words; larger numbers (years, phone numbers) stay digits."""
    if n < 0 or n > 999:
        return [str(n)]
    if n < 20:
        return [_ONES[n]]
    if n < 100:
        return [_TENS[n // 10]] + ([_ONES[n % 10]] if n % 10 else [])
    rest = number_words(n % 100) if n % 100 else []
    return [_ONES[n // 100], "hundred"] + rest


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in text if not unicodedata.combining(ch)).lower()


def norm_tokens(text: str) -> list[str]:
    """Comparable tokens of a word or phrase: case and accents folded, "&" spelled out, a dropped
    g restored (runnin' -> running), apostrophes removed, numerals as words."""
    s = _fold(str(text)).replace("&", " and ")
    s = _ING.sub(r"\1g", s)
    s = s.replace("'", "").replace("’", "").replace("`", "")
    out: list[str] = []
    for tok in _NOT_WORD.split(s):
        tok = tok.strip("_")
        if not tok:
            continue
        if tok.isdigit() and tok.isascii():
            out.extend(number_words(int(tok)))
        else:
            out.append(tok)
    return out


def title_tokens(title: str | None) -> list[str]:
    """The sung part of a title: without bracketed subtitles, "feat." credits, version tails
    ("- Remastered 2011") and "Part 4"; each removal is undone if it would leave nothing."""
    s = str(title or "").strip()
    if not s:
        return []
    for strip in (lambda x: _BRACKETED.sub(" ", x), lambda x: _FEAT.sub("", x),
                  lambda x: _VERSION_TAIL.sub("", x), lambda x: _PART_TAIL.sub("", x)):
        cut = strip(s).strip()
        if norm_tokens(cut):
            s = cut
    return norm_tokens(s)


def _same(a: str, b: str) -> bool:
    if a == b:
        return True
    if len(a) >= 4 and len(b) >= 4:          # a plural or a possessive of the same word
        return a + "s" == b or b + "s" == a
    return False


def _rhymes(a: str, b: str) -> bool:
    """Same length and one letter apart: a rhyme or a near-spelling, which small word vectors
    score as related although the meaning is not."""
    return len(a) == len(b) and len(a) >= 3 and sum(x != y for x, y in zip(a, b)) == 1


def match_title(title: list[str], line: list[str]) -> list[tuple[int, int, float]]:
    """Where the title is sung in a line of tokens: [(start, end, strength)], end exclusive.

    The whole title is strength 1.  A part of it counts only when it holds a content word: one
    content word of three letters or more, or a run of two or more title words in title order.
    A title made only of function words therefore matches as a whole or not at all."""
    stop = _stop()
    n, m = len(title), len(line)
    if not n or not m:
        return []
    content = [tok not in stop and len(tok) >= 3 for tok in title]
    n_content = sum(content)
    out: list[tuple[int, int, float]] = []
    i = 0
    while i < m:
        best_k, best_j = 0, 0
        for j in range(n):
            if not _same(line[i], title[j]):
                continue
            k = 1
            while i + k < m and j + k < n and _same(line[i + k], title[j + k]):
                k += 1
            if k > best_k:
                best_k, best_j = k, j
        k, j = best_k, best_j
        if k == n:
            out.append((i, i + k, 1.0))
            i += k
            continue
        # a partial run: function words at its ends are dropped, and what is left must hold a
        # content word
        while k and not content[j + k - 1]:
            k -= 1
        skip = 0
        while skip < k and not content[j + skip]:
            skip += 1
        if k - skip >= 1:
            got = sum(content[j + skip:j + k])
            out.append((i + skip, i + k, round(0.75 + 0.2 * got / max(n_content, 1), 3)))
            i += max(k, 1)
            continue
        i += 1
    return out


# ============================================================================ theme tables
_load_lock = threading.Lock()
_vectors_lock = _load_lock          # lexicon loader shares the load lock


def store_dir() -> Path:
    want = os.environ.get("VIZ_SEM_MODEL", "")
    if want and want.lower() not in ("off", "0", "none"):
        return Path(want)
    return MODEL_DIR


def data_ready() -> bool:
    """True when the built tables are on disk and have not been switched off."""
    if os.environ.get("VIZ_SEM_MODEL", "").lower() in ("off", "0", "none"):
        return False
    return (store_dir() / "meta.json").is_file() and (store_dir() / "vocab.txt").is_file()


class Store:
    """Memory-mapped Numberbatch rows plus the ConceptNet and WordNet tables.

    The vocabulary is a sorted tuple and looked up by binary search, so loading does not
    build a hash of half a million strings.  The vector matrix stays on disk; a song only
    pages in the rows it touches.  The graph is small enough to hold in memory.
    """

    def __init__(self, directory: Path) -> None:
        import numpy as np
        meta = json.loads((directory / "meta.json").read_text("utf-8"))
        if int(meta.get("v", 0)) != 1 or meta.get("quant") != "int8-rownorm":
            raise ValueError("semantics tables are a different build")
        self.model = str(meta.get("model") or MODEL_NAME)
        self.dim = int(meta["dim"])
        self.rels: list[str] = list(meta["rels"])
        self.rel_of = {name: i for i, name in enumerate(self.rels)}
        self.theme = [float(REL_THEME.get(name, 0.0)) for name in self.rels]
        terms = (directory / "vocab.txt").read_text("utf-8").splitlines()
        if terms and terms[-1] == "":
            terms.pop()
        self.terms: tuple[str, ...] = tuple(terms)
        self.n = len(self.terms)
        self.vec = np.load(directory / "vec.i8.npy", mmap_mode="r")
        self.norm = np.load(directory / "norm.f16.npy", mmap_mode="r")
        self.degree = np.load(directory / "degree.u16.npy")
        self.indptr = np.load(directory / "graph.indptr.i32.npy")
        self.idx = np.load(directory / "graph.idx.i32.npy")
        self.rel = np.load(directory / "graph.rel.u8.npy")
        self.gw = np.load(directory / "graph.w.f16.npy")
        self.t_indptr = np.load(directory / "thes.indptr.i32.npy")
        self.t_idx = np.load(directory / "thes.idx.i32.npy")
        self.lemma: dict[str, str] = {}
        lemma_path = directory / "lemma.tsv"
        if lemma_path.is_file():
            for line in lemma_path.read_text("utf-8").splitlines():
                if not line or line.startswith("#"):
                    continue
                a, _, b = line.partition("\t")
                if a and b:
                    self.lemma[a] = b
        self.xref: dict[tuple[str, str], tuple[str, ...]] = {}
        xref_path = directory / "xref.tsv"
        if xref_path.is_file():
            acc: dict[tuple[str, str], list[str]] = {}
            for line in xref_path.read_text("utf-8").splitlines():
                if not line or line.startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) < 3:
                    continue
                acc.setdefault((parts[0], parts[1]), []).append(parts[2])
            self.xref = {k: tuple(v) for k, v in acc.items()}
        self.sources = {
            "vectors": True,
            "graph": int(self.indptr[-1]) > 0,
            "thesaurus": int(self.t_indptr[-1]) > 0,
            "xref": bool(self.xref),
        }
        self._centroid: Any = None
        self.np = np

    def index(self, key: str) -> int | None:
        i = bisect.bisect_left(self.terms, key)
        if i < self.n and self.terms[i] == key:
            return i
        return None

    def rows(self, ids):
        """Unit vectors (float32) for integer ids.  Cosine of the int8 rows, scales cancel."""
        np = self.np
        ids = np.asarray(ids, dtype=np.int64)
        v = np.asarray(self.vec[ids], dtype=np.float32)
        n = np.asarray(self.norm[ids], dtype=np.float32)
        n[n < 1e-6] = 1.0
        v /= n[:, None]
        return v

    def centroid(self):
        if self._centroid is not None:
            return self._centroid
        ids = [i for w in CENTROID_WORDS if (i := self.index(w)) is not None]
        np = self.np
        if len(ids) < 8:
            self._centroid = np.zeros(self.dim, np.float32)
            return self._centroid
        m = self.rows(ids).mean(axis=0)
        nrm = float(np.linalg.norm(m))
        self._centroid = m / nrm if nrm > 1e-6 else m
        return self._centroid

    def edges(self, i: int):
        a = int(self.indptr[i])
        b = int(self.indptr[i + 1])
        return self.idx[a:b], self.rel[a:b], self.gw[a:b]

    def synonyms(self, i: int):
        a = int(self.t_indptr[i])
        b = int(self.t_indptr[i + 1])
        return self.t_idx[a:b]


_store: Store | None = None
_store_tried = False


def get_store() -> Store | None:
    """The shared tables, or None when they are missing or VIZ_SEM_MODEL=off."""
    global _store, _store_tried
    if _store_tried:
        return _store
    with _load_lock:
        if not _store_tried:
            try:
                if data_ready():
                    _store = Store(store_dir())
                    _store.centroid()
            except Exception:
                _store = None
            _store_tried = True
    return _store


def warm() -> None:
    """Load the tables and the lexicon on a background thread."""
    def run() -> None:
        get_store()
        get_lexicon()
    threading.Thread(target=run, name="semantics-warm", daemon=True).start()


# Ordinary lyric words.  Their mean vector is the "this could be any song" direction:
# a theme word has to beat it, which is what keeps love / night / heart dark in a song
# that is not about them.  COMMON is the same idea for the graph: a context edge onto
# "queen" or "good" is not evidence.
BACKGROUND = tuple("""
time way day night thing things man girl boy people world life hand hands eyes face head mind
back home door room street town road car phone name word words game side place line year years
morning money friend friends mother father kid kids story song music radio feet floor wall table
want need know think say said tell told make made take took give gave come came going gone keep
kept look looked feel felt see saw hear heard walk run turn stay wait leave left call called
talk play move stand stop start try tried find found bring show hold put work live
good bad new old little big long high low last first next real right wrong true same hard easy
young ready alone again away around always never ever maybe really still enough together tonight
""".split())
CENTROID_WORDS = BACKGROUND + ("love", "baby", "heart", "feel", "feeling")
COMMON = frozenset(CENTROID_WORDS) | frozenset(
    "yeah oh la na gonna wanna queen king girl boy man men woman women person top bottom "
    "play room thing things stuff people person day days night nights time times".split())


def concept_key(text: str) -> str:
    """ConceptNet-style key: accents folded, '&' dropped, apostrophes removed, gaps as '_'."""
    s = _fold(str(text)).replace("&", " ")
    s = s.replace("'", "").replace("’", "").replace("`", "")
    s = re.sub(r"[^\w]+", "_", s, flags=re.UNICODE).strip("_")
    return s


def _lang_code(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    s = value.strip().lower()
    if s in ("de", "ger", "deu", "german", "deutsch"):
        return "de"
    if s in ("ko", "kor", "korean"):
        return "ko"
    if s in ("en", "eng", "english"):
        return "en"
    return s if len(s) == 2 else None


_aliases: dict[str, tuple[str, ...]] | None = None


def get_aliases() -> dict[str, tuple[str, ...]]:
    """Hand-curated title expansions.  ``title_key -> extra concept keys``."""
    global _aliases
    if _aliases is not None:
        return _aliases
    out: dict[str, tuple[str, ...]] = {}
    try:
        for line in ALIAS_PATH.read_text("utf-8").splitlines():
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) < 2 or not parts[0].strip():
                continue
            out[parts[0].strip()] = tuple(parts[1].split())
    except OSError:
        out = {}
    _aliases = out
    return out


def title_keys(title: str | None) -> list[tuple[str, str]]:
    """Concept keys to try for a title, each tagged phrase / word / alias.

    The whole sung title is tried ConceptNet-style (``S&M`` -> ``s_m``) and, when it
    contains '&', with "and" spelled out.  Content words, their adjacent pairs and the
    run of content words are tried too, then anything the alias table adds.
    """
    stop = _stop()
    sung = str(title or "").strip()
    if not sung:
        return []
    for strip in (lambda x: _BRACKETED.sub(" ", x), lambda x: _FEAT.sub("", x),
                  lambda x: _VERSION_TAIL.sub("", x), lambda x: _PART_TAIL.sub("", x)):
        cut = strip(sung).strip()
        if norm_tokens(cut):
            sung = cut
    out: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(key: str, kind: str) -> None:
        key = key.strip("_")
        if not key or len(key) > 48 or key.count("_") > 5 or key in seen:
            return
        seen.add(key)
        out.append((key, kind))

    add(concept_key(sung), "phrase")
    if "&" in _fold(sung):
        add(concept_key(_fold(sung).replace("&", " and ")), "phrase")
    toks = title_tokens(sung)
    content = [t for t in toks if t not in stop and len(t) >= 3 and t.isalpha()]
    for t in content:
        add(t, "word")
    def _numeric(key: str) -> bool:
        parts = [p for p in key.split("_") if p]
        return bool(parts) and all(p in _NUMBER_WORDS or p.isdigit() for p in parts)

    for a, b in zip(content, content[1:]):
        if not (a in _NUMBER_WORDS and b in _NUMBER_WORDS):
            add(f"{a}_{b}", "phrase")
    if len(content) >= 3 and not all(t in _NUMBER_WORDS for t in content):
        add("_".join(content), "phrase")
        for a, b, c in zip(content, content[1:], content[2:]):
            if not _numeric(f"{a}_{b}_{c}"):
                add(f"{a}_{b}_{c}", "phrase")
    if len(toks) >= 2:
        add("_".join(toks), "phrase")
    aliases = get_aliases()
    for key, _kind in list(out):
        for term in aliases.get(key, ()):
            add(concept_key(term), "alias")
    return out


def _foreign_stems(key: str) -> list[str]:
    """A few plural/case endings, longest first, so a translation of the lemma can be found."""
    stems = []
    for suf in ("es", "en", "er", "s", "n", "e"):
        if key.endswith(suf) and len(key) - len(suf) >= 4:
            stems.append(key[:-len(suf)])
    return stems


def _edit_distance(a: str, b: str) -> int:
    if abs(len(a) - len(b)) > 2:
        return 3
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _near_miss(word: str, title_words: list[str]) -> bool:
    """Shares a spelling with a title word and not just a plural.  Trailer/thriller, joel/jolene."""
    for t in title_words:
        if word == t or abs(len(word) - len(t)) > 3:
            continue
        if word + "s" == t or t + "s" == word or word + "es" == t or t + "es" == word:
            continue
        if _edit_distance(word, t) <= 2:
            return True
        if len(t) >= 4 and (word.startswith(t) or word.endswith(t) or t.startswith(word) or t.endswith(word)):
            if 0 < abs(len(word) - len(t)) <= 3:
                return True
    return False


def _morph(token: str, index) -> str:
    """WordNet-style inflection guess.  ``index(candidate)`` is true when it is in the vocab."""
    if len(token) < 5:
        return ""
    rules = (
        ("sses", "ss"), ("ies", "y"), ("ses", "s"), ("xes", "x"), ("zes", "z"),
        ("ches", "ch"), ("shes", "sh"), ("ves", "f"), ("ing", ""), ("ing", "e"),
        ("ed", ""), ("ed", "e"), ("es", ""), ("es", "e"), ("s", ""),
        ("est", ""), ("est", "e"), ("er", ""), ("er", "e"),
    )
    for suf, rep in rules:
        if not token.endswith(suf) or len(token) <= len(suf) + 2:
            continue
        cand = token[:-len(suf)] + rep
        if len(cand) >= 3 and index(cand):
            return cand
        if len(cand) >= 4 and cand[-1] == cand[-2] and cand[-1] not in "aeiouy":
            short = cand[:-1]
            if index(short):
                return short
    return ""


def _forms(store: Store, token: str, lang: str | None) -> list[int]:
    """Vocab ids for a token: the surface, its lemma, and a translation when it needs one."""
    ids: list[int] = []
    seen: set[int] = set()

    def add(key: str) -> None:
        i = store.index(key)
        if i is None or i in seen:
            return
        seen.add(i)
        ids.append(i)

    phrase = " " in token or "_" in token
    surface = token.replace(" ", "_")
    add(surface)
    if not phrase:
        lem = store.lemma.get(token)
        if lem:
            add(lem)
        if len(token) > 4 and token.endswith("s") and not token.endswith("ss"):
            add(token[:-1])
        if not ids:
            stem = _morph(token, store.index)
            if stem:
                add(stem)
    fk = concept_key(token)
    if lang in ("de", "ko"):
        # A German or Korean word that is also an English word ("mutter", "art") must
        # use the translation when ConceptNet has one, not the English homograph.
        trans: list[int] = []
        seen_t: set[int] = set()
        for en in store.xref.get((lang, fk), ()):
            i = store.index(en)
            if i is None or i in seen_t:
                continue
            seen_t.add(i)
            trans.append(i)
        if trans:
            return trans
        # Luftballons -> Luftballon, the form ConceptNet actually stores.
        for stem in _foreign_stems(fk):
            stemmed: list[int] = []
            seen_s: set[int] = set()
            for en in store.xref.get((lang, stem), ()):
                i = store.index(en)
                if i is None or i in seen_s:
                    continue
                seen_s.add(i)
                stemmed.append(i)
            if stemmed:
                return stemmed
        return ids
    if not ids:
        for lg in ("de", "ko"):
            for en in store.xref.get((lg, fk), ()):
                add(en)
            if ids:
                break
    return ids


def _empty_hit() -> dict[str, Any]:
    return {"nb": 0.0, "bg": 0.0, "cn": 0.0, "cn2": 0.0, "th": 0, "deg": 0,
            "spec": 0.0, "theme": False, "strength": 0.0}


def decide(nb: float, bg: float, cn: float, cn2: float, th: int, deg: int,
           lyric: float, rhyme: bool, generic: bool, p: dict[str, float] | None = None
           ) -> tuple[bool, float, float]:
    """Whether one word is on-theme.  Returns (flag, strength 0.56..0.84, specificity)."""
    p = PARAMS if p is None else p
    spec = nb - p["bg"] * (bg if bg > 0 else 0.0)
    graph = max(cn, p["cn2_scale"] * cn2)
    if deg > p["deg_heavy"]:
        graph *= p["deg_penalty"]
    ly = lyric if max(spec, graph) >= p["lyric_floor"] else 0.0
    fused = max(spec, graph, p["th_weight"] if th else 0.0) + ly
    need = p["spec"] + (p["generic_bump"] if generic else 0.0)
    ok = (spec >= need or graph >= p["cn"] or (th and spec >= p["th_spec"])
          or (graph >= p["cn_soft"] and spec >= p["spec_soft"]))
    # A near-spelling of the title is not a theme, even if a thesaurus links the two strings.
    if rhyme and graph < p["cn"]:
        ok = False
    # A Numberbatch row with no ConceptNet edges is usually a stray token.  It can still
    # win on a strong cosine, but a weak one (the German function words near "Amerika") cannot.
    if ok and deg == 0 and th == 0 and graph < p["cn_soft"] and nb < 0.45:
        ok = False
    strength = min(0.84, 0.56 + 0.22 * max(0.0, fused))
    return ok, round(strength, 3), spec


def _seed_weights(store: Store, title: str, lang: str | None) -> list[tuple[int, float, bool]]:
    """(vocab id, weight, from_the_title_itself) after one hop of expansion."""
    weights: dict[int, float] = {}
    original: set[int] = set()
    for key, kind in title_keys(title):
        ids = _forms(store, key, lang)
        if not ids:
            # "T.N.T." folds to t_n_t; the vector, when there is one, is usually tnt.
            parts = key.split("_")
            if 2 <= len(parts) <= 6 and all(len(p) == 1 and p.isalpha() for p in parts):
                ids = _forms(store, "".join(parts), lang)
        if not ids:
            continue
        i = ids[0]
        if kind == "phrase":
            w = 1.0
        elif kind == "alias":
            w = 0.95
        elif key in _BROAD or key in _NUMBER_WORDS:
            # present, but not an anchor: "born" must not mean birth for every title
            w = 0.25
        else:
            w = 0.85
        if w > weights.get(i, 0.0):
            weights[i] = w
            # remember degree for the expansion cut below
        if kind != "alias":
            original.add(i)
    if not any(w >= QUALIFY for w in weights.values()) and weights:
        # Last resort for a one-word title the tables barely know.  Not for "born" or "take".
        best = min(weights, key=lambda i: int(store.degree[i]))
        term = store.terms[best]
        if term not in _BROAD and term not in _NUMBER_WORDS and int(store.degree[best]) <= HUB_DEG:
            weights[best] = max(weights[best], QUALIFY)
            original.add(best)

    # A phrase row that is almost unused and points away from its own words is not the title.
    # numberbatch's fast_car is one of those: degree 1, and not near "car". Drop it before
    # it can demote the content word that actually carries the title.
    phrase_ids = [i for i, w in weights.items() if w >= 0.99]
    content_ids = [i for i in original if i not in phrase_ids and weights.get(i, 0) >= 0.25]
    for pid in list(phrase_ids):
        if int(store.degree[pid]) > 2 or not content_ids:
            continue
        if float((store.rows(content_ids) @ store.rows([pid]).T).max()) < 0.20:
            weights[pid] = 0.0
            phrase_ids.remove(pid)
    # "guy" in "bad guy" points elsewhere (chap, cove, bloke). A content word stays a seed
    # only when it agrees with a real phrase vector.
    if phrase_ids:
        P = store.rows(phrase_ids)
        for i in list(original):
            if i in phrase_ids or weights.get(i, 0.0) < QUALIFY:
                continue
            if float((store.rows([i]) @ P.T).max()) < 0.45:
                weights[i] = 0.25
    bases = [(i, w) for i, w in weights.items() if i in original and w >= QUALIFY]
    anchors = phrase_ids or [i for i, _w in bases]
    if not anchors or not bases:
        return [(i, w, i in original) for i, w in weights.items()]

    # One hop, then keep the neighbours whose vectors actually agree with the title.
    # Near-duplicates (cosine above 0.93) are the title again and only waste the cap.
    cands: list[int] = []
    cand_rel: dict[int, str] = {}
    allowed = _ALWAYS_EXPAND | _EXPAND_GRAPH | {"formof"}
    for sid, _sw in bases:
        if int(store.degree[sid]) > HUB_DEG and sid not in phrase_ids:
            continue
        idx, rel, _gw = store.edges(sid)
        sterm = store.terms[sid]
        for k in range(len(idx)):
            dst = int(idx[k])
            if dst == sid:
                continue
            name = store.rels[int(rel[k])] if int(rel[k]) < len(store.rels) else ""
            if name not in allowed:
                continue
            deg = int(store.degree[dst])
            if deg > (400 if name in _ALWAYS_EXPAND else EXPAND_DEG):
                continue
            term = store.terms[dst]
            if term in COMMON and name not in _ALWAYS_EXPAND:
                continue
            if name == "formof":
                short, long = (sterm, term) if len(sterm) <= len(term) else (term, sterm)
                if not (long.startswith(short) and 0 < len(long) - len(short) <= 4):
                    continue
            cands.append(dst)
            if dst not in cand_rel or name in _ALWAYS_EXPAND:
                cand_rel[dst] = name
    if cands:
        import numpy as np
        uniq = list(dict.fromkeys(cands))
        sims = store.rows(uniq) @ store.rows(anchors).T
        best = sims.max(axis=1)
        order = np.argsort(-best)
        kept = 0
        for j in order:
            cos = float(best[int(j)])
            if cos < EXPAND_COS:
                break
            if cos > 0.93:
                continue
            dst = uniq[int(j)]
            w = 0.95 if cand_rel.get(dst) in _ALWAYS_EXPAND else 0.90
            if w > weights.get(dst, 0.0):
                weights[dst] = w
            kept += 1
            if kept >= 8:
                break
    return [(i, w, i in original) for i, w in weights.items()]


def explain_title(title: str, lang: str | None = None) -> list[tuple[str, float]]:
    """(term, weight) of the concepts a title expands to.  For calibration, not lyrics."""
    store = get_store()
    if store is None:
        return []
    rows = _seed_weights(store, title, _lang_code(lang) if lang else None)
    rows.sort(key=lambda t: -t[1])
    return [(store.terms[i], round(w, 3)) for i, w, _o in rows if w >= QUALIFY]


def score_words(title: str, words: list[str], *, lang: str | None = None,
                boost: dict[str, float] | None = None,
                params: dict[str, float] | None = None) -> dict[str, dict[str, Any]]:
    """Score each word (a token, or ``two tokens``) the way ``annotate`` does.

    Keys of the result are the strings passed in.  With the tables missing, every word
    comes back not-theme.  ``lang`` is ``en``, ``de``, ``ko`` or None.
    """
    store = get_store()
    out = {w: _empty_hit() for w in words}
    if store is None or not title or not words:
        return out
    lang_c = _lang_code(lang) if lang else None
    stop = _stop()
    p = PARAMS if params is None else params
    seeds = [(i, w) for i, w, _o in _seed_weights(store, title, lang_c) if w >= QUALIFY]
    if not seeds:
        return out
    seed_ids = [i for i, _w in seeds]
    S = store.rows(seed_ids)
    cent = store.centroid()
    title_toks = [t for t in title_tokens(title) if t not in stop and len(t) >= 3]

    # graph evidence, walked once from the seeds
    cn: dict[int, float] = {}
    cn2_mids: list[tuple[int, float]] = []
    for sid, sw in seeds:
        idx, rel, gw = store.edges(sid)
        for k in range(len(idx)):
            dst = int(idx[k])
            r = int(rel[k])
            tw = store.theme[r] if r < len(store.theme) else 0.0
            if tw <= 0.0:
                continue
            term = store.terms[dst]
            if term in stop or term in COMMON:
                continue
            name = store.rels[r] if r < len(store.rels) else ""
            deg = int(store.degree[dst])
            if name == "context" and deg > 30:
                continue
            score = tw * min(float(gw[k]), 1.0) * sw
            if score > cn.get(dst, 0.0):
                cn[dst] = score
            if (name in ("synonym", "similar", "related", "context") and deg <= 40
                    and term not in COMMON and score >= 0.45):
                cn2_mids.append((dst, score))
    cn2: dict[int, float] = {}
    cn2_mids.sort(key=lambda t: -t[1])
    for mid, mw in cn2_mids[:8]:
        idx, rel, gw = store.edges(mid)
        for k in range(min(len(idx), 24)):
            dst = int(idx[k])
            r = int(rel[k])
            tw = store.theme[r] if r < len(store.theme) else 0.0
            if tw <= 0.0:
                continue
            term = store.terms[dst]
            if term in stop or term in COMMON:
                continue
            score = 0.55 * mw * tw * min(float(gw[k]), 1.0)
            if score > cn2.get(dst, 0.0):
                cn2[dst] = score

    # thesaurus neighbourhood of the strong seeds
    near: set[int] = set(seed_ids)
    for sid in seed_ids:
        for j in store.synonyms(sid):
            near.add(int(j))

    # one matmul for every form of every word
    parsed: list[tuple[str, str, list[int]]] = []
    flat: list[int] = []
    for word in dict.fromkeys(words):
        toks = norm_tokens(word)
        if len(toks) == 1:
            tok = toks[0]
        elif len(toks) == 2:
            tok = toks[0] + " " + toks[1]
        else:
            continue
        if " " not in tok and (tok in stop or len(tok) < 3 or not tok.isalpha()):
            continue
        if " " in tok:
            a, b = tok.split(" ")
            if a in stop or b in stop or len(a) < 3 or len(b) < 3:
                continue
        ids = _forms(store, tok, lang_c)
        parsed.append((word, tok, ids))
        flat.extend(ids)
    if flat:
        uniq = list(dict.fromkeys(flat))
        M = store.rows(uniq)
        nb_m = M @ S.T
        bg_m = M @ cent
        at = {i: k for k, i in enumerate(uniq)}
    else:
        nb_m = bg_m = None
        at = {}

    boost = boost or {}
    for word, tok, ids in parsed:
        if ids and nb_m is not None:
            nb = max(float(nb_m[at[i]].max()) for i in ids)
            bg = max(float(bg_m[at[i]]) for i in ids)
            c1 = max((cn.get(i, 0.0) for i in ids), default=0.0)
            c2 = max((cn2.get(i, 0.0) for i in ids), default=0.0)
            th = 1 if any(i in near for i in ids) else 0
            deg = int(store.degree[ids[0]])
        else:
            nb = bg = c1 = c2 = 0.0
            th = 0
            deg = 0
        rhyme = " " not in tok and (any(_rhymes(tok, t) for t in title_toks) or _near_miss(tok, title_toks))
        # The English concept counts too: a German filler translated to "girl" is still filler.
        generic = tok in COMMON or any(store.terms[i] in COMMON for i in ids)
        ly = float(boost.get(tok, 0.0))
        use = dict(p)
        if " " in tok:
            use["spec"] = p["spec_pair"]
        ok, strength, spec = decide(nb, bg, c1, c2, th, deg, ly, rhyme, generic, use)
        # a thesaurus hit on the seed itself (the title word) is not extra evidence
        if th and ids and all(i in seed_ids for i in ids) and c1 < 0.5 and nb < 0.5:
            th = 0
            ok, strength, spec = decide(nb, bg, c1, c2, th, deg, ly, rhyme, generic, use)
        out[word] = {"nb": round(nb, 4), "bg": round(bg, 4), "cn": round(c1, 4),
                     "cn2": round(c2, 4), "th": th, "deg": deg, "spec": round(spec, 4),
                     "theme": bool(ok), "strength": strength if ok else 0.0}
    return out


# ============================================================================ valence
_lexicon: dict[str, float] | None = None
_lexicon_tried = False


_lexicon_name: str | None = None


def get_lexicon() -> dict[str, float] | None:
    """Word valence in [-1, 1].  ``valence.tsv`` wins per word when it is present;
    VADER fills the gaps.  None when neither file loads."""
    global _lexicon, _lexicon_tried, _lexicon_name
    if _lexicon_tried:
        return _lexicon
    with _vectors_lock:
        if not _lexicon_tried:
            lex: dict[str, float] = {}
            used = []
            if VALENCE_PATH.is_file():
                try:
                    for row in VALENCE_PATH.read_text("utf-8").splitlines():
                        if not row or row.startswith("#"):
                            continue
                        parts = row.split("\t")
                        if len(parts) < 2:
                            continue
                        try:
                            lex[parts[0].lower()] = max(-1.0, min(1.0, float(parts[1])))
                        except ValueError:
                            continue
                    if lex:
                        used.append("valence.tsv")
                except OSError:
                    pass
            try:
                before = len(lex)
                for row in LEXICON_PATH.read_text("utf-8").splitlines():
                    parts = row.split("\t")
                    if len(parts) >= 2 and parts[0].isalpha() and parts[0].lower() not in lex:
                        lex[parts[0].lower()] = max(-1.0, min(1.0, float(parts[1]) / 4.0))
                if len(lex) > before:
                    used.append("vader")
            except (OSError, ValueError):
                pass
            _lexicon = lex or None
            _lexicon_name = "+".join(used) or None
            _lexicon_tried = True
    return _lexicon


_NEGATORS = frozenset("not no never none nothing nobody neither nor without cannot cant dont doesnt didnt "
                      "wont wouldnt couldnt shouldnt isnt arent wasnt werent aint hardly barely".split())
# words whose VADER value reflects an everyday sense that lyrics rarely mean
_VALENCE_SKIP = frozenset("like please well yeah yes okay ok pretty kind sure want play playing cool "
                          "no stop leave miss".split())


def valence(word: str, lexicon: dict[str, float] | None = None) -> float:
    lex = lexicon if lexicon is not None else get_lexicon()
    if not lex:
        return 0.0
    toks = norm_tokens(word)
    if len(toks) != 1 or toks[0] in _VALENCE_SKIP:
        return 0.0
    return lex.get(toks[0], 0.0)


# ============================================================================ layer 3 hook
class ThemeProvider(Protocol):
    """Names the on-theme words of a song.  Implementations may be slow (they run where the
    score is built, never on the render thread) and must return plain single words."""

    name: str

    def theme_words(self, title: str, artist: str, lyric: str) -> list[str]: ...


class NullThemeProvider:
    name = "none"

    def theme_words(self, title: str, artist: str, lyric: str) -> list[str]:
        return []


class CachedThemeProvider:
    """Wraps a provider with a cache directory: one small JSON file of words per (provider,
    title, artist, lyric), named by a digest, so a song is asked about once."""

    def __init__(self, inner: ThemeProvider, cache_dir: Path = THEME_CACHE_DIR) -> None:
        self.inner = inner
        self.name = inner.name
        self.dir = Path(cache_dir)

    def _path(self, title: str, artist: str, lyric: str) -> Path:
        key = "\x1f".join((self.inner.name, title, artist, lyric))
        return self.dir / (hashlib.sha1(key.encode("utf-8")).hexdigest() + ".json")

    def theme_words(self, title: str, artist: str, lyric: str) -> list[str]:
        path = self._path(title, artist, lyric)
        try:
            data = json.loads(path.read_text("utf-8"))
            if isinstance(data, list):
                return [str(w) for w in data]
        except (OSError, ValueError):
            pass
        words = [str(w) for w in self.inner.theme_words(title, artist, lyric)]
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(words, ensure_ascii=False), "utf-8")
        except OSError:
            pass
        return words


_provider: ThemeProvider = NullThemeProvider()


def set_theme_provider(provider: ThemeProvider | None, cache_dir: Path | None = THEME_CACHE_DIR) -> None:
    """Install a layer 3 provider (None restores the null one).  It is wrapped in the cache
    unless cache_dir is None."""
    global _provider
    if provider is None:
        _provider = NullThemeProvider()
    elif cache_dir is None:
        _provider = provider
    else:
        _provider = CachedThemeProvider(provider, cache_dir)


def get_theme_provider() -> ThemeProvider:
    return _provider


# ============================================================================ annotation
_ELONGATED = re.compile(r"(\w)\1{2,}", re.U)
_AUTO = object()


def _median(vals: list[float], default: float) -> float:
    if not vals:
        return default
    s = sorted(vals)
    return s[len(s) // 2]


# German function words: they mark a German lyric, and they are never theme candidates there.
_DE_STOP = frozenset("""
der die das den dem des ein eine einen einem einer eines und oder aber doch denn dass weil wenn
ob als wie so ich du er sie es wir ihr mich dich mir dir sich uns euch ihm ihn ihnen mein meine
dein deine sein seine nicht kein keine nur noch schon auch ja nein nie immer mal hier da dort
jetzt ist bin bist sind seid war waren hab habe hast hat haben wird werden will willst kann
kannst muss musst soll mit von zu zum zur auf aus bei nach vor für über unter um durch ohne gegen
bis im in an am ins was wer wo wohin alle alles man dann sehr ganz gar viel mehr
""".split())
_HANGUL = re.compile(r"[\uac00-\ud7a3\u1100-\u11ff\u3130-\u318f]")


def guess_lang(lines: list[list[list[str]]]) -> str | None:
    """"ko" when Hangul carries the lyric, "de" when German function words do, else None
    (English, or unknown).  Cheap: a count over the normalised tokens of the whole song."""
    toks = [t for ln in lines for ts in ln for t in ts]
    if len(toks) < 12:
        return None
    hangul = sum(1 for t in toks if _HANGUL.search(t))
    if hangul >= 0.3 * len(toks):
        return "ko"
    de = sum(1 for t in toks if t in _DE_STOP)
    en = sum(1 for t in toks if t in _stop() and t not in _DE_STOP)
    if de >= 0.12 * len(toks) and de > en:
        return "de"
    return None


def annotate(score: dict[str, Any], vectors: Any = _AUTO, lexicon: Any = _AUTO,
             provider: ThemeProvider | None = None, inplace: bool = True) -> dict[str, Any]:
    """Add the meaning flags, ``sal``, ``val`` and ``run`` to every word of a score, and ``sem``
    to the score.  Safe to call twice.  With inplace=False the score and its lines are copied
    first (the engine uses that for scores built before this existed)."""
    t_start = time.perf_counter()
    if not isinstance(score, dict):
        return score
    if not inplace:
        score = dict(score)
        score["lines"] = [dict(ln, words=[dict(w) for w in ln.get("words") or [] if isinstance(w, dict)])
                          for ln in score.get("lines") or [] if isinstance(ln, dict)]
    lines = [ln for ln in score.get("lines") or [] if isinstance(ln, dict) and isinstance(ln.get("words"), list)]
    # vectors=None switches the theme tables off (the old tests, and a missing model).
    store = None if vectors is None else get_store()
    lex = get_lexicon() if lexicon is _AUTO else lexicon
    prov = provider or _provider
    stop = _stop()
    track = score.get("track") if isinstance(score.get("track"), dict) else {}
    title = title_tokens(track.get("title"))
    word_tier = score.get("tier") == "word"
    counts = dict.fromkeys(SEM_FLAGS, 0)

    # tokens of every word, and a clean slate
    per_line: list[list[list[str]]] = []
    for ln in lines:
        toks = []
        for w in ln["words"]:
            w["flags"] = [f for f in (w.get("flags") or []) if f not in SEM_FLAGS]
            for k in ("sal", "val", "run"):
                w.pop(k, None)
            toks.append(norm_tokens(str(w.get("w", ""))))
        per_line.append(toks)

    strength: dict[int, float] = {}          # id(word) -> title strength / theme strength
    run_no = 0

    # ---- layer 1: the title, sung
    if title:
        for ln, toks in zip(lines, per_line):
            flat = [(tok, wi) for wi, ts in enumerate(toks) for tok in ts]
            for a, b, s in match_title(title, [f[0] for f in flat]):
                run_no += 1
                for wi in sorted({flat[k][1] for k in range(a, b)}):
                    w = ln["words"][wi]
                    if "title" not in w["flags"]:
                        w["flags"].append("title")
                        w["run"] = run_no
                        strength[id(w)] = s
                        counts["title"] += 1

    # ---- layer 2a / 3: words related to the title
    lang = _lang_code(track.get("lang") or track.get("language")) or guess_lang(per_line)
    lstop = stop | _DE_STOP if lang == "de" else stop

    def content(ts: list[str]) -> str | None:
        return ts[0] if len(ts) == 1 and ts[0] not in lstop and len(ts[0]) >= 3 and ts[0].isalpha() else None

    themed: dict[str, float] = {}
    if title and prov.name != "none":
        try:
            lyric = "\n".join(" ".join(str(w.get("w", "")) for w in ln["words"]) for ln in lines)
            for word in prov.theme_words(str(track.get("title") or ""), str(track.get("artist") or ""), lyric):
                for tok in norm_tokens(word):
                    if tok not in stop:
                        themed[tok] = 0.8
        except Exception:
            themed = {}
    pairs: dict[tuple[str, str], float] = {}
    if title and store is not None:
        singles: list[str] = []
        bigrams: list[str] = []
        reps: dict[str, int] = {}
        mates: set[str] = set()
        for ln, toks in zip(lines, per_line):
            prev = None
            titled = any("title" in w["flags"] for w in ln["words"])
            for w, ts in zip(ln["words"], toks):
                c = content(ts) if "title" not in w["flags"] else None
                if not c:
                    prev = None
                    continue
                reps[c] = reps.get(c, 0) + 1
                if titled:
                    mates.add(c)
                singles.append(c)
                if prev:
                    bigrams.append(prev + " " + c)
                prev = c
        boost = {c: (0.04 if c in mates else 0.0) + (0.03 if n >= 4 else 0.0)
                 for c, n in reps.items()}
        boost = {c: b for c, b in boost.items() if b}
        try:
            rel = score_words(str(track.get("title") or ""), list(dict.fromkeys(singles + bigrams)),
                              lang=lang,
                              boost=boost)
        except Exception:
            rel = {}
        for word in dict.fromkeys(singles):
            hit = rel.get(word) or {}
            if hit.get("theme"):
                themed[word] = max(themed.get(word, 0.0), float(hit.get("strength") or 0.6))
        for bg in dict.fromkeys(bigrams):
            hit = rel.get(bg) or {}
            if not hit.get("theme"):
                continue
            a, _, b = bg.partition(" ")
            if a in themed or b in themed:
                continue
            pairs[(a, b)] = float(hit.get("strength") or 0.6)
    if themed or pairs:
        for ln, toks in zip(lines, per_line):
            prev_w, prev_c = None, None
            for w, ts in zip(ln["words"], toks):
                c = content(ts) if "title" not in w["flags"] else None
                if c and c in themed and "theme" not in w["flags"]:
                    w["flags"].append("theme")
                    strength[id(w)] = themed[c]
                    counts["theme"] += 1
                elif c and prev_c and (prev_c, c) in pairs and "theme" not in prev_w["flags"]:
                    run_no += 1
                    for x in (prev_w, w):
                        x["flags"].append("theme")
                        x["run"] = run_no
                        strength[id(x)] = pairs[(prev_c, c)]
                        counts["theme"] += 1
                prev_w, prev_c = w, c

    # ---- layer 2b: valence, and held words
    durs = [float(w["e"]) - float(w["t"]) for ln in lines for w in ln["words"]
            if isinstance(w.get("t"), (int, float)) and isinstance(w.get("e"), (int, float))]
    median = _median(durs, 0.3)
    for ln, toks in zip(lines, per_line):
        words = ln["words"]
        for j, (w, ts) in enumerate(zip(words, toks)):
            c = ts[0] if len(ts) == 1 else None
            if lex and c and c not in stop and len(c) >= 3:
                v = valence(c, lex)
                negated = any(t in _NEGATORS for k in range(max(0, j - 2), j) for t in toks[k])
                if abs(v) >= VALENCE_MIN and not negated:
                    w["val"] = round(v, 3)
                    flag = "pos" if v > 0 else "neg"
                    w["flags"].append(flag)
                    counts[flag] += 1
            # held: a long note that ends something (the line, or the words before a breath)
            held = bool(_ELONGATED.search("".join(ts)))
            if word_tier and not held and isinstance(w.get("t"), (int, float)) and isinstance(w.get("e"), (int, float)):
                dur = float(w["e"]) - float(w["t"])
                nxt = words[j + 1].get("t") if j + 1 < len(words) else None
                breath = nxt is None or (isinstance(nxt, (int, float)) and float(nxt) - float(w["e"]) >= 0.2)
                held = dur >= max(0.8, 2.2 * median) and breath
            if held:
                w["flags"].append("held")
                counts["held"] += 1
            # ---- salience: the strongest reason this word has
            emph = w.get("emph")
            emph = float(emph) if isinstance(emph, (int, float)) else 0.4
            is_stop = not ts or all(t in stop for t in ts)
            sal = 0.1 if is_stop else 0.55 * emph
            if "title" in w["flags"]:
                sal = max(sal, 0.85 + 0.15 * strength.get(id(w), 1.0))
            if "theme" in w["flags"]:
                sal = max(sal, strength.get(id(w), 0.6))
            if "val" in w:
                sal = max(sal, 0.35 + 0.3 * abs(w["val"]))
            if held:
                sal += 0.1
            w["sal"] = round(min(1.0, sal), 3)

    score["sem"] = {"v": SEM_VERSION, "model": store.model if store is not None else None,
                    "lexicon": bool(lex), "title": bool(title), "lang": lang, "provider": prov.name,
                    "counts": counts, "ms": round((time.perf_counter() - t_start) * 1000.0, 2),
                    "sources": dict(store.sources) if store is not None else None,
                    "valence": _lexicon_name if lex else None}
    return score
