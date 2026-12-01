"""GL context and helpers.

* ``create_context()``      headless moderngl context (EGL, GL 3.3 core).
* ``fullscreen_program()``  build a program + VAO that draws one screen-covering triangle.
* ``make_target()``         texture + framebuffer pair.
* ``reclaim()``             put the GL state back to what moderngl expects after foreign GL code
                            (projectM) ran in the same context.
* ``Readback``              PBO based asynchronous readback of an RGBA8 framebuffer.
* ``raw``                   the handful of raw GL entry points the engine needs (ctypes).

Orientation: everything here is GL-native (v = 0 is the bottom of the picture).
"""

from __future__ import annotations

import ctypes
import os
import ctypes.util
from dataclasses import dataclass

import moderngl

# --------------------------------------------------------------------------- raw GL (ctypes)

GL_TEXTURE_2D = 0x0DE1
GL_TEXTURE_3D = 0x806F
GL_TEXTURE0 = 0x84C0
GL_FRAMEBUFFER = 0x8D40
GL_READ_FRAMEBUFFER = 0x8CA8
GL_DRAW_FRAMEBUFFER = 0x8CA9
GL_ARRAY_BUFFER = 0x8892
GL_ELEMENT_ARRAY_BUFFER = 0x8893
GL_PIXEL_PACK_BUFFER = 0x88EB
GL_PIXEL_UNPACK_BUFFER = 0x88EC
GL_UNIFORM_BUFFER = 0x8A11
GL_BLEND = 0x0BE2
GL_DEPTH_TEST = 0x0B71
GL_CULL_FACE = 0x0B44
GL_SCISSOR_TEST = 0x0C11
GL_STENCIL_TEST = 0x0B90
GL_DITHER = 0x0BD0
GL_RASTERIZER_DISCARD = 0x8C89
GL_PROGRAM_POINT_SIZE = 0x8642
GL_LINE_SMOOTH = 0x0B20
GL_SAMPLE_ALPHA_TO_COVERAGE = 0x809E
GL_FRAMEBUFFER_SRGB = 0x8DB9
GL_ZERO = 0
GL_ONE = 1
GL_SRC_ALPHA = 0x0302
GL_ONE_MINUS_SRC_ALPHA = 0x0303
GL_CONSTANT_COLOR = 0x8001
GL_CONSTANT_ALPHA = 0x8003
GL_FUNC_ADD = 0x8006
GL_PACK_ALIGNMENT = 0x0D05
GL_UNPACK_ALIGNMENT = 0x0CF5
GL_PACK_ROW_LENGTH = 0x0D02
GL_UNPACK_ROW_LENGTH = 0x0CF2
GL_CCW = 0x0901
GL_BACK = 0x0405
GL_LESS = 0x0201
GL_FILL = 0x1B02
GL_FRONT_AND_BACK = 0x0408
GL_COLOR_ATTACHMENT0 = 0x8CE0
GL_NO_ERROR = 0


