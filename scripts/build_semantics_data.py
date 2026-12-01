#!/usr/bin/env python3
"""Build the compact theme tables used by portal/semantics.py.

Reads only (never executes) the raw files in third_party/semantics-src/:

    numberbatch-en-19.08.txt.gz          ConceptNet Numberbatch 19.08 English, CC BY-SA 4.0
    conceptnet-assertions-5.7.0.csv.gz   ConceptNet 5.7 assertions, CC BY-SA 4.0 (parts CC BY 4.0)
    wordnet.zip                          WordNet 3.0 via NLTK, WordNet licence (permissive)

Writes third_party/models/semantics/: int8 Numberbatch rows, a relation-filtered
English ConceptNet adjacency (CSR), a WordNet synonym table, a lemma map, and
German/Korean -> English synonym links. No network. Run with the repo venv:

    .venv/bin/python -I scripts/build_semantics_data.py

Failures exit non-zero. The caller (scripts/setup.sh) treats that as optional.
"""
from __future__ import annotations

import gzip
import json
import re
import sys
import time
import unicodedata
import zipfile
from array import array
from collections import defaultdict
from pathlib import Path
from urllib.parse import unquote

import numpy as np

BUILD = 1
ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "third_party" / "semantics-src"
OUT = ROOT / "third_party" / "models" / "semantics"

NB_NAME = "numberbatch-en-19.08.txt.gz"
CN_NAME = "conceptnet-assertions-5.7.0.csv.gz"
WN_NAME = "wordnet.zip"
SHA = {
    NB_NAME: "90e57611eb71077ada9fd0b011fd0206de8ec13d035aced40b81b1a4d549c6a2",
    CN_NAME: "accd65fe94038584295574ddc26e1500c1919c8c4532bf771811cafd0948af7e",
    WN_NAME: "cbda5ea6eef7f36a97a43d4a75f85e07fccbb4f23657d27b4ccbc93e2646ab59",
}

# Relation id is the index in this tuple. Stored in the CSR as uint8.
RELS = (
    "synonym", "similar", "related", "hyponym", "usedfor", "partof",
    "hasa", "madeof", "receives", "desires", "subevent", "context",
    "formof", "derived",
)
REL_ID = {name: i for i, name in enumerate(RELS)}

# File relation -> (our name, symmetric?). Asymmetric ones are stored reversed
# so a walk that starts at the title reaches the specific word:
#   A IsA B            becomes  B -hyponym-> A
#   A HasContext B     becomes  B -context-> A
# FormOf is "A is a form of B" (A inflected, B lemma): stored both ways.
_FILE_REL = {
    "RelatedTo": ("related", True),
    "Synonym": ("synonym", True),
    "SimilarTo": ("similar", True),
    "UsedFor": ("usedfor", True),
    "PartOf": ("partof", True),
    "HasA": ("hasa", True),
    "MadeOf": ("madeof", True),
    "ReceivesAction": ("receives", True),
    "Desires": ("desires", True),
    "HasSubevent": ("subevent", True),
    "DerivedFrom": ("derived", True),
    "FormOf": ("formof", True),
    "IsA": ("hyponym", False),
    "HasContext": ("context", False),
}

# RelatedTo below this weight is a weak single-source link and mostly noise.
RELATED_MIN = 1.0
OTHER_MIN = 0.5
# Context edges (slang registered to a domain) only stay when the slang word
# itself is not a hub. "flogger HasContext bdsm" stays; "big HasContext bdsm" goes.
CONTEXT_MAX_DEGREE = 40
WEIGHT_CAP = 4.0

_SINGLE = re.compile(r"[a-z][a-z'-]{1,24}\Z")
_MULTI = re.compile(r"[a-z0-9]+(?:_[a-z0-9]+){1,3}\Z")


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def concept_key(text: str) -> str:
    """Same folding as portal/semantics.py: accents off, '&' dropped, apostrophes removed."""
    s = unicodedata.normalize("NFKD", str(text))
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).lower()
    s = s.replace("&", " ")
    s = s.replace("'", "").replace("’", "").replace("`", "")
    s = re.sub(r"[^\w]+", "_", s, flags=re.UNICODE).strip("_")
    return s


def _parse_weight(meta: str) -> float | None:
    i = meta.find('"weight"')
    if i < 0:
        return None
    colon = meta.find(":", i)
    if colon < 0:
        return None
    j = colon + 1
    while j < len(meta) and meta[j] == " ":
        j += 1
    k = j
    while k < len(meta) and meta[k] in "0123456789.eE+-":
        k += 1
    try:
        return float(meta[j:k])
    except ValueError:
        return None


