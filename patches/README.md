# Patches to projectM

`scripts/setup.sh` clones [projectM](https://github.com/projectM-visualizer/projectm) at a pinned
commit (`PM_COMMIT` in the script), applies every `*.patch` in this folder with `git apply`, and
builds it as a shared library in `third_party/projectm/` (not in git). The engine loads
`libprojectM-4.so` from there at run time.

projectM is licensed under the GNU Lesser General Public License 2.1. These patches modify it, so
**the patches themselves are distributed under the LGPL 2.1** (not under this repository's MIT
licence). They are small additions written for this project:

- `0001-expose-feedback-and-motion-uv-textures.patch`: two new C API functions,
  `projectm_opengl_get_feedback_texture()` and `projectm_opengl_get_motion_uv_texture()`, that
  return the active preset's feedback image and its per-frame warp u/v map so the lyric stage can
  burn letters into the feedback and move them with the picture. Nothing upstream changes
  behaviour. Copyright (c) 2026 Joey Hersh, LGPL-2.1 (as projectM).

Because projectM is used as a separately built shared library, you can replace it with your own
build (any projectM 4.2 with these functions) without rebuilding this project.