class _RawGL:
    """Lazy ctypes access to the GL functions used outside moderngl.

    With libglvnd the entry points in libOpenGL / libGL dispatch to whichever context is current
    on the calling thread, so they act on the moderngl EGL context.
    """

    _SIGS = {
        "glBindFramebuffer": (None, [ctypes.c_uint, ctypes.c_uint]),
        "glUseProgram": (None, [ctypes.c_uint]),
        "glBindVertexArray": (None, [ctypes.c_uint]),
        "glActiveTexture": (None, [ctypes.c_uint]),
        "glBindTexture": (None, [ctypes.c_uint, ctypes.c_uint]),
        "glBindSampler": (None, [ctypes.c_uint, ctypes.c_uint]),
        "glBindBuffer": (None, [ctypes.c_uint, ctypes.c_uint]),
        "glEnable": (None, [ctypes.c_uint]),
        "glDisable": (None, [ctypes.c_uint]),
        "glBlendFunc": (None, [ctypes.c_uint, ctypes.c_uint]),
        "glBlendFuncSeparate": (None, [ctypes.c_uint] * 4),
        "glBlendEquation": (None, [ctypes.c_uint]),
        "glBlendColor": (None, [ctypes.c_float] * 4),
        "glColorMask": (None, [ctypes.c_ubyte] * 4),
        "glDepthMask": (None, [ctypes.c_ubyte]),
        "glDepthFunc": (None, [ctypes.c_uint]),
        "glViewport": (None, [ctypes.c_int] * 4),
        "glScissor": (None, [ctypes.c_int] * 4),
        "glPixelStorei": (None, [ctypes.c_uint, ctypes.c_int]),
        "glFrontFace": (None, [ctypes.c_uint]),
        "glCullFace": (None, [ctypes.c_uint]),
        "glPolygonMode": (None, [ctypes.c_uint, ctypes.c_uint]),
        "glLineWidth": (None, [ctypes.c_float]),
        "glFinish": (None, []),
        "glFlush": (None, []),
        "glGetError": (ctypes.c_uint, []),
        "glDrawBuffers": (None, [ctypes.c_int, ctypes.POINTER(ctypes.c_uint)]),
        "glReadBuffer": (None, [ctypes.c_uint]),
    }

    def __init__(self) -> None:
        self._lib = None

    def _load(self):
        if self._lib is None:
            last = None
            for name in ("libOpenGL.so.0", "libGL.so.1", ctypes.util.find_library("GL")):
                if not name:
                    continue
                try:
                    self._lib = ctypes.CDLL(name, mode=ctypes.RTLD_GLOBAL)
                    break
                except OSError as exc:  # pragma: no cover - depends on the machine
                    last = exc
            if self._lib is None:
                raise OSError(f"could not load an OpenGL library: {last}")
        return self._lib

    def __getattr__(self, name: str):
        sig = self._SIGS.get(name)
        if sig is None:
            raise AttributeError(name)
        fn = getattr(self._load(), name)
        fn.restype, fn.argtypes = sig
        setattr(self, name, fn)
        return fn


raw = _RawGL()

# --------------------------------------------------------------------------- context


_PRIORITY_LEVEL = {"high": 0x3101, "medium": 0x3102, "low": 0x3103}
_egl_keep: list = []        # the EGL display/context made here live as long as the process


