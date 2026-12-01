"""Final composite: one full-resolution pass.

Reads visual A (and B), the resolved lyric field and the ghost buffer, and writes the finished
picture: Deflect (the picture pushed outward round the letters), Window (B through the letters or
through a flooding liquid shape), core fill with per-word polarity, thin opposite-polarity rim,
palette-coloured edge, capped mean-preserving detail suppression, glass refraction, the ghost,
then the colour grade (palette mapping that keeps luminance structure), brightness, a soft shoulder
and dither.

Nothing here dims or plates the picture behind text.

Brightness is a gain at the very end of this pass, before the flash limiter, so text and picture
scale together: 0.5 leaves the picture as designed, 0 is about 0.4x, 1 is about 1.3x, and the
shoulder below it keeps the extra from clipping. With no user colours the grade is unchanged.

The flash limiter is the last step. "calm" (the default, and what a calm message forces on) is
the rule below. "gentle" only low-passes cells that are genuinely strobing. "off" skips the pass.
Content that does not flash passes through bit for bit.
"""
from __future__ import annotations

import numpy as np

from .stage.fonts import SPREAD_EM
from .stage.glutil import NOISE_GLSL, Quad, tex
from .stage.icons import HI_SPREAD_EM

FRAG = """
#version 330
uniform sampler2D u_a, u_as, u_b, u_f0, u_f1, u_f2, u_f3, u_ghost;
uniform vec2 u_res, u_fres;
uniform float u_time, u_flip;
uniform float u_field;          // 1 when the field holds anything
uniform float u_has_b;
uniform float u_deflect, u_kick, u_detail, u_through, u_rim, u_glass, u_caustic, u_double;
uniform float u_ghost_gain, u_ghost_refr, u_wflow, u_gloss, u_settle, u_frost, u_bleedhue;
uniform vec4 u_flood;           // centre px (y down), radius px, amount
uniform vec3 u_pal[6];          // grade ramp, dark -> light (the look uses the first five)
uniform vec3 u_ink_light, u_ink_dark, u_accent;
uniform float u_grade, u_contrast, u_sat, u_gain, u_bmix, u_bremap;
uniform float u_stroke;        // outline width in em; 0 keeps the backing-vocal hairline
uniform sampler2D u_fine;       // stroke glyphs at output resolution: S (em), em (px)
uniform float u_has_fine;       // 1 when u_fine holds this frame's stroke
uniform float u_bkeep;          // 1: a portal window keeps B's detail (a luma shift, not a flat tint)
uniform vec4 u_ring[4];         // portal ring while words are live: centre px, inner r, outer r (inner 0 = disc)
uniform float u_nring;
uniform vec4 u_clear;           // phrase box the ring must not cover: x, y, w, h (px, y down). w <= 0 = off
uniform float u_brightness;     // 0.5 = as designed, 0 = 0.4x, 1 = 1.3x
uniform float u_user;           // 1: gradient-map u_pal (six stops); 0: the look's own grade
uniform float u_strength;       // user-map amount; 0 leaves the pixel unchanged
uniform float u_hue_keep;       // share of the picture's own hue kept by the user map
uniform float u_debug;
uniform vec4 u_icon[6];         // bouncing icons: centre px (y down), radius px, lens strength 0..1
uniform vec4 u_iconv[6];        // direction of travel (unit), drag px, hit flash 0..1
uniform vec4 u_icq[6];          // half size px of the fine field's quad (x, y), em px, S offset em
uniform vec4 u_iccol[6];        // the icon's colour, polarity (1 = bright icon on a dark picture)
uniform sampler2D u_ictex;      // the icon's fine distance field: em, + inside, kept to +-HSP
uniform vec4 u_icstyle;         // treatment (0 ink, 1 window, 2 glass, 3 stroke), fine field, gradient, 1 = keep the given hit colour
uniform vec2 u_icshape;         // half extents of the shape as a share of its radius
uniform vec4 u_rip[6];          // ripples: centre px, ring radius px, displacement px
uniform vec4 u_shock;           // corner shockwave: centre px, ring radius px, displacement px
uniform vec4 u_burst;           // corner colour sweep: centre px, front radius px, amount 0..1
uniform vec4 u_burstc;          // its colour, soft width of the front px
uniform float u_nicon, u_nrip, u_rip_w, u_crest, u_shock_w;
const float SP = %(SP).6f;
const float HSP = %(HSP).6f;
in vec2 v_uv;
out vec4 o_col;
%(NOISE)s
float luma(vec3 c) { return dot(c, vec3(0.2126, 0.7152, 0.0722)); }
float aa(float d) { return clamp(d * 0.75 + 0.5, 0.0, 1.0); }
// one crisp band of constant width about the outline. ``u_stroke`` is the full width of
// the line (em), not the radius, so a bold stem stays hollow instead of filling in.
// the halo is a thin line of the opposite polarity, just outside the band.
float stroke_px(float em) {
    float w = u_stroke > 0.001 ? u_stroke : 0.036;
    return max(w * em, 3.0 * u_res.y / 1080.0);
}
float stroke_line(float dist, float full_w) {
    float half = max(full_w * 0.5, 0.8);
    return 1.0 - smoothstep(half - 0.85, half + 0.85, abs(dist));
}
float stroke_halo(float dist, float full_w) {
    float half = max(full_w * 0.5, 0.8);
    float o = -dist;                              // px outside the outline; negative inside
    float far = half + 1.8;
    return smoothstep(half - 0.25, half + 0.45, o) * (1.0 - smoothstep(far - 0.35, far + 0.55, o));
}

vec3 ramp(float l) {
    float x = clamp(l, 0.0, 1.0) * 4.0;
    int i = int(min(floor(x), 3.0));
    return mix(u_pal[i], u_pal[i + 1], x - float(i));
}
vec3 ramp6(float l) {
    float x = clamp(l, 0.0, 1.0) * 5.0;
    int i = int(min(floor(x), 4.0));
    return mix(u_pal[i], u_pal[i + 1], x - float(i));
}
// a colour with the hue of ``hue`` and exactly the luma ``l`` (pulled towards grey where the
// colour would leave the gamut, so the luma is kept)
vec3 hue_at(vec3 hue, float l) {
    vec3 t = hue * (l / max(luma(hue), 0.02));
    float m = max(t.r, max(t.g, t.b));
    if (m > 1.0) t = vec3(l) + (t - l) * ((1.0 - l) / max(m - l, 1e-4));
    return t;
}
vec3 grade(vec3 c) {
    c *= u_gain;
    float l = luma(c);
    // No user colours: the look's own grade, unchanged.
    if (u_user < 0.5) {
        vec3 pc = ramp(pow(l, 0.8));
        // keep the luminance structure of the picture, take hue/saturation from the palette
        vec3 g = pc * (l / max(luma(pc), 0.02));
        g = mix(g, vec3(l), smoothstep(0.75, 1.0, l) * 0.5);
        return mix(c, min(g, vec3(1.3)), u_grade);
    }
    // User colours (presets.map_pixel is this formula). Luma selects a stop on the six-stop
    // ramp, the stop keeps its hue, and its luma is pulled 0.55 of the way to the pixel so
    // light and dark still read. hue_keep blends back to the pixel's own hue. strength 0
    // returns the pixel. A flat hue spread from dark to light therefore shows every stop.
    float t = pow(clamp(l, 0.0, 1.0), 0.85);
    vec3 pc = ramp6(t);
    float pl = max(luma(pc), 0.02);
    float target = mix(pl, min(l, 1.4), 0.55);
    vec3 mapped = pc * (target / pl);
    vec3 kept = hue_at(c, luma(mapped));
    vec3 g = mix(mapped, kept, clamp(u_hue_keep, 0.0, 1.0));
    return mix(c, g, clamp(u_strength, 0.0, 1.0));
}
// ``c`` stained with the colour ``hc``: its light and dark stay where they are, but no brighter
// than the colour can be and still be that colour (so a bright patch goes coloured, not white)
vec3 stain(vec3 c, vec3 hc, float amt) {
    float l = clamp(luma(c), 0.0, 1.0);
    float top = luma(hc / max(max(hc.r, max(hc.g, hc.b)), 0.05));
    float lt = min(l, top + 0.35 * max(l - top, 0.0));
    return mix(c, hue_at(hc, lt), amt);
}
float hue_of(vec3 c) {
    float mx = max(c.r, max(c.g, c.b));
    float mn = min(c.r, min(c.g, c.b));
    float d = mx - mn;
    if (d < 1e-4) return 0.0;
    float h;
    if (mx == c.r) h = mod((c.g - c.b) / d, 6.0);
    else if (mx == c.g) h = (c.b - c.r) / d + 2.0;
    else h = (c.r - c.g) / d + 4.0;
    return h / 6.0;
}
vec3 hue_rotate(vec3 c, float turn) {
    float x = fract(hue_of(c) + turn) * 6.0;
    vec3 pure = clamp(vec3(abs(x - 3.0) - 1.0, 2.0 - abs(x - 2.0), 2.0 - abs(x - 4.0)), 0.0, 1.0);
    return hue_at(pure, luma(c));
}
vec3 sampleB(vec2 uv) {
    if (u_has_b > 0.5) return texture(u_b, uv).rgb;
    // no second visual: a mirrored, zoomed copy of A with its hue turned a third, at the same luma,
    // so a missing B cannot collapse to the warm orange of a channel mix
    vec2 q = (vec2(1.0 - uv.x, uv.y) - 0.5) * 0.72 + 0.5;
    vec3 c = texture(u_a, q).rgb;
    return hue_at(c.gbr, luma(c));
}
// Portal's window, ring and blob. The old path added a luma shift and then stretched
// contrast around 0.5 with a hard ceiling, so a bright low-contrast picture (the wire
// grid, a flat spiral) landed on one near-white and the window was a flat disc.
// This curve is strictly increasing: two different lumas stay different, only a blown
// highlight is eased, and the same grade as the rest of the frame recolours it.
vec3 portal_b(vec3 B) {
    float lb = luma(B);
    float l2 = 0.03 + 0.97 * lb;
    float over = max(l2 - 0.80, 0.0);
    l2 = l2 - over * 0.55;
    vec3 shown = hue_at(B, clamp(l2, 0.02, 0.94));
    return grade(clamp(shown, 0.0, 1.2));
}
void main() {
    vec2 uv = v_uv;
    vec2 fuv = vec2(uv.x, mix(uv.y, 1.0 - uv.y, u_flip));   // field/ghost are stored y-up == uv
    vec2 px = vec2(uv.x, 1.0 - uv.y) * u_res;               // y-down pixel coords (as the planner)
    if (u_flip > 0.5) px.y = uv.y * u_res.y;

    // ---- field
    vec4 f0 = vec4(-SP, 0.0, 0.0, 0.0), f1 = vec4(0.0), f2 = vec4(0.0), f3 = vec4(0.0);
    vec2 n = vec2(0.0);
    float gmag = 0.0;
    if (u_field > 0.5) {
        f0 = texture(u_f0, fuv);
        if (f0.g > 0.5) {
            f1 = texture(u_f1, fuv); f2 = texture(u_f2, fuv); f3 = texture(u_f3, fuv);
            vec2 ft = 1.0 / u_fres;
            float sx = texture(u_f0, fuv + vec2(ft.x, 0.0)).r - texture(u_f0, fuv - vec2(ft.x, 0.0)).r;
            float sy = texture(u_f0, fuv + vec2(0.0, ft.y)).r - texture(u_f0, fuv - vec2(0.0, ft.y)).r;
            vec2 g = vec2(sx, sy);
            gmag = length(g);
            n = gmag > 1e-6 ? g / gmag : vec2(0.0);          // points INTO the letter (uv space)
        }
    }
    float S = f0.r, em = f0.g;
    float newv = f0.b, emph = f0.a;
    float win = f1.r, fillA = f1.g, emit = f1.b, pol = f1.a;
    float tint = f2.a, glass = f3.r;
    vec3 wcol = max(f2.rgb, vec3(0.0));
    float present = step(0.5, em);
    vec2 nflip = vec2(n.x, mix(n.y, -n.y, u_flip));

    // ---- icons: the outline is taken from the icon's fine field at output resolution (the
    //      half-size field above still does Deflect and the wake); icw is 1 on and inside an icon
    float icw = 0.0, icpol = 1.0, icflash = 0.0, icv = 0.0, best = -1.0, bem = 0.0;
    vec3 iccol = vec3(1.0);
    if (u_icstyle.y > 0.5) {
        vec2 buv = vec2(0.0), bstep = vec2(0.0);
        for (int i = 0; i < 6; i++) {
            if (float(i) >= u_nicon) break;
            vec4 qd = u_icq[i];
            vec2 t = (px - u_icon[i].xy) / qd.xy;                 // -1..1 across the quad
            if (abs(t.x) >= 1.0 || abs(t.y) >= 1.0) continue;
            vec2 tuv = t * 0.5 + 0.5;
            float s = texture(u_ictex, tuv).r + qd.w;
            if (s > best) {
                best = s; bem = qd.z; buv = tuv; bstep = 0.75 / qd.xy;
                iccol = u_iccol[i].rgb; icpol = u_iccol[i].a; icflash = u_iconv[i].w; icv = t.y;
            }
        }
        icw = smoothstep(-0.105, -0.06, best);
        if (icw > 0.0) {
            vec2 g = vec2(texture(u_ictex, buv + vec2(bstep.x, 0.0)).r - texture(u_ictex, buv - vec2(bstep.x, 0.0)).r,
                          texture(u_ictex, buv + vec2(0.0, bstep.y)).r - texture(u_ictex, buv - vec2(0.0, bstep.y)).r);
            float gl2 = length(g);
            vec2 nic = gl2 > 1e-6 ? vec2(g.x, mix(-g.y, g.y, u_flip)) / gl2 : nflip;   // into the shape, uv space
            S = mix(S, best, icw);
            em = mix(em, bem, icw);
            nflip = mix(nflip, nic, icw);
            present = max(present, step(0.5, icw));
            // the letters' own drawing is switched off here: the icon is drawn by its own block
            float lett = 1.0 - icw;
            win *= lett; fillA *= lett; glass *= lett; tint *= lett;
        }
    }
    float d = S * em;                                         // px, + inside
    float outside = clamp(-S / SP, 0.0, 1.0);                 // 0 at the edge, 1 at the far band limit
    float prof = (1.0 - smoothstep(0.0, 1.0, outside));
    prof *= prof * present;

    // ---- ghost (released words carried away): refracts the picture a little and glows faintly
    vec4 gh = texture(u_ghost, fuv);
    vec2 gt = 2.0 / u_fres;
    vec2 gg = vec2(texture(u_ghost, fuv + vec2(gt.x, 0.0)).a - texture(u_ghost, fuv - vec2(gt.x, 0.0)).a,
                   texture(u_ghost, fuv + vec2(0.0, gt.y)).a - texture(u_ghost, fuv - vec2(0.0, gt.y)).a);
    gg.y = mix(gg.y, -gg.y, u_flip);

    // ---- icons: wall-hit ripples (a displacement ring travelling out from the hit point, with a
    //      weaker one behind it), the corner shockwave, and the steady distortion round an icon
    vec2 dpx = vec2(0.0);
    vec2 rpx = vec2(0.0);           // the share of dpx that is a travelling wave (it splits colours)
    float crest = 0.0;              // zero-mean across a ring: light is moved, none is added
    for (int i = 0; i < 6; i++) {
        if (float(i) >= u_nrip) break;
        vec4 rp = u_rip[i];
        if (rp.w <= 0.01) continue;
        vec2 q = px - rp.xy;
        float r = length(q);
        float x = (r - rp.z) / u_rip_w;
        float x2 = x + 2.5;
        float wave = 2.33 * x * exp(-x * x) - 1.2 * x2 * exp(-x2 * x2);
        float fade = smoothstep(0.0, u_rip_w * 0.6, r);
        rpx += (q / max(r, 1.0)) * (rp.w * wave * fade);
        crest += wave * fade * min(rp.w / 16.0, 1.0);
    }
    if (u_shock.w > 0.01) {
        vec2 q = px - u_shock.xy;
        float r = length(q);
        float x = (r - u_shock.z) / u_shock_w;
        float x2 = x + 2.3, x3 = x + 4.6;
        float wave = 2.33 * x * exp(-x * x) - 1.5 * x2 * exp(-x2 * x2) + 0.7 * x3 * exp(-x3 * x3);
        rpx += (q / max(r, 1.0)) * (u_shock.w * wave);
    }
    dpx += rpx;
    for (int i = 0; i < 6; i++) {
        if (float(i) >= u_nicon) break;
        vec4 ic = u_icon[i];
        if (ic.w <= 0.001) continue;
        vec2 q = px - ic.xy;
        float r = max(length(q), 1e-3);
        vec2 rh = q / r;
        vec2 vd = u_iconv[i].xy;
        // the picture flows round the icon as water round a hull: pushed on ahead of it, swept
        // back along its sides (the flow of a body moving through still water, 1/r^2 beyond it)
        vec2 e = q / (ic.z * u_icshape * 1.12 + ic.z * 0.12);
        float r2 = dot(e, e);
        float fall = (r2 < 1.0 ? r2 : 1.0 / r2) * (1.0 - smoothstep(9.0, 20.0, r2));
        vec2 flow = (2.0 * dot(vd, rh) * rh - vd) * (ic.z * (0.07 + 0.50 * ic.w) * fall);
        // a lens over the icon itself (seen in the looks whose icons are glass or windows)
        float f = clamp(1.0 - r2, 0.0, 1.0);
        flow += q * (0.42 * ic.w * f * f);
        // the wake: behind it the picture is dragged along, and wavers from side to side
        float along = dot(q, -vd);                                // > 0 behind the icon
        float perp = dot(q, vec2(-vd.y, vd.x));
        float wk = exp(-(perp * perp) / (ic.z * ic.z * 0.55)) * smoothstep(-ic.z * 0.6, ic.z * 0.5, along)
                 * exp(-max(along, 0.0) / (ic.z * 3.6));
        flow += vd * (u_iconv[i].z * wk);
        flow += vec2(-vd.y, vd.x) * (u_iconv[i].z * 0.55 * wk * sin(along / (ic.z * 0.55) - u_time * 4.0)
                                     * smoothstep(0.0, ic.z * 1.5, along));
        dpx -= flow;
    }
    vec2 duv = vec2(dpx.x, mix(-dpx.y, dpx.y, u_flip)) / u_res;

    // ---- Deflect: the picture is pushed outward round the letters
    float defl = u_deflect * (1.0 + u_kick) * em * 0.30 * prof * smoothstep(-0.02, 0.05, -S + 0.03);
    vec2 uva = uv + duv + nflip * defl / u_res - gg * u_ghost_refr * 14.0 / u_res;
    vec3 A = texture(u_a, uva).rgb;
    if (dot(rpx, rpx) > 1.0) {
        // a travelling wave bends the colours by different amounts: fringes on whatever is there
        vec2 cr = vec2(rpx.x, mix(-rpx.y, rpx.y, u_flip)) / u_res * 0.38;
        A.r = texture(u_a, uva + cr).r;
        A.b = texture(u_a, uva - cr).b;
    }
    if (u_deflect > 0.5 && defl > 0.4) {
        // a fringe shows the bend on a smooth gradient, where a pure displacement does not
        vec2 cd = nflip * (0.25 * defl) / u_res;
        A.r = texture(u_a, uva + cd).r;
        A.b = texture(u_a, uva - cd).b;
    }
    vec3 blur = textureLod(u_as, uva, 1.6).rgb;
    float Lm = luma(textureLod(u_as, uv, 4.0).rgb);

    // capped, mean-preserving suppression of fine detail in a narrow band round the letters
    float band = (1.0 - smoothstep(0.0, 0.5, outside)) * present * step(S, 0.02);
    A = mix(A, blur, min(u_detail, 0.5) * band);
    vec3 col = grade(A);

    // ---- Portal ring: while a phrase is live the blob is a ring (or a disc slid clear of the
    //      words). It never covers the phrase box. The ring is the blob's edge: the same
    //      second picture as the window, not a white stroke.
    float stroke_a = 0.0;
    if (u_nring > 0.5) {
        float ring = 0.0;
        for (int i = 0; i < 4; i++) {
            if (float(i) >= u_nring) break;
            vec4 rg = u_ring[i];
            float r = length(px - rg.xy);
            float enter = rg.z <= 0.5 ? 1.0 : smoothstep(rg.z - 1.6, rg.z + 1.6, r);
            float leave = 1.0 - smoothstep(rg.w - 1.6, rg.w + 1.6, r);
            ring = max(ring, enter * leave);
        }
        if (u_clear.z > 1.0 && u_clear.w > 1.0) {
            vec2 q = px - u_clear.xy;
            if (q.x >= 0.0 && q.y >= 0.0 && q.x <= u_clear.z && q.y <= u_clear.w) ring = 0.0;
        }
        // glyphs that have travelled outside the box keep their margin too
        ring *= 1.0 - present * (1.0 - smoothstep(0.02, 0.07, -S));
        if (ring > 0.004) {
            col = mix(col, portal_b(sampleB(uv)), ring);
        }
    }

    // ---- Window: B through the letters / through the flood shape
    float inside = aa(d) * present;
    float wm = 0.0;
    float fl = 0.0;
    if (win > 0.003 || u_flood.w > 0.001) {
        float wob = vnoise(vec3(px * 0.006, u_time * 0.6)) + 0.5 * vnoise(vec3(px * 0.017, u_time * 0.9));
        if (u_flood.w > 0.001) {
            float r = length(px - u_flood.xy);
            float edge = u_flood.z * (1.0 + 0.10 * wob) - r;
            fl = smoothstep(-3.0, 3.0, edge) * u_flood.w;
        }
        float wl = aa(d + u_wflow * wob * 1.5) * present * win;
        float full = clamp(fl, 0.0, 1.0);                     // flooded background: B is the picture
        if (u_bkeep > 0.5) {
            // a half-open flood used to mix B through the words themselves, so the
            // crosshatch ate the line. The words stay a solid window until the flood
            // is open, then a hole back to the first picture (the stroke is drawn later).
            float hole = smoothstep(0.55, 0.90, full);
            wm = mix(max(wl, full * (1.0 - wl)), full * (1.0 - wl), hole);
        } else {
            wm = mix(wl, 1.0 - wl, full);
        }
        if (wm > 0.002) {
            vec2 uvb = uv + duv * 0.5 + nflip * (-0.05 * em * (1.0 - clamp(S / 0.08, 0.0, 1.0)) * inside) / u_res;
            vec3 B = sampleB(uvb);
            float lb = luma(B);
            if (u_bkeep > 0.5) {
                B = portal_b(B);
                // a bright second picture is scaled down as a whole so a flood is not a
                // white screen. A dark patterned one is left alone: the old cap (mean
                // 0.22 to 0.40) turned a wire grid into a flat grey hash the words sank into.
                if (full > 0.0 && u_has_b > 0.5) {
                    float mB = luma(textureLod(u_b, vec2(0.5), 6.0).rgb);
                    if (mB > 0.55) B *= mix(1.0, min(1.0, 0.48 / mB), full);
                }
            } else {
                // make sure B reads against A: push its luminance away from A's local mean
                float lo, hi;
                if (Lm < 0.42) { lo = Lm + 0.30; hi = 1.0; } else { lo = 0.0; hi = Lm - 0.30; }
                float lt = mix(lo, hi, smoothstep(0.0, 1.0, lb));
                float full_bg = full * (1.0 - clamp(wl, 0.0, 1.0)); // the letter keeps the full contrast push
                float tgt = mix(lb, mix(lt, lb, full_bg), u_bremap);
                B = mix(B * (tgt / max(lb, 0.04)), B + (tgt - lb), 0.5);
                B = grade(clamp(B, 0.0, 1.4));
                // a flood puts B over the whole screen: a near-white B is given a shoulder there, so
                // the reveal is a change of picture and not a screen of white
                float lb2 = luma(B);
                if (lb2 > 0.68) B *= mix(1.0, (0.68 + (lb2 - 0.68) * 0.55) / lb2, full);
                // ...and a B much brighter than the picture it replaces is turned down as a whole: the
                // flood may lift the picture's mean a little (to 0.22 at least, 0.40 at most), not to B's own
                if (full > 0.0) {
                    float mA = luma(textureLod(u_as, vec2(0.5), 12.0).rgb) * u_gain;
                    float mB = u_has_b > 0.5 ? luma(textureLod(u_b, vec2(0.5), 12.0).rgb) * u_gain : mA * 1.1;
                    B *= mix(1.0, min(1.0, clamp(mA + 0.12, 0.22, 0.40) / max(mB, 0.02)), full);
                }
            }
            col = mix(col, B, wm * u_bmix);
        }
    }

    // ---- glass: the letters are lenses made of the picture (no fill of their own)
    float gl = glass * inside;
    if (gl > 0.002) {
        float t = clamp(S / 0.10, 0.0, 1.0);
        float bend = (1.0 - t); bend *= bend;
        // a thick lens: near the rim the ray is bent right across the stroke, so the letter shows
        // a squeezed, displaced, slightly magnified copy of the picture beyond it
        vec2 o = nflip * (bend * 0.46 + 0.08) * em / u_res;
        vec2 base = (uv + duv - 0.5) * 0.92 + 0.5;
        vec3 G = vec3(texture(u_a, base + o * 0.80).r, texture(u_a, base + o).g, texture(u_a, base + o * 1.24).b);
        // frosted: inside the letter the picture's fine detail is smoothed away, so on a busy
        // picture the letters read by texture (calm inside, busy outside) before brightness
        G = mix(G, textureLod(u_as, base + o, 1.5).rgb, 0.3);
        G = mix(G, textureLod(u_as, base + o * 0.6, 3.2).rgb, u_frost);
        G = grade(G);
        float lg = luma(G);
        // separation by luminance only: the glass gathers light (or, on a bright picture, shades it)
        // just enough to stand clear of the local mean; the picture's own structure stays inside
        vec3 tintc = mix(vec3(1.0), u_accent, 0.35);
        vec3 lifted = G * 1.22 + tintc * (0.03 + (0.55 + 0.35 * u_frost) * max(Lm + 0.22 + 0.12 * u_frost - lg * 1.22, 0.0));
        vec3 sunk = G * clamp((Lm - 0.30 - 0.08 * u_frost) / max(lg, 0.05), 0.22, 0.75);
        G = mix(sunk, lifted, pol);
        col = mix(col, G, gl);
        // bevel: light from the upper left, a darker inner line on the far side
        float facing = dot(nflip, normalize(vec2(0.5, -0.8)));
        col += gl * pow(max(facing, 0.0), 2.0) * bend * 0.55 * tintc;
        col *= 1.0 - gl * pow(max(-facing, 0.0), 2.0) * bend * 0.45;
    }

    // ---- stroke words: the interior is read from the same output-resolution field as the line,
    //      so the fill meets the line exactly. It is a dark veil (the line's opposite polarity),
    //      not a pale wash of the ink: it calms the picture inside the letter and keeps the
    //      counters open instead of fogging them over.
    bool fine_fill = false;
    if (u_has_fine > 0.5 && u_stroke > 0.001 && icw < 0.5) {
        vec4 ff0 = texture(u_fine, fuv);
        if (ff0.g > 0.5) {
            fine_fill = true;
            float vin = aa(ff0.r * ff0.g) * fillA;
            if (vin > 0.002) {
                float focus = smoothstep(0.56, 0.82, emph);
                float paint = clamp(max(tint, focus * 0.9), 0.0, 1.0);
                vec3 veil = mix(u_ink_light, u_ink_dark, pol);
                veil = mix(veil, wcol * mix(1.25, 0.22, pol), paint * 0.6);
                col = mix(col, veil, min(vin * 1.9, 0.62));
            }
        }
    }

    // ---- core fill (polarity per word), palette edge, newest-word highlight
    float fa = fine_fill ? 0.0 : fillA * inside;
    if (fa > 0.002) {
        vec3 ink = mix(u_ink_dark, u_ink_light, pol);
        // coloured (payoff) words stay loud on any background: bright fill, dark rim
        float polc = max(pol, tint * 0.75);
        vec3 tinted = mix(wcol, wcol * 0.30, 1.0 - polc);
        vec3 fc = mix(ink, tinted, tint);
        float edge_in = 1.0 - smoothstep(0.0, 0.04, S);
        fc = mix(fc, mix(fc, tinted, 0.45), edge_in * (1.0 - tint));
        // newest word: full strength; settled words sit back a little (luminance, not hue)
        float nv = clamp(newv, 0.0, 1.0);
        fc *= mix(mix(1.0, u_settle, pol), 1.0, nv);
        // liquid looks: the ink is a bead. A lit upper-left shoulder, a tinted shade on the far side
        if (u_gloss > 0.0) {
            float tb = clamp(S / 0.09, 0.0, 1.0);
            float bend = (1.0 - tb) * (1.0 - tb);
            float facing = dot(nflip, normalize(vec2(0.5, -0.8)));
            vec3 shade = wcol * 0.62;
            fc = mix(fc, mix(shade, fc, 1.0 - polc), u_gloss * pow(max(-facing, 0.0), 1.5) * bend * 0.8 * polc);
            fc += u_gloss * pow(max(facing, 0.0), 2.0) * bend * 0.35;
        }
        fc = mix(fc, mix(fc, wcol, 0.25) + 0.06, nv * (1.0 - tint) * pol);
        fc += vec3(0.10) * nv * tint;
        // the picture shows faintly through the ink
        vec3 thr = fc * (0.55 + 0.9 * luma(A)) + (A - luma(A)) * 0.25;
        fc = mix(fc, thr, u_through);
        // ...and the ink takes on the hue of the picture around it (hue only: brightness is kept)
        vec3 hue = blur / max(luma(blur), 0.06);
        hue = mix(vec3(1.0), clamp(hue, vec3(0.45), vec3(1.7)), smoothstep(0.02, 0.12, luma(blur)));
        vec3 hued = fc * hue;
        hued *= luma(fc) / max(luma(hued), 0.02);
        fc = mix(fc, min(hued, vec3(1.0)), u_bleedhue * (1.0 - tint));
        col = mix(col, fc, fa);
    }

    // ---- stroke: a hollow monoline from the output-resolution distance, not the half-size field.
    //      One band of constant width on the glyph outline (counters stay open, bold stems stay
    //      hollow) plus a thin opposite-polarity halo just outside it. No second copy, no blur.
    {
        float fine_em = 0.0, fd = d;
        if (u_has_fine > 0.5) {
            vec4 ff = texture(u_fine, fuv);
            fine_em = ff.g;
            fd = ff.r * ff.g;
        }
        bool fine_on = u_has_fine > 0.5 && u_stroke > 0.001 && fine_em > 0.5 && icw < 0.5;
        if (fine_on) {
            // plain words stay the look's ink. A focus word (emph above the plain cap of 0.55)
            // is a heavier line in its own colour, so it reads at a sofa's distance on wire art.
            float focus = smoothstep(0.56, 0.82, emph);
            float paint = clamp(max(tint, focus * 0.9), 0.0, 1.0);
            float sw = stroke_px(fine_em) * mix(1.0, 1.2, focus);
            if (abs(fd) < sw + 5.0) {
                vec3 ink = mix(u_ink_dark, u_ink_light, pol);
                vec3 painted = mix(wcol, mix(wcol, vec3(1.0), 0.2), pol);
                ink = mix(ink, painted, paint);
                ink = mix(ink, mix(ink, vec3(1.0), 0.35), clamp(newv - 0.9, 0.0, 1.0));
                vec3 rimc = mix(u_ink_light, u_ink_dark, pol);
                float line = stroke_line(fd, sw);
                col = mix(col, rimc, stroke_halo(fd, sw) * 0.9);
                col = mix(col, ink, line);
                stroke_a = max(stroke_a, line);
            }
        }
    }

    // ---- rim: thin, opposite polarity; outline-only words draw a stroke instead of a fill
    // (not at the far limit of the field: there the filtered em runs down to nothing, which would
    //  put the "edge" of d = S * em under every pixel and draw a hairline round the whole band)
    // A pixel the fine stroke already owns is not drawn again from the half-size field.
    bool fine_pixel = u_has_fine > 0.5 && u_stroke > 0.001 && texture(u_fine, fuv).g > 0.5;
    if (present > 0.5 && outside < 0.9 && icw < 0.5 && !fine_pixel) {
        float rw = max(u_rim * em, 2.6);
        vec3 rim_dark = u_ink_dark * 0.6;
        vec3 rim_light = mix(u_ink_light, wcol, 0.35);
        // outline-only (backing vocals, and a stroke the fine field did not cover)
        float ol = (1.0 - max(max(fillA, glass), win));
        if (ol > 0.01) {
            if (u_stroke > 0.001) {
                float focus = smoothstep(0.56, 0.82, emph);
                float paint = clamp(max(tint, focus * 0.9), 0.0, 1.0);
                float sw = stroke_px(em) * mix(1.0, 1.2, focus);
                vec3 ink = mix(u_ink_dark, u_ink_light, pol);
                vec3 painted = mix(wcol, mix(wcol, vec3(1.0), 0.2), pol);
                ink = mix(ink, painted, paint);
                ink = mix(ink, mix(ink, vec3(1.0), 0.35), clamp(newv - 0.9, 0.0, 1.0));
                vec3 rimc = mix(u_ink_light, u_ink_dark, pol);
                float line = stroke_line(d, sw);
                col = mix(col, rimc, stroke_halo(d, sw) * 0.9 * ol);
                col = mix(col, ink, line * ol);
                stroke_a = max(stroke_a, line * ol);
            } else {
                float sw = max(0.028 * em, 2.2);
                float stroke = aa(d + sw) - aa(d - sw);
                float sh = aa(d + sw + 2.0) - aa(d + sw);
                col = mix(col, mix(rim_light, rim_dark, pol), sh * ol * 0.55);
                col = mix(col, mix(rim_dark, rim_light, pol), stroke * ol * 0.95);
            }
        }
        // a window look keeps an outline through a flood, so the letters do not become holes in B
        if (fl > 0.02 && win > 0.15) {
            float swf = max(0.045 * em, 4.0);
            vec3 ink = mix(u_ink_dark, u_ink_light, pol);
            float amt = 0.95;
            if (u_bkeep > 0.5) {
                // the flood has replaced the picture, so the stroke steps off THAT and
                // takes the palette. A thin white line on the grey hash did not read.
                swf = max(0.062 * em, 5.5);
                ink = luma(col) > 0.42 ? u_ink_dark : u_ink_light;
                ink = mix(ink, u_accent, 0.40);
                amt = 1.0;
            }
            float stk = aa(d + swf) - aa(d - swf);
            col = mix(col, ink, stk * clamp(fl, 0.0, 1.0) * amt);
        }
        float rim = (aa(d + rw) - aa(d)) * smoothstep(0.0, 1.0, (d + rw) / rw + 0.35);
        vec3 rc = mix(rim_light, rim_dark, max(pol, tint * fillA));
        float ralpha = mix(0.85, 0.55, glass) * max(fillA, max(glass, win * 0.9)) * (1.0 - fl_guard(0.0));
        col = mix(col, rc, rim * ralpha);
        // caustic: bright thin line just inside the edge (glass, windows, portal).
        // Portal's takes the palette accent; a white one read as a UI stroke.
        float cw = max(mix(0.012, 0.017, glass) * em, 1.3);
        float ca = exp(-pow((d - cw * 1.2) / cw, 2.0)) * u_caustic * max(glass, win);
        vec3 caustic = u_bkeep > 0.5 ? mix(u_accent, u_ink_light, 0.35) : mix(vec3(1.0), u_accent, 0.35);
        col += ca * caustic * mix(0.85, mix(0.35, 1.0, pol), glass);
        // second, luminous rim outside the dark one on payoff words (marquee)
        if (u_double > 0.0) {
            float d2 = d + rw;
            float w2 = max(0.016 * em, 1.8);
            float lr = (aa(d2 + w2) - aa(d2)) * u_double * tint;
            col = mix(col, mix(wcol, vec3(1.0), 0.55), lr * 0.95);
        }
    }

    // ---- an icon, in the look's own material. It is lit and coloured by the picture it is in:
    //      the same bead shading, hue bleed, glass and window as the letters, in its hit colour.
    float iccov = 0.0;
    if (icw > 0.0) {
        float cov = aa(d);
        float mode = u_icstyle.x;
        float tb = clamp(S / 0.09, 0.0, 1.0);
        float bend = (1.0 - tb) * (1.0 - tb);                 // 1 at the outline, 0 well inside
        float facing = dot(nflip, normalize(vec2(0.5, -0.8)));    // > 0 on the upper-left shoulder
        vec3 hc = iccol;
        // what the icon "sees" of the picture round it: a soft copy, looked up a little outward
        vec2 look = uv + duv - nflip * (0.10 * em * (0.4 + bend)) / u_res;
        vec3 env = grade(textureLod(u_as, look, 2.6).rgb);
        float le = luma(env);
        // the hit colour has to step off the picture it sits on: more than a sixth of a turn in hue
        // and a real gap in luma. User colours stay inside the palette (the CPU already chose).
        if (u_icstyle.w < 0.5) {
            float env_sat = max(env.r, max(env.g, env.b)) - min(env.r, min(env.g, env.b));
            float dh = hue_of(hc) - hue_of(env);
            dh = dh - floor(dh + 0.5);
            float ad = abs(dh);
            float dl = abs(luma(hc) - le);
            // hue is meaningless on a black or grey patch: only step off a picture that has a hue
            if (env_sat > 0.08 && ad < 0.167) {
                float dir = ad < 0.02 ? 1.0 : (dh >= 0.0 ? 1.0 : -1.0);
                // a warm stop rotated backwards wraps into magenta; step the other way
                if (hue_of(hc) < 0.18 && dir < 0.0) dir = 1.0;
                hc = hue_rotate(hc, dir * max(0.18, 0.19 - ad));
            }
            float lhc = luma(hc);
            if (abs(lhc - le) < 0.15)
                hc = hue_at(hc, le < 0.45 ? min(lhc + 0.22, 0.9) : max(lhc - 0.22, 0.08));
        }
        vec3 hn = hc / max(luma(hc), 0.08);
        vec3 body;
        float ralpha = 0.85;
        vec3 rim_dark = u_ink_dark * 0.6;
        vec3 rim_light = mix(u_ink_light, hc, 0.35);
        vec3 rc = mix(rim_light, rim_dark, icpol);            // opposite polarity to the icon
        if (mode < 0.5) {
            // ink: a bead of the hit colour (deep on a bright picture, bright on a dark one)
            vec3 base = mix(hc * 0.34, hc, icpol);
            base *= 1.0 - 0.09 * icv;                         // lighter at the top
            if (u_icstyle.z > 0.5) base = mix(base, hue_at(u_accent, luma(base) * 0.9), 0.55 * smoothstep(-0.25, 0.75, icv));
            base *= 0.78 + 0.50 * le;                         // lit by the picture
            vec3 hue = env / max(le, 0.06);
            hue = mix(vec3(1.0), clamp(hue, vec3(0.5), vec3(1.6)), smoothstep(0.02, 0.12, le));
            vec3 hued = base * hue;
            hued *= luma(base) / max(luma(hued), 0.02);
            base = mix(base, min(hued, vec3(1.0)), min(0.12, 0.14 + 0.30 * u_bleedhue));
            vec3 thr = base * (0.55 + 0.9 * luma(A)) + (A - luma(A)) * 0.25;
            base = mix(base, thr, min(0.1, 0.6 * u_through));
            float gls = max(u_gloss, 0.45);
            base = mix(base, hc * mix(0.16, 0.5, icpol), gls * pow(max(-facing, 0.0), 1.5) * bend * 0.85);
            base += gls * pow(max(facing, 0.0), 2.0) * bend * mix(0.16, 0.42, icpol) * mix(vec3(1.0), hn, 0.3);
            // a slim sheen across the upper part, as a bead has
            base += gls * 0.10 * icpol * smoothstep(0.35, -0.6, icv) * tb * mix(vec3(1.0), hn, 0.5);
            body = base;
            if (u_double > 0.0) {                             // marquee: a second, luminous rim outside
                float rw0 = max(u_rim * em, 2.6);
                float d2 = d + rw0;
                float w2 = max(0.016 * em, 1.8);
                col = mix(col, mix(hc, vec3(1.0), 0.55), (aa(d2 + w2) - aa(d2)) * 0.95);
            }
        } else if (mode < 1.5) {
            // window: the other visual through the icon, stained with the hit colour
            vec2 uvb = uv + duv * 0.5 + nflip * (-0.05 * em * (1.0 - clamp(S / 0.08, 0.0, 1.0))) / u_res;
            vec3 B = mix(sampleB(uvb), texture(u_a, (uvb - 0.5) * 0.9 + 0.5).rgb, clamp(fl, 0.0, 1.0));
            if (u_bkeep > 0.5) {
                // portal's icon is a window onto the same second picture as the blob
                B = portal_b(B);
            } else {
                float lb = luma(B);
                // the window is bright on a dark picture and dark on a bright one; which is the
                // icon's own (eased) polarity, the same over the whole icon, so no seam runs through it
                float sb = smoothstep(0.0, 1.0, lb);
                float tgt = mix(lb, mix(0.30 * sb, mix(0.44, 1.0, sb), icpol), u_bremap);
                B = mix(B * (tgt / max(lb, 0.04)), B + (tgt - lb), 0.5);
                B = grade(clamp(B, 0.0, 1.4));
            }
            body = stain(B, hc, u_bkeep > 0.5 ? 0.45 : 0.6);
            body *= 1.0 - 0.30 * bend * pow(max(-facing, 0.0), 1.5);
            float cw = max(0.014 * em, 1.4);
            body += exp(-pow((d - cw * 1.2) / cw, 2.0)) * 0.9 * mix(hc, vec3(1.0), 0.25) * mix(0.3, 1.0, icpol);
            rc = mix(mix(u_ink_light, hc, 0.6), rim_dark, icpol);
            ralpha = 0.8;
        } else if (mode < 2.5) {
            // glass: a thick lens made of the picture, stained with the hit colour
            float t = clamp(S / 0.10, 0.0, 1.0);
            float bd = (1.0 - t); bd *= bd;
            vec2 o = nflip * (bd * 0.46 + 0.08) * em / u_res;
            vec2 base = (uv + duv - 0.5) * 0.92 + 0.5;
            vec3 G = vec3(texture(u_a, base + o * 0.80).r, texture(u_a, base + o).g, texture(u_a, base + o * 1.24).b);
            G = mix(G, textureLod(u_as, base + o, 1.5).rgb, 0.3);
            G = mix(G, textureLod(u_as, base + o * 0.6, 3.2).rgb, u_frost);
            G = grade(G);
            float lg = luma(G);
            vec3 lifted = G * 1.22 + hn * (0.03 + (0.55 + 0.35 * u_frost) * max(Lm + 0.22 + 0.12 * u_frost - lg * 1.22, 0.0));
            vec3 sunk = G * clamp((Lm - 0.30 - 0.08 * u_frost) / max(lg, 0.05), 0.22, 0.75);
            G = mix(sunk, lifted, icpol);
            G = stain(G, hc, 0.72);
            G += pow(max(facing, 0.0), 2.0) * bd * 0.55 * mix(vec3(1.0), hn, 0.4);
            G *= 1.0 - pow(max(-facing, 0.0), 2.0) * bd * 0.45;
            float cw = max(0.017 * em, 1.3);
            G += exp(-pow((d - cw * 1.2) / cw, 2.0)) * mix(0.35, 1.0, icpol) * mix(hc, vec3(1.0), 0.3);
            body = G;
            ralpha = 0.55;
        } else if (mode > 2.5) {
            // Line-art looks stroke their words. The icon is not a word: this fills the logo's
            // own silhouette from the fine field (counters stay open). The lyric stroke width
            // is not used, and the body is the hit colour, not the white/grey lyric ink.
            float idist = best * bem;
            cov = smoothstep(-1.35, 1.05, idist);
            body = mix(hc * 0.40, hc, icpol);
            float outside = -idist;
            float rw = 3.0;
            float rim = smoothstep(-0.35, 0.85, outside) * (1.0 - smoothstep(rw, rw + 1.6, outside));
            col = mix(col, mix(vec3(0.97), vec3(0.02), icpol), rim * 0.92);
            ralpha = 0.0;
        }
        // the hit: the icon itself lights up a little, in its new colour (never to white)
        body += icflash * 0.10 * hn * mix(0.4, 1.0, icpol);
        // a thin, hard keyline of the opposite polarity. The letters' rim (u_rim * em) is a
        // share of the size: at an icon's em that is a soft band a dozen px wide, which read as a
        // dark halo round the logo on a dark picture (and a pale glow on a bright one).
        float rw = max(0.0075 * em, 1.6);
        float rim = aa(d + rw) - aa(d);
        col = mix(col, rc, rim * ralpha);
        col = mix(col, body, cov);
        iccov = cov;
    }

    // ---- ghost glow (added light, faint)
    // (not over an icon: its own wake would wash its colour out)
    // a live stroke is the line itself: the ghost must not lay a second, smeared copy on it
    col += gh.rgb * u_ghost_gain * (1.0 - 0.8 * iccov) * (1.0 - stroke_a);
    // on a near-black picture a wake has nothing to move, so it may add a capped line of the light
    // ink. Never under a live word: that would be a plate.
    if (luma(A) < 0.07 && gh.a > 0.15)
        col += u_ink_light * min(gh.a * 0.12, 0.06) * (1.0 - present);
    // a ripple moves light and adds none where there is a picture to move. On black (line art)
    // there is nothing to displace, so a thin ring of the accent is drawn there. It stays a line:
    // the cap is under a flash, and it is not laid over live text or the icon.
    if (crest != 0.0) {
        float local = luma(A);
        float on_black = smoothstep(0.16, 0.035, local);
        float ring = smoothstep(0.16, 0.58, abs(crest));
        vec3 ringc = mix(u_accent, vec3(1.0), 0.35);
        col += ringc * min(ring * 0.62, 0.26) * on_black * (1.0 - present) * (1.0 - iccov);
        col *= clamp(1.0 + crest * u_crest * mix(1.05, 0.30, smoothstep(0.03, 0.42, local)), 0.32, 1.8);
    }

    // ---- finish: contrast, saturation, soft shoulder, dither
    col = (col - 0.5) * u_contrast + 0.5;
    float l = luma(col);
    col = mix(vec3(l), col, u_sat);
    col = max(col, vec3(0.0));
    // brightness: 0.5 is exactly 1x (presets.brightness_gain). The shoulder below is unchanged,
    // so at 0.5 the picture matches the old finish and at 1 the extra gain does not hard-clip.
    float brt = clamp(u_brightness, 0.0, 1.0);
    float bgain = mix(0.4, 1.0, clamp(brt * 2.0, 0.0, 1.0));
    bgain = mix(bgain, 1.3, clamp(brt * 2.0 - 1.0, 0.0, 1.0));
    col *= bgain;
    vec3 hi = max(col - 0.82, vec3(0.0));
    col = min(col, vec3(0.82)) + 0.18 * (1.0 - exp(-hi / 0.18));
    // ---- corner colour sweep: behind a soft front the picture takes the icon's hue and keeps its
    //      own brightness exactly (done after the tone curve, so the shown luma does not move)
    if (u_burst.w > 0.001) {
        float rb = length(px - u_burst.xy);
        float m = u_burst.w * smoothstep(u_burst.z + u_burstc.w, u_burst.z - u_burstc.w, rb);
        if (m > 0.001) {
            vec3 c1 = min(col, vec3(1.0));
            col = mix(col, hue_at(u_burstc.rgb, luma(c1)), 0.8 * m);
        }
    }
    col += (hash13(vec3(gl_FragCoord.xy, fract(u_time) * 60.0)) - 0.5) / 255.0;
    if (u_debug > 1.5) col = gh.rgb * 8.0;
    else if (u_debug > 0.5) col = vec3(S / SP * 0.5 + 0.5, present * 0.5, inside);
    o_col = vec4(col, 1.0);
}
""".replace("* (1.0 - fl_guard(0.0))", "") % {"SP": SPREAD_EM, "HSP": HI_SPREAD_EM, "NOISE": NOISE_GLSL}