def _uri_name(uri: str) -> tuple[str, str] | None:
    if not uri.startswith("/c/"):
        return None
    parts = uri.split("/")
    # '', 'c', lang, name, optional pos
    if len(parts) < 4 or len(parts) > 5:
        return None
    lang = parts[2]
    name = unquote(parts[3]).lower().replace(" ", "_")
    if not name or len(name) > 48 or name.count("_") > 5:
        return None
    return lang, name


def load_wordnet(path: Path) -> tuple[set[str], dict[tuple[str, str], list[str]], dict[str, str]]:
    """Lemmas, synset -> lemmas, and the exception map (inflected -> lemma)."""
    lemmas: set[str] = set()
    synsets: dict[tuple[str, str], list[str]] = defaultdict(list)
    exc: dict[str, str] = {}
    with zipfile.ZipFile(path) as zf:
        for pos, name in (("n", "wordnet/index.noun"), ("v", "wordnet/index.verb"),
                          ("a", "wordnet/index.adj"), ("r", "wordnet/index.adv")):
            for line in zf.read(name).decode("utf-8", "replace").splitlines():
                if not line or line.startswith(" "):
                    continue
                p = line.split()
                if len(p) < 6:
                    continue
                try:
                    synset_cnt = int(p[2])
                    p_cnt = int(p[3])
                except ValueError:
                    continue
                i = 4 + p_cnt + 2
                if i + synset_cnt > len(p):
                    continue
                lemma = p[0].lower()
                lemmas.add(lemma)
                for off in p[i:i + synset_cnt]:
                    synsets[(pos, off)].append(lemma)
        for name in ("wordnet/noun.exc", "wordnet/verb.exc", "wordnet/adj.exc", "wordnet/adv.exc"):
            for line in zf.read(name).decode("utf-8", "replace").splitlines():
                if not line or line.startswith(" "):
                    continue
                p = line.split()
                if len(p) >= 2:
                    exc[p[0].lower()] = p[1].lower()
    log(f"wordnet: {len(lemmas)} lemmas, {len(synsets)} synsets, {len(exc)} exceptions")
    return lemmas, synsets, exc


def load_terms(path: Path) -> tuple[list[str], dict[str, int], int]:
    terms: list[str] = []
    id_of: dict[str, int] = {}
    dim = 300
    with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
        header = fh.readline().split()
        if len(header) >= 2 and header[0].isdigit():
            dim = int(header[1])
        else:
            # no counts header; treat this line as a row if it ever happens
            term = header[0] if header else ""
            if term and term not in id_of:
                id_of[term] = 0
                terms.append(term)
        for line in fh:
            term = line.split(" ", 1)[0]
            if term in id_of:
                continue
            id_of[term] = len(terms)
            terms.append(term)
    log(f"numberbatch: {len(terms)} terms, dim {dim}")
    return terms, id_of, dim


