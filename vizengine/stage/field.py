"""The liquid field: glyph quads -> exponential smooth union -> resolved field textures.

Accumulate (additive, RGBA32F x3, field resolution):
    e_i = w_i * (exp(k_i * s_i) - exp(-k_i * SPREAD))      s_i = signed insideness in em
    acc0 = sum e * (1, k, em_px, new)      acc1 = sum e * (emph, window, fill, emit)
    acc2 = sum e * (colour.rgb, polarity)  acc3 = sum e * (tint, glass, 0, 0)
Resolve:
    S = log(sum e + exp(-k SPREAD)) / k   -> exponential smooth union of all letters, in em.
    Low k = blobby and merging (necks between neighbours), high k = crisp outlines.
    Attributes are recovered as weighted means (dominated by the nearest letter).
Ghost: own low-res buffer advected by a procedural flow, fed by the letter edge band.
"""
from __future__ import annotations

import moderngl
import numpy as np

from .fonts import SPREAD_EM
from .glutil import NOISE_GLSL, Quad, tex

INST_FLOATS = 32
MAX_INST = 1024

ACC_VERT = """
#version 330
uniform vec2 u_res;
in vec2 in_org; in vec2 in_ax; in vec2 in_ay;
in vec4 in_uv; in vec4 in_p0; in vec4 in_p1; in vec4 in_col; in vec4 in_p2; in vec4 in_col2;
in vec2 in_p3;
out vec2 v_uv; out vec2 v_c; out vec2 v_px;
flat out vec4 p0; flat out vec4 p1; flat out vec4 col; flat out vec4 p2; flat out vec4 col2;
flat out vec2 p3;
void main() {
    vec2 c = vec2(float(gl_VertexID & 1), float(gl_VertexID >> 1));
    vec2 px = in_org + in_ax * c.x + in_ay * c.y;
    v_px = px; v_c = c;
    v_uv = mix(in_uv.xy, in_uv.zw, c);
    p0 = in_p0; p1 = in_p1; col = in_col; p2 = in_p2; col2 = in_col2; p3 = in_p3;
    vec2 n = px / u_res * 2.0 - 1.0;
    gl_Position = vec4(n.x, -n.y, 0.0, 1.0);
}
"""

ACC_FRAG = """
#version 330
uniform sampler2D u_atlas;
const float SP = %(SP).6f;
in vec2 v_uv; in vec2 v_c; in vec2 v_px;
flat in vec4 p0; flat in vec4 p1; flat in vec4 col; flat in vec4 p2; flat in vec4 col2;
flat in vec2 p3;
layout(location=0) out vec4 o0;
layout(location=1) out vec4 o1;
layout(location=2) out vec4 o2;
layout(location=3) out vec4 o3;
void main() {
    float s;
    if (p2.x < 0.5) {
        s = (texture(u_atlas, v_uv).r - 0.50196) * 2.0 * SP;
    } else {
        float r = length(v_c - 0.5) * 2.0;
        s = (1.0 - r * (1.0 + 2.0 * SP)) * 0.5;
    }
    float fade = smoothstep(-SP, -SP + 0.06, s);
    float k = p0.y;
    s = clamp(s + p0.x, -SP, 0.14);
    float e = max(exp(k * s) - exp(-k * SP), 0.0) * fade;
    float g = clamp((v_px.y - p2.y) * p2.z, 0.0, 1.0);
    vec3 c = mix(col.rgb, col2.rgb, g * col2.a);
    o0 = e * vec4(1.0, k, p0.z, p0.w);
    o1 = e * p1;
    o2 = e * vec4(c, col.a);
    o3 = e * vec4(p3, 0.0, 0.0);
}
""" % {"SP": SPREAD_EM}