# --------------------------------------------------------------------------- flash limiter
# The rule (WCAG 2.2, "general flash and red flash thresholds", which is the television rule of
# ITU-R BT.1702 / Ofcom adapted for a desk): no more than three general flashes and no more than
# three red flashes in any one second, unless the flashing area is small. A general flash is a
# pair of opposing changes in relative luminance of 10 % or more of the maximum where the darker
# state is below 0.80. A red flash is a pair of opposing transitions involving a saturated red;
# the working definition used here is the older one, a change of more than 20 in
# (R - G - B) x 320 with negative values taken as zero and linear R, G, B (it needs no chromaticity
# and counts more than the newer one does). A fine balanced pattern (cells under 0.1 degree) is
# exempt.
#
# "Small" is where the two differ. Television: a quarter of the screen. WCAG: a quarter of any
# 10 degree field, which on its reference screen is a ninth of the picture, because a desk
# monitor is watched from closer. This is a television picture, so the television area is the
# default (FLASH_FIELD: the whole picture). FLASH_FIELD = 5 gives the WCAG field for a screen
# that fills 30 degrees, at the price of holding the picture much more often on loud music
# (measured: docs/lyric-engine.md, Flash limiter).
FLASH_MAX_PER_S = 3.0        # flashes (pairs of opposing transitions) allowed in any one second
FLASH_SWING = 0.10           # change of relative luminance that makes a transition
FLASH_DARK = 0.80            # ...unless the darker of the two states is at least this bright
FLASH_RED_SWING = 20.0 / 320.0   # change of max(R - G - B, 0) that makes a red transition
FLASH_COUNT = 0.95           # transitions are counted from this share of a swing
FLASH_SECOND = 1.0 - 0.4 / 30.0  # the second, less a part of a frame: seven transitions spread over exactly one
                             # second are three flashes a second, which is allowed; any closer is not
