"""ctypes binding for the libprojectM 4.2-dev C API (the pinned build made by scripts/setup.sh).

Only what the engine uses is bound. All calls must happen on the thread that owns the GL context,
and ``vizengine.gl.reclaim(ctx)`` must be called before moderngl is used again afterwards.

BURN RECIPE  (see the ``ProjectM.burn`` docstring; verified by ``vizengine/tools/burn_test.py``)
------------------------------------------------------------------------------------------------
``projectm_opengl_burn_texture`` binds the preset's feedback framebuffer (the pre-composite image
the next frame is warped from) and draws the texture with a plain copy shader. It sets no blend
state, no viewport and no colour mask, so whatever GL state is current applies. ``burn()`` below
sets that state explicitly. See the method for the measured behaviour.
"""

from __future__ import annotations

import ctypes
import os
from ctypes import (CFUNCTYPE, POINTER, Structure, c_bool, c_char_p, c_double, c_float, c_int,
                    c_int32, c_size_t, c_uint, c_uint32, c_void_p)
from pathlib import Path
from typing import Callable

from . import PROJECTM_LIB
from . import gl as G

MONO = 1
STEREO = 2

_PRESET_SWITCH_FAILED = CFUNCTYPE(None, c_char_p, c_char_p, c_void_p)
_PRESET_SWITCH_REQUESTED = CFUNCTYPE(None, c_bool, c_void_p)


class TextureLoadData(Structure):
    _fields_ = [
        ("data", c_void_p),        # raw pixels, first row = bottom of the image, or NULL
        ("width", c_uint),
        ("height", c_uint),
        ("channels", c_uint),      # 3 or 4
        ("texture_id", c_uint),    # an existing GL texture, or 0
    ]


_TEXTURE_LOAD = CFUNCTYPE(None, c_char_p, POINTER(TextureLoadData), c_void_p)

_lib = None


def lib_path() -> Path:
    return Path(os.environ.get("VIZ_PROJECTM_LIB", str(PROJECTM_LIB)))


def load_library():
    """Load libprojectM-4.so and declare signatures (taken from the installed headers)."""
    global _lib
    if _lib is not None:
        return _lib
    path = lib_path()
    if not path.exists():
        raise FileNotFoundError(f"{path} not found: run scripts/setup.sh")
    L = ctypes.CDLL(str(path))
    H = c_void_p

    def sig(name, restype, *argtypes, optional=False):
        try:
            fn = getattr(L, name)
        except AttributeError:
            if optional:
                return
            raise
        fn.restype = restype
        fn.argtypes = list(argtypes)

    # core.h
    sig("projectm_create", H)
    sig("projectm_destroy", None, H)
    sig("projectm_load_preset_file", None, H, c_char_p, c_bool)
    sig("projectm_load_preset_data", None, H, c_char_p, c_bool)
    sig("projectm_reset_textures", None, H)
    sig("projectm_get_version_components", None, POINTER(c_int), POINTER(c_int), POINTER(c_int))
    sig("projectm_get_vcs_version_string", c_void_p)
    sig("projectm_free_string", None, c_void_p)
    # audio.h
    sig("projectm_pcm_get_max_samples", c_uint)
    sig("projectm_pcm_add_float", None, H, c_void_p, c_uint, c_int)
    sig("projectm_pcm_add_int16", None, H, c_void_p, c_uint, c_int)
    sig("projectm_pcm_add_uint8", None, H, c_void_p, c_uint, c_int)
    # render_opengl.h
    sig("projectm_opengl_render_frame", None, H)
    sig("projectm_opengl_render_frame_fbo", None, H, c_uint32)
    sig("projectm_opengl_burn_texture", None, H, c_uint32, c_int, c_int, c_int, c_int)
    sig("projectm_opengl_get_feedback_texture", c_uint32, H, optional=True)    # patches/0001
    sig("projectm_opengl_get_motion_uv_texture", c_uint32, H, optional=True)   # patches/0001
    # parameters.h
    sig("projectm_set_texture_search_paths", None, H, POINTER(c_char_p), c_size_t)
    sig("projectm_set_frame_time", None, H, c_double)
    sig("projectm_get_last_frame_time", c_double, H)
    sig("projectm_set_beat_sensitivity", None, H, c_float)
    sig("projectm_get_beat_sensitivity", c_float, H)
    sig("projectm_set_hard_cut_duration", None, H, c_double)
    sig("projectm_set_hard_cut_enabled", None, H, c_bool)
    sig("projectm_set_hard_cut_sensitivity", None, H, c_float)
    sig("projectm_set_soft_cut_duration", None, H, c_double)
    sig("projectm_get_soft_cut_duration", c_double, H)
    sig("projectm_set_preset_duration", None, H, c_double)
    sig("projectm_set_mesh_size", None, H, c_size_t, c_size_t)
    sig("projectm_get_mesh_size", None, H, POINTER(c_size_t), POINTER(c_size_t))
    sig("projectm_set_fps", None, H, c_int32)
    sig("projectm_set_aspect_correction", None, H, c_bool)
    sig("projectm_set_easter_egg", None, H, c_float)
    sig("projectm_set_preset_locked", None, H, c_bool)
    sig("projectm_get_preset_locked", c_bool, H)
    sig("projectm_set_window_size", None, H, c_size_t, c_size_t)
    sig("projectm_get_window_size", None, H, POINTER(c_size_t), POINTER(c_size_t))
    sig("projectm_set_preset_start_clean", None, H, c_bool)
    # callbacks.h
    sig("projectm_set_preset_switch_failed_event_callback", None, H, _PRESET_SWITCH_FAILED, c_void_p)
    sig("projectm_set_preset_switch_requested_event_callback", None, H, _PRESET_SWITCH_REQUESTED, c_void_p)
    sig("projectm_set_texture_load_event_callback", None, H, _TEXTURE_LOAD, c_void_p)
    # user_sprites.h
    sig("projectm_sprite_create", c_uint32, H, c_char_p, c_char_p)
    sig("projectm_sprite_destroy", None, H, c_uint32)
    sig("projectm_sprite_destroy_all", None, H)
    sig("projectm_sprite_get_sprite_count", c_uint32, H)
    sig("projectm_sprite_set_max_sprites", None, H, c_uint32)
    sig("projectm_sprite_get_var", c_double, H, c_uint32, c_char_p)
    sig("projectm_sprite_set_var", None, H, c_uint32, c_char_p, c_double)
    _lib = L
    return L