RESOLVE_FRAG = """
#version 330
uniform sampler2D u_acc0, u_acc1, u_acc2, u_acc3;
uniform vec2 u_out;        // output resolution (px)
uniform float u_time, u_wobble, u_boil;
const float SP = %(SP).6f;
in vec2 v_uv;
layout(location=0) out vec4 f0;   // S (em), em (px), new, emph
layout(location=1) out vec4 f1;   // window, fill, emit, polarity
layout(location=2) out vec4 f2;   // colour rgb, tint
layout(location=3) out vec4 f3;   // glass, k
%(NOISE)s
void main() {
    vec2 uv = v_uv;
    vec4 a0 = texture(u_acc0, uv);
    float em0 = a0.r > 1e-7 ? clamp(a0.b / a0.r, 0.0, 8192.0) : 0.0;
    vec2 p = uv * u_out;
    float fq = 1.0 / max(em0, 24.0);
    // liquid domain warp: outlines that never sit quite still
    vec2 w = vnoise2(vec3(p * fq * 1.7, u_time * 0.55)) + 0.5 * vnoise2(vec3(p * fq * 4.1, u_time * 0.9 + 7.0));
    uv += w * u_wobble * em0 / u_out;
    a0 = texture(u_acc0, uv);
    if (a0.r <= 1e-7) {
        f0 = vec4(-SP, 0.0, 0.0, 0.0); f1 = vec4(0.0); f2 = vec4(0.0); f3 = vec4(0.0);
        return;
    }
    float inv = 1.0 / a0.r;
    float k = a0.g * inv;
    float S = log(a0.r + exp(-k * SP)) / k;
    S += u_boil * vnoise(vec3(p * fq * 2.6, u_time * 1.3)) * smoothstep(-SP, -SP * 0.6, S);
    f0 = vec4(S, clamp(a0.b * inv, 0.0, 8192.0), clamp(a0.a * inv, 0.0, 4.0), 0.0);
    vec4 a1 = clamp(texture(u_acc1, uv) * inv, 0.0, 4.0);
    f0.a = a1.r;
    f1 = vec4(a1.g, a1.b, a1.a, 0.0);
    vec4 a2 = clamp(texture(u_acc2, uv) * inv, 0.0, 4.0);
    f1.a = a2.a;
    vec4 a3 = clamp(texture(u_acc3, uv) * inv, 0.0, 4.0);
    f2 = vec4(a2.rgb, a3.r);
    f3 = vec4(a3.g, k, 0.0, 0.0);
}
""" % {"SP": SPREAD_EM, "NOISE": NOISE_GLSL}

FINE_RESOLVE = """
#version 330
uniform sampler2D u_acc0;
const float SP = %(SP).6f;
in vec2 v_uv;
layout(location=0) out vec4 f0;   // S (em), em (px), 0, 0
void main() {
    vec4 a0 = texture(u_acc0, v_uv);
    if (a0.r <= 1e-7) {
        f0 = vec4(-SP, 0.0, 0.0, 0.0);
        return;
    }
    float inv = 1.0 / a0.r;
    float k = max(a0.g * inv, 1e-3);
    float S = log(a0.r + exp(-k * SP)) / k;
    f0 = vec4(S, clamp(a0.b * inv, 0.0, 8192.0), 0.0, 0.0);
}
""" % {"SP": SPREAD_EM}