FLASH_CELLS = (16, 9)        # areas whose mean is judged: 1/144 of the picture each
FLASH_FIELD = 16             # cells per side of the field the area rule is applied in (16: the whole picture)
FLASH_AREA = 0.25            # share of a field that may flash over the limit
FLASH_AREA_ON = 0.8          # ...acted on from this share of it
FLASH_AREA_OFF = 0.5         # ...and, once acting, down to this share (so an area near the limit is not let go and caught again)
FLASH_HOLD = 0.5             # seconds a field stays under watch after it was last over
FLASH_GRID = (192, 108)      # elements measured: 10 px at 1080p, about 0.15 degree on a screen filling 30
FLASH_TILE = 6               # elements per side of a tile of the fine-pattern check (32 x 18 tiles)
FLASH_BUZZ = (8, 0.35)       # an element is alternating when it made this many transitions in this many seconds
# Gentle limiter: only a cell offered this many transitions in one second (6 flashes, strobe
# rate) is low-passed. The offered-transition buffer holds exactly this many, so "12" means
# the cell has been flashing at least that fast for the whole second. Slower flashes pass.
GENTLE_TRANSITIONS = 12


class _Transitions:
    """Per element: the transitions of one signal, by hysteresis. A transition is a move of at
    least ``theta`` away from the last extreme, against the direction that led to it. Before an
    element has a direction it has two extremes, and its first transition is the first time they
    are ``theta`` apart. The times of the last ``keep`` transitions are remembered."""

    def __init__(self, n, theta, keep, dark=None):
        self.theta, self.dark = float(theta), dark
        self.ext = np.zeros(n, np.float32)
        self.far = np.zeros(n, np.float32)       # the other (upper) extreme, while there is no direction
        self.sign = np.zeros(n, np.float32)
        self.times = np.full((keep, n), -1e9)
        self.idle = np.arange(n)                 # elements without a direction yet

    def start(self, v):
        self.ext[:] = v
        self.far[:] = v
        self.sign[:] = 0.0
        self.times[:] = -1e9
        self.idle = np.arange(self.ext.size)

    def probe(self, v):
        """The elements that would make a transition if they showed ``v``, and which of them upward."""
        th = self.theta
        m = (self.ext - v) * self.sign >= th
        z = self.idle
        if z.size:
            vz = v[z]
            m[z] = (vz - self.ext[z] >= th) | (self.far[z] - vz >= th)
        if self.dark is not None and float(v.max()) >= self.dark:
            m &= np.minimum(v, self.ext) < self.dark
        idx = np.flatnonzero(m)
        if not idx.size:
            return idx, _NO_UP
        sg = self.sign[idx]
        return idx, np.where(sg != 0.0, sg < 0.0, v[idx] - self.ext[idx] >= th)

    def commit(self, v, idx, up, t):
        """Show ``v``; ``idx, up`` are probe(v)."""
        np.copyto(self.ext, v, where=((v - self.ext) * self.sign) > 0.0)
        z = self.idle
        if z.size:
            vz = v[z]
            self.far[z] = np.maximum(self.far[z], vz)
            self.ext[z] = np.minimum(self.ext[z], vz)
        if idx.size:
            self.sign[idx] = np.where(up, 1.0, -1.0)
            self.ext[idx] = v[idx]
            self.times[1:, idx] = self.times[:-1, idx]
            self.times[0, idx] = t
            if z.size:
                self.idle = np.flatnonzero(self.sign == 0.0)

    def within(self, k, t, span=FLASH_SECOND):
        """Elements with at least ``k`` transitions in the last second."""
        return self.times[k - 1] > t - span


