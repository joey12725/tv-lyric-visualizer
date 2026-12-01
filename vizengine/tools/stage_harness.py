"""Stage harness: render stills, contact sheets and transition strips of any look WITHOUT projectM.

Visuals A and B are animated procedural stand-ins; the lyric is a built-in ORIGINAL test text
with word timings, sections and beats (a held word, a fast passage, a backing-vocal aside and a
chorus with a repeated hook).

Examples (from the repo root):
  .venv/bin/python -m vizengine.tools.stage_harness --look tidewater --bg plasma --start 4 --seconds 12 --every 1 --sheet
  .venv/bin/python -m vizengine.tools.stage_harness --look rapids --bg kaleido --strip 8 --at 25.2
  .venv/bin/python -m vizengine.tools.stage_harness --look all --bench
  .venv/bin/python -m vizengine.tools.stage_harness --look all --check
"""
from __future__ import annotations

import argparse
import math
import os
import sys
import time

import moderngl
import numpy as np
from PIL import Image

from ..looks import LOOKS
from ..stage import Stage
from ..stage.glutil import NOISE_GLSL, Quad

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

BPM = 100.0
BEAT = 60.0 / BPM
BAR = 4 * BEAT


# --------------------------------------------------------------------------- test song (original text)
def _line(t, items, role="lead"):
    """items: (word, beats, [flags], [emph]) - words run back to back unless a "_" rest is given."""
    words = []
    cur = t
    for it in items:
        w, beats = it[0], it[1]
        flags = list(it[2]) if len(it) > 2 and it[2] else []
        dur = beats * BEAT
        if w != "_":
            d = {"w": w, "t": round(cur, 3), "e": round(cur + dur * (0.96 if "sustain" in flags else 0.82), 3),
                 "conf": 0.95, "flags": flags}
            if len(it) > 3:
                d["emph"] = it[3]
            words.append(d)
        cur += dur
    return {"t": words[0]["t"], "e": words[-1]["e"], "role": role, "words": words}


def test_score(tier="word"):
    L = []
    v = 2 * BAR                                   # verse starts after a 2-bar intro
    L.append(_line(v, [("Paper", 1), ("lanterns", 1.5), ("on", .5), ("the", .5), ("water", 2)]))
    L.append(_line(v + 2 * BAR, [("carry", 1), ("what", .5), ("I", .5), ("couldn't", 1), ("say", 2.5, ["sustain"])]))
    L.append(_line(v + 4 * BAR, [("Every", 1), ("window", 1.5), ("holds", 1), ("a", .5), ("morning", 2)]))
    L.append(_line(v + 6 * BAR, [("waiting", 4, ["sustain"]), ("_", .5), ("for", .5), ("the", .5), ("grey", 1), ("to", .5), ("break", 1.5)]))
    L.append(_line(v + 7 * BAR + 1.5 * BEAT, [("(slowly", 1), ("now)", 1.5)], role="bg"))
    p = v + 8 * BAR                               # fast passage, ~5 words/s
    fast = [
        "Count it up count it down never stopping turn around",
        "Pocket full of static feet above the ground",
        "Say it once say it twice let the echo make it loud",
        "Tip the sky and spill it out",
    ]
    for i, txt in enumerate(fast):
        ws = txt.split()
        step = (BAR * 0.9) / len(ws)
        L.append(_line(p + i * BAR, [(w, step / BEAT) for w in ws]))
    c = p + 4 * BAR                               # chorus with a repeated hook
    hook = [("We", .5), ("glow", 1.5, ["payoff"]), ("in", .5), ("the", .5), ("undertow", 3, ["sustain"])]
    L.append(_line(c, hook))
    L.append(_line(c + 2 * BAR, [("hold", 1), ("on,", 1), ("hold", 1), ("on", 2)]))
    L.append(_line(c + 2 * BAR + 2.5 * BEAT, [("(undertow)", 2)], role="bg"))
    L.append(_line(c + 4 * BAR, hook))
    L.append(_line(c + 6 * BAR, [("till", .5), ("the", .5), ("tide", 1), ("lets", 1), ("go", 4, ["sustain"])]))
    o = c + 8 * BAR + 4 * BAR                     # 4-bar instrumental, then an outro line
    L.append(_line(o, [("Paper", 1), ("lanterns,", 2), ("going", 1), ("home", 3, ["sustain"])]))
    dur = o + 3 * BAR
    beats = [round(i * BEAT, 4) for i in range(int(dur / BEAT) + 1)]
    score = {
        "track": {"id": "harness-test-song", "title": "Undertow (harness test)", "artist": "stage_harness",
                  "album": "", "duration": dur},
        "tier": tier, "bpm": BPM, "beats": beats, "downbeats": beats[::4],
        "sections": [
            {"t": 0.0, "e": v, "type": "intro", "rep": 0},
            {"t": v, "e": p, "type": "verse", "rep": 0},
            {"t": p, "e": c, "type": "prechorus", "rep": 0},
            {"t": c, "e": c + 8 * BAR, "type": "chorus", "rep": 0},
            {"t": c + 8 * BAR, "e": o, "type": "instrumental", "rep": 0},
            {"t": o, "e": dur, "type": "outro", "rep": 0},
        ],
        "mood": {"energy": 0.55, "valence": 0.6, "speechiness": 0.1, "acousticness": 0.4},
        "lines": L,
    }
    if tier == "line":
        for ln in score["lines"]:
            ln["words"] = [{"w": w["w"]} for w in ln["words"]]
    elif tier == "none":
        score["lines"] = []
    return score