def _egl_priority_context(level: str) -> str | None:
    """Make a GL 3.3 core context with an ``EGL_IMG_context_priority`` level current on this
    thread (EGL device 0, surfaceless). Returns the granted level, or None if it could not.

    The GPU is shared by every engine (TV rooms, the preview) and by offline renders and
    benchmarks, which draw as fast as they can. The driver time-slices contexts of equal
    priority, so a busy offline render used to stretch a real-time frame past its slot and the
    engine re-anchored (a visible jump). A real-time engine asks for high priority and an
    offline one for low (``VIZ_GL_PRIORITY`` overrides). NVIDIA grants this to a normal user.
    """
    import ctypes
    import ctypes.util

    try:
        egl = ctypes.CDLL(ctypes.util.find_library("EGL") or "libEGL.so.1")
    except OSError:
        return None
    vp = ctypes.c_void_p
    egl.eglGetProcAddress.restype = vp
    egl.eglGetProcAddress.argtypes = [ctypes.c_char_p]

    def ext(name: bytes, res, *args):
        addr = egl.eglGetProcAddress(name)
        return ctypes.CFUNCTYPE(res, *args)(addr) if addr else None

    query_devices = ext(b"eglQueryDevicesEXT", ctypes.c_int, ctypes.c_int, ctypes.POINTER(vp),
                        ctypes.POINTER(ctypes.c_int))
    platform_display = ext(b"eglGetPlatformDisplayEXT", vp, ctypes.c_int, vp, vp)
    if query_devices is None or platform_display is None:
        return None
    egl.eglInitialize.argtypes = [vp, vp, vp]
    egl.eglBindAPI.argtypes = [ctypes.c_uint]
    egl.eglQueryString.restype = ctypes.c_char_p
    egl.eglQueryString.argtypes = [vp, ctypes.c_int]
    egl.eglCreateContext.restype = vp
    egl.eglCreateContext.argtypes = [vp, vp, vp, ctypes.POINTER(ctypes.c_int)]
    egl.eglMakeCurrent.argtypes = [vp, vp, vp, vp]
    egl.eglQueryContext.argtypes = [vp, vp, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
    devices = (vp * 16)()
    count = ctypes.c_int(0)
    if not query_devices(16, devices, ctypes.byref(count)) or count.value < 1:
        return None
    index = int(os.environ.get("GLCONTEXT_DEVICE_INDEX", "0") or 0)
    dpy = platform_display(0x313F, devices[min(index, count.value - 1)], None)   # EGL_PLATFORM_DEVICE_EXT
    if not dpy or not egl.eglInitialize(dpy, None, None):
        return None
    exts = (egl.eglQueryString(dpy, 0x3055) or b"").split()                    # EGL_EXTENSIONS
    if b"EGL_IMG_context_priority" not in exts or b"EGL_KHR_surfaceless_context" not in exts:
        return None
    if not egl.eglBindAPI(0x30A2):                                                 # EGL_OPENGL_API
        return None
    attrs = (ctypes.c_int * 9)(0x3098, 3, 0x30FB, 3, 0x30FD, 1,                   # 3.3 core
                               0x3100, _PRIORITY_LEVEL[level], 0x3038)             # priority, EGL_NONE
    ctx = egl.eglCreateContext(dpy, None, None, attrs)                             # EGL_NO_CONFIG_KHR
    if not ctx or not egl.eglMakeCurrent(dpy, None, None, ctx):
        return None
    granted = ctypes.c_int(0)
    egl.eglQueryContext(dpy, ctx, 0x3100, ctypes.byref(granted))
    _egl_keep.append((egl, dpy, ctx))
    return {v: k for k, v in _PRIORITY_LEVEL.items()}.get(granted.value, hex(granted.value))


class _EglLoader:
    """moderngl loader for the context made current by ``_egl_priority_context``."""

    def __init__(self) -> None:
        self._egl = _egl_keep[-1][0]

    def load_opengl_function(self, name: str) -> int:
        return self._egl.eglGetProcAddress(name.encode()) or 0

    def __enter__(self):
        return None

    def __exit__(self, *args):
        return None

    def release(self) -> None:
        return None


CONTEXT_PRIORITY: str | None = None     # granted EGL priority of the context made here, if any


def create_context(priority: str | None = None) -> moderngl.Context:
    """Headless GL 3.3 core context on the NVIDIA EGL device (no X or Wayland needed).

    ``priority`` ("high", "medium", "low") asks the driver to schedule this context's GPU work
    ahead of (or behind) other processes; ``VIZ_GL_PRIORITY`` overrides it, "default" skips it.
    Falls back to an ordinary context when the driver does not offer it.
    """
    global CONTEXT_PRIORITY
    want = (os.environ.get("VIZ_GL_PRIORITY") or priority or "default").strip().lower()
    if want in _PRIORITY_LEVEL:
        granted = None
        try:
            granted = _egl_priority_context(want)
        except Exception:
            granted = None
        if granted:
            from collections import deque
            from moderngl import mgl as _mgl

            ctx = moderngl.Context.__new__(moderngl.Context)
            ctx.mglo, ctx.version_code = _mgl.create_context(glversion=330, mode="detect", context=_EglLoader())
            ctx._info = None
            ctx._extensions = None
            ctx.extra = None
            ctx._gc_mode = None
            ctx._objects = deque()
            ctx._screen = None
            ctx.fbo = None
            if ctx.version_code >= 330:
                CONTEXT_PRIORITY = granted
                ctx.gc_mode = None
                return ctx
    ctx = moderngl.create_context(standalone=True, backend="egl", require=330)
    ctx.gc_mode = None  # objects are released explicitly; nothing is collected mid-frame
    return ctx


def describe(ctx: moderngl.Context) -> str:
    info = ctx.info
    return f"{info.get('GL_RENDERER')} | GL {info.get('GL_VERSION')}"


# --------------------------------------------------------------------------- programs

FULLSCREEN_VS = """
#version 330
out vec2 v_uv;      // 0..1, v = 0 at the bottom of the target
void main() {
    vec2 p = vec2(float((gl_VertexID << 1) & 2), float(gl_VertexID & 2));
    v_uv = p;
    gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0);
}
"""


@dataclass
class FullscreenPass:
    """A program that covers the whole target with one triangle. ``v_uv`` is the varying."""

    ctx: moderngl.Context
    program: moderngl.Program
    vao: moderngl.VertexArray

    def __getitem__(self, name: str):
        return self.program[name]

    def set(self, **uniforms) -> "FullscreenPass":
        """Set uniforms by name, silently skipping ones the compiler optimised away."""
        for key, value in uniforms.items():
            member = self.program.get(key, None)
            if member is not None:
                member.value = value
        return self

    def render(self, target: moderngl.Framebuffer | None = None, **textures: moderngl.Texture) -> None:
        """Draw. ``textures`` maps sampler uniform names to textures; units are assigned here."""
        if target is not None:
            target.use()
        for unit, (name, tex) in enumerate(textures.items()):
            member = self.program.get(name, None)
            if member is None or tex is None:
                continue
            tex.use(location=unit)
            member.value = unit
        self.vao.render(mode=moderngl.TRIANGLES, vertices=3)

    def release(self) -> None:
        self.vao.release()
        self.program.release()


def fullscreen_program(ctx: moderngl.Context, fragment_shader: str) -> FullscreenPass:
    """Compile ``fragment_shader`` (which reads ``in vec2 v_uv``) into a fullscreen pass."""
    prog = ctx.program(vertex_shader=FULLSCREEN_VS, fragment_shader=fragment_shader)
    vao = ctx.vertex_array(prog, [])
    return FullscreenPass(ctx, prog, vao)


BLIT_FS = """
#version 330
uniform sampler2D tex;
uniform float flip_y;     // 1.0 to flip vertically
uniform float opaque;     // 1.0 forces alpha = 1
in vec2 v_uv;
out vec4 f_color;
void main() {
    vec2 uv = vec2(v_uv.x, mix(v_uv.y, 1.0 - v_uv.y, flip_y));
    vec4 c = texture(tex, uv);
    f_color = vec4(c.rgb, mix(c.a, 1.0, opaque));
}
"""


def blit_program(ctx: moderngl.Context) -> FullscreenPass:
    p = fullscreen_program(ctx, BLIT_FS)
    p.set(flip_y=0.0, opaque=1.0)
    return p


# --------------------------------------------------------------------------- targets


@dataclass
class Target:
    """Colour texture + framebuffer of the same size."""

    tex: moderngl.Texture
    fbo: moderngl.Framebuffer

    @property
    def size(self) -> tuple[int, int]:
        return self.tex.size

    def release(self) -> None:
        self.fbo.release()
        self.tex.release()


def make_texture(ctx: moderngl.Context, size: tuple[int, int], components: int = 4,
                 dtype: str = "f1", linear: bool = True, repeat: bool = False,
                 data: bytes | None = None) -> moderngl.Texture:
    tex = ctx.texture(size, components, data=data, dtype=dtype)
    tex.filter = (moderngl.LINEAR, moderngl.LINEAR) if linear else (moderngl.NEAREST, moderngl.NEAREST)
    tex.repeat_x = repeat
    tex.repeat_y = repeat
    return tex


def make_target(ctx: moderngl.Context, size: tuple[int, int], components: int = 4,
                dtype: str = "f1", linear: bool = True) -> Target:
    """RGBA8 by default. ``dtype='f2'`` gives a half-float target."""
    tex = make_texture(ctx, size, components, dtype, linear)
    fbo = ctx.framebuffer(color_attachments=[tex])
    fbo.clear(0.0, 0.0, 0.0, 1.0)
    return Target(tex, fbo)


# --------------------------------------------------------------------------- state reclaim

_RECLAIM_TEXTURE_UNITS = 16
_DISABLE_CAPS = (
    GL_BLEND, GL_DEPTH_TEST, GL_CULL_FACE, GL_SCISSOR_TEST, GL_STENCIL_TEST,
    GL_RASTERIZER_DISCARD, GL_SAMPLE_ALPHA_TO_COVERAGE, GL_LINE_SMOOTH, GL_FRAMEBUFFER_SRGB,
)


def reclaim(ctx: moderngl.Context, viewport: tuple[int, int] | None = None) -> None:
    """Reset GL state after foreign GL code so moderngl draws behave again.

    projectM leaves behind: its own program, VAO, array/element buffers, textures AND sampler
    objects on several units (a leftover sampler object silently overrides the filter and wrap
    settings of any texture moderngl binds to that unit), blend state, colour masks, viewport and
    a framebuffer binding. moderngl re-binds program, VAO, textures and (on ``fbo.use()``) the
    framebuffer, viewport and masks for every draw, but it never unbinds samplers, never resets
    pixel-store state or buffer bindings it did not make, and it remembers which framebuffer it
    thinks is bound. So this function:

    1. clears every binding and capability projectM may have touched back to GL defaults,
    2. re-applies moderngl's own cached state (enable flags off, default blend func),
    3. re-binds the framebuffer moderngl believes is current.

    Call it after each projectM call sequence and before the next moderngl call. After it, state
    is: no program, no VAO, no textures/samplers on units 0..15, blending/depth/cull/scissor off,
    blend func (SRC_ALPHA, ONE_MINUS_SRC_ALPHA), all colour channels and depth writable.
    """
    g = raw
    g.glUseProgram(0)
    g.glBindVertexArray(0)
    for unit in range(_RECLAIM_TEXTURE_UNITS - 1, -1, -1):
        g.glActiveTexture(GL_TEXTURE0 + unit)
        g.glBindTexture(GL_TEXTURE_2D, 0)
        g.glBindTexture(GL_TEXTURE_3D, 0)
        g.glBindSampler(unit, 0)
    # ends with GL_TEXTURE0 active
    for target in (GL_ARRAY_BUFFER, GL_PIXEL_PACK_BUFFER, GL_PIXEL_UNPACK_BUFFER, GL_UNIFORM_BUFFER):
        g.glBindBuffer(target, 0)
    for cap in _DISABLE_CAPS:
        g.glDisable(cap)
    g.glEnable(GL_DITHER)
    g.glBlendEquation(GL_FUNC_ADD)
    g.glBlendFunc(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA)
    g.glBlendColor(0.0, 0.0, 0.0, 0.0)
    g.glColorMask(1, 1, 1, 1)
    g.glDepthMask(1)
    g.glDepthFunc(GL_LESS)
    g.glFrontFace(GL_CCW)
    g.glCullFace(GL_BACK)
    g.glPolygonMode(GL_FRONT_AND_BACK, GL_FILL)
    g.glLineWidth(1.0)
    g.glPixelStorei(GL_PACK_ALIGNMENT, 1)
    g.glPixelStorei(GL_UNPACK_ALIGNMENT, 1)
    g.glPixelStorei(GL_PACK_ROW_LENGTH, 0)
    g.glPixelStorei(GL_UNPACK_ROW_LENGTH, 0)
    g.glBindFramebuffer(GL_FRAMEBUFFER, 0)
    while g.glGetError() != GL_NO_ERROR:  # drain errors left by foreign code
        pass

    # moderngl's own bookkeeping.
    ctx.enable_only(moderngl.NOTHING)
    ctx.blend_func = moderngl.DEFAULT_BLENDING
    ctx.blend_equation = moderngl.FUNC_ADD
    bound = ctx.fbo or ctx.screen
    if bound is not None:
        bound.use()  # rebinds what moderngl thinks is bound, restoring its viewport and masks
    if viewport is not None:
        ctx.viewport = (0, 0, viewport[0], viewport[1])


# --------------------------------------------------------------------------- readback


class Readback:
    """Asynchronous RGBA8 readback through pixel-pack buffers.

    ``submit(fbo)`` starts a transfer into a PBO and returns immediately; ``collect()`` returns
    the bytes of the OLDEST submitted frame (blocking only if the GPU has not finished it). With
    ``depth=2`` the caller submits frame n and collects frame n-1, so the copy to system memory
    overlaps with rendering of the next frame instead of stalling the pipeline.

    Rows come back in GL order (bottom row first); draw through a y-flip first if top-down rows
    are needed.
    """

    def __init__(self, ctx: moderngl.Context, size: tuple[int, int], depth: int = 2) -> None:
        self.ctx = ctx
        self.size = size
        self.nbytes = size[0] * size[1] * 4
        self._pbos = [ctx.buffer(reserve=self.nbytes, dynamic=True) for _ in range(max(1, depth))]
        self._queue: list[int] = []
        self._next = 0

    @property
    def pending(self) -> int:
        return len(self._queue)

    def submit(self, fbo: moderngl.Framebuffer) -> None:
        if len(self._queue) == len(self._pbos):
            raise RuntimeError("Readback queue full: call collect() first")
        idx = self._next
        self._next = (self._next + 1) % len(self._pbos)
        fbo.read_into(self._pbos[idx], components=4, alignment=1)
        self._queue.append(idx)

    def collect(self, out: bytearray | None = None) -> bytearray | None:
        """Bytes of the oldest submitted frame, or None if nothing is pending."""
        if not self._queue:
            return None
        idx = self._queue.pop(0)
        if out is None:
            out = bytearray(self.nbytes)
        self._pbos[idx].read_into(out)
        return out

    def read_now(self, fbo: moderngl.Framebuffer, out: bytearray | None = None) -> bytearray:
        """Synchronous read (offline rendering)."""
        if out is None:
            out = bytearray(self.nbytes)
        fbo.read_into(out, components=4, alignment=1)
        return out

    def release(self) -> None:
        for pbo in self._pbos:
            pbo.release()
        self._pbos = []
        self._queue = []


# --------------------------------------------------------------------------- NV12 (BT.709 limited, top-down)

# ITU-R BT.709, studio swing. Y = 16 + 219*Y', Cb/Cr = 128 + 224*(delta / denom).
# Chroma is the average of the four pixels' Cb and Cr (not the chroma of the average RGB).
_NV12_Y_FS = """
#version 330
uniform sampler2D tex;
uniform vec2 u_size;
in vec2 v_uv;
out vec4 f_color;
void main() {
    int H = int(u_size.y);
    ivec2 p = ivec2(gl_FragCoord.xy);
    ivec2 s = ivec2(p.x, H - 1 - p.y);
    vec3 c = texelFetch(tex, s, 0).rgb;
    float yp = dot(c, vec3(0.2126, 0.7152, 0.0722));
    f_color = vec4(clamp(16.0 + 219.0 * yp, 0.0, 255.0) / 255.0, 0.0, 0.0, 1.0);
}
"""

_NV12_UV_FS = """
#version 330
uniform sampler2D tex;
uniform vec2 u_size;
in vec2 v_uv;
out vec4 f_color;
vec2 chroma(vec3 c) {
    float yp = dot(c, vec3(0.2126, 0.7152, 0.0722));
    float cb = (c.b - yp) / 1.8556;
    float cr = (c.r - yp) / 1.5748;
    return vec2(128.0 + 224.0 * cb, 128.0 + 224.0 * cr);
}
void main() {
    int H = int(u_size.y);
    ivec2 p = ivec2(gl_FragCoord.xy);
    // p.y = 0 is the bottom of this framebuffer, which glReadPixels returns first, so it must be
    // the top 2x2 of the picture.
    int y_top = p.y * 2;
    int x0 = p.x * 2;
    int s0 = H - 1 - y_top;
    int s1 = s0 - 1;
    vec2 c00 = chroma(texelFetch(tex, ivec2(x0,     s0), 0).rgb);
    vec2 c10 = chroma(texelFetch(tex, ivec2(x0 + 1, s0), 0).rgb);
    vec2 c01 = chroma(texelFetch(tex, ivec2(x0,     s1), 0).rgb);
    vec2 c11 = chroma(texelFetch(tex, ivec2(x0 + 1, s1), 0).rgb);
    vec2 uv = clamp((c00 + c10 + c01 + c11) * 0.25, 0.0, 255.0) / 255.0;
    f_color = vec4(uv, 0.0, 1.0);
}
"""


class NV12Convert:
    """Draw a GL-oriented RGBA texture into top-down limited-range BT.709 NV12 planes.

    The Y plane is full resolution (R8). The UV plane is half resolution (RG8) and each texel is
    the average of the 2x2 block's chroma. Both framebuffers are stored so ``glReadPixels`` (bottom
    row first) yields top-down rows. Dither is off for the two draws so the code values are the
    rounded BT.709 values, not a dithered neighbour.
    """

    def __init__(self, ctx: moderngl.Context, size: tuple[int, int]) -> None:
        w, h = int(size[0]), int(size[1])
        if w % 2 or h % 2 or w < 2 or h < 2:
            raise ValueError(f"NV12 needs even dimensions, got {w}x{h}")
        self.size = (w, h)
        self.y = make_target(ctx, (w, h), components=1, linear=False)
        self.uv = make_target(ctx, (w // 2, h // 2), components=2, linear=False)
        self._y = fullscreen_program(ctx, _NV12_Y_FS)
        self._uv = fullscreen_program(ctx, _NV12_UV_FS)
        self._y.set(u_size=(float(w), float(h)))
        self._uv.set(u_size=(float(w), float(h)))

    def convert(self, src: moderngl.Texture) -> None:
        raw.glDisable(GL_DITHER)
        self._y.render(self.y.fbo, tex=src)
        self._uv.render(self.uv.fbo, tex=src)
        raw.glEnable(GL_DITHER)

    def release(self) -> None:
        self._y.release()
        self._uv.release()
        self.y.release()
        self.uv.release()


class NV12Readback:
    """Asynchronous readback of the two NV12 planes into one top-down buffer (Y then interleaved UV).

    ``nbytes`` is 1.5 bytes per pixel. Same double-buffering as ``Readback``: submit frame n,
    collect frame n-1.
    """

    def __init__(self, ctx: moderngl.Context, size: tuple[int, int], depth: int = 2) -> None:
        w, h = int(size[0]), int(size[1])
        self.size = (w, h)
        self.y_bytes = w * h
        self.uv_bytes = w * h // 2
        self.nbytes = self.y_bytes + self.uv_bytes
        n = max(1, depth)
        self._y = [ctx.buffer(reserve=self.y_bytes, dynamic=True) for _ in range(n)]
        self._uv = [ctx.buffer(reserve=self.uv_bytes, dynamic=True) for _ in range(n)]
        self._queue: list[int] = []
        self._next = 0

    @property
    def pending(self) -> int:
        return len(self._queue)

    def submit(self, y_fbo: moderngl.Framebuffer, uv_fbo: moderngl.Framebuffer) -> None:
        if len(self._queue) == len(self._y):
            raise RuntimeError("NV12 readback queue full: call collect() first")
        idx = self._next
        self._next = (self._next + 1) % len(self._y)
        y_fbo.read_into(self._y[idx], components=1, alignment=1)
        uv_fbo.read_into(self._uv[idx], components=2, alignment=1)
        self._queue.append(idx)

    def collect(self, out: bytearray | None = None) -> bytearray | None:
        if not self._queue:
            return None
        idx = self._queue.pop(0)
        if out is None or len(out) != self.nbytes:
            out = bytearray(self.nbytes)
        self._y[idx].read_into(out, size=self.y_bytes, write_offset=0)
        self._uv[idx].read_into(out, size=self.uv_bytes, write_offset=self.y_bytes)
        return out

    def read_now(self, y_fbo: moderngl.Framebuffer, uv_fbo: moderngl.Framebuffer,
                 out: bytearray | None = None) -> bytearray:
        if out is None or len(out) != self.nbytes:
            out = bytearray(self.nbytes)
        y_fbo.read_into(out, components=1, alignment=1)
        uv_fbo.read_into(out, components=2, alignment=1, write_offset=self.y_bytes)
        return out

    def release(self) -> None:
        for buf in self._y + self._uv:
            buf.release()
        self._y = []
        self._uv = []
        self._queue = []
