"""Planner: score -> phrases -> emphasis -> layouts.

Pure CPU and deterministic: every discrete choice is seeded by hash(track id, phrase index),
so a song always looks the same.
"""
from __future__ import annotations

import hashlib
import math
import re
from bisect import bisect_right
from dataclasses import dataclass, field

STOP = set("""a an the and or but if so of in on at to for from by with as is are was were be been am
i i'm i'll i've i'd you you're you'll your we we're our they them their he she it it's its his her
me my mine this that these those there here then than not no nor do does did don't can't won't just
all some any up down out over under into onto off what when where who how why oh ooh ah yeah uh la na
will would could should can have has had got get let's let like till until while still""".split())

SIZE_MULT = ((1.0, 1.0), (1.0, 1.6), (1.0, 2.6), (1.0, 3.2))    # class -> (size dial 0, size dial 1)

# ---------------------------------------------------------------------------- emphasis
# Per phrase the planner picks AT MOST one focus unit (a word, a run of title words, or a
# positive/negative pair) and gives it a reason. A look says how each reason is drawn
# (look["emphasis"][reason], merged over these defaults); everything else in the phrase is plain.
#   cls    size class 0..3 (cls >= look payoff_cls, default 2, takes the look's "payoff" font)
#   color  "payoff" | "payoff2" | "word": which of the phrase's colours fills the word, or "#rrggbb"
#   color2 the gradient's second colour, the same way (default: the phrase's "payoff2")
#   tint   0..1 how far the fill goes from ink to that colour (None: the look's own payoff tint)
#   grad   0..1 vertical gradient to the second colour (None: as the look does for payoff words)
#   hold   seconds the word stays after the rest of the phrase has started to leave
#   lit    0..1 floor under the "newest word" brightness while the phrase is up
#   track  multiplier on the Stretch of a held word
#   rise   em the word drifts up (positive) once it has landed; a pair uses it mirrored
#   fill, win   override the look's fill / window amount for the word (None: leave)
#   pol    True: a pair forces opposite ink polarity (light / dark) on its two words
#   slam   multiplier on the landing slam
REASONS = ("title", "theme", "held", "pair", "last")
DEFAULT_EMPHASIS = {
    "title": {"cls": 3, "color": "payoff", "tint": None, "grad": None, "hold": 0.45, "lit": 0.7, "slam": 1.3},
    "theme": {"cls": 2, "color": "payoff", "tint": None, "grad": None, "lit": 0.35},
    "held": {"cls": 1, "color": "word", "tint": None, "grad": 0.0, "track": 1.7, "rise": 0.05, "lit": 0.5},
    "pair": {"cls": 1, "color": "pair", "tint": 0.8, "grad": 0.0, "rise": 0.09, "lit": 0.5},
    "last": {"cls": 1, "color": "payoff", "tint": None, "grad": None},
    "warm": "#ffb35c", "cool": "#7fc4ff",
}
_TREAT_BASE = {"cls": 0, "color": "word", "tint": None, "grad": None, "hold": 0.0, "lit": 0.0, "track": 1.0,
               "rise": 0.0, "fill": None, "win": None, "pol": False, "slam": 1.0}


def emphasis_table(look_emphasis=None):
    """The treatment of each reason: defaults overlaid with a look's own table."""
    le = look_emphasis if isinstance(look_emphasis, dict) else {}
    out = {}
    for r in REASONS:
        out[r] = dict(_TREAT_BASE, **DEFAULT_EMPHASIS[r])
        if isinstance(le.get(r), dict):
            out[r].update(le[r])
        out[r]["reason"] = r
    for k in ("warm", "cool"):
        out[k] = le.get(k) or DEFAULT_EMPHASIS[k]
    return out


FOCUS_SHARE = (0.47, 0.58)     # share of lead phrases that get a focus (seeded per track)
FOCUS_FLOOR = 0.50             # no candidate below this is ever a focus
FOCUS_RUN = 3                  # after this many focused phrases in a row the next one is plain
PAIR_GAP = 6                   # phrases between two mirrored pairs (a repeated phrase is exempt)
TITLE_RUN = 2                  # after this many title phrases in a row the next sung title is plain


def seed_of(*parts) -> int:
    h = hashlib.blake2b("|".join(str(p) for p in parts).encode("utf-8", "replace"), digest_size=8)
    return int.from_bytes(h.digest(), "little")