def features_at(t, score):
    ph = (t / BEAT) % 1.0
    bar = (t / BAR) % 1.0
    sec = next((s for s in score["sections"] if s["t"] <= t < s["e"]), None)
    en = {"intro": 0.25, "verse": 0.4, "prechorus": 0.6, "chorus": 0.85, "instrumental": 0.5,
          "outro": 0.3}.get(sec["type"] if sec else "", 0.4)
    down = 1.0 if int(t / BEAT) % 4 == 0 else 0.6
    bass = en * down * math.exp(-5.0 * ph)
    return {"bass": bass, "mid": en * (0.4 + 0.3 * math.sin(t * 3.1)), "treb": en * (0.3 + 0.3 * math.sin(t * 7.3) ** 2),
            "energy": en, "onset": math.exp(-9.0 * ph) * en, "beat_phase": ph, "bar_phase": bar, "has_audio": True}


# --------------------------------------------------------------------------- stand-in visuals
BG_FRAG = """
#version 330
uniform float u_time, u_bass;
uniform int u_kind;
uniform vec2 u_res;
in vec2 v_uv;
out vec4 o;
%(NOISE)s
vec3 pal(float t, vec3 a, vec3 b, vec3 c, vec3 d) { return a + b * cos(6.28318 * (c * t + d)); }
void main() {
    vec2 p = (v_uv - 0.5) * vec2(u_res.x / u_res.y, 1.0);
    float t = u_time;
    vec3 col;
    if (u_kind == 0) {
        // dark smooth plasma
        float n = vnoise(vec3(p * 1.3 + vec2(t * 0.05, 0.0), t * 0.07)) + 0.5 * vnoise(vec3(p * 2.9, t * 0.11 + 4.0));
        float m = vnoise(vec3(p * 0.8 - vec2(0.0, t * 0.04), t * 0.05 + 9.0));
        col = pal(n * 0.35 + m * 0.3 + t * 0.01, vec3(0.16, 0.14, 0.22), vec3(0.16, 0.13, 0.2), vec3(1.0, 0.8, 0.6), vec3(0.6, 0.35, 0.2));
        col *= 0.55 + 0.5 * smoothstep(-0.6, 0.8, n);
    } else if (u_kind == 1) {
        // bright busy kaleidoscope
        float a = atan(p.y, p.x), r = length(p);
        a = abs(mod(a + t * 0.1, 1.0472) - 0.5236);
        vec2 q = vec2(cos(a), sin(a)) * r;
        float n = vnoise(vec3(q * 7.0 + t * 0.4, t * 0.3)) + 0.6 * vnoise(vec3(q * 17.0 - t * 0.6, t * 0.5));
        float rings = sin(r * 26.0 - t * 2.2 + n * 2.5);
        col = pal(n * 0.4 + r * 0.6 - t * 0.05, vec3(0.62, 0.58, 0.55), vec3(0.38, 0.4, 0.42), vec3(1.0, 1.0, 0.9), vec3(0.0, 0.33, 0.62));
        col *= 0.72 + 0.3 * rings + 0.25 * u_bass;
    } else if (u_kind == 2) {
        // sparkle lines on a dark field
        col = vec3(0.02, 0.025, 0.05);
        for (int i = 0; i < 7; i++) {
            float fi = float(i);
            float y = 0.32 * sin(p.x * (2.0 + fi * 0.9) + t * (0.5 + 0.13 * fi) + fi * 1.7) * (0.6 + 0.4 * sin(t * 0.3 + fi))
                    + 0.05 * vnoise(vec3(p.x * 9.0, t * 1.5, fi));
            float d = abs(p.y - y);
            vec3 c = pal(fi * 0.14 + t * 0.03, vec3(0.6), vec3(0.4), vec3(1.0, 0.9, 0.8), vec3(0.1, 0.4, 0.7));
            col += c * (0.0022 / (d * d + 0.00002)) * 0.02 * (1.0 + 2.0 * u_bass);
            col += c * 0.012 / (d + 0.02);
        }
        float sp = pow(max(hash13(vec3(floor(gl_FragCoord.xy / 3.0), floor(t * 12.0))) - 0.985, 0.0) * 66.0, 2.0);
        col += vec3(sp);
    } else if (u_kind == 3) {
        // bright soft daylight gradient (tests dark-polarity text)
        float n = vnoise(vec3(p * 1.1 + t * 0.04, t * 0.06));
        col = mix(vec3(0.95, 0.78, 0.55), vec3(0.55, 0.8, 0.95), v_uv.y + 0.25 * n);
        col += 0.08 * vnoise(vec3(p * 5.0, t * 0.2));
    } else {
        // visual B: hot, bright, swirling
        float a = atan(p.y, p.x), r = length(p);
        float n = vnoise(vec3(vec2(cos(a), sin(a)) * (1.5 + r * 2.0) + t * 0.25, r * 3.0 - t * 0.5));
        float s = sin(a * 5.0 + r * 9.0 - t * 1.6 + n * 3.0);
        col = pal(r * 0.8 - t * 0.12 + n * 0.25, vec3(0.6, 0.45, 0.4), vec3(0.4, 0.42, 0.4), vec3(1.0, 0.7, 0.4), vec3(0.0, 0.15, 0.3));
        col *= 0.75 + 0.35 * s;
    }
    o = vec4(clamp(col, 0.0, 1.0), 1.0);
}
""" % {"NOISE": NOISE_GLSL}

