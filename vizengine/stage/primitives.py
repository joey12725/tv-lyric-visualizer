"""The primitives, as behaviour of one phrase on screen.

A PhraseInst owns a block of damped springs (per word x channel) and turns them into glyph
instances for the field pass each frame. Appear, Join, Stretch, Emphasise and Release are all
just retargeting of those springs: nothing is ever reset, a spring restarts from wherever it is.
"""
from __future__ import annotations

import colorsys
import math

import numpy as np

from . import spring
from .. import trace
from .field import INST_FLOATS
from .fonts import ATLAS_SIZE
from .planner import Rng, emphasis_table
from ..looks import hex_rgb

# word spring channels
GROW, SCALE, DX, DY, K, TRACK, ROT, WIN, POL, SX, FILL = range(11)
NCH = 11
GROW_DEPTH = 0.44        # em of inward bias at grow = 0 (letter fully condensed away)


def lerp(a, b, t):
    return a + (b - a) * t


def radial_dirs(centers, frame):
    """Unit vectors from the screen centre out through each word (y grows downward).

    A word sitting on the centre leaves upward. Words on opposite sides leave opposite ways,
    never along one shared drift vector."""
    centers = np.asarray(centers, dtype=np.float64).reshape(-1, 2)
    W, H = float(frame[0]), float(frame[1])
    d = centers - np.array([W * 0.5, H * 0.5])
    n = np.hypot(d[:, 0], d[:, 1])
    ux = np.divide(d[:, 0], n, out=np.zeros(len(d)), where=n > 1.0)
    uy = np.divide(d[:, 1], n, out=np.full(len(d), -1.0), where=n > 1.0)
    return np.stack([ux, uy], axis=1)


# A near-white payoff is rebuilt on the family's hue. Each reason takes its own step so
# the five treatments are not the same blue line. A warm anchor does not wrap into magenta.
_STROKE_TURN = {"title": 0.00, "theme": 0.12, "held": -0.08, "last": 0.06}
STROKE_FOCUS_TINT = 0.82


def _hsv3(rgb):
    r, g, b = (min(max(float(x), 0.0), 1.0) for x in rgb[:3])
    return colorsys.rgb_to_hsv(r, g, b)


def vivid_stroke_color(rgb, family, reason, pole=0):
    """Focus colour for a stroke look.

    A saturated colour is kept. The light end of a line-art ramp is near-white, which is
    the same ink as a plain word, so it is rebuilt on ``family`` (the ramp's chromatic
    stop) with a turn per reason. A pair goes to either side of that hue.
    """
    h, s, v = _hsv3(rgb)
    hf, sf, _vf = _hsv3(family)
    if s >= 0.42 and v >= 0.35:
        return np.array(colorsys.hsv_to_rgb(h, min(s, 1.0), max(v, 0.86)), dtype=np.float64)
    anchor = h if s >= 0.28 else (hf if sf >= 0.15 else h)
    if reason == "pair":
        turn = 0.16 if float(pole) >= 0.0 else -0.16
    else:
        turn = _STROKE_TURN.get(reason or "", 0.0)
    if anchor < 0.14 and anchor + turn < 0.0:
        turn = abs(turn) if reason == "pair" else 0.0
    return np.array(colorsys.hsv_to_rgb((anchor + turn) % 1.0, 0.80, 0.97), dtype=np.float64)


RADIAL_EM = 5.5          # how far a radially leaving word aims, in em of its own size
GAP_EM = 0.25            # painted gap that must survive a swell, in em of the smaller word
ROW_PAD_EM = 0.08        # vertical air between swollen rows, in em
SCAN_DRAW = 0.18         # a scope beam finishes a word within this, or the word's own length
OVERLAP_CLEAR = 0.15     # an older phrase that shares a box is gone this long after the new one starts
STROKE_FILL = 0.32       # faint interior of a stroke outline, so the line reads on line art
ISOLATE_K = 56.0         # crisp union: letters of two phrases must not melt into one blob


def omega_arrive(duration, zeta):
    """Spring frequency for an entrance that must have ARRIVED after `duration` (on the sung onset).

    Bouncy springs cross their goal exactly at `duration` (the overshoot is the pop, on the beat);
    soft ones are 92 % there, the rest is the settle.
    """
    duration = max(duration, 1e-3)
    if zeta < 0.8:
        return spring.omega_for(duration, zeta)
    return 4.2 / duration


def motion_params(look, dials, beat):
    """Continuous motion parameters from the dials (liquid, punch) and the beat length."""
    L, P = dials["liquid"], dials["punch"]
    ent = min(max(beat * 0.5, 0.08), 0.25) * lerp(1.15, 0.55, P) * lerp(0.9, 1.3, L)
    ent = min(ent, 0.28)
    return {
        "ent": ent,
        "k_hold": lerp(64.0, 40.0, L),
        "k_enter": lerp(26.0, 9.0, L),
        "k_release": lerp(9.0, 3.6, L),
        "z_scale": lerp(1.0, 0.5, P),
        "z_grow": lerp(1.0, 0.62, P),
        "z_move": lerp(0.95, 0.55, 0.5 * (P + L)),
        "pop_from": lerp(0.97, 0.6, P * (1.0 - 0.6 * L)),
        "stagger": lerp(0.05, 0.32, L),
        "carry": lerp(0.08, 0.2, L),
        "slam": P,
        "tau_new": 0.28 + 0.5 * L,
    }


def evaporate_dur(liquid):
    """How long an evaporate release takes, before the short per-word stagger."""
    L = min(1.0, max(0.0, float(liquid)))
    return lerp(1.15, 1.7, L)


def evaporate_clear(liquid):
    """Seconds from the start of an evaporate until the line is out of its slot.

    The last word waits 0.10 s, the fade starts 0.05 s after that, and a critical
    spring is about 10 % from its goal at 0.67 of the 98 % time (0.62 of the
    duration). The pad lets the rise and the ghost finish leaving the slot.
    """
    dur = evaporate_dur(liquid)
    return 0.10 + 0.05 + 0.67 * (dur * 0.62) + 0.18