_NO_UP = np.zeros(0, bool)


def _fields(frac, fh, fw):
    """Mean of ``frac`` (rows x cols) over every position of an fh x fw field."""
    ii = np.zeros((frac.shape[0] + 1, frac.shape[1] + 1))
    ii[1:, 1:] = frac.cumsum(axis=0).cumsum(axis=1)
    return (ii[fh:, fw:] - ii[:-fh, fw:] - ii[fh:, :-fw] + ii[:-fh, :-fw]) / float(fh * fw)


def _cover(over, fh, fw, shape):
    """The cells covered by the fields marked in ``over``."""
    cells = np.zeros(shape, bool)
    for i, j in zip(*np.nonzero(over)):
        cells[i:i + fh, j:j + fw] = True
    return cells


class FlashGuard:
    """The limiter's decision for large-area flashes, on the CPU, per frame. No GL.

    The picture is judged in cells (FLASH_CELLS, each the mean of 1/144 of the picture: over an
    area that size motion and texture average out and a flash is left). Each cell carries two
    signals, relative luminance and the red measure, and for each the transitions of what was
    offered and of what was shown, counted exactly as the rule counts them.

    step() takes this frame's candidate values and returns how much of the PREVIOUS output to keep
    in each cell (0 = show the frame untouched; the blend is done in linear light, so what a cell
    then shows is known). Nothing is held unless cells over the limit fill more than FLASH_AREA of
    the field (see FLASH_FIELD); then, in that field, and only for the cells that are over:

      * the hard rule: with six transitions (three flashes) shown in the last second, a move that
        would be a seventh is cut short just under a transition. Only the excess is taken off: a
        cell pulsing four times a second still shows three of the four.
      * smoothing: a cell offered far more than that (a strobe) follows its input through a
        low-pass instead, so it settles near its mean and is not chopped into a slower strobe.

    Up to three flashes a second (a beat pulse that jumps and decays is one) pass untouched
    whatever their size, and so does anything that flashes over a small area.
    """

    def __init__(self, shape=(FLASH_CELLS[1], FLASH_CELLS[0]), field=FLASH_FIELD, max_per_s=FLASH_MAX_PER_S):
        self.shape = (int(shape[0]), int(shape[1]))
        self.n = self.shape[0] * self.shape[1]
        self.fh, self.fw = min(int(field), self.shape[0]), min(int(field), self.shape[1])
        self.budget = k = int(round(2 * max_per_s))           # transitions in any one second
        self.sig = [(_Transitions(self.n, theta * FLASH_COUNT, 2 * k, dark),      # offered
                     _Transitions(self.n, theta * FLASH_COUNT, k + 1, dark))      # shown
                    for theta, dark in ((FLASH_SWING, FLASH_DARK), (FLASH_RED_SWING, None))]
        self._zero = np.zeros(self.shape, np.float32)
        self.gentle = False                               # strobe-rate cells only; see step()
        self.reset()

    def reset(self):
        self.prev = None                                      # last shown, per signal
        self.strength = np.zeros(self.n)
        self.watch = np.full(self.shape, -1e9)                # until when each cell is under watch
        self.active = False
        self.t = 0.0
        self.frames = 0
        self.limited_frames = 0
        self.offered = 0.0            # transitions offered and shown, in whole pictures' worth
        self.shown = 0.0
        self.last_alpha = 0.0
        self.last_area = 0.0

    def step(self, lum, dt, red=None, held=None):
        """``held``: a hold already decided elsewhere for these cells (the fine-pattern check)."""
        lum = np.asarray(lum, np.float32).ravel()
        cand = [lum, np.zeros_like(lum) if red is None else np.asarray(red, np.float32).ravel()]
        dt = float(dt)
        dt = 1.0 / 30.0 if not np.isfinite(dt) else min(max(dt, 1e-3), 0.25)
        self.t += dt
        t = self.t
        self.frames += 1
        if self.prev is None:
            for (inp, out), c in zip(self.sig, cand):
                inp.start(c)
                out.start(c)
            self.prev = [c.copy() for c in cand]
            return self._zero
        k = self.budget
        flags = np.zeros(self.n, bool)
        want = []
        offered_n = None
        for (inp, out), c in zip(self.sig, cand):
            idx, up = inp.probe(c)
            inp.commit(c, idx, up, t)
            self.offered += idx.size / self.n
            w = out.probe(c)
            want.append(w)
            if self.gentle:
                n_here = (inp.times > t - FLASH_SECOND).sum(axis=0)
                offered_n = n_here if offered_n is None else np.maximum(offered_n, n_here)
            else:
                flags |= inp.within(k + 1, t) | out.within(k + 1, t)
                if w[0].size:
                    flags[w[0]] |= out.within(k, t)[w[0]]
        if self.gentle:
            flags = offered_n >= GENTLE_TRANSITIONS
        some = bool(flags.any())
        if not self.active and not some and held is None:
            # nothing is over the limit anywhere: the frame is shown as it is
            for (inp, out), c, w in zip(self.sig, cand, want):
                out.commit(c, w[0], w[1], t)
                self.shown += w[0].size / self.n
            self.prev = cand
            self.last_alpha = 0.0
            return self._zero

        # --- area: only cells inside a field of which too much is over the limit
        if some:
            share = FLASH_AREA_OFF if bool((self.watch > t - dt).any()) else FLASH_AREA_ON
            over = _fields(flags.reshape(self.shape).astype(np.float64), self.fh, self.fw) >= FLASH_AREA * share - 1e-9
            if over.any():
                self.watch[_cover(over, self.fh, self.fw, self.shape)] = t + FLASH_HOLD
        watched = (self.watch > t).ravel()
        self.last_area = float(watched.mean())
        # --- smoothing: a cell offered a strobe follows it through a low-pass.
        # Gentle skips the hard rule below and only reaches here for strobe-rate cells.
        if self.gentle:
            goal = np.where(watched & (offered_n >= GENTLE_TRANSITIONS), 1.0, 0.0)
        else:
            excess = np.zeros(self.n)
            for inp, _out in self.sig:
                excess = np.maximum(excess, (inp.times > t - FLASH_SECOND).sum(axis=0) - k)
            goal = np.where(watched, np.clip((excess - 2.0) / 3.0, 0.0, 1.0), 0.0)
        rate = np.where(goal > self.strength, 1.0 - np.exp(-dt / 0.06), 1.0 - np.exp(-dt / 0.5))
        self.strength += (goal - self.strength) * rate
        self.strength[(self.strength < 0.03) & (goal <= 0.0)] = 0.0
        tau = 0.5 * self.strength
        alpha = np.where(tau > 1e-3, np.exp(-dt / np.maximum(tau, 1e-3)), 0.0)
        if held is not None:
            alpha = np.maximum(alpha, np.asarray(held, np.float64).ravel())
        # --- the hard rule: a watched cell that has shown the second's transitions shows no more.
        # Gentle does not use it: a strobe is low-passed above, and anything slower is left alone.
        if watched.any() and not self.gentle:
            for (inp, out), c, prev in zip(self.sig, cand, self.prev):
                full = watched & out.within(k, t)
                if not full.any():
                    continue
                v = c + (prev - c) * alpha
                idx, up = out.probe(v)
                sel = full[idx]
                b, upb = idx[sel], up[sel]
                if not b.size:
                    continue
                # stopped 0.8 of a transition from the extreme it would have left (or where it
                # was, if it was already further than that)
                bound = out.ext[b] + np.where(upb, 0.8, -0.8) * out.theta
                vb, pb = v[b], prev[b]
                vb = np.where(upb, np.minimum(vb, np.maximum(pb, bound)), np.maximum(vb, np.minimum(pb, bound)))
                d = c[b] - pb
                ok = np.abs(d) > 1e-6
                a = np.where(ok, (c[b] - vb) / np.where(ok, d, 1.0), 1.0)
                alpha[b] = np.maximum(alpha[b], np.clip(a, 0.0, 1.0))
        alpha[alpha < 0.004] = 0.0
        shown = []
        for (inp, out), c, prev in zip(self.sig, cand, self.prev):
            v = (c + (prev - c) * alpha).astype(np.float32)
            idx, up = out.probe(v)
            out.commit(v, idx, up, t)
            self.shown += idx.size / self.n
            shown.append(v)
        self.prev = shown
        self.active = bool(self.strength.any()) or bool(watched.any())
        self.last_alpha = float(alpha.max())
        if self.last_alpha > 0.0:
            self.limited_frames += 1
        return alpha.reshape(self.shape).astype(np.float32)


