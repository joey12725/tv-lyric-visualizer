"""vizengine: headless render engine (projectM visuals + procedural lyric stage -> H.264).

Conventions shared by every module:

* One GL context (moderngl, EGL, GL 3.3 core), one thread. projectM draws into the same context
  behind moderngl's back; call ``vizengine.gl.reclaim(ctx)`` after any projectM call before using
  moderngl again.
* Every texture and framebuffer uses the OpenGL orientation: texture coordinate v = 0 is the
  BOTTOM row of the picture. The flip to top-down rows happens once, in the output pass of
  ``render.py``.
* "Song time" is seconds from the start of the track. "Media time" is seconds from the first
  encoded frame (frame_index / fps).
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
THIRD_PARTY = ROOT / "third_party"
FONTS_DIR = THIRD_PARTY / "fonts"
PRESETS_DIR = THIRD_PARTY / "presets" / "cream-of-the-crop"
TEXTURES_DIR = THIRD_PARTY / "presets" / "textures" / "textures"
PROJECTM_LIB = THIRD_PARTY / "projectm" / "install" / "lib" / "libprojectM-4.so"
CACHE_DIR = ROOT / "cache"

SAMPLE_RATE = 44100

__all__ = [
    "ROOT", "THIRD_PARTY", "FONTS_DIR", "PRESETS_DIR", "TEXTURES_DIR", "PROJECTM_LIB",
    "CACHE_DIR", "SAMPLE_RATE",
]
