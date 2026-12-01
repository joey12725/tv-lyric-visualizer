#!/usr/bin/env python3
"""Precision and recall of theme emphasis, by source and by split.

    .venv/bin/python scripts/calibrate_semantics.py
    .venv/bin/python scripts/calibrate_semantics.py --songs
    .venv/bin/python scripts/calibrate_semantics.py -v

The evaluation set is portal/tests/semantics_pairs.py.  Thresholds in portal/semantics.py
were chosen on split="tune" only; holdout is printed afterwards and is not a tuning input.
``--songs`` annotates out/livecache/*/score.json and prints, per song, how many words were
flagged theme and which distinct words.  Single words only; lyric lines are not printed.

The old potion-base-8M scorer still runs when third_party/models/potion-base-8M is on disk,
so the two can be compared.  It is not used at run time.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from portal import semantics  # noqa: E402
from portal.tests.semantics_pairs import ENTRIES, FILLER  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
FILLER_SET = set(FILLER)


def _prf(tp: int, fp: int, pos: int) -> tuple[float, float, float]:
    prec = tp / (tp + fp) if tp + fp else 1.0
    rec = tp / pos if pos else 0.0
    f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
    return prec, rec, f1


def _evaluate(entries, *, source: str) -> dict:
    """source is fused | nb | cn | th.  nb/cn/th use the same gates as the fused decision
    but with the other sources zeroed, so a column is that source alone."""
    tp = fp = pos = 0
    buckets: dict[tuple, list[int]] = {}
    falses = []
    misses = []
    show = []
    for e in entries:
        words = e.related.split() + e.unrelated.split()
        hits = semantics.score_words(e.title, words, lang=e.lang)
        sub = next((t for t in e.tags if t != "hard"), "plain")
        key = (sub, e.lang)
        b = buckets.setdefault(key, [0, 0, 0])  # tp, fp, pos
        for w, related in ((w, True) for w in e.related.split()):
            pos += 1
            b[2] += 1
            h = hits[w]
            flag = _alone(h, source)
            tp += flag
            b[0] += flag
            if not flag:
                misses.append((e.title, w, h))
            if e.title == "S&M" and w in ("whips", "chains", "sex"):
                show.append((w, flag, h))
        for w in e.unrelated.split():
            h = hits[w]
            flag = _alone(h, source)
            if flag:
                fp += 1
                b[1] += 1
                falses.append((e.title, w, h))
    # filler false-positive rate: unrelated filler words only
    f_hit = f_n = 0
    for e in entries:
        fw = [w for w in e.unrelated.split() if w in FILLER_SET]
        if not fw:
            continue
        hits = semantics.score_words(e.title, fw, lang=e.lang)
        for w in fw:
            f_n += 1
            f_hit += _alone(hits[w], source)
    prec, rec, f1 = _prf(tp, fp, pos)
    return {"tp": tp, "fp": fp, "pos": pos, "prec": prec, "rec": rec, "f1": f1,
            "buckets": buckets, "falses": falses, "misses": misses, "sm": show,
            "filler": (f_hit / f_n if f_n else 0.0), "filler_n": f_n}


def _alone(h: dict, source: str) -> bool:
    if source == "fused":
        return bool(h["theme"])
    # Re-decide from the recorded components so each source is scored on its own.
    nb = h["nb"] if source == "nb" else 0.0
    cn = h["cn"] if source == "cn" else 0.0
    cn2 = h["cn2"] if source == "cn" else 0.0
    th = h["th"] if source == "th" else 0
    ok, _, _ = semantics.decide(nb, h["bg"], cn, cn2, th, h["deg"], 0.0, False, False)
    return ok


def _print_block(name: str, entries) -> dict | None:
    if semantics.get_store() is None:
        print(f"{name}: theme tables missing (scripts/setup.sh)")
        return None
    t0 = time.perf_counter()
    fused = _evaluate(entries, source="fused")
    parts = {s: _evaluate(entries, source=s) for s in ("nb", "cn", "th")}
    dt = time.perf_counter() - t0
    n = len(entries)
    print(f"\n== {name}  {n} titles, {fused['pos']} related, {dt:.1f}s ==")
    print(f"{'method':8} {'prec':>7} {'rec':>7} {'f1':>7} {'tp':>5} {'fp':>5} {'filler':>8}")
    for label, row in (("fused", fused), ("vectors", parts["nb"]), ("graph", parts["cn"]),
                       ("thesaurus", parts["th"])):
        print(f"{label:8} {row['prec']:7.3f} {row['rec']:7.3f} {row['f1']:7.3f} "
              f"{row['tp']:5d} {row['fp']:5d} {row['filler']:8.3f}")
    print("subtype / lang")
    for key in sorted(fused["buckets"]):
        tp, fp, pos = fused["buckets"][key]
        prec, rec, f1 = _prf(tp, fp, pos)
        print(f"  {key[0]:12} {key[1]:3}  prec {prec:.3f}  rec {rec:.3f}  f1 {f1:.3f}  "
              f"tp {tp} fp {fp} pos {pos}")
    print("S&M (whips, chains, sex):")
    for w, flag, h in fused["sm"]:
        print(f"  {'theme' if flag else 'miss '} {w:8} nb {h['nb']:.3f} spec {h['spec']:.3f} "
              f"cn {h['cn']:.3f} cn2 {h['cn2']:.3f}")
    if "-v" in sys.argv:
        print("false positives:")
        for title, w, h in fused["falses"]:
            print(f"  {title} / {w}  nb {h['nb']:.3f} spec {h['spec']:.3f} cn {h['cn']:.3f}")
        print("misses:")
        for title, w, h in fused["misses"]:
            print(f"  {title} / {w}  nb {h['nb']:.3f} spec {h['spec']:.3f} cn {h['cn']:.3f}")
    return fused


# --- old potion scorer, only for the comparison. Not used by the portal. -----------------
def _potion_available() -> Path | None:
    path = ROOT / "third_party" / "models" / "potion-base-8M"
    if (path / "model.safetensors").is_file() and (path / "tokenizer.json").is_file():
        return path
    return None


class _Potion:
    """The previous static vectors: model2vec potion-base-8M, numpy only."""

    def __init__(self, directory: Path) -> None:
        import numpy as np
        import struct
        self.np = np
        tok = json.loads((directory / "tokenizer.json").read_text("utf-8"))
        model = tok["model"]
        self.vocab = model["vocab"]
        self.prefix = model.get("continuing_subword_prefix", "##")
        self.unk = self.vocab.get(model.get("unk_token", "[UNK]"))
        path = directory / "model.safetensors"
        with path.open("rb") as fh:
            (hlen,) = struct.unpack("<Q", fh.read(8))
            header = json.loads(fh.read(hlen))
        ent = header["embeddings"]
        dtype = {"F32": "<f4", "F16": "<f2", "F64": "<f8"}[ent["dtype"]]
        rows, dim = ent["shape"]
        self.emb = np.memmap(path, dtype=dtype, mode="r", offset=8 + hlen + ent["data_offsets"][0],
                             shape=(rows, dim))
        self._cache: dict[str, object] = {}

    def _pieces(self, word: str) -> list[int]:
        ids = []
        start = 0
        while start < len(word):
            end = len(word)
            cur = None
            while start < end:
                sub = word[start:end]
                if start:
                    sub = self.prefix + sub
                cur = self.vocab.get(sub)
                if cur is not None:
                    break
                end -= 1
            if cur is None:
                return []
            ids.append(cur)
            start = end
        return ids

    def encode(self, text: str):
        hit = self._cache.get(text, False)
        if hit is not False:
            return hit
        np = self.np
        ids = []
        for word in text.lower().split():
            ids.extend(i for i in self._pieces(word) if i != self.unk)
        vec = None
        if ids:
            v = np.asarray(self.emb[ids], dtype=np.float32).mean(axis=0)
            n = float(np.linalg.norm(v))
            if n > 1e-6:
                vec = v / n
        if len(self._cache) < 20000:
            self._cache[text] = vec
        return vec


OLD_BACKGROUND = tuple("""
time way day night thing things man girl boy people world life hand hands eyes face
head mind back home door room street town road car phone name word words game side
place line year years morning money friend friends mother father kid kids story song music radio
feet floor wall table want need know think say said tell told make made take took
give gave come came going gone keep kept look looked feel felt see saw hear heard
walk run turn stay wait leave left call called talk play move stand stop start try
tried find found bring show hold put work live good bad new old little big long
high low last first next real right wrong true same hard easy young ready alone again
away around always never ever maybe really still enough together tonight
""".split())  # the old scorer's fixed sample (portal/semantics.py before 2026-11-30)


def _potion_block(entries, label: str) -> None:
    path = _potion_available()
    if path is None:
        print(f"\n== potion-base-8M on {label}: model files not on disk ==")
        return
    vec = _Potion(path)
    # The old rule: best cosine to the title and its content words, then a robust z-score
    # against the candidate list.  Theme at z >= 2.8 and cosine >= 0.18.
    z_cut, c_cut = 2.8, 0.18
    tp = fp = pos = 0
    import numpy as np
    for e in entries:
        title = semantics.title_tokens(e.title)
        stop = semantics._stop()
        words = e.related.split() + e.unrelated.split()
        refs = [vec.encode(" ".join(title))]
        refs += [vec.encode(t) for t in title if t not in stop and len(t) >= 3]
        refs = [r for r in refs if r is not None]
        if not refs:
            pos += len(e.related.split())
            continue
        R = np.stack(refs)

        def cos(w: str) -> float | None:
            v = vec.encode(w)
            return None if v is None else float((R @ v).max())

        raw = {w: c for w in words if (c := cos(w)) is not None}
        # as the old relatedness() did: the candidates plus the fixed background sample
        base = list(raw.values())
        base += [c for w in OLD_BACKGROUND if w not in raw and w not in title
                 and (c := cos(w)) is not None]
        if len(base) < 8:
            pos += len(e.related.split())
            continue
        arr = np.array(base)
        med = float(np.median(arr))
        sigma = max(1.4826 * float(np.median(np.abs(arr - med))), 0.035)
        for w in e.related.split():
            pos += 1
            c = raw.get(w)
            if c is not None and (c - med) / sigma >= z_cut and c >= c_cut:
                tp += 1
        for w in e.unrelated.split():
            c = raw.get(w)
            if c is not None and (c - med) / sigma >= z_cut and c >= c_cut:
                fp += 1
    prec, rec, f1 = _prf(tp, fp, pos)
    sm = next((e for e in entries if e.title == "S&M"), None)
    sm_txt = ""
    if sm is not None:
        # absolute cosines, which is what the old write-up reported (nothing above 0.1)
        title = " ".join(semantics.title_tokens(sm.title))
        bits = []
        for w in ("whips", "chains", "sex"):
            a, b = vec.encode(title), vec.encode(w)
            c = float(a @ b) if a is not None and b is not None else float("nan")
            bits.append(f"{w} {c:.3f}")
        sm_txt = "   S&M cosines: " + ", ".join(bits)
    print(f"\n== potion-base-8M on {label} (old z>={z_cut}, cos>={c_cut}) ==")
    print(f"prec {prec:.3f}  rec {rec:.3f}  f1 {f1:.3f}  tp {tp} fp {fp} pos {pos}")
    if sm_txt:
        print(sm_txt)


def _songs() -> None:
    root = ROOT / "out" / "livecache"
    paths = sorted(root.glob("*/score.json"))
    if not paths:
        print("\nno captured songs in out/livecache")
        return
    print(f"\n== captured songs ({len(paths)}) ==")
    # warm
    semantics.get_store()
    for path in paths:
        score = json.loads(path.read_text("utf-8"))
        t0 = time.perf_counter()
        semantics.annotate(score)
        ms = (time.perf_counter() - t0) * 1000.0
        title = (score.get("track") or {}).get("title")
        words = []
        seen = set()
        for ln in score.get("lines") or []:
            for w in ln.get("words") or []:
                if "theme" in (w.get("flags") or []):
                    tok = str(w.get("w", "")).lower()
                    if tok not in seen:
                        seen.add(tok)
                        words.append(tok)
        n = sum(1 for ln in score.get("lines") or [] for w in ln.get("words") or []
                if "theme" in (w.get("flags") or []))
        print(f"{ms:7.1f} ms  {n:4d} flags  {len(words):3d} words  {title}")
        print("         " + " ".join(words))


def main() -> None:
    tune = [e for e in ENTRIES if e.split == "tune"]
    hold = [e for e in ENTRIES if e.split == "holdout"]
    print(f"entries {len(ENTRIES)}  tune {len(tune)}  holdout {len(hold)}")
    if "--songs" in sys.argv:
        _songs()
        return
    _print_block("tune", tune)
    _print_block("holdout", hold)
    _potion_block(tune, "tune")
    _potion_block(hold, "holdout")


if __name__ == "__main__":
    main()