class Rng:
    """Tiny deterministic generator (splitmix64)."""

    def __init__(self, seed):
        self.s = seed & 0xFFFFFFFFFFFFFFFF

    def next(self) -> float:
        self.s = (self.s + 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF
        z = self.s
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & 0xFFFFFFFFFFFFFFFF
        z ^= z >> 31
        return (z >> 11) / float(1 << 53)

    def range(self, a, b):
        return a + (b - a) * self.next()

    def pick(self, seq):
        return seq[int(self.next() * len(seq)) % len(seq)]


@dataclass
class PWord:
    text: str
    t: float
    e: float
    conf: float = 1.0
    emph: float = 0.0
    flags: tuple = ()
    cls: int = 0
    final: bool = False
    gap_prev: float = 9.0       # silence before this word (s)
    sal: float = 0.0            # salience from the score (portal/semantics.py), 0 when absent
    val: float = 0.0            # valence -1..1
    run: int = 0                # words of one sung title run share a number
    focus: str = ""             # why this word is the phrase's focus ("" = it is not): see REASONS
    pole: int = 0               # +1 / -1 for the two words of a mirrored pair
    treat: dict | None = None   # how the look draws that reason (emphasis_table()[focus])

    @property
    def sustain(self):
        return "sustain" in self.flags or (self.e - self.t) > 0.8


@dataclass
class Phrase:
    idx: int
    words: list
    role: str = "lead"
    unit: str = "word"          # "word": per-word entrances; "line": one soft sweeping unit
    line_idx: int = 0
    section: str | None = None
    section_rep: int = 0
    section_start: bool = False
    hook: bool = False          # repeated line inside a chorus
    card: bool = False          # fast passage: replace-in-place card
    wps: float = 2.0
    uncertainty: float = 0.03
    t0: float = 0.0
    t1: float = 0.0
    next_t0: float = 1e9        # onset of the next phrase with the same role
    seed: int = 0
    reason: str = ""            # the focus reason of this phrase ("" = no word is drawn differently)


@dataclass
class Plan:
    phrases: list = field(default_factory=list)
    starts: list = field(default_factory=list)
    beat: float = 0.5
    beats: list = field(default_factory=list)
    downbeats: list = field(default_factory=list)
    sections: list = field(default_factory=list)
    tier: str = "none"
    track_id: str = ""
    duration: float = 0.0
    focus_stats: dict = field(default_factory=dict)   # counts per reason, for reports

    def section_at(self, t):
        for s in self.sections:
            if s.get("t", 0) <= t < s.get("e", 1e9):
                return s
        return None

    def beat_at(self, t):
        """Local beat length around t (falls back to the global median)."""
        b = self.beats
        if len(b) > 2:
            i = bisect_right(b, t)
            if 0 < i < len(b):
                d = b[i] - b[i - 1]
                if 0.2 < d < 2.0:
                    return d
        return self.beat


def _num(x, default=None):
    try:
        v = float(x)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def _norm_word(w):
    return re.sub(r"[^\w']", "", w.lower(), flags=re.UNICODE)


def _clean_lines(score):
    """Normalise raw score lines: fill missing times, drop empties. Returns (lines, tier)."""
    tier = score.get("tier") if score.get("tier") in ("line", "word") else "word"
    raw = [l for l in (score.get("lines") if isinstance(score.get("lines"), list) else []) if isinstance(l, dict)]
    out = []
    for li, ln in enumerate(raw):
        rw = ln.get("words")
        words = [w for w in (rw if isinstance(rw, list) else []) if isinstance(w, dict) and str(w.get("w", "")).strip()]
        if not words and ln.get("text"):
            words = [{"w": s} for s in str(ln["text"]).split()]
        if not words:
            continue
        lt = _num(ln.get("t"))
        le = _num(ln.get("e"))
        have_times = all(_num(w.get("t")) is not None for w in words) and tier != "line"
        if lt is None:
            lt = _num(words[0].get("t"))
        if lt is None:
            continue
        if le is None or le <= lt:
            le = _num(words[-1].get("e")) if have_times else None
        if le is None or le <= lt:
            nxt = None
            for l2 in raw[li + 1:]:
                nxt = _num(l2.get("t"))
                if nxt is not None and nxt > lt:
                    break
                nxt = None
            est = lt + max(1.2, 0.38 * len(words))
            le = min(est, nxt - 0.15) if nxt is not None else est
            le = max(le, lt + 0.4)
        ws = []
        if have_times:
            for i, w in enumerate(words):
                t = _num(w.get("t"))
                e = _num(w.get("e"))
                if e is None or e <= t:
                    nt = _num(words[i + 1].get("t")) if i + 1 < len(words) else le
                    e = max(t + 0.08, min(nt if nt is not None else t + 0.4, t + 1.5))
                ws.append((w, t, e, _num(w.get("conf"), 0.9)))
        else:
            # line-level only: spread the words over the line by length, mark as uncertain.
            # A stamp that runs long (the end was padded into the gap before the next line)
            # does not crawl: the words finish, and the rest of the line stays silence.
            n = len(words)
            budget = le - lt
            if budget > 0.45 * n + 0.8:
                budget = min(budget, 0.42 * n + 0.6)
            wts = [len(str(w.get("w"))) + 1.5 for w in words]
            tot = sum(wts)
            span = budget * 0.92
            acc = 0.0
            for w, wt in zip(words, wts):
                t = lt + span * acc / tot
                acc += wt
                ws.append((w, t, lt + span * acc / tot, min(_num(w.get("conf"), 0.2), 0.3)))
        out.append({"t": lt, "e": le, "role": "bg" if ln.get("role") == "bg" else "lead",
                    "words": ws, "word_times": have_times})
    out.sort(key=lambda l: l["t"])
    return out, tier


def _emphasis(lines):
    """Fill emphasis for every word (uses "emph"/flags when present, heuristics otherwise)."""
    counts = {}
    durs = []
    for ln in lines:
        for w, t, e, _c in ln["words"]:
            k = _norm_word(str(w.get("w")))
            counts[k] = counts.get(k, 0) + 1
            durs.append(e - t)
    durs.sort()
    med = durs[len(durs) // 2] if durs else 0.3
    for ln in lines:
        n = len(ln["words"])
        seen = set()
        res = []
        for i, (w, t, e, conf) in enumerate(ln["words"]):
            text = str(w.get("w")).strip()
            k = _norm_word(text)
            flags = tuple(f for f in (w.get("flags") or []) if isinstance(f, str))
            given = _num(w.get("emph"))
            if given is not None:
                em = max(0.0, min(1.0, given))
            else:
                content = 0.0 if (k in STOP or len(k) <= 1) else min(1.0, 0.55 + 0.07 * len(k))
                em = 0.34 * content
                if ln["word_times"]:
                    em += 0.22 * min(1.0, (e - t) / max(2.5 * med, 0.6))
                if i == n - 1:
                    em += 0.16
                if counts.get(k, 0) >= 3 and content > 0:
                    em += 0.1
                if text.isupper() and len(k) > 1:
                    em += 0.2
                if text.endswith("!"):
                    em += 0.12
                if k in seen:
                    em -= 0.15
            if "payoff" in flags:
                em = max(em, 0.85)
            if "shout" in flags:
                em = max(em, 0.7)
            if "sustain" in flags:
                em += 0.1
            seen.add(k)
            res.append((text, t, e, conf, max(0.0, min(1.0, em)), flags,
                        (_num(w.get("sal"), 0.0) or 0.0, _num(w.get("val"), 0.0) or 0.0,
                         int(_num(w.get("run"), 0) or 0))))
        ln["pw"] = res


ASIDE_MAX_WORDS = 8
_BRACKETS = (("(", ")"), ("（", "）"), ("[", "]"))


def _balance_brackets(chunks):
    """Each chunk of a split aside opens and closes its own brackets."""
    if len(chunks) < 2:
        return
    for op, cl in _BRACKETS:
        depth = 0
        for ch in chunks:
            start = depth
            for w in ch:
                depth = max(0, depth + w.text.count(op) - w.text.count(cl))
            if start > 0 and not ch[0].text.startswith(op):
                ch[0].text = op + ch[0].text
            if depth > 0 and not ch[-1].text.endswith(cl):
                ch[-1].text = ch[-1].text + cl


def _split(words, max_words, beat, min_chunk=1):
    """Split a line's words into phrases: at gaps >= 1 beat, then balanced to max_words."""
    segs = [[]]
    for i, w in enumerate(words):
        if segs[-1] and (w.t - segs[-1][-1].e) >= beat:
            segs.append([])
        segs[-1].append(w)
    out = []
    for seg in segs:
        n = len(seg)
        if n <= max_words:
            out.append(seg)
            continue
        parts = math.ceil(n / max_words)
        cuts = []
        for p in range(1, parts):
            ideal = round(p * n / parts)
            lo = max((cuts[-1] if cuts else 0) + min_chunk, ideal - 1)
            hi = min(n - min_chunk, ideal + 1)
            best = max(range(lo, max(lo, hi) + 1),
                       key=lambda c: (seg[c].t - seg[c - 1].e) - 0.02 * abs(c - ideal)
                       - (0.15 if _norm_word(seg[c - 1].text) in STOP else 0.0)
                       # never cut a sung title in two when a neighbouring cut would not
                       - (1.0 if seg[c].run and seg[c].run == seg[c - 1].run else 0.0)) if lo <= n - 1 else ideal
            cuts.append(min(max(best, 1), n - 1))
        prev = 0
        for c in cuts + [n]:
            if c > prev:
                out.append(seg[prev:c])
            prev = c
    return out


def _with_meaning(score):
    """A score built before the meaning flags existed (a captured song, an old cache entry) is
    annotated here, on a copy. Costs a few milliseconds once per song; a score from the portal
    arrives annotated and skips this. Without the portal package the score is used as it is."""
    if isinstance(score.get("sem"), dict) or not score.get("lines"):
        return score
    try:
        from portal import semantics
        return semantics.annotate(score, inplace=False)
    except Exception:
        return score


def build_plan(score, max_words=8, card_words=4, size_dial=0.5, line_words=None, emphasis=None) -> Plan:
    """line_words: the most words one phrase takes from a line that has no word timing (default
    max_words). Such a line is cut into balanced phrases at its interpolated word times.
    emphasis: the look's treatment table (look["emphasis"]); see DEFAULT_EMPHASIS."""
    plan = Plan()
    if not score or not isinstance(score, dict):
        return plan
    score = _with_meaning(score)
    track = score.get("track") if isinstance(score.get("track"), dict) else {}
    plan.track_id = str(track.get("id") or track.get("title") or "")
    plan.duration = _num(track.get("duration"), 0.0) or 0.0
    def _nums(v):
        return sorted(b for b in (_num(x) for x in (v if isinstance(v, list) else [])) if b is not None)
    plan.beats = _nums(score.get("beats"))
    plan.downbeats = _nums(score.get("downbeats"))
    bpm = _num(score.get("bpm"))
    if len(plan.beats) > 4:
        d = sorted(b2 - b1 for b1, b2 in zip(plan.beats, plan.beats[1:]) if b2 - b1 > 0.15)
        plan.beat = d[len(d) // 2] if d else 0.5
    elif bpm and bpm > 20:
        plan.beat = 60.0 / bpm
    plan.beat = min(max(plan.beat, 0.25), 1.5)
    plan.sections = sorted((dict(s) for s in (score.get("sections") or [])
                            if isinstance(s, dict) and _num(s.get("t")) is not None),
                           key=lambda s: _num(s["t"]))
    for i, s in enumerate(plan.sections):
        s["t"] = _num(s.get("t"))
        if _num(s.get("e")) is None:
            s["e"] = _num(plan.sections[i + 1].get("t")) if i + 1 < len(plan.sections) else 1e9
        else:
            s["e"] = _num(s.get("e"))
    lines, tier = _clean_lines(score)
    plan.tier = tier if lines else "none"
    if not lines:
        return plan
    _emphasis(lines)
    # repeated lines (hooks)
    keyc = {}
    for ln in lines:
        key = " ".join(_norm_word(p[0]) for p in ln["pw"])
        ln["key"] = key
        keyc[key] = keyc.get(key, 0) + 1

    seen_section = set()
    for li, ln in enumerate(lines):
        words = []
        prev_e = None
        for (text, t, e, conf, em, flags, (sal, val, run)) in ln["pw"]:
            pw = PWord(text, t, e, conf, em, flags, sal=sal, val=val, run=run)
            pw.gap_prev = (t - prev_e) if prev_e is not None else 9.0
            prev_e = e
            words.append(pw)
        words[-1].final = True
        sec = plan.section_at(ln["t"])
        stype = sec.get("type") if sec else None
        dur = max(ln["e"] - ln["t"], 0.2)
        line_wps = len(words) / dur
        lowconf = (not ln["word_times"]) or (sum(w.conf for w in words) / len(words) < 0.5)
        fast = ln["word_times"] and line_wps > 3.5 and len(words) > 3
        if lowconf:
            lw = max(1, int(line_words or max_words))
            chunks = [words] if len(words) <= lw + (1 if lw > 4 else 0) else _split(words, lw, 1e9, 2)
        elif fast and max_words > card_words:
            chunks = _split(words, card_words, plan.beat, 2)
        else:
            chunks = _split(words, max_words, plan.beat)
        if ln["role"] == "bg":
            # a backing-vocal aside is one small unit: split it only when it is very long, and never
            # leave a bracket open in one part and closed in another
            if len(words) <= ASIDE_MAX_WORDS:
                chunks = [words]
            _balance_brackets(chunks)
        for ch in chunks:
            ph = Phrase(len(plan.phrases), ch, role=ln["role"], line_idx=li)
            ph.unit = "line" if lowconf else "word"
            ph.card = bool(fast)
            ph.t0, ph.t1 = ch[0].t, max(w.e for w in ch)
            ph.wps = len(ch) / max(ph.t1 - ph.t0, 0.2)
            ph.uncertainty = 0.03 + 0.25 * (1.0 - min(1.0, sum(w.conf for w in ch) / len(ch)))
            if sec:
                ph.section = stype
                ph.section_rep = int(_num(sec.get("rep"), 0) or 0)
                sk = (sec["t"], ln["role"])
                if sk not in seen_section and ln["role"] == "lead":
                    seen_section.add(sk)
                    ph.section_start = True
            ph.hook = (stype in ("chorus", "drop")) and keyc.get(ln["key"], 0) >= 2
            ph.seed = seed_of(plan.track_id, ph.idx)
            plan.phrases.append(ph)
    plan.phrases.sort(key=lambda p: p.t0)
    for i, p in enumerate(plan.phrases):
        p.idx = i
        p.seed = seed_of(plan.track_id, i)
    last = {}
    for p in reversed(plan.phrases):
        p.next_t0 = last.get(p.role, 1e9)
        last[p.role] = p.t0
    plan.starts = [p.t0 for p in plan.phrases]
    _choose_focus(plan, emphasis_table(emphasis))
    return plan


# ============================================================================ focus
def _is_content(w):
    k = _norm_word(w.text).replace("'", "")
    return len(k) > 1 and k not in STOP and _norm_word(w.text) not in STOP


def _candidates(ph):
    """Every way this phrase could have a focus: [(score, reason, word indices, poles)].

    Title candidates are returned with a score of 1 or more; they are not subject to the budget."""
    ws = ph.words
    n = len(ws)
    out = []
    # the title, sung: the longest run in the phrase is one unit
    runs = {}
    for i, w in enumerate(ws):
        if "title" in w.flags:
            runs.setdefault(w.run or -(i + 1), []).append(i)
    if runs:
        idx = max(runs.values(), key=lambda r: (sum(len(ws[i].text) for i in r), r[0]))
        out.append((1.0 + 0.01 * len(idx), "title", tuple(idx), ()))
    if n < 2:
        return out
    content = [i for i in range(n) if _is_content(ws[i])]
    # a positive and a negative word in one phrase: a mirrored pair
    pos = [i for i in content if "pos" in ws[i].flags and "title" not in ws[i].flags]
    neg = [i for i in content if "neg" in ws[i].flags and "title" not in ws[i].flags]
    if pos and neg:
        a = max(pos, key=lambda i: ws[i].val)
        b = min(neg, key=lambda i: ws[i].val)
        out.append((0.88 + 0.1 * min(abs(ws[a].val), abs(ws[b].val)), "pair",
                    tuple(sorted((a, b))), (1, -1) if a < b else (-1, 1)))
    # a word related to the title (adjacent theme words that share a run count as one unit)
    theme = [i for i in content if "theme" in ws[i].flags]
    if theme:
        i = max(theme, key=lambda i: (ws[i].sal, i))
        idx = tuple(j for j in theme if ws[j].run and ws[j].run == ws[i].run) or (i,)
        out.append((0.52 + 0.4 * max(ws[i].sal, 0.5), "theme", idx, ()))
    # a held last word: stronger the longer it is held
    last = ws[-1]
    if ph.unit == "word" and ("held" in last.flags or "sustain" in last.flags or last.e - last.t > 1.0) \
            or "held" in last.flags and ph.unit != "word":
        dur = last.e - last.t if ph.unit == "word" else 1.2
        s = 0.52 + 0.33 * min(1.0, max(0.0, (dur - 0.7) / 1.5))
        if not _is_content(last):
            s -= 0.12
        out.append((s, "held", (n - 1,), ()))
    # the positional fallback: the strongest content word, which is usually the last one
    if content:
        i = max(content, key=lambda i: (ws[i].emph + (0.08 if i == content[-1] else 0.0), i))
        s = 0.22 + 0.42 * ws[i].emph + 0.08 * abs(ws[i].val) + (0.12 if "shout" in ws[i].flags else 0.0)
        out.append((min(s, 0.8), "last", (i,), ()))
    return out


def _phrase_key(ph):
    return " ".join(_norm_word(w.text) for w in ph.words)


def _parallel(a, b):
    """Two consecutive phrases that could carry one mirrored pair between them."""
    return abs(len(a.words) - len(b.words)) <= 1 and len(a.words) >= 2 and 0.0 <= b.t0 - a.t1 < 2.5


def _choose_focus(plan, table):
    """Give at most one focus unit to each lead phrase, and set every word's size class.

    Deterministic per track. A title run always wins. Other candidates need a score over a
    threshold set so that FOCUS_SHARE of the phrases have a focus (never under FOCUS_FLOOR),
    chorus phrases a little more readily; after FOCUS_RUN focused phrases the next is plain. A
    phrase whose words were seen before repeats the earlier decision, so a chorus keeps its
    choices."""
    lead = [p for p in plan.phrases if p.role == "lead"]
    stats = dict.fromkeys(REASONS, 0)
    stats.update(phrases=len(lead), focus=0)
    plan.focus_stats = stats
    for p in plan.phrases:
        for w in p.words:
            w.cls, w.focus, w.pole, w.treat = 0, "", 0, None
        p.reason = ""
    if not lead:
        return
    rng = Rng(seed_of(plan.track_id, "focus"))
    share = rng.range(*FOCUS_SHARE)
    cands, keys, best = {}, {}, {}
    for p in lead:
        key = keys[p.idx] = _phrase_key(p)
        cs = sorted(_candidates(p), key=lambda c: -c[0])
        jit = (Rng(seed_of(plan.track_id, "focus", key)).next() - 0.5) * 0.10    # same words, same nudge
        bonus = 0.06 if p.section in ("chorus", "drop") else 0.0
        cands[p.idx] = [(c[0] if c[1] == "title" else c[0] + jit + bonus,) + c[1:] for c in cs]
        best[p.idx] = max((c[0] for c in cands[p.idx] if c[1] != "title"), default=0.0)
    n_title = sum(1 for p in lead if cands[p.idx] and cands[p.idx][0][1] == "title")
    rest = sorted((best[p.idx] for p in lead if not (cands[p.idx] and cands[p.idx][0][1] == "title")),
                  reverse=True)
    # the non-title phrases share out what is left of the budget; a few always get through
    want = max(int(round(share * len(lead))) - n_title, int(round(0.2 * len(rest))))
    want = min(want, int(round(0.7 * len(rest))))
    thr = max(FOCUS_FLOOR, rest[want - 1] if 0 < want <= len(rest) else 9.0)
    # a song with (almost) nothing from its title: the positional word is all there is, so the
    # strongest of them take the look's payoff treatment, as every song did before
    meaning = sum(1 for p in lead if any(c[1] in ("title", "theme") for c in cands[p.idx]))
    plain_song = meaning < 0.08 * len(lead)

    memo = {}
    run_len = 0
    dry = 0                    # plain phrases in a row
    since_pair = PAIR_GAP
    title_run = 0              # title phrases treated in a row
    linked = {}                # phrase idx -> (reason, idx, poles) promised by the phrase before
    for k, p in enumerate(lead):
        key = keys[p.idx]
        choice = None
        if key in memo:
            choice = memo[key]
        elif p.idx in linked:
            choice = linked[p.idx]
        else:
            for c in cands[p.idx]:
                if c[1] == "title":
                    choice = c[1:]
                    break
                if run_len >= FOCUS_RUN or c[0] < (thr if dry < FOCUS_RUN else FOCUS_FLOOR - 0.1):
                    break
                if c[1] == "pair" and since_pair < PAIR_GAP:
                    continue
                choice = c[1:]
                break
            # a positive word here and a negative one in the parallel phrase that follows
            # (or the reverse): the pair is drawn across the two phrases
            if (choice is None or choice[0] == "last") and since_pair >= PAIR_GAP and k + 1 < len(lead) \
                    and run_len < FOCUS_RUN:
                q = lead[k + 1]
                if _parallel(p, q) and keys[q.idx] not in memo and not any(c[1] == "title" for c in cands[q.idx]):
                    mine = [i for i, w in enumerate(p.words) if w.val and ("pos" in w.flags or "neg" in w.flags)
                            and _is_content(w)]
                    theirs = [i for i, w in enumerate(q.words) if w.val and ("pos" in w.flags or "neg" in w.flags)
                              and _is_content(w)]
                    if mine and theirs:
                        a = max(mine, key=lambda i: abs(p.words[i].val))
                        b = max(theirs, key=lambda i: abs(q.words[i].val))
                        if p.words[a].val * q.words[b].val < 0:
                            sa = 1 if p.words[a].val > 0 else -1
                            choice = ("pair", (a,), (sa,))
                            linked[q.idx] = ("pair", (b,), (-sa,))
        memo.setdefault(key, choice)
        # the title is never refused for its score, but it is rationed: in a song that sings it
        # in line after line, every third one in a row is set plain, so the treatment keeps
        # meaning something (the big title words are otherwise on screen all the time)
        if choice is not None and choice[0] == "title":
            if title_run >= TITLE_RUN:
                choice = None
                title_run = 0
            else:
                title_run += 1
        else:
            title_run = 0
        if choice is None:
            run_len = 0
            dry += 1
            since_pair += 1
            if len(p.words) == 1 and p.words[0].emph > 0.4:
                p.words[0].cls = 1          # a word alone is not "drawn differently" from anything
            for w in p.words:
                w.emph = min(w.emph, 0.55)
            continue
        reason, idx, poles = choice
        idx = tuple(i for i in idx if i < len(p.words))
        if not idx:
            continue
        run_len += 1
        dry = 0
        since_pair = 0 if reason == "pair" else since_pair + 1
        p.reason = reason
        stats[reason] += 1
        stats["focus"] += 1
        treat = table[reason]
        if reason == "last" and plain_song and p.words[idx[0]].emph >= 0.8:
            treat = dict(table["theme"], reason="last")
        last = p.words[-1]
        for j, i in enumerate(idx):
            w = p.words[i]
            w.focus, w.treat, w.cls = reason, treat, int(treat["cls"])
            w.pole = poles[j] if j < len(poles) else 0
            if reason == "title":
                w.emph = max(w.emph, 0.95)
            elif reason == "theme":
                w.emph = max(w.emph, 0.85)
            elif reason == "held":
                w.emph = max(w.emph, 0.6 + 0.3 * min(1.0, max(0.0, (last.e - last.t - 0.7) / 1.5)))
            elif reason == "pair":
                w.emph = max(w.emph, 0.75)
            else:
                w.emph = max(w.emph, 0.7)
        for i, w in enumerate(p.words):
            if i not in idx:
                w.emph = min(w.emph, 0.55)
    for p in plan.phrases:
        if p.role != "lead":
            for w in p.words:
                w.emph = min(w.emph, 0.55)


# ============================================================================ layout
@dataclass
class LGlyph:
    g: object           # fonts.Glyph (atlas rect + quad metrics)
    x: float            # pen-relative x in em of the word's size, from the word's left edge
    y: float
    u: float            # 0..1 position along the word (for staggered entrances)
    face: object = None  # fonts.Face and glyph id, to look the rectangle up again after an atlas wipe
    gid: int = 0


@dataclass
class LWord:
    pw: PWord
    glyphs: list
    x: float = 0.0      # left edge, px, relative to the layout box
    y: float = 0.0      # baseline, px
    size: float = 64.0  # em in px
    width: float = 0.0  # px
    cap: float = 0.7    # cap height in em
    row: int = 0
    font: str = "main"


@dataclass
class Layout:
    words: list
    w: float
    h: float
    template: str
    rows: int = 1
    rot: float = 0.0
    align: str = "center"


def size_mult(cls, size_dial):
    a, b = SIZE_MULT[cls]
    return a + (b - a) * max(0.0, min(1.0, size_dial))


def _display(text, upper, strip_punct):
    s = text.strip()
    if strip_punct:
        s = s.rstrip(",.;:")
        s = s or text.strip()
    return s.upper() if upper else s


MIN_WORD_EM = 0.066        # of the picture height: no lead-vocal word is set smaller than this
MIN_ASIDE_EM = 0.050       # backing vocals may sit under the lead floor, not under this
# A font's own space, then shrunk by 0.92, is about 0.28 em. The rim and the smooth
# union eat that, so hero words sharing a row read as one word. 0.58 em of advance
# leaves about 0.3 em of paint between the outlines.
HERO_GAP_EM = 0.58


def _gap_px(template, prev, word):
    """Pixels between two words on one row. Hero keeps a gap the rim cannot close."""
    if template == "hero":
        return max(prev._space, word._space, HERO_GAP_EM) * max(prev.size, word.size)
    return max(word._space * word.size, prev._space * prev.size) * 0.92


def _place_rows(rows, upper, align, template):
    """Write each word's box position. Returns (box width, box height) in px."""
    y = 0.0
    box_w = 0.0
    geos = []
    for ri, r in enumerate(rows):
        if not r:
            continue
        asc = max(w.cap * w.size for w in r)
        desc = max(getattr(w, "_desc", 0.0) * w.size for w in r)
        lead = (0.13 if upper else 0.2) * max(w.size for w in r)
        rw = sum(w.width for w in r)
        for k, w in enumerate(r[1:], 1):
            rw += _gap_px(template, r[k - 1], w)
        if geos:
            y += lead
        y += asc
        geos.append((y, rw, r))
        box_w = max(box_w, rw)
        y += desc
    for ri, (by, rw, r) in enumerate(geos):
        x = 0.0 if align == "left" else (box_w - rw) * 0.5
        for i, w in enumerate(r):
            if i:
                x += _gap_px(template, r[i - 1], w)
            w.x, w.y, w.row = x, by, ri
            x += w.width
    return box_w, y


def _split_widest_row(rows):
    """Move the last word of the widest multi-word row onto a row of its own."""
    cands = [i for i, r in enumerate(rows) if len(r) > 1]
    if not cands:
        return False
    i = max(cands, key=lambda j: sum(w.width for w in rows[j]))
    rows.insert(i + 1, [rows[i].pop()])
    return True


def layout_phrase(ph: Phrase, look, dials, book, W, H, template=None) -> Layout:
    """Shape and lay out one phrase. Returns positions relative to the layout box (px).

    When the fit to the frame would shrink the setup words below a readable size, the size
    contrast is given up step by step (the payoff word shrinks, the setup words do not)."""
    lay = None
    for squeeze in (1.0, 0.6, 0.3, 0.0):
        d = dials if squeeze == 1.0 else dict(dials, size=dials["size"] * squeeze)
        lay = _layout_phrase(ph, look, d, book, W, H, template)
        if lay.template == "aside" or not lay.words:
            break
        if min(w.size for w in lay.words) >= MIN_WORD_EM * H:
            break
    return lay


def _layout_phrase(ph: Phrase, look, dials, book, W, H, template=None) -> Layout:
    template = template or look["template"]
    if ph.role == "bg":
        template = "aside"
    elif ph.card and template in ("line", "stack"):
        template = "card"
    fonts = look["fonts"]
    upper = look.get("upper", False)
    presence = dials["presence"]
    lp = look["dials"].get("presence")
    lp = 0.5 if lp is None else lp
    base = H * look["base_size"] * (0.72 + 0.56 * presence) / (0.72 + 0.56 * lp)
    sd = dials["size"]
    if template == "card" and look["template"] != "card":
        base *= 1.25
        upper = upper or look["template"] == "line" and False
    if template == "aside":
        base = max(base * 0.8, MIN_ASIDE_EM * H) * (1.6 if fonts.get("aside", ("",))[0] == "caveat" else 1.0)
        base = min(base, H * float(look.get("aside_cap", 0.10)))
        base = max(base, MIN_ASIDE_EM * H)

    words = []
    for pw in ph.words:
        payoff_at = int(look.get("payoff_cls", 2) or 2)
        role = "aside" if template == "aside" else ("payoff" if pw.cls >= payoff_at else "main")
        fam, var = fonts.get(role) or fonts["main"]
        face = book.face(fam, **var)
        text = _display(pw.text, upper, template in ("hero", "card"))
        shaped, adv = book.shape(text, face)
        m = size_mult(min(pw.cls, len(SIZE_MULT) - 1), sd)
        if template == "line":
            m = 1.0 + (m - 1.0) * 0.45
        elif template == "hero":
            m = 1.0 + (m - 1.0) * 0.25
        elif template == "aside":
            m = 1.0
        gl = []
        for sg in shaped:
            g = book.glyph(sg.face, sg.gid)
            if g.empty:
                continue
            gl.append(LGlyph(g, sg.x, sg.y, (sg.x + 0.5 * sg.adv) / max(adv, 1e-3), sg.face, sg.gid))
        lw = LWord(pw, gl, size=base * m, width=adv * base * m, cap=face.cap_height if upper else
                   max(face.x_height * 1.12, face.cap_height * 0.86), font=role)
        lw._space = max(face.space, 0.31) if upper else max(face.space, 0.22)
        lw._desc = 0.0 if upper else face.descender * 0.55
        if any(sg.face is not face for sg in shaped):
            # glyphs from a fallback font (Korean, Japanese, Chinese ...): they fill the em square,
            # so rows need the room of capitals plus a little below the baseline
            lw.cap = max(lw.cap, 0.80)
            lw._desc = max(lw._desc, 0.12)
        words.append(lw)

    max_w = W * (0.84 if template == "hero" else 0.74)
    if look.get("max_w") and ph.role != "bg":
        # a look whose words sit in a hole of the picture: rows wrap and shrink to fit the hole
        max_w = min(max_w, W * float(look["max_w"]))
    max_h = H * ((0.78 if len(words) <= 3 else 0.6) if template == "hero" else 0.6)
    align = look.get("align", "center")

    # ---- rows
    rows = []
    if template == "hero":
        if len(words) <= 3:
            # one word a row, then a short neighbour may share. A one-letter word used to
            # fail the old "every word is 2+ letters" test and dump the whole phrase onto
            # one line, which is how three words lost the space between them.
            rows = [[w] for w in words]
            merged = [rows[0]]
            for r in rows[1:]:
                a = merged[-1]
                if sum(len(x.pw.text) for x in a) + len(r[0].pw.text) <= 7 and len(words) > 2:
                    a.extend(r)
                else:
                    merged.append(r)
            rows = merged
        elif len(words) > 3:
            # a long line (line-level lyrics): a poster stack of two or three balanced rows
            nrow = 2 if len(words) <= 6 else 3
            total_c = sum(len(w.pw.text) + 1 for w in words)
            rows, cur, acc = [], [], 0
            for w in words:
                cur.append(w)
                acc += len(w.pw.text) + 1
                if len(rows) < nrow - 1 and acc >= total_c * (len(rows) + 1) / nrow:
                    rows.append(cur)
                    cur = []
            if cur:
                rows.append(cur)
    elif template in ("stack", "card"):
        target = max((w.width for w in words if w.pw.cls >= 2), default=0.0)
        has_pay = any(w.pw.cls >= 2 for w in words)
        target = max(target, W * (0.22 if template == "card" else (0.2 if has_pay else 0.36)))
        cur, cw = [], 0.0
        for w in words:
            sp = w._space * w.size
            if w.pw.cls >= 2 and len(words) > 2:
                # the focus takes a row of its own; the words of one title run share it
                if rows and cur == [] and w.pw.run and rows[-1][-1].pw.run == w.pw.run \
                        and rows[-1][-1].pw.cls >= 2:
                    rows[-1].append(w)
                    continue
                if cur:
                    rows.append(cur)
                rows.append([w])
                cur, cw = [], 0.0
                continue
            if cur and (cw + sp + w.width > target * 1.15 or len(cur) >= 3):
                rows.append(cur)
                cur, cw = [], 0.0
            cur.append(w)
            cw += (sp if len(cur) > 1 else 0) + w.width
        if cur:
            rows.append(cur)
        # avoid a single short orphan word on the last row
        if len(rows) > 1 and len(rows[-1]) == 1 and rows[-1][0].pw.cls == 0 \
                and len(rows[-2]) < 3 and rows[-2][0].pw.cls < 2:
            rows[-2].extend(rows.pop())
        max_rows = look.get("max_lines", 4) + (1 if template == "stack" else 0)
        while len(rows) > max_rows:
            # merge the two shortest adjacent rows
            widths = [sum(x.width for x in r) for r in rows]
            i = min(range(len(rows) - 1), key=lambda j: widths[j] + widths[j + 1])
            rows[i].extend(rows.pop(i + 1))
    else:   # line / aside
        total = sum(w.width for w in words) + sum(w._space * w.size for w in words[1:])
        nlines = 1
        ml = look.get("max_lines", 2)
        if total > max_w and ml > 1 and len(words) > 3:
            nlines = 2
        if nlines == 1:
            rows = [words]
        else:
            best, bi = 1e18, 1
            for i in range(1, len(words)):
                a = sum(w.width for w in words[:i]) + sum(w._space * w.size for w in words[1:i])
                b = total - a
                cost = max(a, b) + (0.08 * total if _norm_word(words[i - 1].pw.text) in STOP else 0)
                if cost < best:
                    best, bi = cost, i
            rows = [words[:bi], words[bi:]]

    # ---- hero: justify rows to a common width (poster stack)
    # Scale size only. The gap is a fraction of that size, so evening the rows
    # cannot pull neighbouring words onto each other.
    if template == "hero" and len(rows) > 1:
        widths = []
        for r in rows:
            wd = sum(w.width for w in r)
            for i in range(1, len(r)):
                wd += _gap_px(template, r[i - 1], r[i])
            widths.append(wd)
        target = min(max(widths), max_w)
        for r, wd in zip(rows, widths):
            f = max(0.55, min(1.7, target / max(wd, 1.0)))
            for w in r:
                w.size *= f
                w.width *= f

    # ---- hero: a lone strong word owns the frame
    if template == "hero" and len(words) == 1 and words[0].pw.cls >= 1:
        w0 = words[0]
        f = max(1.0, min(1.5, 0.6 * W / max(w0.width, 1.0)))
        w0.size *= f
        w0.width *= f

    # ---- place rows, then fit. Wrapping onto another row comes before shrinking
    # under the size floor: a lead word stays at MIN_WORD_EM of the picture, an aside
    # at MIN_ASIDE_EM. A single word that cannot fit the frame is the exception.
    box_w, box_h = _place_rows(rows, upper, align, template)
    floor = (MIN_ASIDE_EM if template == "aside" else MIN_WORD_EM) * H
    stretch = max((0.2 * w.width * (w.pw.treat or {}).get("track", 1.0) for w in words
                   if (w.pw.sustain and ph.unit == "word") or w.pw.focus == "held"), default=0.0)
    f = 1.0
    if words:
        for _ in range(len(words) + 1):
            f = min(1.0, max_w / max(box_w + stretch, 1.0), max_h / max(box_h, 1.0))
            small = min(w.size for w in words)
            if small * f >= floor * 0.998:
                break
            need = floor / max(small, 1e-3)
            fits_up = ((box_w + stretch) * need <= max_w * 1.02 and box_h * need <= max_h * 1.02)
            if fits_up and f >= 0.998:
                f = need
                break
            if _split_widest_row(rows):
                box_w, box_h = _place_rows(rows, upper, align, template)
                continue
            if fits_up:
                f = need
            break
        if abs(f - 1.0) > 1e-4:
            for w in words:
                w.x *= f
                w.y *= f
                w.size *= f
                w.width *= f
            box_w *= f
            box_h *= f
    lay = Layout(words, box_w, box_h, template, len(rows), align=align)
    lay.pad_r = max((0.2 * w.width for w in words if w.pw.sustain), default=0.0) if align == "left" else 0.0
    return lay