class FineGuard:
    """The fine-pattern check: a pattern too fine to move the mean of a cell, alternating in place
    (stripes or a checkerboard that invert every frame or two). Each element (FLASH_GRID) is
    followed for transitions as a cell is. An element that made FLASH_BUZZ transitions in a third
    of a second is alternating; something that merely moves across it does not do that. Where
    alternating elements fill more than FLASH_AREA of the field, the tiles they fill
    follow their input through a low-pass. Works on what is offered only.

    step() returns the hold per tile (rows x cols of FLASH_TILE elements), or None when there is none.
    """

    def __init__(self, shape=(FLASH_GRID[1], FLASH_GRID[0]), tile=FLASH_TILE, field=None):
        self.shape = (int(shape[0]), int(shape[1]))
        self.n = self.shape[0] * self.shape[1]
        self.tile = int(tile)
        self.th, self.tw = self.shape[0] // self.tile, self.shape[1] // self.tile
        field = FLASH_FIELD * FLASH_GRID[0] // (FLASH_CELLS[0] * FLASH_TILE) if field is None else field
        self.fh, self.fw = min(int(field), self.th), min(int(field), self.tw)
        self.sig = [_Transitions(self.n, theta * FLASH_COUNT, FLASH_BUZZ[0], dark)
                    for theta, dark in ((FLASH_SWING, FLASH_DARK), (FLASH_RED_SWING, None))]
        self.reset()

    def reset(self):
        self.started = False
        self.strength = np.zeros((self.th, self.tw))
        self.watch = np.full((self.th, self.tw), -1e9)
        self.t = 0.0

    def step(self, lum, dt, red=None):
        cand = [np.asarray(lum, np.float32).ravel()]
        if red is not None:
            cand.append(np.asarray(red, np.float32).ravel())
        dt = float(dt)
        dt = 1.0 / 30.0 if not np.isfinite(dt) else min(max(dt, 1e-3), 0.25)
        self.t += dt
        t = self.t
        if not self.started:
            for tr, c in zip(self.sig, cand):
                tr.start(c)
            self.started = True
            return None
        buzz = None
        for tr, c in zip(self.sig, cand):
            idx, up = tr.probe(c)
            tr.commit(c, idx, up, t)
            b = tr.within(FLASH_BUZZ[0], t, FLASH_BUZZ[1])
            buzz = b if buzz is None else (buzz | b)
        some = bool(buzz.any())
        if not some and not self.strength.any():
            return None
        k = self.tile
        frac = np.zeros((self.th, self.tw))
        if some:
            frac = buzz.reshape(self.shape)[:self.th * k, :self.tw * k].reshape(self.th, k, self.tw, k).mean(axis=(1, 3))
            share = FLASH_AREA_OFF if bool((self.watch > t - dt).any()) else FLASH_AREA_ON
            over = _fields(frac, self.fh, self.fw) >= FLASH_AREA * share - 1e-9
            if over.any():
                self.watch[_cover(over, self.fh, self.fw, (self.th, self.tw))] = t + FLASH_HOLD
        goal = np.where(self.watch > t, np.clip(frac / 0.25, 0.0, 1.0), 0.0)
        rate = np.where(goal > self.strength, 1.0 - np.exp(-dt / 0.06), 1.0 - np.exp(-dt / 0.5))
        self.strength += (goal - self.strength) * rate
        self.strength[(self.strength < 0.03) & (goal <= 0.0)] = 0.0
        tau = 0.5 * self.strength
        alpha = np.where(tau > 1e-3, np.exp(-dt / np.maximum(tau, 1e-3)), 0.0)
        alpha[alpha < 0.004] = 0.0
        return alpha if alpha.any() else None