GHOST_FRAG = """
#version 330
uniform sampler2D u_prev, u_f0, u_f1, u_f2;
uniform vec2 u_out;
uniform float u_time, u_dt, u_decay, u_curl, u_zoom, u_rot, u_gain, u_hold, u_burn, u_scale, u_melt;
uniform vec2 u_drift;
const float SP = %(SP).6f;
in vec2 v_uv;
layout(location=0) out vec4 o_ghost;
layout(location=1) out vec4 o_burn;
%(NOISE)s
void main() {
    vec2 asp = vec2(u_out.x / u_out.y, 1.0);
    vec2 p = (v_uv - 0.5) * asp;
    // procedural flow: slow zoom + rotation + curl noise + a downstream drift
    float e = 0.02;
    vec3 q = vec3(p * 2.3, u_time * 0.13);
    float n0 = vnoise(q), nx = vnoise(q + vec3(e, 0, 0)), ny = vnoise(q + vec3(0, e, 0));
    vec2 curl = vec2(ny - n0, -(nx - n0)) / e;
    vec3 q2 = vec3(p * 6.1 + 3.0, u_time * 0.21);
    float m0 = vnoise(q2), mx = vnoise(q2 + vec3(e, 0, 0)), my = vnoise(q2 + vec3(0, e, 0));
    curl += 0.45 * vec2(my - m0, -(mx - m0)) / e;
    vec2 v = u_drift + u_zoom * p + u_rot * vec2(-p.y, p.x) + u_curl * curl;
    vec2 src = v_uv - v * u_dt / asp;
    vec2 t = 1.0 / vec2(textureSize(u_prev, 0));
    vec4 g = texture(u_prev, src) * 0.6
           + 0.1 * (texture(u_prev, src + vec2(t.x, 0)) + texture(u_prev, src - vec2(t.x, 0))
                  + texture(u_prev, src + vec2(0, t.y)) + texture(u_prev, src - vec2(0, t.y)));
    g *= exp(-u_dt / max(u_decay, 0.01));
    vec2 edge = smoothstep(vec2(0.0), vec2(0.03), v_uv) * smoothstep(vec2(0.0), vec2(0.03), 1.0 - v_uv);
    g *= edge.x * edge.y;

    vec4 f0 = texture(u_f0, v_uv);
    vec4 f1 = texture(u_f1, v_uv);
    vec4 f2 = texture(u_f2, v_uv);
    float d = f0.r * f0.g;                     // px, + inside
    float bw = max(0.035 * f0.g, 3.0);
    float band = exp(-(d * d) / (bw * bw)) * step(1.0, f0.g);
    float fillm = smoothstep(-1.5, 1.5, d) * step(1.0, f0.g);
    float emit = f1.b;
    float src_a = (band + 0.08 * fillm) * emit * u_gain + band * u_hold;
    vec3 c = max(f2.rgb, vec3(0.0));
    g += vec4(c * src_a, src_a) * min(u_dt * 30.0, 2.0) * 0.22;
    if (any(isnan(g)) || any(isinf(g))) g = vec4(0.0);
    o_ghost = clamp(g, vec4(0.0), vec4(1.5));
    float ba = band * (emit * 0.8 + 0.035) * u_burn;
    if (u_melt > 0.0 && emit > 0.003) {
        // a word that is letting go is not burned in as its own outline (on a slow picture that
        // stays readable beside the next phrase): the outline is read through a wandering
        // displacement and broken up, so what is left in the picture is a stain and not letters
        vec2 wv = vnoise2(vec3(p * 9.0, u_time * 1.7)) * (0.022 * u_melt) / asp;
        vec4 g0 = texture(u_f0, v_uv + wv);
        float dm = g0.r * g0.g;
        float bm = max(0.09 * g0.g, 6.0);
        float soft = exp(-(dm * dm) / (bm * bm)) * step(1.0, g0.g) * texture(u_f1, v_uv + wv).b;
        float holes = smoothstep(-0.25, 0.45, vnoise(vec3(p * 23.0, u_time * 0.9)));
        float melted = soft * holes * 0.42 * u_burn;
        ba = mix(ba, melted + band * 0.035 * u_burn, min(u_melt, 1.0));
    }
    o_burn = vec4(c * ba, ba);
}
""" % {"SP": SPREAD_EM, "NOISE": NOISE_GLSL}

DOWN_FRAG = """
#version 330
uniform sampler2D u_src;
uniform vec2 u_texel;
in vec2 v_uv;
out vec4 o;
void main() {
    vec2 d = u_texel;
    o = 0.25 * (texture(u_src, v_uv + d * vec2(-1, -1)) + texture(u_src, v_uv + d * vec2(1, -1))
              + texture(u_src, v_uv + d * vec2(-1, 1)) + texture(u_src, v_uv + d * vec2(1, 1)));
}
"""

GRID_FRAG = """
#version 330
uniform sampler2D u_src;
uniform float u_lod;
in vec2 v_uv;
out vec4 o;
void main() {
    // r: luminance mean, g: fine detail (difference between two blur levels)
    vec3 c = textureLod(u_src, v_uv, u_lod).rgb;
    vec3 s = textureLod(u_src, v_uv, max(u_lod - 3.0, 0.0)).rgb;
    float l = dot(c, vec3(0.2126, 0.7152, 0.0722));
    float ls = dot(s, vec3(0.2126, 0.7152, 0.0722));
    float mx = max(c.r, max(c.g, c.b));
    float mn = min(c.r, min(c.g, c.b));
    float hd = mx - mn;
    float hue = 0.0;
    if (hd > 1e-4) {
        if (mx == c.r) hue = mod((c.g - c.b) / hd, 6.0);
        else if (mx == c.g) hue = (c.b - c.r) / hd + 2.0;
        else hue = (c.r - c.g) / hd + 4.0;
        hue /= 6.0;
    }
    o = vec4(l, abs(ls - l) * 2.0, ls, hue);
}
"""

GRID_W, GRID_H = 32, 18