def version() -> str:
    L = load_library()
    a, b, c = c_int(), c_int(), c_int()
    L.projectm_get_version_components(ctypes.byref(a), ctypes.byref(b), ctypes.byref(c))
    ptr = L.projectm_get_vcs_version_string()
    vcs = ctypes.string_at(ptr).decode("utf-8", "replace") if ptr else ""
    if ptr:
        L.projectm_free_string(ptr)
    return f"{a.value}.{b.value}.{c.value} ({vcs})"


PREROLL_FRAMES = 60           # frames run unseen after a hard cut (2 s of picture at 30 fps)
PREROLL_BUDGET_S = 0.10       # ...but no longer than this in wall time while the stream is running
PREROLL_GAIN = 0.5
PREROLL_FIRST_S = 1.5         # the first preset of a run: nothing is on screen yet


class ProjectM:
    """One projectM instance. A GL context must be current when constructing.

    Two instances can live in one process and one GL context (measured: works; each keeps its own
    textures, shaders and feedback buffers).

    Things that are NOT what the header suggests (read from the pinned source and tested):

    * ``set_fps`` only informs presets (the ``fps`` variable); it paces nothing.
    * ``set_beat_sensitivity`` is stored and never read.
    * projectM keeps a 576-sample ring per instance and analyses the newest 512 at render time,
      so feed the audio that ENDS at the frame's song time; feeding more than 576 just overwrites.
    * Time: without ``set_frame_time`` projectM reads the system clock. The engine always sets it
      (monotonic, frame_index / fps) so offline renders are reproducible.
    * Preset loads are synchronous (parse + shader compile on the calling thread: 20..400 ms on
      this machine, the first few loads after start-up being the slowest).
    * A failed load keeps the previous preset and fires the switch-failed callback from inside
      ``load_preset_file``; ``load_preset`` below turns that into a return value.
    """

    def __init__(self, width: int, height: int, fps: int = 30,
                 mesh: tuple[int, int] = (48, 32),
                 texture_paths: list[str] | None = None,
                 soft_cut: float = 3.0, name: str = "pm") -> None:
        self._L = load_library()
        self.name = name
        # Pre-roll after a hard cut (see render()): a preset that starts from nothing, or from a
        # picture it fades at once, opens nearly black and takes seconds to build its own image.
        self.frame_dt = 1.0 / max(float(fps), 1.0)
        self.time_offset = 0.0          # added to every frame time; grows by the pre-rolled span
        self._last_time = 0.0
        self._last_pcm = None
        self._preroll = 0               # frames still to run before the next shown frame
        self._loads = 0
        self._quiet_pcm = None          # reused quieter copy for the hard-cut pre-roll
        self.width, self.height = int(width), int(height)
        self._h = self._L.projectm_create()
        if not self._h:
            raise RuntimeError("projectm_create failed (is a GL 3.3 core context current?)")
        L, h = self._L, self._h
        L.projectm_set_window_size(h, self.width, self.height)
        L.projectm_set_fps(h, int(fps))
        L.projectm_set_mesh_size(h, mesh[0], mesh[1])
        # The engine owns preset changes: no automatic switching, no hard cuts.
        L.projectm_set_preset_locked(h, True)
        L.projectm_set_hard_cut_enabled(h, False)
        L.projectm_set_preset_duration(h, 1.0e6)
        L.projectm_set_soft_cut_duration(h, float(soft_cut))
        L.projectm_set_aspect_correction(h, True)
        self._texture_paths_keep = None
        if texture_paths:
            self.set_texture_search_paths(texture_paths)

        self._last_failure: tuple[str, str] | None = None
        self.on_switch_failed: Callable[[str, str], None] | None = None

        def _failed(filename, message, _user):
            fn = (filename or b"").decode("utf-8", "replace")
            msg = (message or b"").decode("utf-8", "replace")
            self._last_failure = (fn, msg)
            if self.on_switch_failed:
                try:
                    self.on_switch_failed(fn, msg)
                except Exception:  # never let an exception cross the C boundary
                    pass

        self._failed_cb = _PRESET_SWITCH_FAILED(_failed)
        L.projectm_set_preset_switch_failed_event_callback(h, self._failed_cb, None)

        self._texture_cb = None
        self._texture_keep: dict[str, object] = {}
        self.preset_path: str | None = None

    # ------------------------------------------------------------------ lifetime
    def destroy(self) -> None:
        if self._h:
            self._L.projectm_destroy(self._h)
            self._h = None

    close = destroy

    # ------------------------------------------------------------------ parameters
    def set_window_size(self, width: int, height: int) -> None:
        self.width, self.height = int(width), int(height)
        self._L.projectm_set_window_size(self._h, self.width, self.height)

    def set_fps(self, fps: int) -> None:
        self._L.projectm_set_fps(self._h, int(fps))

    def set_mesh_size(self, w: int, h: int) -> None:
        self._L.projectm_set_mesh_size(self._h, int(w), int(h))

    def set_texture_search_paths(self, paths: list[str]) -> None:
        enc = [str(p).encode() for p in paths]
        arr = (c_char_p * len(enc))(*enc)
        self._texture_paths_keep = (enc, arr)
        self._L.projectm_set_texture_search_paths(self._h, arr, len(enc))

    def set_frame_time(self, seconds: float) -> None:
        """Seconds since the first frame, used for this instance's next rendered frame."""
        self._last_time = float(seconds)
        self._L.projectm_set_frame_time(self._h, self._last_time + self.time_offset)

    def set_preset_locked(self, locked: bool) -> None:
        self._L.projectm_set_preset_locked(self._h, bool(locked))

    def set_hard_cut(self, enabled: bool, duration: float | None = None,
                     sensitivity: float | None = None) -> None:
        self._L.projectm_set_hard_cut_enabled(self._h, bool(enabled))
        if duration is not None:
            self._L.projectm_set_hard_cut_duration(self._h, float(duration))
        if sensitivity is not None:
            self._L.projectm_set_hard_cut_sensitivity(self._h, float(sensitivity))

    def set_soft_cut_duration(self, seconds: float) -> None:
        self._L.projectm_set_soft_cut_duration(self._h, float(seconds))

    def set_preset_duration(self, seconds: float) -> None:
        self._L.projectm_set_preset_duration(self._h, float(seconds))

    def set_beat_sensitivity(self, value: float) -> None:
        """Stored by projectM but read nowhere in the pinned source (no effect)."""
        self._L.projectm_set_beat_sensitivity(self._h, float(value))

    def set_preset_start_clean(self, enabled: bool) -> None:
        self._L.projectm_set_preset_start_clean(self._h, bool(enabled))

    # ------------------------------------------------------------------ presets
    def load_preset(self, path: str, smooth: bool = True) -> tuple[bool, str]:
        """Load a .milk file. Returns (ok, error message).

        ``smooth=True`` cross-fades over the soft-cut duration, during which projectM renders both
        presets (double cost). On failure the previous preset keeps running.
        """
        self._last_failure = None
        self._L.projectm_load_preset_file(self._h, str(path).encode(), bool(smooth))
        if self._last_failure is not None:
            return False, self._last_failure[1]
        self.preset_path = str(path)
        self._loads += 1
        if not smooth and not os.environ.get("VIZ_NO_PREROLL"):
            self._preroll = PREROLL_FRAMES
        return True, ""

    def load_preset_data(self, data: str, smooth: bool = True) -> tuple[bool, str]:
        self._last_failure = None
        self._L.projectm_load_preset_data(self._h, data.encode(), bool(smooth))
        if self._last_failure is not None:
            return False, self._last_failure[1]
        self.preset_path = None
        return True, ""

    def set_texture_loader(self, loader: Callable[[str], object] | None) -> None:
        """Supply textures for ``sampler_<name>`` lookups before projectM searches the disk.

        ``loader(name)`` returns None (not handled), ``(texture_id, width, height)`` for an
        existing GL texture, or ``(bytes, width, height, channels)`` for raw pixels (bottom row
        first). In the pinned source app-supplied texture ids are NOT deleted by projectM (the
        header says otherwise), so the caller keeps ownership and may redraw the texture.
        """
        if loader is None:
            self._texture_cb = _TEXTURE_LOAD(0)
            self._L.projectm_set_texture_load_event_callback(self._h, self._texture_cb, None)
            return

        def _cb(name, data_ptr, _user):
            try:
                key = (name or b"").decode("utf-8", "replace")
                res = loader(key)
                if not res:
                    return
                d = data_ptr.contents
                if len(res) == 3:
                    d.texture_id, d.width, d.height = int(res[0]), int(res[1]), int(res[2])
                    d.channels = 4
                else:
                    pixels, w, h, ch = res
                    buf = ctypes.create_string_buffer(bytes(pixels), len(pixels))
                    self._texture_keep[key] = buf
                    d.data = ctypes.cast(buf, c_void_p)
                    d.width, d.height, d.channels = int(w), int(h), int(ch)
            except Exception:
                pass

        self._texture_cb = _TEXTURE_LOAD(_cb)
        self._L.projectm_set_texture_load_event_callback(self._h, self._texture_cb, None)

    # ------------------------------------------------------------------ audio
    def pcm_add_float(self, samples, channels: int = STEREO) -> None:
        """``samples``: contiguous float32 numpy array, interleaved, range -1..1."""
        n = samples.size // channels
        if n:
            self._last_pcm = (samples, channels)
            self._L.projectm_pcm_add_float(self._h, samples.ctypes.data, n, channels)

    def pcm_add_int16(self, samples, channels: int = STEREO) -> None:
        n = samples.size // channels
        if n:
            self._L.projectm_pcm_add_int16(self._h, samples.ctypes.data, n, channels)

    def pcm_add_uint8(self, samples, channels: int = STEREO) -> None:
        n = samples.size // channels
        if n:
            self._L.projectm_pcm_add_uint8(self._h, samples.ctypes.data, n, channels)

    def pcm_max_samples(self) -> int:
        return int(self._L.projectm_pcm_get_max_samples())

    # ------------------------------------------------------------------ rendering
    def render(self, fbo_id: int | None = None) -> None:
        """Render one frame into GL framebuffer ``fbo_id`` (None: the default framebuffer).

        The picture comes out in GL orientation (bottom row first), at the window size, into a
        viewport of (0, 0, width, height). GL state afterwards is undefined: call gl.reclaim().
        """
        if self._preroll:
            # A hard cut just happened: run the new preset for a moment, unseen, with the audio of
            # this frame, so that it is shown with a picture already built. Bounded in wall time
            # (generous for the very first preset, when nothing is on screen yet).
            import time as _time
            import numpy as np
            frames, self._preroll = self._preroll, 0
            budget = PREROLL_FIRST_S if self._loads <= 1 else PREROLL_BUDGET_S
            t0 = _time.perf_counter()
            for _ in range(frames):
                self._render(fbo_id)
                self.time_offset += self.frame_dt
                self._L.projectm_set_frame_time(self._h, self._last_time + self.time_offset)
                if self._last_pcm is not None:
                    # the same slice of audio again, quieter: repeated at full level it reads as
                    # one long loud note and overdrives presets that follow the bass
                    smp, ch = self._last_pcm
                    gain = float(os.environ.get("VIZ_PREROLL_GAIN", PREROLL_GAIN))
                    quiet = self._quiet_pcm
                    if quiet is None or quiet.shape != smp.shape or quiet.dtype != smp.dtype:
                        quiet = np.empty_like(smp)
                        self._quiet_pcm = quiet
                    np.multiply(smp, gain, out=quiet)
                    self._L.projectm_pcm_add_float(self._h, quiet.ctypes.data, quiet.size // ch, ch)
                if _time.perf_counter() - t0 > budget:
                    break
        self._render(fbo_id)

    def _render(self, fbo_id):
        if fbo_id is None:
            self._L.projectm_opengl_render_frame(self._h)
        else:
            self._L.projectm_opengl_render_frame_fbo(self._h, int(fbo_id))

    def burn_raw(self, texture_id: int, left: int, top: int, width: int, height: int) -> None:
        """The bare C call. Prefer ``burn``."""
        self._L.projectm_opengl_burn_texture(self._h, int(texture_id), left, top, width, height)

    def burn(self, texture_id: int, mode: str = "premult", strength: float = 1.0,
             flip_y: bool = False) -> None:
        """Burn a full-frame texture into the feedback image the NEXT rendered frame warps.

        WORKING RECIPE (source reading + vizengine/tools/burn_test.py stills, 2026-11-28)

        * When: any time after this instance has rendered at least one frame with the current
          preset (before that the feedback framebuffer has no size and the call is a no-op).
          The engine calls it immediately BEFORE ``render()``: the burned pixels are then warped,
          decayed and composited in that very frame (seen in the stills: the mark is in the "+0"
          frame). Calling it after ``render()`` is the same thing one frame later. During a soft
          transition projectM burns into both presets.
        * Blend state is the caller's. projectM's copy shader writes the texel unchanged and sets
          no blend state; with blending off it stamps an opaque rectangle (alpha included) over
          the whole feedback image. Caller-set blending IS honoured (tested). This method sets:
            - ``mode='add'``: ``glBlendFunc(GL_CONSTANT_COLOR, GL_ONE)`` with the blend colour set
              to ``strength``: adds strength * rgb, ignores alpha, can only brighten. This is the
              controllable low-strength burn: 0.1 is a faint trace, 0.25 clearly visible, 1.0 a
              full-white stamp. The on-screen response is not linear in strength because each
              preset's decay, gamma and composite shader sit between the feedback image and the
              output (measured mean change on one preset: 0.10 / 0.74 / 2.99 / 10.5 levels for
              strength 0.1 / 0.25 / 0.5 / 1.0), but it is monotonic and goes smoothly to nothing.
            - ``mode='premult'``: ``glBlendFunc(GL_ONE, GL_ONE_MINUS_SRC_ALPHA)`` for premultiplied
              RGBA. Covers the picture by alpha, so it can also darken; the strength must be in
              the texture (scale rgb AND alpha together). ``strength`` is ignored in this mode: a
              constant blend factor can only scale the added light, not the coverage, which turns
              a faint white burn into a grey patch that DIMS the picture (seen in the stills).
            - ``mode='copy'``: blending off (opaque stamp; only useful for tests).
          The colour mask is RGB only, so the feedback alpha channel is left alone.
        * Viewport: projectM sets none for the burn; this method sets (0, 0, W, H).
        * Rectangle arguments: ``width``/``height`` scale a quad CENTRED on the frame; ``W x H``
          covers it exactly. ``left``/``top`` are not usable offsets: the copy shader multiplies
          the vertex as a row vector, so the translation lands in clip-space w (w = 1 + x*left/W
          + y*top/H) and skews the quad in perspective. Always pass 0, 0 and position the content
          inside a full-frame texture instead, which is what this method does.
        * Orientation: a texture in GL orientation (v = 0 is the bottom of the picture, the same
          way ``render()`` output and moderngl render targets are stored) burns upright with a
          POSITIVE height. A negative height flips it vertically; pass ``flip_y=True`` for a
          texture whose first row is the top of the picture.
        * Persistence belongs to the preset: its decay, warp and composite shader decide whether a
          mark lives one frame or many seconds, and edge-detecting or kaleidoscopic composite
          shaders show the mark outlined or mirrored. Of eleven presets tried, one showed no trace
          at all (its warp shader repaints the frame); the others ranged from under 0.5 s to
          "grows into the picture and never leaves" (reaction-diffusion presets amplify any seed,
          so keep strength at or below about 0.1 there, or tag them).

        Leaves GL state dirty; the caller reclaims.
        """
        g = G.raw
        g.glViewport(0, 0, self.width, self.height)
        g.glDisable(G.GL_SCISSOR_TEST)
        g.glDisable(G.GL_DEPTH_TEST)
        g.glDisable(G.GL_CULL_FACE)
        g.glEnable(G.GL_BLEND)
        g.glBlendEquation(G.GL_FUNC_ADD)
        s = max(0.0, float(strength))
        if mode == "add":
            g.glBlendColor(min(s, 1.0), min(s, 1.0), min(s, 1.0), 1.0)
            g.glBlendFunc(G.GL_CONSTANT_COLOR, G.GL_ONE)
        elif mode == "premult":
            g.glBlendFunc(G.GL_ONE, G.GL_ONE_MINUS_SRC_ALPHA)
        elif mode == "copy":
            g.glDisable(G.GL_BLEND)
        else:
            raise ValueError(f"unknown burn mode {mode!r}")
        g.glColorMask(1, 1, 1, 0)
        h = -self.height if flip_y else self.height
        self._L.projectm_opengl_burn_texture(self._h, int(texture_id), 0, 0, self.width, h)
        g.glColorMask(1, 1, 1, 1)
        g.glDisable(G.GL_BLEND)

    # ------------------------------------------------------------------ patched getters
    @property
    def has_texture_getters(self) -> bool:
        return hasattr(self._L, "projectm_opengl_get_feedback_texture")

    def feedback_texture(self) -> int:
        """GL name of the active preset's feedback image (patches/0001), or 0.

        GL orientation (same as ``render()`` output). The two feedback textures swap every frame,
        so ask again after each ``render()``. Read only.
        """
        if not self.has_texture_getters:
            return 0
        return int(self._L.projectm_opengl_get_feedback_texture(self._h))

    def motion_uv_texture(self) -> int:
        """GL name of the active preset's warp u/v map (patches/0001), or 0.

        RG16F, window sized. Each texel holds the texture coordinate the warp MESH sampled the
        previous image at for that pixel, so ``uv_here - stored_uv`` is one frame of mesh motion.
        Motion added inside a preset's warp shader code is not recorded. Same orientation as the
        feedback image.
        """
        if not self.has_texture_getters:
            return 0
        return int(self._L.projectm_opengl_get_motion_uv_texture(self._h))

    # ------------------------------------------------------------------ sprites
    def sprite_create(self, code: str, kind: str = "milkdrop") -> int:
        """Create a user sprite from MilkDrop sprite ini code. Returns its id (0 on failure)."""
        return int(self._L.projectm_sprite_create(self._h, kind.encode(), code.encode()))

    def sprite_destroy(self, sprite_id: int) -> None:
        self._L.projectm_sprite_destroy(self._h, int(sprite_id))

    def sprite_destroy_all(self) -> None:
        self._L.projectm_sprite_destroy_all(self._h)

    def sprite_count(self) -> int:
        return int(self._L.projectm_sprite_get_sprite_count(self._h))

    def sprite_set_var(self, sprite_id: int, name: str, value: float) -> None:
        self._L.projectm_sprite_set_var(self._h, int(sprite_id), name.encode(), float(value))

    def sprite_get_var(self, sprite_id: int, name: str) -> float:
        return float(self._L.projectm_sprite_get_var(self._h, int(sprite_id), name.encode()))