_MEASURE_FRAG = """
#version 330
uniform sampler2D u_src;
uniform vec2 u_step;        // a quarter of one output texel, in uv
in vec2 v_uv;
out vec4 o;
vec3 lin(vec3 c) { return mix(c / 12.92, pow((c + 0.055) / 1.055, vec3(2.4)), step(vec3(0.04045), c)); }
void main() {
    // relative luminance and the red measure (R - G - B, negative taken as zero), in linear light
    vec2 acc = vec2(0.0);
    for (int j = 0; j < 2; j++)
        for (int i = 0; i < 2; i++) {
            vec3 c = lin(clamp(texture(u_src, v_uv + (vec2(float(i), float(j)) * 2.0 - 1.0) * u_step).rgb, 0.0, 1.0));
            acc += vec2(dot(c, vec3(0.2126, 0.7152, 0.0722)), max(c.r - c.g - c.b, 0.0));
        }
    o = vec4(acc * 0.25, 0.0, 1.0);
}
"""

_COPY_FRAG = """
#version 330
uniform sampler2D u_src;
out vec4 o;
void main() { o = vec4(texelFetch(u_src, ivec2(gl_FragCoord.xy), 0).rgb, 1.0); }
"""

_PASS_FRAG = """
#version 330
uniform sampler2D u_src;
in vec2 v_uv;
out vec4 o;
void main() { o = vec4(texture(u_src, v_uv).rgb, 1.0); }
"""