def scan_conceptnet(path: Path, id_of: dict[str, int], n_terms: int):
    src = array("I")
    dst = array("I")
    rel = array("B")
    wt = array("f")
    in_graph = np.zeros(n_terms, dtype=np.uint8)
    # (lang, folded foreign) -> list[(weight, english term)] capped at 3
    xref: dict[tuple[str, str], list[tuple[float, str]]] = {}
    formof: dict[str, str] = {}
    n = 0
    kept = 0
    t0 = time.perf_counter()

    def add(a: str, b: str, rel_name: str, w: float) -> None:
        nonlocal kept
        ia = id_of.get(a)
        ib = id_of.get(b)
        if ia is None or ib is None or ia == ib:
            return
        src.append(ia)
        dst.append(ib)
        rel.append(REL_ID[rel_name])
        wt.append(w)
        in_graph[ia] = 1
        in_graph[ib] = 1
        kept += 1

    def add_xref(lang: str, foreign: str, en: str, w: float) -> None:
        if en not in id_of:
            return
        fk = concept_key(foreign)
        if not fk or len(fk) > 48:
            return
        bucket = xref.get((lang, fk))
        if bucket is None:
            xref[(lang, fk)] = [(w, en)]
            return
        for i, (ow, oen) in enumerate(bucket):
            if oen == en:
                if w > ow:
                    bucket[i] = (w, en)
                return
        if len(bucket) < 3:
            bucket.append((w, en))
            return
        j = min(range(3), key=lambda i: bucket[i][0])
        if w > bucket[j][0]:
            bucket[j] = (w, en)

    with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            n += 1
            if "/c/en/" not in line and "/c/de/" not in line and "/c/ko/" not in line:
                continue
            tab1 = line.find("\t")
            if tab1 < 0:
                continue
            tab2 = line.find("\t", tab1 + 1)
            tab3 = line.find("\t", tab2 + 1) if tab2 > 0 else -1
            tab4 = line.find("\t", tab3 + 1) if tab3 > 0 else -1
            if tab4 < 0:
                continue
            rel_uri = line[tab1 + 1:tab2]
            if not rel_uri.startswith("/r/"):
                continue
            rel_file = rel_uri[3:]
            start = line[tab2 + 1:tab3]
            end = line[tab3 + 1:tab4]
            ps = _uri_name(start)
            pe = _uri_name(end)
            if ps is None or pe is None:
                continue
            w = _parse_weight(line[tab4 + 1:])
            if w is None:
                continue
            if ps[0] == "en" and pe[0] == "en":
                spec = _FILE_REL.get(rel_file)
                if spec is None:
                    continue
                rel_name, symmetric = spec
                floor = RELATED_MIN if rel_name == "related" else OTHER_MIN
                if w < floor:
                    continue
                w = min(w, WEIGHT_CAP)
                if rel_name == "formof":
                    # start is the inflected form, end is the lemma
                    prev = formof.get(ps[1])
                    if prev is None or (len(pe[1]) < len(prev)):
                        formof[ps[1]] = pe[1]
                if symmetric:
                    add(ps[1], pe[1], rel_name, w)
                    add(pe[1], ps[1], rel_name, w)
                else:
                    # reversed: the general/domain node points at the specific word
                    add(pe[1], ps[1], rel_name, w)
            elif rel_file == "Synonym" and w >= 1.0:
                if ps[0] in ("de", "ko") and pe[0] == "en":
                    add_xref(ps[0], ps[1], pe[1], w)
                elif pe[0] in ("de", "ko") and ps[0] == "en":
                    add_xref(pe[0], pe[1], ps[1], w)
            if n % 5000000 == 0:
                log(f"  conceptnet {n / 1e6:.0f}M lines, {kept} edge ends, {time.perf_counter() - t0:.0f}s")
    log(f"conceptnet: {n} lines, {kept} directed ends, {len(xref)} xref keys, {len(formof)} formof, "
        f"{time.perf_counter() - t0:.0f}s")
    return src, dst, rel, wt, in_graph, xref, formof


def keep_term(term: str, linked: bool, lemmas: set[str]) -> bool:
    if "_" not in term:
        return _SINGLE.fullmatch(term) is not None
    if len(term) > 40 or term.count("_") > 3:
        return False
    if linked:
        return True
    if _MULTI.fullmatch(term) is None:
        return False
    parts = term.split("_")
    return all(len(p) >= 2 and p in lemmas for p in parts)


def quantize(row: np.ndarray) -> tuple[np.ndarray, float]:
    m = float(np.max(np.abs(row)))
    if m < 1e-8:
        return np.zeros(row.shape[0], np.int8), 0.0
    q = np.rint(row / m * 127.0)
    np.clip(q, -127, 127, out=q)
    q = q.astype(np.int8)
    nrm = float(np.linalg.norm(q.astype(np.float32)))
    return q, nrm