class PhraseInst:
    def __init__(self, ph, layout, origin, look, dials, beat, t_release, style, colors,
                 caret_from=None, rot=0.0, win_all=False):
        self.ph = ph
        self.lay = layout
        self.look = look
        self.origin = np.array(origin, dtype=np.float64)
        self.beat = beat
        self.t_release = t_release
        self.state = "live"
        self.quick = False              # replaced in place by the next phrase: leave fast
        self.rel_t = 0.0
        self.rel_dur = 1.0
        self.rel_style = look["release"]
        self.style = style              # "ink" | "glass" | "window" | "outline" | "stroke"
        self.colors = colors            # dict: word (rgb), payoff (rgb), payoff2 (rgb), gradient(bool)
        self.rot = rot
        self.rng = Rng(ph.seed ^ 0x5EED)
        self.mp = motion_params(look, dials, beat)
        if style == "stroke":
            # a pen-plotter line, not a liquid bead: high k so neighbours do not fuse into a blob
            self.mp["k_hold"] = 64.0
            self.mp["k_enter"] = 48.0
            self.mp["k_release"] = 36.0
        self.dials = dict(dials)
        gl_ = min(1.0, max(0.0, (dials['liquid'] - 0.4) / 0.4))
        self.glassy = gl_ * gl_ * (3 - 2 * gl_) if style == 'ink' else 0.0
        ws = layout.words
        n = len(ws)
        self.n = n
        self.x = np.zeros((n, NCH))
        self.v = np.zeros((n, NCH))
        self.g = np.zeros((n, NCH))
        self.w = np.full((n, NCH), 10.0)
        self.z = np.ones((n, NCH))
        self.x[:, SCALE] = self.g[:, SCALE] = 1.0
        self.x[:, SX] = self.g[:, SX] = 1.0
        self.x[:, K] = self.g[:, K] = self.mp["k_enter"]
        self.x[:, POL] = self.g[:, POL] = 1.0
        self.w[:, POL] = 11.0
        self.w[:, K] = 9.0
        self.w[:, TRACK] = 5.0
        self.w[:, WIN] = 14.0
        self.w[:, FILL] = 14.0
        self.started = np.zeros(n, bool)
        self.join_amt = np.zeros(n)
        self.slammed = np.zeros(n, bool)
        self.pol_state = np.ones(n)
        self.pol_init = False
        self.emit = 0.0
        self.onset = np.array([w.pw.t for w in ws])
        self.wend = np.array([w.pw.e for w in ws])
        self.emph = np.array([w.pw.emph for w in ws])
        self.cls = np.array([w.pw.cls for w in ws])
        self.size = np.array([w.size for w in ws])
        self.width = np.array([w.width for w in ws])
        self.cap = np.array([w.cap for w in ws])
        self.sustain = np.array([w.pw.sustain for w in ws])
        # Emphasise by meaning: the planner gave at most one focus unit a reason, and the look
        # says how that reason is drawn (planner.DEFAULT_EMPHASIS lists the keys)
        tr = [w.pw.treat or {} for w in ws]
        pole = np.array([float(w.pw.pole) for w in ws])
        self.pole = pole
        self.t_hold = np.array([float(t.get("hold") or 0.0) for t in tr])
        self.t_lit = np.array([float(t.get("lit") or 0.0) for t in tr])
        self.t_track = np.array([float(t.get("track") or 1.0) for t in tr])
        self.t_rise = np.array([float(t.get("rise") or 0.0) for t in tr]) * np.where(pole != 0.0, pole, 1.0)
        if style == "stroke":
            # the default drift is a few pixels on a thin line. A look that sets its own
            # rise (about 0.12 em or more) is left as written.
            mag = np.abs(self.t_rise)
            scale = np.where((pole != 0.0) & (mag > 0.0) & (mag < 0.12), 1.8, 1.0)
            self.t_rise = self.t_rise * scale
        self.t_slam = np.array([float(t.get("slam") or 1.0) for t in tr])
        self.t_pol = np.array([bool(t.get("pol")) for t in tr]) & (pole != 0.0)
        self.held_focus = np.array([w.pw.focus == "held" for w in ws])
        table = emphasis_table(look.get("emphasis"))
        self.wcol = np.tile(np.array(colors["word"], dtype=np.float64), (n, 1))
        self.wcol2 = np.tile(np.array(colors["payoff2"], dtype=np.float64), (n, 1))
        self.wtint = np.full(n, float(colors.get("tint_word", 0.0)))
        self.wgrad = np.zeros(n)
        for i, t in enumerate(tr):
            if not t:
                continue
            which = t.get("color", "payoff")
            if which == "pair":
                rgb = np.array(hex_rgb(table["warm"] if pole[i] >= 0 else table["cool"]))
                self.wcol2[i] = rgb
            elif str(which).startswith("#"):
                rgb = np.array(hex_rgb(which))
            else:
                rgb = np.array(colors.get(which, colors["payoff"]), dtype=np.float64)
            if t.get("color2"):
                c2 = t["color2"]
                self.wcol2[i] = np.array(hex_rgb(c2)) if str(c2).startswith("#") else np.array(colors.get(c2, colors["payoff2"]))
            self.wcol[i] = rgb
            self.wtint[i] = float(colors.get("tint", 0.0)) if t.get("tint") is None else float(t["tint"])
            self.wgrad[i] = (1.0 if colors.get("gradient") else 0.0) if t.get("grad") is None else float(t["grad"])
            if style == "stroke":
                # the outline is the whole drawing. A pale payoff is the same colour as the
                # plain ink, so the focus is pushed to a saturated step of the family.
                vivid = vivid_stroke_color(rgb, colors.get("payoff2", rgb), ws[i].pw.focus, pole[i])
                self.wcol[i] = vivid
                self.wcol2[i] = vivid
                self.wtint[i] = max(self.wtint[i], STROKE_FOCUS_TINT)
        # word centres relative to the box
        self.c0 = np.array([[w.x + w.width * 0.5, w.y - w.cap * w.size * 0.5] for w in ws])
        self.row = np.array([w.row for w in ws])
        ent = self.mp["ent"]
        # Line-level lyrics (no word timing). The words keep their interpolated times, but the
        # phrase runs on its own clock (self.tv): a sweep that moves along the line faster while
        # the voice band is loud and slower while it is quiet, never far from the interpolation.
        #   "sweep": words arrive one by one as the sweep reaches them (soft looks: condensing;
        #            punchy looks: held a moment so that the pop lands on a transient in the audio)
        #   "card":  the phrase lands as one unit (fast cards replaced in place)
        #   "whole": the line forms at once and a light travels along it with the sweep
        self.line_mode = None
        self.reveal = None               # "word": draw each word on left to right (word-timed scan)
        self.events = []
        self.tv = None
        self.wait = np.zeros(n)
        self.punchy = dials["punch"] >= 0.55
        if ph.unit == "line":
            mode = look.get("line_mode", "sweep")
            if layout.template == "card":
                mode = "card"
            # a fast line must not appear as a paragraph: it sweeps on instead
            if mode == "whole" and float(getattr(ph, "wps", 0.0) or 0.0) > 2.4:
                mode = "sweep"
            self.line_mode = mode
            soft = max(0.3, 2.0 * ph.uncertainty, ent * 1.6)
            if mode in ("whole", "scan"):
                # scan is laid out at once, like whole; the beam reveals it (see _scan_reveal)
                span = min(0.55, 0.45 * max(ph.t1 - ph.t0, 0.2))
                u = np.linspace(0.0, 1.0, n) if n > 1 else np.zeros(1)
                self.ent = np.full(n, soft)
                self.start = ph.t0 - soft * 0.8 + u * span
            elif mode == "card":
                self.ent = np.full(n, max(ent, 0.07))
                self.start = ph.t0 - self.ent + 0.035 * np.arange(n)
                self.onset = self.start + self.ent
            else:
                e1 = lerp(soft, max(ent, 0.08), min(1.0, max(0.0, (dials["punch"] - 0.3) / 0.4)))
                self.ent = np.full(n, e1)
                self.start = self.onset - self.ent
        else:
            self.ent = np.minimum(np.full(n, ent), np.maximum(0.06, 0.8 * np.array(
                [w.pw.gap_prev + 0.6 * ent if i else ent for i, w in enumerate(ws)])))
            self.ent = np.maximum(self.ent, 2.0 * (ph.uncertainty - 0.03))
            self.start = self.onset - self.ent
            if look.get("line_mode") == "scan":
                self.reveal = "word"
        if ph.role == "bg" and n > 1:
            # A backing-vocal aside arrives as one small unit, a touch staggered: popping its words
            # one at a time leaves "(word" on screen with the bracket still open.
            first = float(self.start.min())
            step = min(0.05, 0.25 * float(np.min(self.ent)))
            self.start = first + step * np.arange(n)
            self.onset = np.minimum(self.onset, self.start + self.ent)
        if layout.template == "hero" and ph.unit == "word":
            # poster stacks: a bare function word never stands alone at full size; it lands
            # together with the word it leads into
            from .planner import STOP, _norm_word
            for i in range(n - 2, -1, -1):
                if _norm_word(ws[i].pw.text) in STOP and self.start[i + 1] - self.start[i] < 0.7:
                    self.start[i] = self.start[i + 1] - 0.03
                    self.onset[i] = self.onset[i + 1] - 0.03
        self.t_start = float(self.start.min())
        self.overlap_by = None       # song time by which this phrase must have no ink
        self.isolate = False         # another phrase shares this box: no smooth union with it
        # window / fill targets by style
        fill = 1.0
        if style in ("glass", "outline"):
            fill = 0.0
        elif style == "stroke":
            # hollow line art disappears into a wireframe. A faint fill inside the outline
            # keeps the counters open and the stroke as the drawing.
            fill = STROKE_FILL
        for i, w in enumerate(ws):
            win = 0.0
            if style == "window" and (win_all or w.pw.cls >= 2):
                win = 1.0
            f = fill * (1.0 - win)
            if tr[i] and ph.role == "lead":
                # a look may fill its focus word differently: solid among windows, stained glass
                if tr[i].get("win") is not None and style == "window":
                    win = float(tr[i]["win"])
                    f = fill * (1.0 - win)
                if tr[i].get("fill") is not None:
                    f = float(tr[i]["fill"])
            self.g[i, WIN] = self.x[i, WIN] = win
            self.g[i, FILL] = self.x[i, FILL] = f
        # per-glyph static arrays
        gw, gx, gy, gew, geh, gu, uv = [], [], [], [], [], [], []
        self._lglyphs = [lg for w in ws for lg in w.glyphs]
        for i, w in enumerate(ws):
            for lg in w.glyphs:
                g = lg.g
                gw.append(i)
                gx.append((lg.x + g.left, lg.x))            # quad left (em), pen x (em)
                gy.append(lg.y - g.top)                      # quad top relative to baseline (em, y down)
                gew.append(g.ew)
                geh.append(g.eh)
                gu.append(lg.u)
                uv.append((g.u / ATLAS_SIZE, g.v / ATLAS_SIZE, (g.u + g.w) / ATLAS_SIZE,
                           (g.v + g.h) / ATLAS_SIZE))
        self.gw = np.array(gw, dtype=np.int64)
        self.gx = np.array(gx, dtype=np.float64).reshape(-1, 2)
        self.gy = np.array(gy, dtype=np.float64)
        self.gew = np.array(gew, dtype=np.float64)
        self.geh = np.array(geh, dtype=np.float64)
        self.gu = np.array(gu, dtype=np.float64)
        self.guv = np.array(uv, dtype=np.float32).reshape(-1, 4)
        self.ng = len(gw)
        first = self.c0[0] + self.origin
        self.caret = spring.Spring2(caret_from if caret_from is not None
                                    else (first[0] - self.width[0] * 0.5 - self.size[0] * 0.4, first[1]),
                                    w=2 * math.pi / max(beat, 0.3), z=0.6)
        self.drops = []      # release droplets / necks: dicts
        self.necks = []
        for i in range(1, n):
            if self.row[i] == self.row[i - 1]:
                legato = 1.0 - min(1.0, max(0.0, ws[i].pw.gap_prev) / max(0.3 * beat, 0.05))
                if legato > 0.05 and ph.unit == "word" and False:   # superseded by budding (see _start_word)
                    self.necks.append((i - 1, i, legato))
        self.drift_dir = np.array([1.0, 0.25])
        self.frame = (1920.0, 1080.0)   # the stage overwrites this with the real picture size
        # the box other phrases keep clear of includes the room a stretched (held) word will take
        grow = float(np.max(np.where(self.sustain | self.held_focus, 0.2 * self.width * self.t_track, 0.0)))
        left = 0.0 if layout.align == "left" else 0.5 * grow
        self.box = (origin[0] - left, origin[1], layout.w + grow, layout.h)
        self.last_t = None

    def refresh_atlas(self, book):
        """The glyph atlas was wiped: look every rectangle up again (re-uploads what is missing)."""
        if not self.ng:
            return
        uv = np.zeros((self.ng, 4), dtype=np.float32)
        for j, lg in enumerate(self._lglyphs):
            if lg.face is None:
                continue
            g = lg.g = book.glyph(lg.face, lg.gid)
            if not g.empty:
                uv[j] = (g.u / ATLAS_SIZE, g.v / ATLAS_SIZE, (g.u + g.w) / ATLAS_SIZE, (g.v + g.h) / ATLAS_SIZE)
        self.guv = uv

    # ------------------------------------------------------------------ lifecycle
    def _start_word(self, i, late=False):
        mp = self.mp
        ent = max(0.05, self.ent[i] * (0.4 if late else 1.0))
        line = self.ph.unit == "line" and not (self.punchy and self.line_mode != "whole")
        zg = 1.0 if line else mp["z_grow"]
        self.started[i] = True
        self.g[i, GROW] = 1.0
        self.w[i, GROW] = omega_arrive(ent, zg)
        self.z[i, GROW] = zg
        fresh = self.x[i, GROW] < 0.08
        if fresh:
            self.x[i, SCALE] = 0.97 if line else mp["pop_from"]
            self.x[i, K] = mp["k_enter"]
            # inherit the caret: the word arrives from where the line's momentum is
            c = self.c0[i] + self.origin
            off = (self.caret.x - c) / self.size[i]
            carry = mp["carry"] * (0.5 if line else 1.0)
            lim = lerp(0.12, 0.4, self.dials["liquid"])
            off = np.clip(off * carry, -lim, lim)
            self.x[i, DX], self.x[i, DY] = off[0], off[1] * 0.6
            cv = np.clip(self.caret.v / self.size[i] * 0.25, -3.0, 3.0)
            self.v[i, DX], self.v[i, DY] = cv[0], cv[1]
            # Join: on a legato gap the new word buds off the previous one. It starts touching it,
            # both go soft (low k) so their outlines fuse into a neck, and as the word slides to
            # its place the neck stretches and lets go. No extra geometry: the smooth union of the
            # letters themselves makes the neck, so nothing is ever left between the words.
            Lq = min(1.0, max(0.0, (self.dials["liquid"] - 0.55) / 0.25))
            if (self.style != "stroke" and self.line_mode != "whole" and i > 0
                    and self.row[i] == self.row[i - 1] and Lq > 0.0 and self.started[i - 1]):
                legato = 1.0 - min(1.0, max(0.0, self.lay.words[i].pw.gap_prev) / max(0.3 * self.beat, 0.05))
                if self.line_mode is not None:
                    legato = 1.0            # interpolated words have no gaps to speak of
                amt = legato * Lq
                if amt > 0.05:
                    gap = (self.c0[i, 0] - self.width[i] * 0.5) - (self.c0[i - 1, 0] + self.width[i - 1] * 0.5)
                    self.x[i, DX] = -(gap / self.size[i] + 0.05) * amt
                    self.v[i, DX] = 0.0
                    self.x[i, DY] *= 0.3
                    self.join_amt[i] = amt
                    kk = lerp(mp["k_hold"], 11.0, amt)
                    self.x[i, K] = min(self.x[i, K], kk)
                    self.x[i - 1, K] = min(self.x[i - 1, K], kk + 4.0)
        zs = 1.0 if line else mp["z_scale"]
        self.g[i, SCALE] = 1.0
        self.w[i, SCALE] = omega_arrive(ent, zs)
        self.z[i, SCALE] = zs
        zm = mp["z_move"]
        for ch in (DX, DY):
            self.g[i, ch] = 0.0
            self.w[i, ch] = spring.omega_for(ent * 1.25, zm)
            self.z[i, ch] = zm
        if self.join_amt[i] > 0.05:      # the budding word takes a little longer to pull away
            self.w[i, DX] = spring.omega_for(ent * 1.25 + 0.16 * self.join_amt[i], 0.8)
            self.z[i, DX] = 0.8
        self.g[i, K] = mp["k_hold"]
        self.w[i, K] = 5.0 / max(ent + 0.25 * self.join_amt[i], 0.06)
        self.z[i, K] = 1.0
        w = self.lay.words[i]
        c = self.c0[i] + self.origin
        self.caret.g = np.array([c[0] + self.width[i] * 0.5 + self.size[i] * 0.25, c[1]])

    def rel_len(self):
        """Roughly how long this phrase's own release takes (s)."""
        L = self.dials["liquid"]
        return {"drift": lerp(0.8, 1.5, L), "collapse": 0.42, "smear": 0.36, "evaporate": evaporate_dur(L),
                "melt": 0.95}.get(self.rel_style, 0.45)

    def begin_release(self, style=None):
        if self.state != "live":
            return
        self.state = "releasing"
        self.rel_t = 0.0
        style = style or self.rel_style
        # drift: "radial" flies each word away from the screen centre. A sideways smear
        # (or the one shared drift vector) would leave them all sliding the same way.
        self._radial = self.look.get("drift") == "radial"
        if self._radial and style in ("drift", "smear"):
            style = "drift"
        self.rel_style = style
        mp = self.mp
        L = self.dials["liquid"]
        n = self.n
        self.g[:, K] = mp["k_release"]
        self.w[:, K] = 7.0
        cen = (self.c0 * self.width[:, None]).sum(0) / max(self.width.sum(), 1e-3)
        u = (np.arange(n) / max(n - 1, 1)) if n > 1 else np.zeros(1)
        self.rel_delay = np.zeros(n)
        # a brief hold: the focus stays a moment after the words around it have let go (only
        # when nothing is about to arrive in its place)
        hold = self.t_hold - float(self.t_hold.min())
        if self.quick or getattr(self, "handoff", False) or getattr(self, "avail", 1e9) < 1.2 or style == "soft":
            hold = np.zeros(n)
        if style == "drift":
            dur = lerp(0.8, 1.5, L)
            self.rel_delay = u * dur * 0.3
            self.w[:, GROW] = spring.omega_for(dur * 0.62, 1.0)
            self.z[:, GROW] = 1.0
            if self._radial:
                # per word, so a line does not smear off along one shared vector.
                # smear_unit (a whole line on one radial) is only for a slow drift.
                # A smear has to fly: sharing the centroid parks a centred line on
                # one short vector and the words fade where they sit.
                dirs = radial_dirs(self.c0 + self.origin, self.frame)
                fast = self.look.get("release") == "smear"
                if self.look.get("smear_unit") and not fast:
                    cen = (self.c0 + self.origin).mean(axis=0)
                    one = radial_dirs(cen.reshape(1, 2), self.frame)[0]
                    dirs = np.repeat(one.reshape(1, 2), n, axis=0)
                    self.rel_delay = np.zeros(n)
                reach = RADIAL_EM * (1.25 if fast else 1.0)
                self.g[:, DX] = dirs[:, 0] * reach
                self.g[:, DY] = dirs[:, 1] * reach
                self.rel_g = {TRACK: 0.35}
                self._fly_hold = None
                if fast:
                    # accelerate outward and grow, and stay readable until the motion is obvious
                    dur = 0.68
                    self.rel_style = "smear"
                    self.rel_delay = np.zeros(n)
                    self.g[:, SCALE] = 1.7
                    self.w[:, SCALE] = 3.4
                    self.z[:, SCALE] = 0.9
                    self.w[:, GROW] = spring.omega_for(0.36, 1.0)
                    self._fly_hold = 0.32
                    for ch in (DX, DY):
                        self.w[:, ch] = 2.7
                        self.z[:, ch] = 0.70
                    self.w[:, TRACK] = 1.6
                    self.z[:, TRACK] = 1.0
                else:
                    for ch in (DX, DY):
                        self.w[:, ch] = 4.5
                        self.z[:, ch] = 1.0
                    self.w[:, TRACK] = 1.6
                    self.z[:, TRACK] = 1.0
            else:
                self.rel_g = {DX: self.drift_dir[0] * 1.5, DY: self.drift_dir[1] * 1.5, TRACK: 0.5}
                for ch in (DX, DY, TRACK):
                    self.w[:, ch] = 1.6
                    self.z[:, ch] = 1.0
            self.rel_grow_delay = dur * 0.18 if getattr(self, "_fly_hold", None) is None else self._fly_hold
        elif style == "collapse":
            dur = 0.42
            self.w[:, GROW] = spring.omega_for(0.24, 1.0)
            self.z[:, GROW] = 1.0
            # the words thin from the first frame and are drawn together more slowly than they
            # thin: pulled in fast at full weight they sat on top of each other, still readable,
            # as one line set without spaces
            pull = (cen[None, :] - self.c0) / self.size[:, None] * 0.42
            self.g[:, DX] = pull[:, 0]
            self.g[:, DY] = pull[:, 1]
            for ch in (DX, DY):
                self.w[:, ch] = 9.0
                self.z[:, ch] = 1.0
            self.g[:, SCALE] = 0.82
            self.w[:, SCALE] = 14.0
            self.z[:, SCALE] = 1.0
            self.rel_g = {}
            self.rel_grow_delay = 0.0
            self._spawn_drops(cen)
        elif style == "smear":
            dur = 0.36
            sgn = 1.0 if (self.ph.idx % 2 == 0) else -1.0
            self.smear_sign = sgn
            self.w[:, GROW] = spring.omega_for(0.28, 1.0)
            self.z[:, GROW] = 1.0
            self.g[:, DX] = sgn * 1.6
            self.w[:, DX] = 13.0
            self.z[:, DX] = 1.0
            self.g[:, SX] = 2.6
            self.w[:, SX] = 16.0
            self.z[:, SX] = 1.0
            self.g[:, K] = 7.0
            self.rel_g = {}
            self.rel_grow_delay = 0.05
        elif style == "evaporate":
            # Rise about a line and thin out together. A 0.3 em lift at a slow spring
            # used to fade the words where they stood, so the next line appeared beside them.
            dur = evaporate_dur(L)
            self.rel_delay = u * 0.10
            self.w[:, GROW] = spring.omega_for(dur * 0.62, 1.0)
            self.z[:, GROW] = 1.0
            self.rel_g = {DY: -1.4, TRACK: 0.12}
            self.w[:, DY] = spring.omega_for(dur * 0.48, 1.0)
            self.z[:, DY] = 1.0
            self.w[:, TRACK] = 1.8
            self.rel_grow_delay = 0.05
        elif style == "melt":
            dur = 0.95
            self.rel_delay = u * 0.15
            self.w[:, GROW] = spring.omega_for(0.6, 1.0)
            self.z[:, GROW] = 1.0
            self.rel_g = {DY: 0.28}
            self.w[:, DY] = 2.5
            self.z[:, DY] = 1.0
            self.rel_grow_delay = 0.08
        else:   # "soft": seek / look change / lyrics off
            dur = 0.45
            self.w[:, GROW] = spring.omega_for(0.32, 1.0)
            self.z[:, GROW] = 1.0
            self.rel_g = {}
            self.rel_grow_delay = 0.0
        avail = getattr(self, "avail", 1e9) * (1.0 if self.look.get("anchor") in ("fixed", "section") else 1.6)
        flying = bool(getattr(self, "_radial", False) and self.look.get("release") == "smear")
        if (self.quick or avail < dur) and style not in ("soft", "evaporate") and not flying:
            # replaced in place: same gesture, compressed so the newcomer has the spot to itself.
            # evaporate is not crushed: a short fade stays in the slot. The next line waits.
            q = min(1.0, (0.26 if self.quick else max(avail, 0.3)) / dur)
            dur *= q
            self.rel_delay = self.rel_delay * q
            self.rel_grow_delay *= q
            self.w[:, GROW] = self.w[:, GROW] / q
            for ch in (DX, DY, TRACK, SX, SCALE):
                self.w[:, ch] = np.maximum(self.w[:, ch], 1.0) / max(q, 0.25) if q < 1.0 else self.w[:, ch]
        self.rel_delay = self.rel_delay + hold
        self.rel_dur = dur + float(self.rel_delay.max())
        self.emit_peak = {"drift": 1.0, "collapse": 0.8, "smear": 1.0, "evaporate": 0.6,
                          "melt": 0.8}.get(style, 0.25)
        if self.style == "stroke":
            # the wake of a stroke is a faint trace, not a second filled copy of the word
            self.emit_peak *= 0.2

    def _spawn_drops(self, cen):
        r = self.rng
        s = float(self.size.max())
        c = cen + self.origin
        for _ in range(6):
            a = r.range(0, 2 * math.pi)
            sp = r.range(2.2, 5.0) * s
            self.drops.append({"p": np.array([c[0] + math.cos(a) * self.lay.w * 0.2,
                                              c[1] + math.sin(a) * self.lay.h * 0.2]),
                               "v": np.array([math.cos(a) * sp, math.sin(a) * sp * 0.7 - 0.4 * s]),
                               "r": r.range(0.035, 0.08) * s, "age": -0.08, "life": r.range(0.22, 0.38)})

    def _trace(self, kind, i, t_song):
        pw = self.lay.words[i].pw
        trace.event(kind, s=round(float(t_song), 4), ph=int(self.ph.idx), i=int(i), t=round(float(pw.t), 4),
                    on=round(float(self.onset[i]), 4), unit=self.ph.unit, role=self.ph.role,
                    mode=self.line_mode, fresh=self.last_t is not None)

    # ------------------------------------------------------------------ per frame
    def _sweep_clock(self, t, dt, feats):
        """The phrase's own clock for line-level lyrics (see __init__)."""
        t0, t1 = self.ph.t0, self.ph.t1
        dur = max(t1 - t0, 0.3)
        if t < t0 or self.line_mode in (None, "card"):
            self.tv = t
            return t
        nom = min(t, t1 + 2.0)
        if self.tv is None or self.tv < t0 or dt <= 0:
            self.tv = nom
        f = feats or {}
        g = 1.0
        if f.get("has_audio"):
            g = min(max(0.3 + 1.4 * float(f.get("mid", 0.5)), 0.3), 1.8)
        remaining = max(t1 - self.tv, 0.0)
        left = max(t1 - t, 0.2)
        self.tv += dt * g * min(remaining / left, 2.5) if t < t1 else dt * 2.0
        back = min(0.18, 0.12 * dur)
        fwd = min(0.12, 0.08 * dur)
        # a clear onset catches a lagging word up, once per hit, instead of waiting the lag out
        onset = float(f.get("onset", 0.0)) if f.get("has_audio") else 0.0
        if onset > 0.5 and self.tv < nom - 0.05 and not getattr(self, "_onset_step", False):
            self.tv = min(self.tv + 0.12, nom)
            self._onset_step = True
        elif onset < 0.35:
            self._onset_step = False
        self.tv = min(max(self.tv, nom - back), nom + fwd)
        return self.tv

    def update(self, t, dt, lum_at, bass=0.0, feats=None):
        ws = self.lay.words
        mp = self.mp
        t_song = t
        self._drive_overlap_clear(t_song)
        if self.line_mode is not None:
            t = self._sweep_clock(t, dt, feats)
        if self.state == "live":
            hit = bool(feats) and feats.get("has_audio") and float(feats.get("onset", 0.0)) > 0.4
            for i in range(self.n):
                if not self.started[i] and t >= self.start[i]:
                    if (self.line_mode == "sweep" and self.punchy and feats and feats.get("has_audio")
                            and not hit and self.wait[i] < 0.2 and t < self.start[i] + 0.5):
                        self.wait[i] += dt          # hold the pop for the next transient
                        continue
                    if self.line_mode == "sweep" and self.wait[i] > 0.0:
                        self.onset[i] = t + self.ent[i]
                    self._start_word(i, late=(t - self.start[i]) > self.ent[i] + 0.05 and self.wait[i] <= 0.0)
                    if trace.ON:
                        self._trace("start", i, t_song)
                if self.started[i] and not self.slammed[i] and t >= self.onset[i]:
                    self.slammed[i] = True
                    if trace.ON:
                        self._trace("land", i, t_song)
                    if self.last_t is not None and t - self.onset[i] < 0.15 and self.ph.role == "lead" \
                            and (self.cls[i] >= 2 or self.emph[i] > 0.6 or (self.n == 1 and self.emph[i] > 0.4)):
                        self.events.append((i, float(self.emph[i])))     # the picture answers (a ripple)
                    if (self.ph.unit == "word" or (self.punchy and self.line_mode != "whole")) \
                            and self.last_t is not None and t - self.onset[i] < 0.1:
                        # Emphasise: a short slam landing on the sung onset
                        amt = mp["slam"] * (0.25 + 1.5 * self.emph[i]) * (0.6 + 0.6 * min(self.cls[i], 2)) \
                            * self.t_slam[i]
                        self.v[i, SCALE] += amt * 2.2
                    # held words: Stretch
                if self.started[i] and ((self.sustain[i] and self.ph.unit == "word") or self.held_focus[i]):
                    held = t >= self.onset[i] + 0.2 and t <= self.wend[i] + 0.05
                    dur = max(self.wend[i] - self.onset[i], 0.3 if self.ph.unit == "word" else 1.2)
                    # a held word chosen as the focus stretches further (the look's "track").
                    # dry line-art looks would otherwise barely move it.
                    wet = 0.5 + 0.5 * self.dials["liquid"]
                    if self.held_focus[i]:
                        wet = max(wet, 0.8)
                    amt = min(1.0, (dur - 0.4) / 1.4) * wet * self.t_track[i]
                    self.g[i, TRACK] = amt if held else amt * 0.35
                    self.w[i, TRACK] = 3.0 / max(dur * 0.5, 0.3) if held else 4.0
                    if t >= self.onset[i]:
                        self.g[i, DY] = (-0.07 * amt if held else -0.02 * amt) - self.t_rise[i]
                        self.w[i, DY] = 4.0
                        self.z[i, DY] = 0.8
                elif self.started[i] and self.t_rise[i] != 0.0 and t >= self.onset[i] + 0.08:
                    # a mirrored pair: one word drifts up, the other down, slowly
                    self.g[i, DY] = -self.t_rise[i]
                    self.w[i, DY] = 3.0
                    self.z[i, DY] = 1.0
            # polarity from the picture under each word, with hysteresis
            # one polarity per phrase (from the mean under its words): a phrase that is half light
            # and half dark, or caught mid-flip as grey, reads worse than either
            lums = [lum_at(self.c0[i, 0] + self.origin[0], self.c0[i, 1] + self.origin[1],
                           self.width[i], self.cap[i] * self.size[i]) for i in range(self.n)]
            known = [v for v in lums if v is not None and not isinstance(v, tuple)]
            mean_lum = sum(known) / len(known) if known else None
            # thin bright lines on a dark field have a low mean and cut light ink: test the peak
            try:
                bx, by, bw, bh = self.box
                peak = lum_at(bx + bw * 0.5, by + bh * 0.5, bw, bh, peak=True)
            except TypeError:
                peak = None
            if isinstance(peak, tuple) and peak[0] is not None and peak[1] - peak[0] > 0.25:
                mean_lum = peak[1]
            for i in range(self.n):
                lum = mean_lum
                if lum is None:
                    continue
                if not self.pol_init:
                    self.pol_state[i] = 0.0 if lum > 0.66 else 1.0
                    self.x[i, POL] = self.pol_state[i]
                elif self.pol_state[i] > 0.5 and lum > 0.72:
                    self.pol_state[i] = 0.0
                elif self.pol_state[i] < 0.5 and lum < 0.58:
                    # back to light ink early: dark ink on a mid-dark picture is the worse error
                    self.pol_state[i] = 1.0
                self.g[i, POL] = self.pol_state[i]
                if self.t_pol[i]:          # a mirrored pair in opposite ink: one light, one dark
                    self.g[i, POL] = 1.0 if self.pole[i] > 0 else 0.0
            if lum_at(0, 0, 1, 1) is not None:
                self.pol_init = True
            self.emit = 0.0
            if t_song >= self.t_release:
                # a phrase followed closely by the next one leaves in the time it has
                self.avail = self.ph.next_t0 - t_song - 0.15
                self.begin_release()
        if self.state == "releasing":
            self.rel_t += dt
            rt = self.rel_t
            for i in range(self.n):
                lt = rt - self.rel_delay[i]
                if lt >= 0:
                    for ch, val in self.rel_g.items():
                        self.g[i, ch] = val
                    if lt >= self.rel_grow_delay:
                        self.g[i, GROW] = 0.0
            self.emit = self.emit_peak * min(1.0, rt / 0.08) * max(0.0, 1.0 - rt / (self.rel_dur * 1.05))
            if rt > self.rel_dur + 0.15 and float(self.x[:, GROW].max()) < 0.04:
                self.state = "dead"
            elif rt > self.rel_dur + 1.5:
                self.state = "dead"
        if dt > 0:
            self.x, self.v = spring.step(self.x, self.v, self.g, self.w, self.z, dt)
            self.caret.update(dt)
            for d in self.drops:
                d["age"] += dt
                if d["age"] > 0:
                    d["p"] = d["p"] + d["v"] * dt
                    d["v"] = d["v"] * math.exp(-3.5 * dt) + np.array([0.0, 900.0 * dt])
            self.drops = [d for d in self.drops if d["age"] < d["life"]]
        if self.overlap_by is not None and t_song >= self.overlap_by - 1e-4:
            self.x[:, GROW] = np.minimum(self.x[:, GROW], 0.02)
            self.v[:, GROW] = 0.0
        self.last_t = t_song

    def centers(self):
        """Word centres in px. Stretch and any scale above 1 push row-neighbours apart.

        A SCALE spring grows a word about its own centre. The extra width (and the
        TRACK stretch) is given back as space, and a painted gap is kept at GAP_EM.
        A swell that would land on the row above or below pushes those rows apart.
        """
        c = (self.c0 + self.origin).copy()
        if self.n == 0:
            return c
        tr = 1.0 + 0.2 * np.maximum(self.x[:, TRACK], 0.0)
        sc = np.maximum(self.x[:, SCALE], 0.05)
        sx = np.maximum(self.x[:, SX], 0.2)
        # visual width is layout width * track * scale * sx. The extra, shared the way
        # TRACK already was, leaves the layout gap intact when a word swells.
        extra = np.maximum(tr * sc * sx - 1.0, 0.0) * self.width
        if np.any(extra > 0.0):
            for r in np.unique(self.row):
                idx = np.nonzero(self.row == r)[0]
                e = extra[idx]
                tot = float(e.sum())
                acc = np.cumsum(e) - e * 0.5
                shift = acc - (tot * 0.5 if self.lay.align != "left" else 0.0)
                c[idx, 0] += shift
        half = 0.5 * self.width * tr * sc * sx
        for r in np.unique(self.row):
            idx = np.nonzero(self.row == r)[0]
            if len(idx) < 2:
                continue
            order = idx[np.argsort(c[idx, 0], kind="mergesort")]
            nudge = np.zeros(len(order))
            for i in range(len(order) - 1):
                a, b = order[i], order[i + 1]
                gap = (c[b, 0] - half[b]) - (c[a, 0] + half[a])
                need = GAP_EM * min(float(self.size[a]), float(self.size[b]))
                if gap < need:
                    nudge[i + 1:] += need - gap
            if self.lay.align != "left":
                nudge = nudge - float(nudge.mean())
            c[order, 0] += nudge
        # vertical: a swollen word must not paint over the row above or below it
        half_y = 0.5 * self.cap * self.size * sc
        rows = list(np.unique(self.row))
        rows.sort(key=lambda r: float(np.mean(c[self.row == r, 1])))
        for ra, rb in zip(rows, rows[1:]):
            ia = np.nonzero(self.row == ra)[0]
            ib = np.nonzero(self.row == rb)[0]
            bot = float(np.max(c[ia, 1] + half_y[ia]))
            top = float(np.min(c[ib, 1] - half_y[ib]))
            pad = ROW_PAD_EM * min(float(np.min(self.size[ia])), float(np.min(self.size[ib])))
            overlap = bot + pad - top
            if overlap > 0.0:
                c[ia, 1] -= overlap * 0.5
                c[ib, 1] += overlap * 0.5
        return c

    def paints(self):
        """True while any started letter still contributes ink to the field.

        GROW near 0 pushes the distance past the field's fade, which is no ink.
        """
        if self.state == "dead" or self.n == 0 or not np.any(self.started):
            return False
        p = np.clip(self.x[:, GROW], 0.0, 1.0)
        bias = -GROW_DEPTH * np.power(1.0 - p, 2.6)
        return bool(np.any(self.started & (bias > -0.26)))

    def arm_overlap_clear(self, by):
        """Be gone (no ink) by ``by`` song-seconds. The nearer deadline wins."""
        by = float(by)
        if self.overlap_by is None or by < self.overlap_by:
            self.overlap_by = by
            self._overlap_retarget = False

    def _drive_overlap_clear(self, t):
        """Once the new phrase is about to show, finish leaving inside OVERLAP_CLEAR."""
        if self.overlap_by is None or t < self.overlap_by - OVERLAP_CLEAR:
            return
        if self.state == "live":
            self.t_release = min(float(self.t_release), float(t))
            radial = self.look.get("drift") == "radial" and self.look.get("release") == "smear"
            self.quick = not radial
            self.avail = 0.0
            self.begin_release(None if radial else "soft")
        if self.state != "releasing" or getattr(self, "_overlap_retarget", False):
            return
        self._overlap_retarget = True
        self.rel_delay[:] = 0.0
        self.rel_grow_delay = 0.0
        self.g[:, GROW] = 0.0
        left = max(float(self.overlap_by) - float(t), 0.05)
        self.w[:, GROW] = spring.omega_for(max(left * 0.70, 0.05), 1.0)
        self.z[:, GROW] = 1.0
        self.g[:, K] = ISOLATE_K
        self.w[:, K] = 28.0
        self.x[:, K] = np.maximum(self.x[:, K], ISOLATE_K)

    def _scan_reveal(self, out, ng, t, gw):
        """Hide glyphs the beam has not reached, and mark the leading edge.

        Each word draws on at its own onset, over at most SCAN_DRAW seconds (or the
        word's own length, when that is shorter), and is complete while it is sung.
        A line-timed scan follows the sweep clock. Column 10 is the SDF bias: a large
        negative value keeps the letter out of the field."""
        clock = float(t)
        if self.line_mode == "scan" and self.tv is not None:
            clock = float(self.tv)
        on = self.onset[gw]
        span = np.minimum(SCAN_DRAW, np.maximum(self.wend[gw] - on, 1e-3))
        cursor = np.clip((clock - on) / span, 0.0, 1.0)
        ahead = (clock + 1e-4 < on) | (self.gu > cursor + 0.035)
        complete = cursor >= 0.999
        edge = (~ahead) & (~complete) & (np.abs(self.gu - cursor) <= 0.10)
        out[:ng, 10] = np.where(ahead, -1.05, out[:ng, 10])
        out[:ng, 16] = np.where(ahead, 0.0, out[:ng, 16])
        out[:ng, 17] = np.where(ahead, 0.0, out[:ng, 17])
        out[:ng, 13] = np.where(edge, np.maximum(out[:ng, 13], 1.55), out[:ng, 13])

    def instances(self, t, wobble_t):
        """Glyph (and droplet) instances for the field pass: (N, INST_FLOATS) float32."""
        ng = self.ng
        nd = len(self.drops) + 2 * len(self.necks)
        out = np.zeros((ng + nd, INST_FLOATS), dtype=np.float32)
        x = self.x
        mp = self.mp
        col = self.colors
        cen = self.centers()
        gw = self.gw
        if ng:
            size = self.size[gw]
            sc = np.maximum(x[gw, SCALE], 0.05)
            sx = np.maximum(x[gw, SX], 0.2)
            tr = 1.0 + 0.2 * np.maximum(x[gw, TRACK], 0.0)
            wid = self.width[gw] * tr
            # local, unrotated, relative to the word centre (px)
            lx = (self.gx[:, 1] * tr + (self.gx[:, 0] - self.gx[:, 1])) * size - wid * 0.5
            ly = self.cap[gw] * size * 0.5 + self.gy * size
            # slow wobble on held words (Stretch)
            wob = np.maximum(x[gw, TRACK], 0.0) * 0.035 * size * np.sin(wobble_t * 2.4 + self.gu * 5.0 + gw)
            ly = ly + wob
            lx = lx * sc * sx
            ly = ly * sc
            w_px = self.gew * size * sc * sx
            h_px = self.geh * size * sc
            rot = x[gw, ROT] + self.rot
            cr, sr = np.cos(rot), np.sin(rot)
            cx = cen[gw, 0] + x[gw, DX] * size
            cy = cen[gw, 1] + x[gw, DY] * size
            out[:ng, 0] = cx + cr * lx - sr * ly
            out[:ng, 1] = cy + sr * lx + cr * ly
            out[:ng, 2] = cr * w_px
            out[:ng, 3] = sr * w_px
            out[:ng, 4] = -sr * h_px
            out[:ng, 5] = cr * h_px
            out[:ng, 6:10] = self.guv
            # Appear: per-letter grow with a left-to-right stagger inside the word
            st = mp["stagger"]
            G = x[gw, GROW]
            gl = np.clip((G * (1.0 + st) - st * self.gu), -0.2, 1.25)
            gl = np.where(G > 1.0, G, gl)
            nw = self._newness(t)
            kk = np.clip(x[gw, K], 3.0, 64.0)
            p = np.clip(gl, 0.0, 1.0)
            # liquid looks: a word arrives as a refractive droplet that contracts into its letters
            ge = self.glassy
            ink = np.where(p < 0.35, 0.0, np.clip((p - 0.35) / 0.5, 0.0, 1.0))
            ink = ink * ink * (3.0 - 2.0 * ink)
            bump = 0.085 * ge * np.sin(np.pi * np.clip(p, 0.0, 1.0)) ** 1.5
            bias = -GROW_DEPTH * (1.0 - p) ** 2.6 + bump + 0.02 * np.maximum(gl - 1.0, 0.0) * 4.0
            # low k inflates neighbours (that is the neck); pull the outline in to compensate
            bias = bias - 0.75 * (1.0 / kk - 1.0 / mp["k_hold"]).clip(0.0, 0.2)
            out[:ng, 10] = bias + 0.010 * self.emph[gw] * nw[gw]
            out[:ng, 11] = np.maximum(kk, ISOLATE_K) if self.isolate else kk
            out[:ng, 12] = size * sc
            out[:ng, 13] = nw[gw]
            out[:ng, 14] = self.emph[gw]
            out[:ng, 15] = np.clip(x[gw, WIN], 0.0, 1.0)
            fill = np.clip(x[gw, FILL], 0.0, 1.0)
            out[:ng, 16] = fill * (1.0 - ge + ge * ink)
            glass_amt = np.maximum(1.0 if self.style == "glass" else 0.0, ge * (1.0 - ink) * fill)
            out[:ng, 17] = self.emit
            # colour, tint and gradient per word: plain words are ink, the focus as its reason says
            out[:ng, 18:21] = self.wcol[gw]
            out[:ng, 21] = np.clip(x[gw, POL], 0.0, 1.0)
            out[:ng, 22] = 0.0
            out[:ng, 23] = cy - self.cap[gw] * size * 0.55
            out[:ng, 24] = 1.0 / np.maximum(self.cap[gw] * size * 1.1, 1.0)
            out[:ng, 26:29] = self.wcol2[gw]
            out[:ng, 29] = self.wgrad[gw]
            out[:ng, 30] = self.wtint[gw]
            out[:ng, 31] = glass_amt
            if self.line_mode == "scan" or self.reveal == "word":
                self._scan_reveal(out, ng, t, gw)
        j = ng
        # Join: a neck between legato neighbours while the newer word is fresh
        for (a, b, legato) in self.necks:
            age = t - self.onset[b]
            L = self.dials["liquid"]
            gb = min(max(x[b, GROW], 0.0), 1.0)
            # the neck forms as the new word arrives and thins out over the next few hundred ms,
            # like two droplets that touched and are pulling apart
            strength = legato * min(1.0, max(0.0, (L - 0.72) / 0.1)) * min(x[a, GROW], 1.0) * min(1.0, 2.2 * gb)
            if self.state == "live":
                strength *= math.exp(-max(age - 0.04, 0.0) / (0.05 + 0.13 * L * L))
            elif self.rel_style not in ("collapse", "melt"):
                strength = 0.0          # drifting / evaporating words part company, no beads between them
            if strength > 0.05 and self.started[b]:
                s = 0.5 * (self.size[a] + self.size[b])
                xa = cen[a, 0] + x[a, DX] * self.size[a] + self.width[a] * 0.5 * x[a, SCALE]
                xb = cen[b, 0] + x[b, DX] * self.size[b] - self.width[b] * 0.5 * x[b, SCALE]
                px = 0.5 * (xa + xb)
                py = 0.5 * (cen[a, 1] + x[a, DY] * self.size[a] + cen[b, 1] + x[b, DY] * self.size[b])
                py += 0.05 * s * math.sin(wobble_t * 1.7 + a)
                gapw = max(xb - xa, 0.1 * s)
                # a liquid bridge: one tongue from each word. While the join is fresh they overlap in
                # the gap; then the bridge snaps in the middle and each tongue retracts into its own
                # word (never a detached bead or a dash left floating between them)
                reach = (0.5 * gapw + 0.05 * s) * min(1.0, strength * 1.5)
                hh = s * 0.085 * min(1.0, 0.3 + strength)
                for ex, wi in ((xa - 0.03 * s, a), (xb + 0.03 * s, b)):
                    self._disc(out[j], ex, py, hh, 0.0,
                               max(min(x[a, K], x[b, K]), 8.0), x[wi], col, 0.0, wi)
                    fx, fy = (reach + 0.03 * s) * (5.0 / 3.0), hh * (5.0 / 3.0)
                    out[j, 0], out[j, 1] = ex - fx, py - fy
                    out[j, 2], out[j, 5] = 2 * fx, 2 * fy
                    if self.style == "ink":
                        out[j, 31] = 0.0    # the neck is the same ink as the words it joins
                    j += 1
        for d in self.drops:
            if d["age"] <= 0:
                continue
            life = 1.0 - d["age"] / d["life"]
            self._disc(out[j], d["p"][0], d["p"][1], d["r"], -0.42 * (1.0 - life) ** 1.5, 8.0,
                       self.x[0], col, self.emit, 0)
            j += 1
        return out[:j]

    def _disc(self, row, px, py, rad, bias, k, xw, col, emit, wi):
        half = rad * (1.0 + 2.0 * 0.3333)
        row[0], row[1] = px - half, py - half
        row[2], row[3] = 2 * half, 0.0
        row[4], row[5] = 0.0, 2 * half
        row[10] = bias
        row[11] = max(3.0, min(64.0, k))
        row[12] = 2.0 * rad
        row[13] = 0.0
        row[14] = 0.0
        row[15] = min(max(xw[WIN], 0.0), 1.0)
        row[16] = min(max(xw[FILL], 0.0), 1.0)
        row[17] = emit
        row[18:21] = col["word"]
        row[21] = min(max(xw[POL], 0.0), 1.0)
        row[22] = 1.0
        row[30] = col.get("tint_word", 0.0)
        row[31] = 1.0 if self.style == "glass" else 0.0

    def _newness(self, t):
        """Newest-word highlight: rises through the entrance, decays after the onset."""
        tau = self.mp["tau_new"]
        on = self.onset
        rise = np.clip((t - self.start) / np.maximum(self.ent, 1e-3), 0.0, 1.0)
        if self.line_mode == "whole":
            # a light travelling along the line with the sweep: the word being sung is at full
            # strength, the ones already sung sit back a little, the ones to come sit back further
            tv = self.tv if self.tv is not None else t
            dur = np.maximum(self.wend - on, 0.15)
            u = (tv - on) / dur
            nw = np.where(u < 0.0, 0.0, np.where(u <= 1.0, 1.0, 0.35 + 0.65 * np.exp(-(u - 1.0) * dur / 0.5)))
            nw = np.maximum(nw, np.exp(-np.square(np.minimum(u, 0.0) * dur / 0.12)))
        else:
            if self.line_mode is not None and self.tv is not None:
                t = self.tv
            hold = np.where(self.sustain, np.clip((self.wend - t) / 0.2, 0.0, 1.0) * 0.5, 0.0)
            dec = np.exp(-np.maximum(t - on, 0.0) / tau)
            nw = rise * np.maximum(dec, hold * (t >= on))
        # the focus stays lit while the words around it settle back
        nw = np.maximum(nw, self.t_lit * np.clip((t - on) / 0.15 + 1.0, 0.0, 1.0))
        if self.state == "releasing":
            nw = nw * np.maximum(0.0, 1.0 - np.maximum(self.rel_t - self.rel_delay, 0.0) * 4.0)
        return nw * self.started

    def contains(self, x, y, pad=0.0):
        bx, by, bw, bh = self.box
        return bx - pad <= x <= bx + bw + pad and by - pad <= y <= by + bh + pad