_MIX_FRAG = """
#version 330
uniform sampler2D u_src, u_prev, u_alpha;
in vec2 v_uv;
out vec4 o;
vec3 lin(vec3 c) { return mix(c / 12.92, pow((c + 0.055) / 1.055, vec3(2.4)), step(vec3(0.04045), c)); }
vec3 enc(vec3 c) { return mix(c * 12.92, 1.055 * pow(c, vec3(1.0 / 2.4)) - 0.055, step(vec3(0.0031308), c)); }
void main() {
    ivec2 p = ivec2(gl_FragCoord.xy);
    float a = texture(u_alpha, v_uv).r;
    vec3 c = texelFetch(u_src, p, 0).rgb;
    // blended in linear light: the luminance shown is then exactly the blend of the two luminances
    if (a > 0.002) c = enc(mix(lin(c), lin(texelFetch(u_prev, p, 0).rgb), a));
    o = vec4(c, 1.0);
}
"""


class FlashLimiter:
    """GL side of the limiter: three full-size pictures (this frame, the one shown last, a spare),
    the measuring pass (relative luminance and red measure, reduced by exact halvings to
    FLASH_GRID and read back), the two decisions, and the blend."""

    def __init__(self, ctx, width, height):
        self.ctx = ctx
        self.W, self.H = width, height
        self.pic = [tex(ctx, (width, height), 4, "f1") for _ in range(3)]
        self.fbo = [ctx.framebuffer(color_attachments=[t]) for t in self.pic]
        self.gw, self.gh = FLASH_GRID
        self.m = tex(ctx, (self.gw * 4, self.gh * 4), 2, "f2", mips=True)
        self.m_fbo = ctx.framebuffer(color_attachments=[self.m])
        self.tw, self.th = self.gw // FLASH_TILE, self.gh // FLASH_TILE
        self.alpha = ctx.texture((self.tw, self.th), 1, dtype="f4")
        self.alpha.filter = (ctx.LINEAR, ctx.LINEAR)
        self.alpha.repeat_x = self.alpha.repeat_y = False
        self.measure = Quad(ctx, _MEASURE_FRAG)
        self.copy = Quad(ctx, _COPY_FRAG)
        self.mix = Quad(ctx, _MIX_FRAG)

        self.guard = FlashGuard()
        self.fine = FineGuard()
        self.last = None            # index of the picture shown last frame
        self.cur = 0

    def reset(self):
        self.guard.reset()
        self.fine.reset()
        self.last = None

    def begin(self):
        """The framebuffer the composite should draw this frame into."""
        self.cur = next(i for i in range(3) if i != self.last)
        return self.fbo[self.cur]

    def decide(self, lum, red, dt):
        """The hold per tile (th x tw) for a frame measured as ``lum``, ``red`` (gh x gw), or None."""
        cw, ch = FLASH_CELLS
        ky, kx, r = self.gh // ch, self.gw // cw, self.tw // cw
        fine = self.fine.step(lum, dt, red)
        held = None if fine is None else fine.reshape(ch, r, cw, r).mean(axis=(1, 3))
        cl = lum.reshape(ch, ky, cw, kx).mean(axis=(1, 3))
        cr = red.reshape(ch, ky, cw, kx).mean(axis=(1, 3))
        a = self.guard.step(cl, dt, cr, held)
        if self.guard.last_alpha <= 0.0:
            return None
        a = np.repeat(np.repeat(a, r, axis=0), r, axis=1)
        if fine is not None:
            a = np.maximum(a, fine)
        # spread by two tiles and then softened by one: the filtered hold is still at full strength
        # over all of a held cell, and falls away round it without the cell's outline showing
        h, w = a.shape
        p = np.pad(a, 2, mode="edge")
        a = np.max([p[i:i + h, j:j + w] for i in range(5) for j in range(5)], axis=0)
        p = np.pad(a, 1, mode="edge")
        return np.mean([p[i:i + h, j:j + w] for i in range(3) for j in range(3)], axis=0)

    def finish(self, target, dt):
        """Measure the frame just drawn, decide, and put the result in ``target``."""
        ctx = self.ctx
        src = self.pic[self.cur]
        self.m_fbo.use()
        ctx.viewport = (0, 0, self.gw * 4, self.gh * 4)
        self.measure.bind(u_src=src)
        self.measure.set(u_step=(0.25 / (self.gw * 4), 0.25 / (self.gh * 4)))
        self.measure.draw()
        self.m.build_mipmaps()
        # Same synchronous read as before (the hold is decided for this frame, so the pixels stay
        # identical). The destination buffer is reused so the read does not allocate.
        nbytes = self.gh * self.gw * 4
        meas = getattr(self, "_meas", None)
        if meas is None or len(meas) != nbytes:
            meas = bytearray(nbytes)
            self._meas = meas
            self._rawf = np.empty((self.gh, self.gw, 2), np.float32)
        self.m.read_into(self._meas, level=2, alignment=1)
        self._rawf[:] = np.frombuffer(self._meas, dtype=np.float16).reshape(self.gh, self.gw, 2)
        alpha = self.decide(self._rawf[..., 0], self._rawf[..., 1], dt)
        shown = self.cur
        ctx.viewport = (0, 0, self.W, self.H)
        if self.last is not None and alpha is not None:
            spare = next(i for i in range(3) if i not in (self.cur, self.last))
            self.alpha.write(np.ascontiguousarray(alpha, "f4").tobytes())
            self.fbo[spare].use()
            self.mix.bind(u_src=src, u_prev=self.pic[self.last], u_alpha=self.alpha)
            self.mix.draw()
            shown = spare
        target.use()
        ctx.viewport = (0, 0, self.W, self.H)
        self.copy.bind(u_src=self.pic[shown])
        self.copy.draw()
        self.last = shown