def write_vectors(nb_path: Path, vocab: list[str], id_of_new: dict[str, int], dim: int, out: Path) -> float:
    vec = np.zeros((len(vocab), dim), np.int8)
    norm = np.zeros(len(vocab), np.float32)
    found = 0
    # a few float rows kept to report quantisation error, then dropped
    check = {"s_m", "bdsm", "bondage", "whip", "whips", "chain", "chains", "sex", "umbrella", "rain", "storm"}
    raw: dict[str, np.ndarray] = {}
    with gzip.open(nb_path, "rt", encoding="utf-8", errors="replace") as fh:
        first = fh.readline()
        if not first.split()[0].isdigit():
            term, rest = first.split(" ", 1)
            _take(term, rest, id_of_new, dim, vec, norm, check, raw)
            if term in id_of_new:
                found += 1
        for line in fh:
            sp = line.find(" ")
            if sp < 0:
                continue
            term = line[:sp]
            nid = id_of_new.get(term)
            if nid is None and term not in check:
                continue
            if nid is None:
                continue
            row = np.fromstring(line[sp + 1:], sep=" ", dtype=np.float32)
            if row.shape[0] != dim:
                continue
            q, nrm = quantize(row)
            vec[nid] = q
            norm[nid] = nrm
            found += 1
            if term in check:
                n = float(np.linalg.norm(row))
                raw[term] = row / n if n else row
    log(f"vectors: wrote {found} of {len(vocab)}")
    np.save(out / "vec.i8.npy", vec)
    np.save(out / "norm.f16.npy", norm.astype(np.float16))
    # quantisation error on the spot-check pairs
    def qcos(a: str, b: str) -> tuple[float, float]:
        if a not in raw or b not in raw or a not in id_of_new or b not in id_of_new:
            return float("nan"), float("nan")
        true = float(raw[a] @ raw[b])
        qa = vec[id_of_new[a]].astype(np.float32)
        qb = vec[id_of_new[b]].astype(np.float32)
        na = float(np.linalg.norm(qa)) or 1.0
        nb_ = float(np.linalg.norm(qb)) or 1.0
        return true, float(qa @ qb) / (na * nb_)

    err = 0.0
    nerr = 0
    for a, b in (("s_m", "bdsm"), ("bdsm", "whips"), ("bondage", "chains"),
                 ("umbrella", "rain"), ("umbrella", "storm"), ("bdsm", "sex")):
        t, q = qcos(a, b)
        if t == t:  # not NaN
            err += abs(t - q)
            nerr += 1
            log(f"  cos {a}·{b}  true {t:.3f}  int8 {q:.3f}")
    return err / nerr if nerr else 0.0


def _take(term, rest, id_of_new, dim, vec, norm, check, raw) -> None:
    nid = id_of_new.get(term)
    if nid is None:
        return
    row = np.fromstring(rest, sep=" ", dtype=np.float32)
    if row.shape[0] != dim:
        return
    q, nrm = quantize(row)
    vec[nid] = q
    norm[nid] = nrm


def build_graph(src_a, dst_a, rel_a, wt_a, new_of: np.ndarray, n_vocab: int, out: Path) -> int:
    src = np.frombuffer(src_a, dtype=np.uint32).astype(np.int64, copy=False)
    dst = np.frombuffer(dst_a, dtype=np.uint32).astype(np.int64, copy=False)
    rel = np.frombuffer(rel_a, dtype=np.uint8).copy()
    w = np.frombuffer(wt_a, dtype=np.float32).copy()
    ns = new_of[src]
    nd = new_of[dst]
    keep = (ns >= 0) & (nd >= 0)
    ns = ns[keep].astype(np.int32, copy=False)
    nd = nd[keep].astype(np.int32, copy=False)
    rel = rel[keep]
    w = w[keep]
    if len(ns) == 0:
        indptr = np.zeros(n_vocab + 1, np.int32)
        np.save(out / "graph.indptr.i32.npy", indptr)
        np.save(out / "graph.idx.i32.npy", np.zeros(0, np.int32))
        np.save(out / "graph.rel.u8.npy", np.zeros(0, np.uint8))
        np.save(out / "graph.w.f16.npy", np.zeros(0, np.float16))
        np.save(out / "degree.u16.npy", np.zeros(n_vocab, np.uint16))
        return 0
    # degree on this graph, then drop context edges into hub words
    deg = np.bincount(np.concatenate([ns, nd]), minlength=n_vocab)
    context_id = REL_ID["context"]
    drop = (rel == context_id) & (deg[nd] > CONTEXT_MAX_DEGREE)
    ns = ns[~drop]
    nd = nd[~drop]
    rel = rel[~drop]
    w = w[~drop]
    if len(ns) == 0:
        indptr = np.zeros(n_vocab + 1, np.int32)
        np.save(out / "graph.indptr.i32.npy", indptr)
        np.save(out / "graph.idx.i32.npy", np.zeros(0, np.int32))
        np.save(out / "graph.rel.u8.npy", np.zeros(0, np.uint8))
        np.save(out / "graph.w.f16.npy", np.zeros(0, np.float16))
        np.save(out / "degree.u16.npy", np.zeros(n_vocab, np.uint16))
        return 0
    order = np.lexsort((rel, nd, ns))
    ns, nd, rel, w = ns[order], nd[order], rel[order], w[order]
    change = np.empty(len(ns), dtype=bool)
    change[0] = True
    change[1:] = (ns[1:] != ns[:-1]) | (nd[1:] != nd[:-1]) | (rel[1:] != rel[:-1])
    group = np.cumsum(change) - 1
    wmax = np.empty(int(group[-1]) + 1, np.float32)
    wmax.fill(-1.0)
    np.maximum.at(wmax, group, w)
    first = np.flatnonzero(change)
    ns, nd, rel = ns[first], nd[first], rel[first]
    w = wmax
    # rebuild indptr. rows are grouped because ns is sorted.
    counts = np.bincount(ns, minlength=n_vocab).astype(np.int32)
    indptr = np.zeros(n_vocab + 1, np.int32)
    np.cumsum(counts, out=indptr[1:])
    degree = np.clip(counts, 0, 65535).astype(np.uint16)
    np.save(out / "graph.indptr.i32.npy", indptr)
    np.save(out / "graph.idx.i32.npy", nd.astype(np.int32, copy=False))
    np.save(out / "graph.rel.u8.npy", rel)
    np.save(out / "graph.w.f16.npy", w.astype(np.float16))
    np.save(out / "degree.u16.npy", degree)
    log(f"graph: {len(ns)} edges after dedup, max degree {int(counts.max())}")
    return int(len(ns))