class FieldPass:
    def __init__(self, ctx, width, height, atlas, field_scale=0.5):
        self.ctx = ctx
        self.W, self.H = width, height
        self.fw = max(16, int(round(width * field_scale)))
        self.fh = max(16, int(round(height * field_scale)))
        self.atlas = atlas
        fs = (self.fw, self.fh)
        self.acc = [tex(ctx, fs, 4, "f4") for _ in range(4)]
        self.acc_fbo = ctx.framebuffer(color_attachments=self.acc)
        self.f = [tex(ctx, fs, 4, "f2") for _ in range(4)]
        self.f_fbo = ctx.framebuffer(color_attachments=self.f)
        self.f0_fbo = ctx.framebuffer(color_attachments=[self.f[0]])
        self._clear_attrs()
        self.ghost = [tex(ctx, fs, 4, "f2") for _ in range(2)]
        self.burn = tex(ctx, fs, 4, "f1")
        self.ghost_fbo = [ctx.framebuffer(color_attachments=[g, self.burn]) for g in self.ghost]
        for fb in self.ghost_fbo:
            fb.clear(0, 0, 0, 0)
        self.gi = 0
        # small copy of A with mips: blur source for the composite + placement analysis
        self.sw, self.sh = max(16, width // 4), max(16, height // 4)
        self.small = tex(ctx, (self.sw, self.sh), 4, "f1", mips=True)
        self.small_fbo = ctx.framebuffer(color_attachments=[self.small])
        self.grid_tex = tex(ctx, (GRID_W, GRID_H), 4, "f1", linear=False)
        self.grid_fbo = ctx.framebuffer(color_attachments=[self.grid_tex])
        self.pbo = ctx.buffer(reserve=GRID_W * GRID_H * 4)
        self.pbo_pending = 0
        self.frame = 0

        self.acc_prog = ctx.program(vertex_shader=ACC_VERT, fragment_shader=ACC_FRAG)
        self.inst = ctx.buffer(reserve=MAX_INST * INST_FLOATS * 4, dynamic=True)
        self.acc_vao = ctx.vertex_array(self.acc_prog, [
            (self.inst, "2f 2f 2f 4f 4f 4f 4f 4f 4f 2f/i",
             "in_org", "in_ax", "in_ay", "in_uv", "in_p0", "in_p1", "in_col", "in_p2", "in_col2",
             "in_p3")])
        self.resolve = Quad(ctx, RESOLVE_FRAG)
        self.ghost_q = Quad(ctx, GHOST_FRAG)
        self.down = Quad(ctx, DOWN_FRAG)
        self.grid_q = Quad(ctx, GRID_FRAG)
        # stroke outlines are read from a second field at output resolution. The half-size field
        # above is what Deflect and the wake use; a thin line taken from it comes out blobby,
        # and a bold stem fills in. One full-size buffer, built only on frames that draw a stroke.
        self.fine_acc = tex(ctx, (self.W, self.H), 4, "f4")
        self.fine_acc_fbo = ctx.framebuffer(color_attachments=[self.fine_acc])
        self.fine = tex(ctx, (self.W, self.H), 4, "f2")
        self.fine_fbo = ctx.framebuffer(color_attachments=[self.fine])
        self.fine_resolve = Quad(ctx, FINE_RESOLVE)
        self.n_inst = 0
        self.has_field = False
        self.has_fine = False
        self.ghost_energy = 0.0

    # ---------------------------------------------------------------- field
    def render(self, inst: np.ndarray, t, wobble, boil, fine=None):
        """inst: (N, INST_FLOATS) float32 in output-pixel coordinates (y down).

        ``fine``, when given, is the stroke glyphs only. They are resolved again at output
        resolution into ``self.fine`` so the outline is the glyph's own distance, not a
        half-size reconstruction of it.
        """
        ctx = self.ctx
        n = min(len(inst), MAX_INST)
        self.n_inst = n
        self.has_fine = False
        if n == 0:
            if self.has_field:
                self.clear()
            return
        self.inst.write(inst[:n].astype("f4", copy=False).tobytes())
        self.acc_fbo.use()
        self.acc_fbo.clear(0, 0, 0, 0)
        ctx.enable(moderngl.BLEND)
        ctx.blend_func = (moderngl.ONE, moderngl.ONE)
        ctx.blend_equation = moderngl.FUNC_ADD
        self.atlas.use(0)
        self.acc_prog["u_atlas"].value = 0
        self.acc_prog["u_res"].value = (self.W, self.H)
        self.acc_vao.render(moderngl.TRIANGLE_STRIP, vertices=4, instances=n)
        ctx.disable(moderngl.BLEND)
        self.f_fbo.use()
        q = self.resolve
        q.bind(u_acc0=self.acc[0], u_acc1=self.acc[1], u_acc2=self.acc[2], u_acc3=self.acc[3])
        q.set(u_out=(self.W, self.H), u_time=t, u_wobble=wobble, u_boil=boil)
        q.draw()
        self.has_field = True
        if fine is not None and len(fine):
            self._render_fine(fine, t)

    def _render_fine(self, fine: np.ndarray, _t):
        """Stroke glyphs at output resolution: S and em, no domain warp, no boil."""
        ctx = self.ctx
        n = min(len(fine), MAX_INST)
        if n <= 0:
            return
        self.inst.write(fine[:n].astype("f4", copy=False).tobytes())
        self.fine_acc_fbo.use()
        self.fine_acc_fbo.clear(0, 0, 0, 0)
        ctx.enable(moderngl.BLEND)
        ctx.blend_func = (moderngl.ONE, moderngl.ONE)
        ctx.blend_equation = moderngl.FUNC_ADD
        self.atlas.use(0)
        self.acc_prog["u_atlas"].value = 0
        self.acc_prog["u_res"].value = (self.W, self.H)
        self.acc_vao.render(moderngl.TRIANGLE_STRIP, vertices=4, instances=n)
        ctx.disable(moderngl.BLEND)
        self.fine_fbo.use()
        q = self.fine_resolve
        q.bind(u_acc0=self.fine_acc)
        q.draw()
        self.has_fine = True

    def _clear_attrs(self):
        # f0 must hold S = -SPREAD; the others zero
        self.f_fbo.clear(0.0, 0.0, 0.0, 0.0)
        self.f0_fbo.clear(-SPREAD_EM, 0.0, 0.0, 0.0)

    def clear(self):
        self._clear_attrs()
        self.has_field = False

    # ---------------------------------------------------------------- ghost
    def step_ghost(self, t, dt, p):
        """Advect/decay the ghost and add this frame's edge-band emission. p: dict of params."""
        src = self.ghost[self.gi]
        self.gi ^= 1
        self.ghost_fbo[self.gi].use()
        q = self.ghost_q
        q.bind(u_prev=src, u_f0=self.f[0], u_f1=self.f[1], u_f2=self.f[2])
        q.set(u_out=(self.W, self.H), u_time=t, u_dt=max(min(dt, 0.1), 0.0), u_decay=p["decay"],
              u_curl=p["curl"], u_zoom=p["zoom"], u_rot=p["rot"], u_gain=p["gain"],
              u_hold=p["hold"], u_burn=p["burn"], u_drift=p["drift"], u_melt=p.get("melt", 0.0))
        q.draw()
        return self.ghost[self.gi]

    @property
    def ghost_tex(self):
        return self.ghost[self.gi]

    def clear_ghost(self):
        for fb in self.ghost_fbo:
            fb.clear(0, 0, 0, 0)

    # ---------------------------------------------------------------- analysis of visual A
    def analyse(self, tex_a):
        """Downsample A (blur source) and kick an async read of a 32x18 luminance/detail grid.

        Returns the grid from a previous frame when one is ready (float array (18,32,4):
        luminance, detail, sharp luminance, hue), else None.
        Row 0 of the result is the TOP of the picture.
        """
        self.frame += 1
        self.small_fbo.use()
        self.down.bind(u_src=tex_a)
        self.down.set(u_texel=(1.0 / self.W, 1.0 / self.H))
        self.down.draw()
        self.small.build_mipmaps()
        out = None
        if self.pbo_pending and self.frame - self.pbo_pending >= 2:
            raw = np.frombuffer(self.pbo.read(), dtype=np.uint8).reshape(GRID_H, GRID_W, 4)
            out = raw[::-1].astype(np.float32) / 255.0
            self.pbo_pending = 0
        if not self.pbo_pending and self.frame % 3 == 0:
            self.grid_fbo.use()
            self.grid_q.bind(u_src=self.small)
            self.grid_q.set(u_lod=3.9)
            self.grid_q.draw()
            self.grid_fbo.read_into(self.pbo, components=4)
            self.pbo_pending = self.frame
        return out