BG_KINDS = {"plasma": 0, "kaleido": 1, "sparkle": 2, "bright": 3, "b": 4}


class Rig:
    """One stage + stand-in visuals + a deterministic clock."""

    def __init__(self, ctx, W, H, look, bg, tier, fps, lyrics=True, fonts_dir=None, field_scale=0.5,
                 no_b=False):
        self.ctx, self.W, self.H, self.fps = ctx, W, H, fps
        self.bg = Quad(ctx, BG_FRAG)
        self.tex_a = ctx.texture((W, H), 4)
        self.tex_a.repeat_x = self.tex_a.repeat_y = False
        self.fbo_a = ctx.framebuffer(color_attachments=[self.tex_a])
        self.tex_b = ctx.texture((640, 360), 4)
        self.tex_b.repeat_x = self.tex_b.repeat_y = False
        self.fbo_b = ctx.framebuffer(color_attachments=[self.tex_b])
        self.out_tex = ctx.texture((W, H), 4)
        self.out = ctx.framebuffer(color_attachments=[self.out_tex])
        self.kind = BG_KINDS[bg]
        self.no_b = no_b
        self.score = test_score(tier)
        self.stage = Stage(ctx, W, H, fonts_dir or os.path.join(ROOT, "third_party", "fonts"),
                           field_scale=field_scale)
        self.stage.set_look(look, snap=True)
        self.stage.pal_cur = self.stage.pal.copy()
        self.stage.grade_cur = dict(self.stage.look['grade'])
        self.stage.set_lyrics_enabled(lyrics)
        self.stage.set_score(self.score)
        self.t = None
        self.burn = None

    def frame(self, t, dt=None):
        dt = (1.0 / self.fps) if dt is None else dt
        f = features_at(t, self.score)
        self.fbo_a.use()
        self.bg.set(u_time=t, u_kind=self.kind, u_res=(self.W, self.H), u_bass=f["bass"])
        self.bg.draw()
        tb = None
        if self.stage.wants_b() and not self.no_b:
            self.fbo_b.use()
            self.bg.set(u_time=t, u_kind=4, u_res=(640, 360), u_bass=f["bass"])
            self.bg.draw()
            tb = self.tex_b
        self.burn = self.stage.prepare(t, dt, f)
        self.stage.composite(self.out, self.tex_a, tb, t, dt, f)
        self.t = t

    def run_to(self, t, preroll=4.0):
        """Step frame by frame (deterministic) up to song time t."""
        step = 1.0 / self.fps
        if self.t is None or t < self.t:
            self.t = None
            cur = max(0.0, t - preroll)
            cur = math.floor(cur * self.fps) / self.fps
            self.frame(cur, 0.0)
        while self.t + step <= t + 1e-6:
            self.frame(self.t + step)

    def image(self, scale=1.0):
        raw = self.out.read(components=3, alignment=1)
        im = Image.frombytes("RGB", (self.W, self.H), raw).transpose(Image.FLIP_TOP_BOTTOM)
        if scale != 1.0:
            im = im.resize((int(self.W * scale), int(self.H * scale)), Image.LANCZOS)
        return im

    def array(self):
        raw = self.out.read(components=3, alignment=1)
        return np.frombuffer(raw, np.uint8).reshape(self.H, self.W, 3)[::-1].astype(np.float32) / 255.0