def build_thesaurus(synsets: dict, id_of_new: dict[str, int], n: int, out: Path) -> int:
    lists: list[list[int]] = [[] for _ in range(n)]
    for lemmas in synsets.values():
        ids = []
        seen = set()
        for lemma in lemmas:
            i = id_of_new.get(lemma)
            if i is None or i in seen:
                continue
            seen.add(i)
            ids.append(i)
        # a synset with dozens of lemmas is a grab-bag; skip it
        if len(ids) < 2 or len(ids) > 12:
            continue
        for i in ids:
            row = lists[i]
            for j in ids:
                if j != i and j not in row:
                    row.append(j)
    indptr = np.zeros(n + 1, np.int32)
    total = 0
    for i, row in enumerate(lists):
        if len(row) > 24:
            row[:] = row[:24]
        total += len(row)
        indptr[i + 1] = total
    idx = np.empty(total, np.int32)
    k = 0
    for row in lists:
        idx[k:k + len(row)] = row
        k += len(row)
    np.save(out / "thes.indptr.i32.npy", indptr)
    np.save(out / "thes.idx.i32.npy", idx)
    log(f"thesaurus: {total} synonym links")
    return total


def write_lemma(exc: dict[str, str], formof: dict[str, str], id_of_new: dict[str, int], out: Path) -> int:
    merged: dict[str, str] = {}
    for surface, lemma in exc.items():
        if surface != lemma and lemma in id_of_new:
            merged[surface] = lemma
    for surface, lemma in formof.items():
        if surface == lemma or surface in merged:
            continue
        # FormOf is only worth a runtime lookup when it is an inflection we might
        # actually see ("whips" -> "whip"), not an arbitrary derived string.
        if not surface.endswith(("s", "es", "ed", "ing", "er", "est", "ies")):
            continue
        if surface in id_of_new and lemma in id_of_new and len(lemma) < len(surface):
            merged[surface] = lemma
    path = out / "lemma.tsv"
    with path.open("w", encoding="utf-8") as fh:
        fh.write("# surface<TAB>lemma   WordNet exceptions + ConceptNet FormOf. Generated.\n")
        for surface in sorted(merged):
            fh.write(f"{surface}\t{merged[surface]}\n")
    log(f"lemmas: {len(merged)}")
    return len(merged)


def write_xref(xref: dict, out: Path) -> int:
    rows = 0
    path = out / "xref.tsv"
    with path.open("w", encoding="utf-8") as fh:
        fh.write("# lang<TAB>foreign<TAB>english<TAB>weight   ConceptNet cross-lingual Synonym. Generated.\n")
        for (lang, foreign) in sorted(xref):
            bucket = sorted(xref[(lang, foreign)], key=lambda t: -t[0])
            for w, en in bucket:
                fh.write(f"{lang}\t{foreign}\t{en}\t{w:.3f}\n")
                rows += 1
    log(f"xref rows: {rows}")
    return rows


