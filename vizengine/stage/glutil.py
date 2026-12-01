"""Small GL helpers private to the stage (the host has its own in vizengine/gl.py)."""
from __future__ import annotations

import numpy as np

FS_VERT = """
#version 330
out vec2 v_uv;
void main() {
    vec2 p = vec2(float(gl_VertexID & 1), float(gl_VertexID >> 1));
    v_uv = p;
    gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0);
}
"""

NOISE_GLSL = """
float hash13(vec3 p) {
    p = fract(p * 0.1031);
    p += dot(p, p.zyx + 31.32);
    return fract((p.x + p.y) * p.z);
}
float vnoise(vec3 p) {
    vec3 i = floor(p), f = fract(p);
    f = f * f * (3.0 - 2.0 * f);
    float a = mix(mix(hash13(i), hash13(i + vec3(1,0,0)), f.x),
                  mix(hash13(i + vec3(0,1,0)), hash13(i + vec3(1,1,0)), f.x), f.y);
    float b = mix(mix(hash13(i + vec3(0,0,1)), hash13(i + vec3(1,0,1)), f.x),
                  mix(hash13(i + vec3(0,1,1)), hash13(i + vec3(1,1,1)), f.x), f.y);
    return mix(a, b, f.z) * 2.0 - 1.0;
}
vec2 vnoise2(vec3 p) { return vec2(vnoise(p), vnoise(p + vec3(17.3, 9.1, 4.7))); }
"""


class Quad:
    """Fullscreen pass: a program plus an attribute-less VAO (4-vertex strip)."""

    def __init__(self, ctx, frag: str):
        self.ctx = ctx
        self.prog = ctx.program(vertex_shader=FS_VERT, fragment_shader=frag)
        self.vao = ctx.vertex_array(self.prog, [])
        self.vao.vertices = 4

    def set(self, **uniforms):
        p = self.prog
        for k, v in uniforms.items():
            u = p.get(k, None)
            if u is not None:
                u.value = v

    def set_bytes(self, name, arr):
        u = self.prog.get(name, None)
        if u is not None:
            u.write(np.ascontiguousarray(arr, dtype="f4").tobytes())

    def bind(self, **textures):
        """Bind textures to consecutive units and set the sampler uniforms."""
        unit = 0
        for k, t in textures.items():
            u = self.prog.get(k, None)
            if u is None or t is None:
                continue
            t.use(unit)
            u.value = unit
            unit += 1

    def draw(self):
        import moderngl
        self.vao.render(moderngl.TRIANGLE_STRIP)


def tex(ctx, size, comps=4, dtype="f1", linear=True, mips=False):
    t = ctx.texture(size, comps, dtype=dtype)
    t.repeat_x = t.repeat_y = False
    if mips:
        t.build_mipmaps()
        t.filter = (ctx.LINEAR_MIPMAP_LINEAR, ctx.LINEAR)
    else:
        f = ctx.LINEAR if linear else ctx.NEAREST
        t.filter = (f, f)
    return t