def tile(images, cols, labels=None):
    w, h = images[0].size
    rows = (len(images) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * w, rows * h), (0, 0, 0))
    from PIL import ImageDraw
    dr = ImageDraw.Draw(sheet)
    for i, im in enumerate(images):
        x, y = (i % cols) * w, (i // cols) * h
        sheet.paste(im, (x, y))
        if labels:
            dr.rectangle((x, y, x + 8 + 7 * len(labels[i]), y + 15), fill=(0, 0, 0))
            dr.text((x + 4, y + 2), labels[i], fill=(255, 255, 0))
    return sheet


def luminance(a):
    return 0.2126 * a[..., 0] + 0.7152 * a[..., 1] + 0.0722 * a[..., 2]


def check_invariant(ctx, args, look, bg):
    """Mean luminance within 0.15 em of text must change by <= 2 % with lyrics on vs off
    (letter fill and its thin rim excluded)."""
    on = Rig(ctx, args.W, args.H, look, bg, args.tier, args.fps, True, field_scale=args.field_scale, no_b=args.no_b)
    off = Rig(ctx, args.W, args.H, look, bg, args.tier, args.fps, False, field_scale=args.field_scale, no_b=args.no_b)
    look_d = next(l for l in LOOKS if l["id"] == look)
    res = []
    for t in args.check_times:
        on.run_to(t)
        off.run_to(t)
        st = on.stage
        steady = (bool(st.insts) and all(i.state == "live" for i in st.insts)
                  and all((i.x[i.started, 0] > 0.97).all() and i.started.any() for i in st.insts)
                  and st.flood.x < 0.01)
        ghost = np.frombuffer(st.field.ghost_tex.read(), np.float16).reshape(st.field.fh, st.field.fw, 4)[::-1, :, 3].astype(np.float32)
        f0 = np.frombuffer(st.field.f[0].read(), np.float16).reshape(st.field.fh, st.field.fw, 4)[::-1].astype(np.float32)
        S, em = f0[..., 0], f0[..., 1]
        ry, rx = args.H // S.shape[0], args.W // S.shape[1]
        S = np.repeat(np.repeat(S, ry, 0), rx, 1)
        em = np.repeat(np.repeat(em, ry, 0), rx, 1)
        d = S * em
        rim_px = np.maximum(look_d["rim"] * em, 2.6) * 1.9 + 1.5
        band = (em > 1) & (S > -0.15) & (d < -rim_px)
        band_all = (em > 1) & (S > -0.15) & (d < -0.75)
        if band.sum() < 500:
            continue
        gband = float(np.repeat(np.repeat(ghost, ry, 0), rx, 1)[band].mean())
        la, lb = luminance(on.array()), luminance(off.array())
        m_on, m_off = float(la[band].mean()), float(lb[band].mean())
        m_on2, m_off2 = float(la[band_all].mean()), float(lb[band_all].mean())
        res.append((t, m_off, (m_on - m_off) / max(m_off, 1e-3) * 100.0, (m_on2 - m_off2) / max(m_off2, 1e-3) * 100.0,
                    int(band.sum()), steady, gband, m_on - m_off))
    after_r = [r for r in res if r[5] and r[6] >= 0.004]
    worst_after = max((abs(r[2]) for r in after_r), default=0.0)
    steady_r = [r for r in res if r[5] and r[6] < 0.004]
    worst = max((abs(r[2]) for r in steady_r), default=0.0)
    worst_abs = max((abs(r[7]) for r in steady_r), default=0.0)
    worst_all = max((abs(r[2]) for r in res), default=0.0)
    if args.verbose:
        for r in res:
            print(f"  {look:14s} {bg:8s} t={r[0]:6.2f} {'hold ' if r[5] else 'trans'} mean_off={r[1]:.3f}  band(excl. fill+rim) {r[2]:+7.2f}% "
                  f"({r[7]:+.4f} abs)   incl. rim {r[3]:+7.2f}%   ghost_in_band={r[6]:.4f}")
    print(f"  {look:14s} {bg:8s} holds: n={len(steady_r):2d} worst |delta| {worst:6.2f}% ({worst_abs:.4f} abs) -> "
          f"{'PASS' if worst <= 2.0 else 'FAIL'} | holds over the previous phrase's afterglow: n={len(after_r):2d} worst {worst_after:6.2f}% | "
          f"all frames incl. transitions/flood: n={len(res):2d} worst {worst_all:7.2f}%")
    return worst


def bench(ctx, args, look, bg):
    rig = Rig(ctx, args.W, args.H, look, bg, args.tier, args.fps, True, field_scale=args.field_scale, no_b=args.no_b)
    if args.realtime:
        rig.frame(max(0.0, args.start), 0.0)      # cold start: glyphs are still being rasterised
    else:
        rig.run_to(args.start)
    ctx.finish()
    n = int(args.seconds * args.fps)
    step = 1.0 / args.fps
    cpu = []
    tot = []
    for i in range(n):
        t = rig.t + step
        f = features_at(t, rig.score)
        rig.fbo_a.use()
        rig.bg.set(u_time=t, u_kind=rig.kind, u_res=(rig.W, rig.H), u_bass=f["bass"])
        rig.bg.draw()
        tb = None
        if rig.stage.wants_b() and not rig.no_b:
            rig.fbo_b.use()
            rig.bg.set(u_time=t, u_kind=4, u_res=(640, 360), u_bass=f["bass"])
            rig.bg.draw()
            tb = rig.tex_b
        ctx.finish()
        t0 = time.perf_counter()
        rig.stage.prepare(t, step, f)
        t1 = time.perf_counter()
        rig.stage.composite(rig.out, rig.tex_a, tb, t, step, f)
        ctx.finish()
        t2 = time.perf_counter()
        rig.t = t
        if args.realtime:
            time.sleep(max(0.0, step - (time.perf_counter() - t0)))
        cpu.append((t1 - t0) * 1e3)
        tot.append((t2 - t0) * 1e3)
    tot_s = sorted(tot)
    print(f"  {look:14s} {bg:8s} {args.W}x{args.H}  stage total: median {tot_s[len(tot_s)//2]:.2f} ms  "
          f"p95 {tot_s[int(len(tot_s)*0.95)]:.2f} ms  max {tot_s[-1]:.2f} ms   "
          f"(prepare call median {sorted(cpu)[len(cpu)//2]:.2f} ms)  frames={n}")


def selftest(ctx, args):
    """Robustness: partial scores, odd Unicode, seeks, look/palette/dial changes. Raises on error."""
    rig = Rig(ctx, 1280, 720, "tidewater", "plasma", "word", 30.0)
    st = rig.stage
    full = test_score()
    cases = {
        "none": None,
        "empty": {},
        "no-lines": {"track": {"id": "x"}, "tier": "none", "lines": []},
        "lines-only": {"tier": "line", "lines": [{"t": 1.0, "words": [{"w": "only"}, {"w": "line"}, {"w": "times"}]},
                                                 {"t": 4.0, "text": "text field instead of words"}]},
        "no-beats": {k: v for k, v in full.items() if k not in ("beats", "downbeats", "bpm", "sections", "mood")},
        "garbage": {"tier": "word", "bpm": "fast", "beats": [None, "x", 1.0], "sections": [{"t": None}, 5],
                    "lines": [None, {"t": "a", "words": 7}, {"t": 2.0, "e": 1.0, "words": [{"w": ""}, {"w": 5, "t": 2.0}]},
                              {"words": [{"w": "notime"}]}, {"t": 3.0, "words": [{"w": "x" * 80, "t": 3.0, "e": 3.1}]}]},
        "unicode": {"tier": "word", "lines": [{"t": 1.0, "e": 5.0, "words": [
            {"w": "na\u00efve", "t": 1.0, "e": 1.4}, {"w": "\u65e5\u672c\u8a9e", "t": 1.5, "e": 1.9},
            {"w": "\u0645\u0631\u062d\u0628\u0627", "t": 2.0, "e": 2.4}, {"w": "\U0001f642\u200d\U0001f525", "t": 2.5, "e": 2.9},
            {"w": "a\u0301\u0302\u0303", "t": 3.0, "e": 3.4}, {"w": "\x00\ud7ff\ufffe", "t": 3.5, "e": 3.9}]}]},
        "full": full,
    }
    for name, sc in cases.items():
        st.set_score(sc)
        for look in [l["id"] for l in LOOKS]:
            st.set_look(look)
            rig.score = full
            t = 0.5
            for i in range(45):
                rig.frame(t)
                t += 1 / 30
            rig.frame(t + 20.0)              # seek forward
            rig.frame(1.0)                   # seek back
            st.set_lyrics_enabled(i % 2 == 0)
            st.set_lyrics_enabled(True)
        st.status(); st.preset_pools(); st.wants_b()
        print(f"  selftest score={name:10s} ok  tier={st.status()['tier']}")
    st.set_palette(["#ff8800", "#2040ff", "bad"], 0.7); rig.frame(2.0)
    st.set_palette(["#ffffff"], 1.0); rig.frame(2.1)
    st.set_palette(None, None); rig.frame(2.2)
    st.set_dials({"liquid": 1.0, "punch": None, "bogus": 3, "size": "x"}); rig.frame(2.3)
    st.set_look("nonexistent"); rig.frame(2.4)
    empty = Stage(ctx, 640, 360, "/nonexistent/fonts")
    empty.set_score(full)
    out = ctx.framebuffer(color_attachments=[ctx.texture((640, 360), 4)])
    a = ctx.texture((640, 360), 4)
    for i in range(30):
        empty.prepare(5.0 + i / 30, 1 / 30, {})
        empty.composite(out, a, None, 5.0 + i / 30, 1 / 30, None)
    print("  selftest palette/dials/unknown look/missing fonts dir ok")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--look", default="tidewater", help="look id, comma list, or 'all'")
    ap.add_argument("--bg", default="plasma", help="plasma|kaleido|sparkle|bright (comma list allowed)")
    ap.add_argument("--out", default=os.path.join(ROOT, "out", "harness"))
    ap.add_argument("--size", default="1920x1080")
    ap.add_argument("--fps", type=float, default=30.0)
    ap.add_argument("--start", type=float, default=4.0)
    ap.add_argument("--seconds", type=float, default=12.0)
    ap.add_argument("--every", type=float, default=1.0)
    ap.add_argument("--scale", type=float, default=0.5, help="PNG downscale for stills")
    ap.add_argument("--sheet", action="store_true", help="also write one contact sheet of the stills")
    ap.add_argument("--sheet-only", action="store_true")
    ap.add_argument("--cols", type=int, default=3)
    ap.add_argument("--strip", type=int, default=0, help="N consecutive frames tiled in one PNG")
    ap.add_argument("--at", type=float, default=None, help="song time of the first strip frame")
    ap.add_argument("--strip-step", type=int, default=1, help="frame stride inside a strip")
    ap.add_argument("--crop", default=None, help="strip crop x0,y0,x1,y1 as fractions")
    ap.add_argument("--tier", default="word", choices=["word", "line", "none"])
    ap.add_argument("--no-lyrics", action="store_true")
    ap.add_argument("--no-b", action="store_true", help="do not supply visual B (tests the fallback)")
    ap.add_argument("--field-scale", type=float, default=0.5)
    ap.add_argument("--seek-test", action="store_true", help="jump the song time mid-phrase in a strip")
    ap.add_argument("--bench", action="store_true")
    ap.add_argument("--realtime", action="store_true", help="bench: pace frames at --fps like the engine does")
    ap.add_argument("--check", action="store_true", help="mean-luminance invariant, lyrics on vs off")
    ap.add_argument("--check-times", default=",".join(str(5.25 + 1.5 * i) for i in range(31)))
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--dials", default=None, help="overrides, e.g. liquid=0.9,punch=0.2")
    args = ap.parse_args(argv)
    args.W, args.H = (int(x) for x in args.size.lower().split("x"))
    args.check_times = [float(x) for x in str(args.check_times).split(",")]
    looks = [l["id"] for l in LOOKS] if args.look == "all" else args.look.split(",")
    bgs = args.bg.split(",")
    ctx = moderngl.create_context(standalone=True, backend="egl")
    os.makedirs(args.out, exist_ok=True)
    if args.selftest:
        return selftest(ctx, args)
    for look in looks:
        for bg in bgs:
            if args.bench:
                bench(ctx, args, look, bg)
                continue
            if args.check:
                if next(l for l in LOOKS if l["id"] == look)["lyrics"]:
                    check_invariant(ctx, args, look, bg)
                continue
            rig = Rig(ctx, args.W, args.H, look, bg, args.tier, args.fps, not args.no_lyrics,
                      field_scale=args.field_scale, no_b=args.no_b)
            if args.dials:
                rig.stage.set_dials({k: float(v) for k, v in (kv.split("=") for kv in args.dials.split(","))})
            tag = f"{look}_{bg}" + ("" if args.tier == "word" else f"_{args.tier}")
            if args.strip:
                at = args.at if args.at is not None else args.start
                rig.run_to(at)
                ims, labels = [], []
                for i in range(args.strip):
                    im = rig.image(1.0)
                    if args.crop:
                        x0, y0, x1, y1 = (float(v) for v in args.crop.split(","))
                        im = im.crop((int(x0 * args.W), int(y0 * args.H), int(x1 * args.W), int(y1 * args.H)))
                    sc = min(1.0, 640.0 / im.size[0])
                    ims.append(im.resize((int(im.size[0] * sc), int(im.size[1] * sc)), Image.LANCZOS))
                    labels.append(f"{rig.t:.3f}")
                    for _ in range(args.strip_step):
                        nt = rig.t + 1.0 / args.fps
                        if args.seek_test and i == args.strip // 2:
                            nt = rig.t + 9.0          # a seek, mid-phrase
                            rig.frame(nt, 1.0 / args.fps)
                            args.seek_test = False
                        else:
                            rig.frame(nt)
                path = os.path.join(args.out, f"strip_{tag}_{at:.2f}.png")
                tile(ims, min(args.cols + 1, 4), labels).save(path)
                print(path)
                continue
            ims, labels = [], []
            t = args.start
            while t <= args.start + args.seconds + 1e-6:
                rig.run_to(t)
                im = rig.image(args.scale)
                if not args.sheet_only:
                    path = os.path.join(args.out, f"{tag}_{t:06.2f}.png")
                    im.save(path)
                ims.append(im if args.scale <= 0.34 else im.resize((640, int(640 * args.H / args.W)), Image.LANCZOS))
                labels.append(f"{look} {bg} t={t:.2f}")
                t += args.every
            if args.sheet or args.sheet_only:
                path = os.path.join(args.out, f"sheet_{tag}_{args.start:.1f}.png")
                tile(ims, args.cols, labels).save(path)
                print(path)
            print(f"{look} {bg}: {len(ims)} stills -> {args.out}   status={rig.stage.status()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