class Compositor:
    def __init__(self, ctx, width, height):
        self.ctx = ctx
        self.W, self.H = width, height
        self.quad = Quad(ctx, FRAG)
        self.flip_y = False
        self.calm = True                 # the flash limiter pass runs (calm or gentle)
        self.gentle = False              # calm's full rule; gentle is strobe-rate cells only
        self.limiter_level = "calm"      # off | gentle | calm, before a calm-message override
        self._calm_override = None       # None, or the bool a calm message forced
        self.limiter = None
        self._dummy = ctx.texture((2, 2), 4, data=bytes(16))
        self._pass = None
        self._zero4 = np.zeros((6, 4), np.float32)
        self._zero_ring = np.zeros((4, 4), np.float32)

    def draw(self, target, tex_a, tex_b, field, p, dt=1.0 / 30.0):
        """field: FieldPass; p: dict of uniforms prepared by the Stage."""
        ctx = self.ctx
        lim = None
        if self.calm:
            if self.limiter is None:
                self.limiter = FlashLimiter(ctx, self.W, self.H)
            lim = self.limiter
            lim.guard.gentle = bool(self.gentle)
            lim.begin().use()
        else:
            if self.limiter is not None and self.limiter.last is not None:
                self.limiter.reset()
            target.use()
        ctx.viewport = (0, 0, self.W, self.H)
        ctx.disable(ctx.BLEND)
        q = self.quad
        if tex_b is not None:
            # a flood asks for B's mean brightness: its smallest level, built for that frame only
            if p["scalars"].get("u_flood", (0, 0, 0, 0))[3] > 0.0:
                tex_b.build_mipmaps()
                tex_b.filter = (ctx.LINEAR_MIPMAP_LINEAR, ctx.LINEAR)
                self._b_mipped = tex_b
            elif getattr(self, "_b_mipped", None) is tex_b:
                tex_b.filter = (ctx.LINEAR, ctx.LINEAR)
                self._b_mipped = None
        q.bind(u_a=tex_a, u_as=field.small, u_b=tex_b if tex_b is not None else self._dummy,
               u_f0=field.f[0], u_f1=field.f[1], u_f2=field.f[2], u_f3=field.f[3],
               u_ghost=field.ghost_tex, u_ictex=p.get("icon_tex") or self._dummy,
               u_fine=field.fine if getattr(field, "has_fine", False) else self._dummy)
        q.set(u_res=(self.W, self.H), u_fres=(field.fw, field.fh),
              u_flip=1.0 if self.flip_y else 0.0,
              u_field=1.0 if field.has_field else 0.0,
              u_has_b=1.0 if tex_b is not None else 0.0, **p["scalars"])
        pal = np.asarray(p["palette"], dtype="f4")
        if pal.ndim != 2 or pal.shape[0] < 6:
            pal = np.atleast_2d(pal)
            if pal.shape[0] < 6:
                pal = np.concatenate([pal, np.repeat(pal[-1:], 6 - pal.shape[0], axis=0)], axis=0)
        q.set_bytes("u_pal", np.ascontiguousarray(pal[:6]))
        icons = p.get("icons")
        q.set_bytes("u_icon", self._zero4 if icons is None else icons[0])
        q.set_bytes("u_iconv", self._zero4 if icons is None else icons[1])
        q.set_bytes("u_icq", self._zero4 if icons is None else icons[2])
        q.set_bytes("u_iccol", self._zero4 if icons is None else icons[3])
        q.set_bytes("u_rip", self._zero4 if p.get("ripples") is None else p["ripples"])
        q.set_bytes("u_ring", self._zero_ring if p.get("rings") is None else p["rings"])
        q.draw()
        if lim is not None:
            lim.finish(target, dt)

    def passthrough(self, target, tex, dt=1.0 / 30.0):
        """Show ``tex`` as it is, without the stage, but still through the flash limiter. For the
        host when the stage failed on a frame: a raw preset is exactly what the limiter is for."""
        ctx = self.ctx
        ctx.disable(ctx.BLEND)
        if self._pass is None:
            self._pass = Quad(ctx, _PASS_FRAG)
        lim = None
        if self.calm:
            if self.limiter is None:
                self.limiter = FlashLimiter(ctx, self.W, self.H)
            lim = self.limiter
            lim.guard.gentle = bool(self.gentle)
            lim.begin().use()
        else:
            target.use()
        ctx.viewport = (0, 0, self.W, self.H)
        self._pass.bind(u_src=tex)
        self._pass.draw()
        if lim is not None:
            lim.finish(target, dt)

    def set_limiter(self, level):
        """Preset flash limiter: "off", "gentle" or "calm". Clears a calm-message override."""
        if level not in ("off", "gentle", "calm"):
            level = "gentle"
        self.limiter_level = level
        self._calm_override = None
        self._sync_limiter()

    def set_calm_override(self, enabled):
        """A calm control message: on forces the full rule, off skips the pass."""
        self._calm_override = bool(enabled)
        self._sync_limiter()

    def set_idle(self, idle):
        """Nothing playing (stopped or paused): the picture keeps moving on the idle stand-in
        audio, but a flashy preset should not keep bursting at a silent room, so the full calm
        rule applies until the music is back. A calm-message override still wins."""
        idle = bool(idle)
        if idle != getattr(self, "_idle", False):
            self._idle = idle
            self._sync_limiter()

    def _sync_limiter(self):
        if self._calm_override is True:
            level = "calm"
        elif self._calm_override is False:
            level = "off"
        elif getattr(self, "_idle", False):
            level = "calm"
        else:
            level = self.limiter_level
        self.calm = level != "off"
        self.gentle = level == "gentle"
        if self.limiter is not None:
            self.limiter.guard.gentle = self.gentle

    def _limiter_level_now(self):
        if self._calm_override is True:
            return "calm"
        if self._calm_override is False:
            return "off"
        if self.gentle:
            return "gentle"
        if not self.calm:
            return "off"
        return self.limiter_level

    def limiter_stats(self):
        level = self._limiter_level_now()
        g = self.limiter.guard if (self.calm and self.limiter is not None) else None
        if g is None:
            return {"level": level, "calm": bool(self.calm), "limited": 0.0, "hold": 0.0}
        # offered / shown: transitions (two make a flash) in whole pictures' worth
        return {"level": level, "calm": True, "limited": round(g.limited_frames / max(g.frames, 1), 4),
                "hold": round(g.last_alpha, 3), "area": round(g.last_area, 3),
                "offered": round(g.offered, 1), "shown": round(g.shown, 1)}
