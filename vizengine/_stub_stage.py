"""Stand-in for ``vizengine.stage.Stage``, used ONLY when the real lyric stage cannot be imported.

It draws no lyrics: ``composite`` copies visual A to the target. It exists so the render loop,
encoder and portal can be developed and tested before the stage lands.
"""

from __future__ import annotations

from . import gl as G


class Stage:
    is_stub = True

    def __init__(self, ctx, width, height, fonts_dir):
        self.ctx = ctx
        self.size = (width, height)
        self._blit = G.blit_program(ctx)
        self._look = None
        self._dials = {}
        self._score = None
        self._lyrics = True

    def set_score(self, score):
        self._score = score

    def update_beats(self, score):
        self._score = score

    def retime(self, score):
        self._score = score

    def set_look(self, look_id):
        self._look = look_id

    def set_dials(self, dials):
        self._dials = dict(dials or {})

    def set_palette(self, colors, amount):
        pass

    def set_lyrics_enabled(self, enabled):
        self._lyrics = bool(enabled)

    def prepare(self, song_t, dt, features):
        return None

    def composite(self, target_fbo, tex_a, tex_b, song_t, dt, features):
        self._blit.set(flip_y=0.0, opaque=1.0)
        self._blit.render(target_fbo, tex=tex_a)

    def wants_b(self):
        return False

    def preset_pools(self):
        return {"a": [], "b": []}

    def status(self):
        tier = (self._score or {}).get("tier", "none") if self._score else "none"
        return {"tier": tier, "dials": self._dials, "look": self._look, "stub": True}