def write_notice(out: Path) -> None:
    (out / "NOTICE").write_text(
        """Theme tables derived for lyric emphasis (portal/semantics.py).
Generated by scripts/build_semantics_data.py. Do not edit.

Numberbatch 19.08 English
    ConceptNet Numberbatch, by the ConceptNet team (Luminoso / Robyn Speer).
    Source: https://github.com/commonsense/conceptnet-numberbatch
    Licence: Creative Commons Attribution-ShareAlike 4.0 (CC BY-SA 4.0)
    https://creativecommons.org/licenses/by-sa/4.0/
    These vectors are quantised to int8 per row. That is a modification of the
    original matrix; the vocabulary is also a subset.

ConceptNet 5.7 assertions
    Source: https://github.com/commonsense/conceptnet5
    Licence: Creative Commons Attribution-ShareAlike 4.0 (CC BY-SA 4.0).
    Some constituent sources are CC BY 4.0. ShareAlike means the derived
    adjacency table, the lemma links taken from FormOf, and the German/Korean
    to English synonym table are CC BY-SA 4.0 as well.
    https://creativecommons.org/licenses/by-sa/4.0/

WordNet 3.0
    Princeton University, 2006. Bundled by NLTK.
    https://wordnet.princeton.edu/
    WordNet licence: permission to use, copy, modify and distribute for any
    purpose without fee or royalty, provided this notice is kept and the name
    of Princeton University is not used in advertising. The software and
    database are provided "as is", without warranty. See the WordNet 3.0
    licence text shipped inside wordnet.zip (wordnet/LICENSE).
    The synonym table and the exception list are derived from WordNet.

No other thesaurus is included. Antonym edges are not included.
""",
        encoding="utf-8",
    )


def main() -> int:
    t0 = time.perf_counter()
    nb_path = SRC / NB_NAME
    cn_path = SRC / CN_NAME
    wn_path = SRC / WN_NAME
    for p in (nb_path, cn_path, wn_path):
        if not p.is_file():
            log(f"missing {p}")
            return 1
    OUT.mkdir(parents=True, exist_ok=True)
    lemmas, synsets, exc = load_wordnet(wn_path)
    terms, id_of, dim = load_terms(nb_path)
    src, dst, rel, wt, in_graph, xref, formof = scan_conceptnet(cn_path, id_of, len(terms))
    vocab = [t for i, t in enumerate(terms) if keep_term(t, bool(in_graph[i]), lemmas)]
    vocab.sort()
    id_of_new = {t: i for i, t in enumerate(vocab)}
    new_of = np.full(len(terms), -1, np.int32)
    for t, i in id_of_new.items():
        new_of[id_of[t]] = i
    log(f"vocab: {len(vocab)} kept of {len(terms)} "
        f"({sum(1 for t in vocab if '_' in t)} multiword)")
    # free the big term map before the vector matrix
    del id_of
    err = write_vectors(nb_path, vocab, id_of_new, dim, OUT)
    log(f"mean abs cosine error on spot checks: {err:.4f}")
    n_edges = build_graph(src, dst, rel, wt, new_of, len(vocab), OUT)
    del src, dst, rel, wt, new_of
    n_thes = build_thesaurus(synsets, id_of_new, len(vocab), OUT)
    n_lemma = write_lemma(exc, formof, id_of_new, OUT)
    n_xref = write_xref(xref, OUT)
    (OUT / "vocab.txt").write_text("\n".join(vocab) + "\n", encoding="utf-8")
    (OUT / "rels.txt").write_text("\n".join(RELS) + "\n", encoding="utf-8")
    for must in ("s_m", "bdsm", "whip", "whips", "chain", "chains", "sex", "umbrella", "rain"):
        if must not in id_of_new:
            log(f"vocab missing required term {must}")
            return 1
    meta = {
        "v": 1,
        "build": BUILD,
        "dim": dim,
        "n": len(vocab),
        "edges": n_edges,
        "thesaurus": n_thes,
        "lemmas": n_lemma,
        "xref": n_xref,
        "quant": "int8-rownorm",
        "rels": list(RELS),
        "model": "numberbatch-en-19.08+conceptnet-5.7+wordnet",
        "quant_cosine_err": round(err, 4),
    }
    (OUT / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    stamp = {
        "build": BUILD,
        "numberbatch": SHA[NB_NAME],
        "conceptnet": SHA[CN_NAME],
        "wordnet": SHA[WN_NAME],
    }
    (OUT / "STAMP.json").write_text(json.dumps(stamp, indent=2) + "\n", encoding="utf-8")
    write_notice(OUT)
    log(f"done in {time.perf_counter() - t0:.0f}s -> {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
