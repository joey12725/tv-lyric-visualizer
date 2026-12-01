"""Stage: the public face of the lyric stage and compositor.

    stage = Stage(ctx, width, height, fonts_dir)
    burn = stage.prepare(song_t, dt, features)          # CPU animation + field + ghost passes
    stage.composite(target_fbo, tex_a, tex_b, song_t, dt, features)

GL orientation: standard OpenGL. The target framebuffer and tex_a/tex_b have their first row at
the BOTTOM of the picture (set stage.flip_y = True if the host stores pictures top-down).
"""
from __future__ import annotations

import math
import os
import time
from bisect import bisect_left

import numpy as np

from .. import auto_select as auto_mod
from .. import looks as looks_mod
from .. import presets as presets_mod
from ..composite import Compositor
from . import spring
from .field import GRID_H, GRID_W, INST_FLOATS, FieldPass
from .fonts import FontBook
from .icons import HI_SIDE, MAX_ICONS, MAX_RIPPLES, IconLayer, IconLibrary, room_palette
from .planner import Plan, Rng, _num, build_plan, layout_phrase, seed_of
from .primitives import OVERLAP_CLEAR, POL, PhraseInst, evaporate_clear, lerp, motion_params

SAFE = 0.05
EVAP_MAX_WAIT = 0.12      # s: the most a line waits for the evaporating line before it
OVERLAYS = ("lyrics", "icons", "off", "auto")
AUTO_IDLE_AFTER = 2.0      # s: "auto" shows the icon once nothing has played for this long
AUTO_ICON_FADE = 1.6       # s: "auto" fades the icon in or out over this long
DYNAMICS = 0.30      # brightness swing with the song's loudness (look key "dynamics" overrides)
STROKE_EM = 0.036          # monoline width; a look may set its own, inside about 0.03–0.04
STROKE_MIN_PX = 3.0        # at 1080p; scales with the frame height
STROKE_FLOOR_EM = 0.05     # stroke on line art: thinner vanishes into the wires; thicker fills the counters


def stroke_width_px(em_px, height=1080.0):
    """Pixel width of a stroke style outline. At least 3 px at 1080p."""
    return max(STROKE_EM * float(em_px), STROKE_MIN_PX * float(height) / 1080.0)


def _dist_to_rect(px, py, x0, y0, x1, y1):
    qx = min(max(px, x0), x1)
    qy = min(max(py, y0), y1)
    return math.hypot(px - qx, py - qy)


def _shove_disc(bx, by, rr, clear, W, H):
    """Move a disc so it sits entirely outside ``clear`` (x0, y0, x1, y1). Radius 0 if it cannot."""
    x0, y0, x1, y1 = clear
    gap = rr + 10.0
    if _dist_to_rect(bx, by, x0, y0, x1, y1) < gap:
        cx = min(max(bx, x0), x1)
        cy = min(max(by, y0), y1)
        dx, dy = bx - cx, by - cy
        n = math.hypot(dx, dy)
        if n < 1.0:
            if by < (y0 + y1) * 0.5:
                by = y0 - gap
            else:
                by = y1 + gap
        else:
            bx = cx + dx / n * gap
            by = cy + dy / n * gap
    if bx < -rr or by < -rr or bx > W + rr or by > H + rr:
        return bx, by, 0.0
    return bx, by, rr
ICON_BURN = 0.16                   # an icon's burn-in into visual A, as a share of a letter's


def _rgb(h):
    return np.array(looks_mod.hex_rgb(h), dtype=np.float64)


def _luma(c):
    return float(0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2])


class Stage:
    def __init__(self, ctx, width, height, fonts_dir, field_scale=0.5):
        self.ctx = ctx
        self.W, self.H = int(width), int(height)
        self.book = FontBook(ctx, fonts_dir)
        self.field = FieldPass(ctx, self.W, self.H, self.book.atlas, field_scale)
        self.comp = Compositor(ctx, self.W, self.H)
        self.director = looks_mod.Director()
        self.look = looks_mod.get_look(looks_mod.DEFAULT_LOOK)
        self.auto = False                  # "auto": the look is chosen again for every score
        self.auto_dir = auto_mod.AutoDirector()   # Auto's pick, reason and one audio refinement
        self.pcm_store = None              # render.py sets this: the engine's PCMStore (read only)
        self.director.set_look(self.look, snap=True)
        self.dials = dict(self.director.values)
        self.score = None
        self.plan = Plan()
        self.overlay = "lyrics"            # lyrics | icons | off | auto, independent of the look
        # "auto": lyrics while a song with lyrics plays, the icon while nothing plays, and for a
        # song without lyrics the icon (no_lyrics_icon) or the bare visual. ``shown`` is what
        # auto shows now ("lyrics" | "icons" | "off"); see _auto_overlay.
        self.no_lyrics_icon = True
        self.shown = "off"
        self._still_since = None           # animation clock at which the music stopped
        self.icon_lib = IconLibrary(self.book)
        self.icons = IconLayer(self.icon_lib, self.W, self.H)
        self.icon_vis = spring.Spring(0.0, w=9.0, z=1.0)
        self._icon_flood_off = -1e9        # animation clock at which a corner-hit flood ends
        self._ictex = None                 # the current icon's fine distance field (see icons.hi_sdf)
        self._ictex_id = None
        self._atlas_gen = self.book.generation
        self._b_frames = 0                 # consecutive frames the host has been asked for visual B
        self._aim = None
        self.ripples = []                  # the picture's answer to a payoff word landing
        self._rip_last = -1e9
        self.insts: list[PhraseInst] = []
        self.done: set[int] = set()
        self.last_t = None
        self.paused = False         # transport stopped: the lyrics have let go and wait for the music
        self.wall = 0.0                    # monotonically increasing animation clock
        self.grid = None                   # (18, 32, 4): luminance, detail, sharp luminance, hue
        self.grid_motion = None
        self.user_palette = None
        self.user_amount = None
        self.palette_strength = 0.0       # user-colour map amount (0 when the look's own colours show)
        self.palette_hue_keep = 0.0
        self.strength_cur = 0.0
        self.hue_keep_cur = 0.0
        self.brightness = 0.5             # 0.5 = the picture as designed
        self.brightness_cur = 0.5
        self.settings = None
        self._calm_override = None
        self.pal = self._look_palette()
        self.pal_cur = self.pal.copy()
        self.grade_cur = dict(self.look["grade"])
        self.flood = spring.Spring(0.0, w=3.0, z=0.9)
        self.flood_c = np.array([self.W * 0.5, self.H * 0.5])
        self.flood_until = -1.0
        self.flood_sections: set = set()
        self.prev_anchor = None            # where the previous phrase ended (px)
        self.prev_caret = None
        self.section_anchor = {}
        self.idle = {"g": spring.Spring(0.0, w=4.0, z=1.0), "p": spring.Spring2((self.W * 0.5, self.H * 0.6), w=1.6, z=0.9)}
        self.bass = spring.Spring(0.0, w=30.0, z=0.7)
        self.energy = spring.Spring(0.3, w=2.0, z=1.0)
        self.portal = {"R": spring.Spring(0.0, w=10.0, z=0.36), "S": spring.Spring(1.0, w=7.0, z=0.4),
                       "beats": 0, "last_phase": 0.0, "last_onset": 0.0, "flood_at": -1e9, "sec": None}
        self.blobs = []
        self.portal_rings = None          # (4, 4) while a lead phrase is live, else None
        self.portal_ring_n = 0
        self.portal_clear = (0.0, 0.0, 0.0, 0.0)
        self._ms = 0.0
        self._burn = False
        self._legib = 1.0
        self._pending_look = None
        self._plan_key = None
        self._ph_glyphs = {}
        self._defer = {}                 # (plan, phrase) -> animation clock when it first waited for glyphs
        self.flip_y = False
        self.burn_mode = "add"           # how the host should blend the burn texture into A's feedback
        self.burn_strength = 1.0
        self._flood_plan = None
        self._flood_r = 0.0
        self._rebuild_plan()
        self._env_setup()

    def _env_setup(self):
        """Offline aids (the engine's command line has no flags for these): VIZ_OVERLAY, VIZ_ICON,
        VIZ_ICON_COUNT, VIZ_ICON_DISTORT, VIZ_ICON_CORNER (the corner effect), VIZ_ICON_COLOR (the
        colour mode), VIZ_CALM=0, and VIZ_ICON_AIM=corner@T or wall@T, which puts one icon on a
        course into a corner (or a wall) at song time T for a test strip; test@T presses the
        page's "corner test" at T instead. VIZ_PALETTE=#rrggbb,#rrggbb,... stands in for a palette
        message. VIZ_SETTINGS is a JSON settings message (preset, overlay, colors, brightness).
        VIZ_ICON_LOG=FILE writes one line a frame for the first icon: song time, x, y,
        its colour, and the events of that frame."""
        env = os.environ
        self._icon_log = None
        if env.get("VIZ_ICON_LOG"):
            try:
                self._icon_log = open(env["VIZ_ICON_LOG"], "w", buffering=1)
            except OSError:
                self._icon_log = None
        if env.get("VIZ_SETTINGS"):
            try:
                import json
                self.apply_settings(json.loads(env["VIZ_SETTINGS"]))
            except Exception:
                pass
        if env.get("VIZ_PALETTE") and not (self.settings and self.settings.get("colors")):
            self.set_palette([c for c in env["VIZ_PALETTE"].split(",") if c], 0.5)
        if env.get("VIZ_OVERLAY") or env.get("VIZ_ICON"):
            self.set_overlay(env.get("VIZ_OVERLAY") or "icons", env.get("VIZ_ICON"),
                             env.get("VIZ_ICON_COUNT"), env.get("VIZ_ICON_DISTORT"),
                             env.get("VIZ_ICON_CORNER"), env.get("VIZ_ICON_COLOR"))
        if env.get("VIZ_CALM") in ("0", "off", "false"):
            self.set_calm(False)
        aim = env.get("VIZ_ICON_AIM")
        if aim and "@" in aim:
            what, at = aim.split("@", 1)
            try:
                self._aim = (what, float(at))
            except ValueError:
                self._aim = None

    @property
    def lyrics_enabled(self):
        return self.mode == "lyrics"

    @property
    def mode(self):
        """The overlay drawn now: "lyrics", "icons" or "off" ("auto" resolves to one of them)."""
        return self.shown if self.overlay == "auto" else self.overlay

    # ------------------------------------------------------------------ public setters
    def set_score(self, score):
        self.score = score if isinstance(score, dict) else None
        self.director.set_score(self.score)
        if self.auto and self.score is not None:
            # (a None score marks a track change: keep the picture until the real score comes)
            pick = self._auto_pick("score")
            if pick is not self.look:
                self._apply_look(pick, False)       # releases, re-plans and pre-warms
                return
        self._soft_release_all()
        self.done.clear()
        self.flood_sections.clear()
        self.section_anchor.clear()
        self.flood_until = -1.0
        self.prev_anchor = None
        self._rebuild_plan(force=True)
        self._prewarm()

    def retime(self, score):
        """The same song and the same words with better timing (word times found from the audio
        while the song plays, portal/align.py).

        Plans again with the new times but keeps what is on screen: a line already showing finishes
        on its old timing, a phrase whose moment has passed is skipped, and everything still to
        come lands on the new times. set_score() would release everything and rejoin.
        """
        if not isinstance(score, dict):
            return
        self.score = score
        self.director.set_score(score)
        self._rebuild_plan(force=True)
        self._prewarm()
        t = self.last_t
        if t is None:
            return
        shown = {(inst.ph.role, inst.ph.line_idx) for inst in self.insts if inst.state == "live"}
        self.done.clear()
        for ph in self.plan.phrases:
            if (ph.role, ph.line_idx) in shown or min(ph.t1 + 0.4, ph.next_t0 - 0.05) <= t:
                self.done.add(ph.idx)

    def update_beats(self, score):
        """The same song with more of its beat grid known (live beats arrive as the track plays).

        Takes the beats and nothing else: the phrases, what is on screen and every spring stay as
        they are. set_score() would release all live phrases and plan again.
        """
        if not isinstance(score, dict):
            return
        self.score = score
        self.director.set_score(score)

        def nums(v):
            return sorted(b for b in (_num(x) for x in (v if isinstance(v, list) else [])) if b is not None)

        plan = self.plan
        plan.beats = nums(score.get("beats"))
        plan.downbeats = nums(score.get("downbeats"))
        if len(plan.beats) > 4:
            d = sorted(b2 - b1 for b1, b2 in zip(plan.beats, plan.beats[1:]) if b2 - b1 > 0.15)
            if d:
                plan.beat = min(max(d[len(d) // 2], 0.25), 1.5)

    def _score_for_auto(self):
        """The score auto_look sees. User colours go on a shallow copy so Auto stays inside
        the four universal presets (looks._user_colors). The stored score is left alone."""
        base = self.score if isinstance(self.score, dict) else None
        cols = []
        settings = self.settings if isinstance(self.settings, dict) else None
        raw = settings.get("colors") if settings else None
        if isinstance(raw, (list, tuple)):
            cols = [c for c in raw if isinstance(c, str) and c.strip()]
        if not cols and self.user_palette:
            for rgb in self.user_palette:
                ch = [int(round(min(1.0, max(0.0, float(x))) * 255)) for x in list(rgb)[:3]]
                cols.append("#{:02x}{:02x}{:02x}".format(*ch))
        if not cols:
            return base
        score = dict(base) if base else {}
        score["colors"] = cols
        return score

    # ------------------------------------------------------------------ Auto (vizengine/auto_select.py)
    def _auto_settings(self):
        """The settings Auto weighs: overlay as shown, and the user colours (settings or palette)."""
        s = presets_mod.normalize({}, self.settings) if isinstance(self.settings, dict) else presets_mod.normalize({})
        # Auto picks the look for the song, and in "auto" a song with lyrics shows them
        s["overlay"] = {"icons": "icon", "off": "none", "auto": "lyrics"}.get(self.overlay, self.overlay)
        sc = self._score_for_auto()
        if isinstance(sc, dict) and sc.get("colors"):
            s["colors"] = list(sc["colors"])
        return s

    def _auto_pick(self, event):
        """The look Auto wants now. ``event``: "score" (a new or better score for the song) or
        "settings" (overlay or colours changed). Context from the portal rides on the score:
        ``context.recent`` (earlier picks in this room), ``context.flash_max``, ``context.now``."""
        from datetime import datetime
        ctx = self.score.get("context") if isinstance(self.score, dict) else None
        ctx = ctx if isinstance(ctx, dict) else {}
        now = None
        if isinstance(ctx.get("now"), str):
            try:
                now = datetime.fromisoformat(ctx["now"])
            except ValueError:
                now = None
        now = now or datetime.now()
        room = {"flash_max": ctx["flash_max"]} if isinstance(ctx.get("flash_max"), str) else None
        recent = ctx.get("recent") if isinstance(ctx.get("recent"), list) else None
        try:
            if event == "score" and self.score is not None:
                self.auto_dir.on_score(self.score, self._auto_settings(), self.last_t or 0.0,
                                       room=room, recent=recent, now=now)
            else:
                self.auto_dir._now = self.auto_dir._now or now
                self.auto_dir.on_settings(self._auto_settings(), self.last_t or 0.0)
            look_id = self.auto_dir.status().get("preset")
            preset = presets_mod.PRESETS_BY_ID.get(look_id) if look_id else None
            if preset is not None:
                return looks_mod.get_look(preset.get("look") or look_id)
        except Exception:
            pass
        return looks_mod.get_look(looks_mod.auto_look(self._score_for_auto()))

    def _auto_tick(self, song_t):
        """Once a frame while Auto is on: the one audio refinement, and the whole-track cache."""
        try:
            d = self.auto_dir.tick(song_t, self.pcm_store)
            if self.pcm_store is not None and isinstance(self.score, dict):
                self.auto_dir.whole_track_done(self.pcm_store, (self.score.get("track") or {}).get("duration"))
        except Exception:
            return
        if d and d.get("preset") in presets_mod.PRESETS_BY_ID:
            pick = looks_mod.get_look(presets_mod.PRESETS_BY_ID[d["preset"]].get("look") or d["preset"])
            if pick is not self.look:
                self._apply_look(pick, False)

    def set_look(self, look_id, snap=False):
        """A look id pins that look; "auto" hands the choice to the song (see looks.auto_look)."""
        self.auto = look_id == looks_mod.AUTO
        look = self._auto_pick("settings") if self.auto else looks_mod.get_look(look_id)
        if look is self.look:
            return
        self._apply_look(look, snap)

    def _apply_look(self, look, snap=False):
        self.look = look
        snap = snap or self.last_t is None      # nothing shown yet: no reason to ease the dials in
        self.director.set_look(look, snap=snap)
        if snap:
            self.dials = dict(self.director.values)
        self.pal = self._look_palette()
        self._follow_auto_preset()
        self.section_anchor.clear()
        self.flood_until = -1.0
        self._soft_release_all()
        # the new look splits the song into different phrases, so the old "done" indices mean
        # nothing: forget them, and prepare() rejoins the phrase being sung in the new look
        self.done.clear()
        self._flood_plan = None
        self.prev_caret = None
        self._rebuild_plan(force=True)
        self._prewarm()

    def set_dials(self, values):
        self.director.set_overrides(values or {})

    def set_palette(self, colors, amount=None):
        cols = None
        if colors:
            try:
                cols = [_rgb(c) for c in colors if isinstance(c, str)]
            except Exception:
                cols = None
        self.user_palette = cols or None
        try:
            self.user_amount = None if amount is None else min(1.0, max(0.0, float(amount)))
        except (TypeError, ValueError):
            self.user_amount = None
        if self.user_palette is None:
            self.palette_strength = 0.0
        elif self.user_amount is not None:
            self.palette_strength = float(self.user_amount)
        self.pal = self._look_palette()
        # nothing on screen yet, or the ramp changed length: take the new map at once.
        # a colour change while a picture is up eases in prepare() (about half a second).
        if self.last_t is None or self.pal_cur.shape != self.pal.shape:
            self.pal_cur = self.pal.copy()
            self.strength_cur = float(self.palette_strength)
            self.hue_keep_cur = float(self.palette_hue_keep)
        self._icon_pal_key = None
        self._room_key = None
        if self.auto:
            pick = self._auto_pick("settings")
            if pick is not self.look:
                self._apply_look(pick, self.last_t is None)

    def set_lyrics_enabled(self, enabled):
        """The old switch: lyrics on or off. Leaves the icons alone while they are the overlay,
        except that switching lyrics on asks for lyrics."""
        if enabled:
            if self.overlay != "auto":           # auto already shows lyrics when there are some
                self.set_overlay("lyrics")
        elif self.overlay == "lyrics":
            self.set_overlay("off")

    def set_overlay(self, mode=None, icon=None, count=None, distort=None, corner=None, color=None):
        """What is drawn over the visual: "lyrics", "icons" (bouncing icons) or "off". For the
        icons: which one, how many, the distortion, what a corner hit does ("flood", "shockwave",
        "burst", "off") and how a side hit changes the colour ("random", "cycle", "room", "off")."""
        if mode in OVERLAYS and mode != self.overlay:
            was = self.mode
            self.overlay = mode
            if mode == "auto":
                self.shown = was               # auto starts from what is on screen, then eases
            if was == "lyrics" and self.mode != "lyrics":
                self._soft_release_all()
        self.icons.configure(icon, count, distort, corner, color)
        if self.icons.corner_effect != "flood":
            self._icon_flood_off = -1e9

    def set_no_lyrics_icon(self, enabled):
        """In "auto": a song without lyrics shows the icon (True) or only the visual (False)."""
        self.no_lyrics_icon = bool(enabled)

    def _auto_overlay(self, playing, here=True):
        """Once a frame: in "auto", choose what is shown. Nothing playing on this room's own
        speaker for AUTO_IDLE_AFTER (paused, stopped, no song yet, or the picture is following
        music in another room: ``here`` False) shows the icon; a playing song shows its lyrics, or for
        a song without lyrics the icon or nothing (no_lyrics_icon). Between songs, while the new
        score is still unknown, whatever is up stays up. The change is never a cut: the words
        let go softly (or join the line being sung) and the icon eases in or out (prepare)."""
        playing = playing and here
        if playing:
            self._still_since = None
        elif self._still_since is None:
            self._still_since = self.wall
        if self.overlay != "auto":
            return
        if self._still_since is not None and self.wall - self._still_since >= AUTO_IDLE_AFTER:
            want = "icons"
        elif self.score is None:
            want = self.shown
        elif self.score.get("lines"):
            want = "lyrics"
        else:
            want = "icons" if self.no_lyrics_icon else "off"
        if not playing and want == "lyrics":
            want = self.shown          # a short stop (seek, track change) changes nothing
        if want == self.shown:
            return
        if self.shown == "lyrics":
            self._soft_release_all()
        elif want == "lyrics" and self.last_t is not None:
            # join the line being sung now, not every phrase that started while the icon was up
            self.done.clear()
            latest = {}
            for ph in self.plan.phrases:
                if ph.t0 > self.last_t:
                    break
                if ph.role in latest:
                    self.done.add(latest[ph.role])
                latest[ph.role] = ph.idx
        self.shown = want

    def icon_test(self, what="corner"):
        """The page's "corner test": sends the first icon into a corner within a few seconds."""
        if self.mode == "icons" and what == "corner":
            return self.icons.corner_test()
        return None

    def set_calm(self, enabled):
        """The flash limiter. On forces calm's full rule; off skips the pass. Either one
        overrides the preset's limiter until the next settings message."""
        self._calm_override = bool(enabled)
        self.comp.set_calm_override(bool(enabled))

    def apply_settings(self, settings):
        """One settings message. Missing fields keep their current value (presets.normalize).

        The look comes from the preset (or "auto"). Overlay "icon" is the stage's "icons" and
        "none" is "off". Colours, when given, are a palette at the preset's strength and hue
        keep; none restores the look's own colours. Brightness and the preset's flash limiter
        are applied too. With preset "auto", strength, hue keep and the limiter follow the
        look auto picked. Returns the normalized settings.
        """
        s = presets_mod.normalize(settings, self.settings)
        self.settings = {k: (list(s[k]) if k == "colors" else s[k])
                         for k in ("preset", "overlay", "colors", "brightness", "no_lyrics_icon")}
        self._calm_override = None
        if s["preset"] == presets_mod.AUTO:
            self.set_look(presets_mod.AUTO)
            active = presets_mod.preset_for_look(self.look["id"])
        else:
            active = presets_mod.get_preset(s["preset"])
            self.set_look(active["look"])
        ov = presets_mod.effective_overlay(s)
        self.no_lyrics_icon = bool(s.get("no_lyrics_icon", True))
        self.set_overlay({"lyrics": "lyrics", "icon": "icons", "none": "off", "auto": "auto"}[ov])
        spec = active.get("palette") or {}
        self.palette_hue_keep = float(spec.get("hue_keep", 0.0))
        cols = self.settings["colors"]
        self.brightness = float(self.settings["brightness"])
        self.comp.set_limiter(active.get("limiter") or "gentle")
        if cols:
            self.palette_strength = float(spec.get("strength", 0.8))
            self.set_palette(cols, self.palette_strength)
        else:
            self.palette_hue_keep = 0.0
            self.set_palette(None, None)
        if self.last_t is None:
            self.brightness_cur = float(self.brightness)
            self.strength_cur = float(self.palette_strength)
            self.hue_keep_cur = float(self.palette_hue_keep)
        return dict(self.settings)

    def current_settings(self):
        """The normalized settings in force (defaults when none have been applied)."""
        if not isinstance(self.settings, dict):
            return presets_mod.normalize({})
        return presets_mod.normalize({}, self.settings)

    def _follow_auto_preset(self):
        """While the settings preset is auto, the look that was just picked brings its
        palette strength, hue keep and flash limiter with it. Colours and brightness stay."""
        s = self.settings
        if not isinstance(s, dict) or s.get("preset") != presets_mod.AUTO:
            return
        active = presets_mod.preset_for_look(self.look["id"])
        spec = active.get("palette") or {}
        self.palette_hue_keep = float(spec.get("hue_keep", 0.0)) if s.get("colors") else 0.0
        if s.get("colors"):
            self.palette_strength = float(spec.get("strength", 0.8))
            self.user_amount = self.palette_strength
        else:
            self.palette_strength = 0.0
        if self._calm_override is None:
            self.comp.set_limiter(active.get("limiter") or "gentle")

    def icon_catalog(self):
        return self.icon_lib.catalog()

    def icon_default(self):
        """The id of the icon used until one is chosen ("default" when config/icons/default.* exists)."""
        return self.icon_lib.default_id()

    def wants_b(self):
        want = self._wants_b()
        self._b_frames = self._b_frames + 1 if want else 0
        return want

    def _wants_b(self):
        if self.mode == "icons":
            # window looks show B through the icons; any look needs it for the corner-hit flood,
            # which is asked for a few seconds ahead so that B is running when it opens
            return bool(self.look["style"] in ("window", "portal") or self.flood.x > 0.004
                        or self.wall < self._icon_flood_off
                        or (self.icons.corner_effect == "flood" and self.icons.corner_soon() is not None))
        if self.look["style"] == "portal":
            return True
        return bool(self.look["lyrics"] and self.lyrics_enabled and self.look["style"] == "window"
                    and self.plan.phrases and self.dials.get("mask", 0) > 0.25)

    def preset_pools(self):
        return {"a": list(self.look["presets"]["a"]), "b": list(self.look["presets"]["b"]),
                "blend_seconds": self.look.get("blend_seconds", 3.0),
                "cut_on": self.look.get("cut_on", "none")}

    def status(self):
        live = [i for i in self.insts if i.state == "live"]
        return {
            "look": self.look["id"],
            "look_mode": "auto" if self.auto else "pinned",
            "auto": self.auto_dir.status() if self.auto else None,
            "dials": {k: round(v, 3) for k, v in self.dials.items()},
            "tier": self.plan.tier if (self.look["lyrics"] and self.lyrics_enabled) else "none",
            "overlay": self.overlay,
            "overlay_shown": self.mode,
            "no_lyrics_icon": self.no_lyrics_icon,
            "icon": self.icons.icon_id,
            "icon_count": self.icons.count,
            "icon_distort": round(self.icons.distort, 3),
            "icon_corner": self.icons.corner_effect,
            "icon_color": self.icons.color_mode,
            "icon_hits": [self.icons.wall_hits, self.icons.corner_hits],
            "limiter": self.comp.limiter_stats(),
            "atlas_wipes": self.book.wipes,
            "phrases": len(self.plan.phrases),
            "active": len(self.insts),
            "phrase_index": live[-1].ph.idx if live else -1,
            "template": live[-1].lay.template if live else None,
            "glyphs": int(self.field.n_inst),
            "flood": round(float(self.flood.x), 3),
            "legibility": round(self._legib, 3),
            "stage_ms": round(self._ms, 3),
        }

    # ------------------------------------------------------------------ helpers
    def _look_palette(self):
        """Six stops, dark to light. User colours are the gradient-map ramp; otherwise the
        look's own five colours, with the last one repeated so the old grade (which reads
        the first five) is unchanged."""
        if self.user_palette:
            ramp = presets_mod.palette_ramp(self.user_palette)
            if ramp is not None:
                return ramp
        base = np.array([_rgb(c) for c in self.look["palette"]], dtype=np.float64)
        if len(base) < 6:
            base = np.vstack([base, np.repeat(base[-1:], 6 - len(base), axis=0)])
        return base[:6]

    def _rebuild_plan(self, force=False):
        look = self.look
        key = (id(self.score), look["id"])
        if not force and key == self._plan_key:
            return
        self._plan_key = key
        try:
            if self.score and look["lyrics"]:
                self.plan = build_plan(self.score, max_words=look["max_words"],
                                       size_dial=self.dials.get("size", 0.5),
                                       line_words=look.get("line_words"),
                                       emphasis=look.get("emphasis"))
            elif self.score:
                self.plan = build_plan({k: v for k, v in self.score.items() if k != "lines"})
            else:
                self.plan = Plan()
        except Exception as e:      # a malformed score must never take the picture down
            import sys
            # the type only: the message of an error raised over a score can quote its words
            print(f"stage: could not plan score ({type(e).__name__}); showing no lyrics", file=sys.stderr)
            self.plan = Plan()

    def _prewarm(self):
        self._defer = {}
        if not self.plan.phrases:
            return
        items = []
        fonts = self.look["fonts"]
        upper = self.look.get("upper", False)
        seen = set()
        self._ph_glyphs = {}
        for ph in self.plan.phrases:
            mine = self._ph_glyphs.setdefault(ph.idx, [])
            for pw in ph.words:
                for role in ("main", "payoff", "aside"):
                    if role not in fonts:
                        continue
                    if role == "payoff" and pw.cls < 2:
                        continue
                    if role == "aside" and ph.role != "bg":
                        continue
                    fam, var = fonts[role]
                    text = pw.text.upper() if upper else pw.text
                    try:
                        face = self.book.face(fam, **var)
                        gl = [(sg.face, sg.gid) for sg in self.book.shape(text, face)[0]]
                    except Exception:
                        continue
                    mine.extend(gl)
                    if (role, text) not in seen:
                        seen.add((role, text))
                        items.extend(gl)
        self.book.prewarm(items)

    def _soft_release_all(self):
        for inst in self.insts:
            inst.begin_release("soft")
        self.idle["g"].g = 0.0

    def lum_at(self, x, y, w=1.0, h=1.0, peak=False):
        """Mean luminance of visual A under a box centred at (x, y) px; None before first readback.

        peak=True returns (mean, max) so a phrase on thin bright lines can choose dark ink."""
        g = self.grid
        if g is None:
            return None
        x0 = int(np.clip((x - w * 0.5) / self.W * GRID_W, 0, GRID_W - 1))
        x1 = int(np.clip((x + w * 0.5) / self.W * GRID_W, x0, GRID_W - 1)) + 1
        y0 = int(np.clip((y - h * 0.5) / self.H * GRID_H, 0, GRID_H - 1))
        y1 = int(np.clip((y + h * 0.5) / self.H * GRID_H, y0, GRID_H - 1)) + 1
        lum = g[y0:y1, x0:x1, 0]
        if lum.size == 0:
            return None
        mean = float(lum.mean())
        if peak:
            return mean, float(lum.max())
        return mean

    def chroma_at(self, x, y):
        """(luma, hue 0..1) of the latest grid sample under a point, or None."""
        g = self.grid
        if g is None or g.shape[-1] < 4:
            return None
        xi = int(np.clip(x / self.W * GRID_W, 0, GRID_W - 1))
        yi = int(np.clip(y / self.H * GRID_H, 0, GRID_H - 1))
        return float(g[yi, xi, 0]), float(g[yi, xi, 3])

    def _box_stats(self, bx, by, bw, bh):
        g = self.grid
        x0 = int(np.clip(bx / self.W * GRID_W, 0, GRID_W - 1))
        x1 = int(np.clip((bx + bw) / self.W * GRID_W, x0, GRID_W - 1)) + 1
        y0 = int(np.clip(by / self.H * GRID_H, 0, GRID_H - 1))
        y1 = int(np.clip((by + bh) / self.H * GRID_H, y0, GRID_H - 1)) + 1
        cell = g[y0:y1, x0:x1]
        lum = cell[..., 0]
        busy = float(cell[..., 1].mean()) * 4.0 + float(lum.std()) * 1.5
        if self.grid_motion is not None:
            busy += float(self.grid_motion[y0:y1, x0:x1].mean()) * 6.0
        m = float(lum.mean())
        # the peak is the sharper sample where we have one. The blurred mean hides
        # a bright bar behind the black gaps between the blocks.
        peak = lum
        if cell.shape[-1] > 2:
            peak = np.maximum(lum, cell[..., 2])
        return busy, m, float(peak.max()) if lum.size else m

    # ------------------------------------------------------------------ placement
    def _place(self, ph, lay, look, rng):
        W, H = self.W, self.H
        cx, cy, rx, ry = look["region"]
        policy = look.get("anchor", "free")
        variety = self.dials["variety"]
        mx, my = W * SAFE, H * SAFE

        def clamp_box(x, y):
            return (min(max(x, mx), max(mx, W - mx - lay.w - getattr(lay, 'pad_r', 0.0))), min(max(y, my), max(my, H - my - lay.h)))

        if ph.role == "bg":
            # asides: small, off to a corner of the lead phrase (or of the frame)
            lead = next((i for i in reversed(self.insts) if i.ph.role == "lead" and i.state == "live"), None)
            if lead is not None:
                bx, by, bw, bh = lead.box
                right = (bx + bw * 0.5) < W * 0.5
                x = bx + bw + 0.02 * W if right and bx + bw + lay.w + mx < W else bx - lay.w - 0.02 * W
                if x < mx or x + lay.w > W - mx:
                    x = bx + bw - lay.w
                y = by + bh + 0.035 * H if by + bh + lay.h + 0.035 * H < H - my else by - lay.h - 0.035 * H
                return clamp_box(x, y)
            return clamp_box(W * 0.72 - lay.w * 0.5, H * 0.2)

        if look.get("id") == "marquee":
            # the picture is a bright surface in the middle. Phrases take the dark
            # margin around it, and a new spot each time, instead of the generic
            # search (which treats a bright flat area as a good place to land).
            return self._place_marquee(lay, rng, clamp_box)

        sec_key = None
        if policy != "grid" and (policy == "section" or (ph.card and policy != "fixed")):
            sec = self.plan.section_at(ph.t0)
            sec_key = sec["t"] if sec else int(ph.t0 // 24)
            if ph.card and policy != "section":
                sec_key = ("card", sec_key)       # a fast passage: cards replace each other in place
            if sec_key in self.section_anchor:
                ax, ay = self.section_anchor[sec_key]
                x = ax if lay.align == "left" else ax - lay.w * 0.5
                return clamp_box(x, ay - lay.h * 0.5)
        if policy == "grid":
            return self._place_grid(ph, lay, look, rng, clamp_box)
        if policy == "fixed" or self.grid is None and policy != "new":
            dy = 0.0
            if look.get("ping_pong"):       # two slots, taken in turn: the old line leaves as the new one forms
                dy = (0.5 if ph.line_idx % 2 else -0.5) * float(look["ping_pong"]) * H
            x, y = clamp_box(cx * W - lay.w * 0.5, cy * H - lay.h * 0.5 + dy)
            if sec_key is not None:
                self.section_anchor[sec_key] = (x if lay.align == "left" else x + lay.w * 0.5, y + lay.h * 0.5)
            return x, y
        best, bxy = 1e18, None
        live = [i for i in self.insts if i.state == "live" and i.ph.role == "lead"]
        prev = self.prev_anchor
        for iu in range(-3, 4):
            for iv in range(-2, 3):
                u, v = iu / 3.0, iv / 2.0
                x, y = clamp_box((cx + rx * u) * W - lay.w * 0.5, (cy + ry * v) * H - lay.h * 0.5)
                cost = 0.3 * (u * u + v * v)
                if self.grid is not None:
                    busy, m, _mx = self._box_stats(x, y, lay.w, lay.h)
                    cost += 2.4 * busy + 0.5 * (1.0 - min(1.0, abs(m - 0.5) * 2.5))
                if prev is not None:
                    dist = math.hypot(x + lay.w * 0.5 - prev[0], y + lay.h * 0.5 - prev[1]) / W
                    if policy == "new":
                        cost += 1.6 * max(0.0, 0.28 - dist) * 4.0
                    else:
                        cost += 0.7 * dist
                for o in self.insts:
                    if o.ph.role != "lead":
                        continue
                    ox, oy, ow, oh = o.box
                    ix = max(0.0, min(x + lay.w, ox + ow) - max(x, ox))
                    iy = max(0.0, min(y + lay.h, oy + oh + 0.02 * H) - max(y, oy - 0.02 * H))
                    cost += 6.0 * (ix * iy) / max(lay.w * lay.h, 1.0)
                cost += rng.next() * (0.15 + 0.9 * variety)
                if cost < best:
                    best, bxy = cost, (x, y)
        x, y = bxy
        if sec_key is not None:
            self.section_anchor[sec_key] = (x if lay.align == "left" else x + lay.w * 0.5, y + lay.h * 0.5)
        return x, y

    def _place_marquee(self, lay, rng, clamp_box):
        """Put a phrase in the dark margin around a bright centre, and not on the centre.

        Spots run along the top band, the two sides and the bottom. When any of them
        is actually dark, a bright one is not eligible. Consecutive phrases are pushed
        apart so the line keeps moving.
        """
        W, H = self.W, self.H
        spots = []
        for u in (0.14, 0.32, 0.50, 0.68, 0.86):
            spots.append((u, 0.14))
            spots.append((u, 0.24))
            spots.append((u, 0.76))
            spots.append((u, 0.88))
        for v in (0.36, 0.50, 0.64):
            spots.append((0.12, v))
            spots.append((0.24, v))
            spots.append((0.76, v))
            spots.append((0.88, v))
        prev = self.prev_anchor
        scored = []
        for u, v in spots:
            x, y = clamp_box(u * W - lay.w * 0.5, v * H - lay.h * 0.5)
            busy, m, mx = 0.0, 0.5, 0.5
            if self.grid is not None:
                busy, m, mx = self._box_stats(x, y, lay.w, lay.h)
            # Mean alone is not enough: a box whose empty half hangs in the black
            # and whose ink touches the bright surface averages out dark. The brightest
            # cell under the box has to stay dim, or the words sit on the bars.
            cost = 4.0 * m + 8.0 * max(0.0, mx - 0.12) + 0.25 * busy
            if prev is not None:
                dist = math.hypot(x + lay.w * 0.5 - prev[0], y + lay.h * 0.5 - prev[1]) / W
                cost += 0.55 * max(0.0, 0.18 - dist)
            for o in self.insts:
                if getattr(o, "ph", None) is None or o.ph.role != "lead":
                    continue
                ox, oy, ow, oh = o.box
                ix = max(0.0, min(x + lay.w, ox + ow) - max(x, ox))
                iy = max(0.0, min(y + lay.h, oy + oh + 0.02 * H) - max(y, oy - 0.02 * H))
                cost += 6.0 * (ix * iy) / max(lay.w * lay.h, 1.0)
            cost += float(rng.next()) * 0.06
            scored.append((cost, m, mx, x, y))
        # a spot that actually misses the bright surface, when one exists.
        # Otherwise take the least bright: overlap and the wish to move must not
        # pull a phrase onto the bars when a dimmer spot is free.
        dark = [s for s in scored if s[1] < 0.22 and s[2] < 0.38]
        pool = dark if dark else scored
        pool.sort(key=lambda s: (round(s[2], 2), round(s[1], 2), s[0]))
        return pool[0][3], pool[0][4]

    def _quantise_to_grid(self, lay, cw):
        """Snap a phrase's width to a whole number of lattice cells, and scale the line with it,
        so the words sit between grid lines. A scale that would wreck the size is left alone."""
        if lay.w < 1.0 or cw < 1.0:
            return
        cells = max(1, min(6, int(round(lay.w / cw))))
        scale = (cells * cw) / lay.w
        if not (0.8 <= scale <= 1.25):
            return
        for w in lay.words:
            w.x *= scale
            w.y *= scale
            w.size *= scale
            w.width *= scale
        lay.w *= scale
        lay.h *= scale

    def _place_grid(self, ph, lay, look, rng, clamp_box):
        """Left-aligned origins on a 12 by 8 lattice, among the quieter half of the cells."""
        W, H = self.W, self.H
        cw, ch = W / 12.0, H / 8.0
        self._quantise_to_grid(lay, cw)
        cx, cy = look["region"][0], look["region"][1]
        cands = []
        for gx in range(12):
            for gy in range(8):
                x, y = clamp_box(gx * cw, gy * ch)
                # clamp can slide a box off the lattice; put the origin back on a line
                x = round(x / cw) * cw
                y = round(y / ch) * ch
                x, y = clamp_box(x, y)
                busy, mean = 0.0, 0.5
                if self.grid is not None:
                    busy, mean, _mx = self._box_stats(x, y, lay.w, lay.h)
                du = (x + lay.w * 0.5) / W - cx
                dv = (y + lay.h * 0.5) / H - cy
                cost = 2.4 * busy + 0.35 * (du * du + dv * dv) + rng.next() * 0.05
                for o in self.insts:
                    if o.ph.role != "lead":
                        continue
                    ox, oy, ow, oh = o.box
                    ix = max(0.0, min(x + lay.w, ox + ow) - max(x, ox))
                    iy = max(0.0, min(y + lay.h, oy + oh) - max(y, oy))
                    cost += 6.0 * (ix * iy) / max(lay.w * lay.h, 1.0)
                cands.append((cost, busy, x, y))
        if not cands:
            return clamp_box(cw, ch)
        # The quiet half of the whole frame is the sky. A look that names a floor cell
        # has to land there, or the label never sits in the grid it is about.
        rx = float(look["region"][2]) if len(look["region"]) > 2 else 0.25
        ry = float(look["region"][3]) if len(look["region"]) > 3 else 0.16
        near = [c for c in cands
                if abs((c[2] + lay.w * 0.5) / W - cx) <= max(rx, 0.20)
                and abs((c[3] + lay.h * 0.5) / H - cy) <= max(ry, 0.07)]
        if not near:
            # the region sits between lattice rows (or against the frame edge): take the cells
            # nearest to it, never the whole frame, or a floor label lands in the sky
            def _off(c):
                return (abs((c[3] + lay.h * 0.5) / H - cy) + 0.5 * max(0.0, abs((c[2] + lay.w * 0.5) / W - cx) - max(rx, 0.20)))
            best = min(_off(c) for c in cands)
            near = [c for c in cands if _off(c) <= best + 0.05]
        cands = near
        if self.grid is not None:
            busies = sorted(c[1] for c in cands)
            med = busies[len(busies) // 2]
            kept = [c for c in cands if c[1] <= med + 1e-9]
            if kept:
                cands = kept
        cands.sort(key=lambda c: c[0])
        return cands[0][2], cands[0][3]

    def _colors(self, ph, look, rng):
        pal = self.pal
        col = {"word": pal[3], "payoff": pal[3], "payoff2": pal[2], "gradient": False,
               "tint": 0.0, "tint_word": 0.0}
        if look.get("gradient"):
            pairs = look.get("phrase_palettes")
            if pairs and not self.user_palette:
                a, b = pairs[int(rng.next() * len(pairs)) % len(pairs)]
                col.update(payoff=_rgb(a), payoff2=_rgb(b), word=_rgb(a))
            else:
                col.update(payoff=pal[3], payoff2=pal[2])
            col.update(gradient=True, tint=1.0)
        elif look["id"] == "rapids":
            col.update(payoff=pal[3], payoff2=pal[2], tint=0.85, word=pal[3])
        return col

    def _clear_evaporate(self, older, newer, song_t):
        """Start the line in this slot leaving, and hold the new line until it has gone.

        The old line has to be faded and risen out of the slot before the new line's
        first word. Crushing the release into a quarter-second used to dissolve it
        where it stood, beside the new line.
        """
        clear = evaporate_clear(self.dials["liquid"])
        if older.state == "releasing":
            ready = song_t + max(0.0, clear - float(older.rel_t))
        else:
            earliest = max(older.ph.t1 - 0.25, float(older.t_start) + 0.45)
            scheduled = min(float(older.t_release), earliest)
            if scheduled < song_t:
                scheduled = song_t
            older.t_release = scheduled
            older.handoff = True
            ready = scheduled + clear
        if newer.t_start + 1e-3 < ready:
            # Lyrics must stay on the voice: the old line is sent off early (above), and the
            # new one may wait at most EVAP_MAX_WAIT for it. Whatever ink is still in the
            # slot is cleared within OVERLAP_CLEAR of the new line's first word.
            wait = min(ready - float(newer.t_start), EVAP_MAX_WAIT)
            newer.start = newer.start + wait
            newer.t_start = float(newer.start.min())

    def _isolate_overlapping(self):
        """Letters of two phrases whose boxes meet must not smooth-union.

        High k makes the field's union a hard edge, so the two shapes stay separate
        for the short moment both still have ink."""
        alive = [i for i in self.insts if i.state != "dead"]
        for inst in alive:
            inst.isolate = False
        pad = 0.03 * self.H
        for i, a in enumerate(alive):
            ax, ay, aw, ah = a.box
            for b in alive[i + 1:]:
                bx, by, bw, bh = b.box
                hit = (ax < bx + bw + pad and bx < ax + aw + pad
                       and ay < by + bh + pad and by < ay + ah + pad)
                if hit:
                    a.isolate = b.isolate = True

    def _activate(self, ph, t):
        look = self.look
        rng = Rng(ph.seed)
        try:
            lay = layout_phrase(ph, look, self.dials, self.book, self.W, self.H)
        except Exception:
            self.done.add(ph.idx)
            return
        if not lay.words or not any(w.glyphs for w in lay.words):
            self.done.add(ph.idx)
            return
        x, y = self._place(ph, lay, look, rng)
        beat = self.plan.beat_at(ph.t0)
        mp = motion_params(look, self.dials, beat)
        linger = min(look["linger"] * lerp(0.75, 1.25, self.dials["liquid"]), 3.0 * beat * 4)
        margin = {"drift": 0.3, "collapse": 0.1, "smear": 0.04, "evaporate": 0.5, "melt": 0.25}.get(look["release"], 0.2)
        if look["release"] == "evaporate":
            # the next line's first word lands a little before next_t0; be gone before that
            margin = evaporate_clear(self.dials["liquid"]) + 0.35
        t_rel = min(ph.t1 + linger, ph.next_t0 - mp["ent"] - margin)
        t_rel = max(t_rel, ph.words[-1].t + 0.12, ph.t1 - 0.05 if ph.unit == "word" else ph.t1 - 0.3)
        style = look["style"]
        if ph.role == "bg":
            # backing vocals: rim-only echo when large enough to read as an outline, else quiet ink
            style = "outline" if min(w.size for w in lay.words) >= 0.085 * self.H else "ink"
        elif style == "portal":
            # lyrics: the words are windows and the blob shrinks behind them. Icon or none keeps
            # the blob and does not draw words (the overlay gate), so the remap is unused there.
            style = "window" if (self.lyrics_enabled and look.get("lyrics")) else "ink"
        elif style == "none":
            style = "ink"
        caret_from = None
        if self.idle["g"].x > 0.3:
            caret_from = tuple(self.idle["p"].x)
        elif self.prev_caret is not None and ph.role == "lead" and (ph.t0 - self.prev_caret[2]) < 2.0 * beat:
            caret_from = self.prev_caret[:2]
        rot = 0.0
        if ph.role == "bg" and look["id"] == "marquee":
            rot = -0.04 if rng.next() < 0.5 else 0.04
        inst = PhraseInst(ph, lay, (x, y), look, self.dials, beat, t_rel, style,
                          self._colors(ph, look, rng), caret_from=caret_from, rot=rot,
                          win_all=self.dials["mask"] >= 0.75)
        inst.drift_dir = np.array(self._drift_dir(ph))
        inst.frame = (float(self.W), float(self.H))
        if ph.role == "lead":
            # Never two readable phrases in one place: whatever this phrase would land on lets go
            # as it starts to arrive (replace in place; the old one pours into the new one).
            # A box that still overlaps is gone — no ink — within OVERLAP_CLEAR of the new
            # phrase's first word. The new phrase is not held longer than EVAP_MAX_WAIT.
            pad = 0.03 * self.H
            for o in self.insts:
                if o.state == "dead":
                    continue
                ox, oy, ow, oh = o.box
                hit = (x < ox + ow + pad and ox < x + lay.w + pad
                       and y < oy + oh + pad and oy < y + lay.h + pad)
                shares = hit or ph.card or (
                    look.get("anchor") in ("fixed", "section") and not look.get("ping_pong"))
                fp = getattr(self, "_flood_plan", None)
                held = bool(fp and look.get("flood") and o.ph.hook and o.ph.role == "lead"
                            and t < fp.get("t_off", -1))
                if (look.get("release") == "evaporate" and o.ph.role == "lead"
                        and o.state in ("live", "releasing") and shares):
                    # the old line rises and fades out of the slot before this one forms
                    self._clear_evaporate(o, inst, t)
                    if hit and not held:
                        o.arm_overlap_clear(float(inst.t_start) + OVERLAP_CLEAR)
                    continue
                if hit and not held:
                    o.arm_overlap_clear(float(inst.t_start) + OVERLAP_CLEAR)
                if o.state != "live":
                    continue
                if o.ph.role != "lead":
                    # an aside that has been sung and is only lingering gives way too
                    if hit and inst.t_start >= o.ph.t1 - 0.05:
                        o.t_release = min(o.t_release, inst.t_start)
                        o.quick = True
                    continue
                if shares:
                    # a chorus flood keeps the giant capitals up; the next line does not
                    # shrink them into a corner leftover while the picture is full-bleed
                    if not held and inst.t_start < o.t_release + o.rel_len():
                        radial = o.look.get("drift") == "radial" and o.look.get("release") == "smear"
                        if radial and hit:
                            # leave early enough to be flying before the next phrase takes the slot
                            fly_from = max(float(o.ph.t1) - 0.02, float(inst.t_start) - 0.70)
                            o.t_release = min(float(o.t_release), fly_from)
                            o.quick = False
                        else:
                            o.t_release = min(o.t_release, inst.t_start)
                            o.quick = True
        self.insts.append(inst)
        self.done.add(ph.idx)
        if ph.role == "lead":
            self.prev_anchor = (x + lay.w * 0.5, y + lay.h * 0.5)
        # Window flood: a chorus that starts with a repeated hook line
        if look.get("flood") and ph.hook and ph.role == "lead":
            sec = self.plan.section_at(ph.t0)
            skey = sec["t"] if sec else None
            if skey is not None and skey not in self.flood_sections and ph.t0 - sec["t"] < 4 * beat * 2:
                self.flood_sections.add(skey)
                hero = max(range(len(lay.words)), key=lambda i: lay.words[i].pw.emph)
                c = inst.c0[hero] + inst.origin
                self._flood_plan = {"t_on": lay.words[hero].pw.t - 0.05, "c": c,
                                    # held for the hook, but never for bars on end: a long line of
                                    # line-timed lyrics used to keep the whole picture replaced
                                    "t_off": min(max(ph.t1, lay.words[hero].pw.t + 4 * beat * (1.0 + 0.5 * min(ph.section_rep, 3))),
                                                 lay.words[hero].pw.t + min(max(8 * beat, 1.2), 1.6)),
                                    "bar": 4 * beat}
                # the flood is the giant letters, not a full-bleed that outlives them
                inst.t_release = max(inst.t_release, self._flood_plan["t_off"])

    def _drift_dir(self, ph):
        r = Rng(seed_of(self.plan.track_id, "drift"))
        a = r.range(-0.5, 0.5)
        return (math.cos(a), math.sin(a) + 0.15)

    # ------------------------------------------------------------------ frame: CPU + field
    def prepare(self, song_t, dt, features=None):
        t_wall0 = time.perf_counter()
        f = features or {}
        ctx = self.ctx
        ctx.disable(ctx.DEPTH_TEST | ctx.CULL_FACE | ctx.BLEND)   # the host (projectM) may leave these on
        ctx.scissor = None
        dt = float(min(max(dt, 0.0), 0.25))
        song_t = float(song_t)
        self.wall += dt
        self.book.pump()
        sec = self.plan.section_at(song_t)
        if self.auto:
            self._auto_tick(song_t)
        self.dials = dict(self.director.update(dt, sec.get("type") if sec else None))
        self.comp.set_idle(not f.get("playing", True))
        self.bass.update(dt, g=float(f.get("bass", 0.0)))
        self.energy.update(dt, g=float(f.get("energy", 0.3)))
        self.level = float(f.get("level", 0.5))     # loudness within the song, 0..1 (audio.SongLevel)
        a = 1.0 - math.pow(0.5, dt / 0.6)
        if self.last_t is None or self.pal_cur.shape != self.pal.shape:
            self.pal_cur = self.pal.copy()
            self.strength_cur = float(self.palette_strength)
            self.hue_keep_cur = float(self.palette_hue_keep)
            self.brightness_cur = float(self.brightness)
        else:
            # look colours keep the old half-second-ish ease; a user palette eases over ~0.5 s
            ae = a if self.user_palette is None else (1.0 - math.pow(0.5, dt / 0.5))
            self.pal_cur += (self.pal - self.pal_cur) * ae
            ab = 1.0 - math.pow(0.5, dt / 0.5)
            self.strength_cur += (float(self.palette_strength) - self.strength_cur) * ab
            self.hue_keep_cur += (float(self.palette_hue_keep) - self.hue_keep_cur) * ab
            self.brightness_cur += (float(self.brightness) - self.brightness_cur) * ab
        for k, v in self.look["grade"].items():
            self.grade_cur[k] = self.grade_cur.get(k, v) + (v - self.grade_cur.get(k, v)) * a
        for k in list(self.grade_cur):
            if k not in self.look["grade"]:
                tgt = 1.0
                self.grade_cur[k] += (tgt - self.grade_cur[k]) * a

        # --- time jumps (seek, track change, loop): release softly and re-plan
        jumped = self.last_t is not None and (song_t < self.last_t - 0.25 or song_t > self.last_t + dt + 0.75)
        # --- pause: the words let go at once (they would otherwise sit there, because the song
        # clock that times their exit has stopped) and the phrase being sung re-forms on resume
        playing = bool(f.get("playing", True))
        if not playing and not self.paused and self.last_t is not None:
            self.paused = True
            self._soft_release_all()
        resumed = playing and self.paused
        if playing:
            self.paused = False
        if jumped or resumed:
            self._soft_release_all()
            self.done.clear()
            self.flood_until = -1.0
            self._flood_plan = None
            self.prev_caret = None
            # join only the phrase being sung now, not everything whose tail is still open
            latest = {}
            for ph in self.plan.phrases:
                if ph.t0 > song_t:
                    break
                if ph.role in latest:
                    self.done.add(latest[ph.role])
                latest[ph.role] = ph.idx
        self.last_t = song_t
        self._auto_overlay(playing, bool(f.get("here", True)))

        lyr = self.look["lyrics"] and self.lyrics_enabled and bool(self.plan.phrases) and not self.paused
        if lyr:
            ent = motion_params(self.look, self.dials, self.plan.beat)["ent"]
            lead_in = max(ent, 0.35) + 0.1
            i = bisect_left(self.plan.starts, song_t - 30.0)
            while i < len(self.plan.phrases):
                ph = self.plan.phrases[i]
                if ph.t0 - lead_in > song_t:
                    break
                if ph.idx not in self.done:
                    end = min(ph.t1 + 0.4, ph.next_t0 - 0.05)
                    if song_t < end:
                        # glyphs still being rasterised off-thread: wait a frame while there is time
                        # (also after the onset: joining a phrase late, e.g. right after a look
                        # change, must not stall the frame on synchronous rasterising; the phrase
                        # appears a few frames later instead. Bounded in case the worker died.)
                        need = self._ph_glyphs.get(ph.idx)
                        if need and self.book.missing(need):
                            first = self._defer.setdefault((self._plan_key, ph.idx), self.wall)
                            if song_t < ph.t0 - ent - 0.03 or self.wall - first < 1.0:
                                i += 1
                                continue
                        fp = getattr(self, "_flood_plan", None)
                        if self.look.get("flood") and ph.role == "bg":
                            # an aside in the corner is the small leftover the flood used to leave
                            self.done.add(ph.idx)
                            i += 1
                            continue
                        if (fp and self.look.get("flood") and ph.role == "lead"
                                and song_t < fp["t_off"] and ph.t0 > fp["t_on"] + 0.15):
                            i += 1
                            continue
                        self._activate(ph, song_t)
                    else:
                        self.done.add(ph.idx)
                i += 1
        # --- update instances
        bass = self.bass.x
        for inst in self.insts:
            inst.update(song_t, dt, self.lum_at, bass, f)
            if inst.events:
                amp = float(self.look.get("ripple", 0.0))
                for wi, em in inst.events:
                    if amp > 0.0 and self.wall - self._rip_last > 0.22:
                        c = inst.c0[wi] + inst.origin
                        self._rip_last = self.wall
                        self.ripples.append({"c": (float(c[0]), float(c[1])), "t": self.wall,
                                             "amp": amp * (0.55 + 0.6 * em) * (0.7 + 0.5 * self.dials["punch"])})
                inst.events = []
            if inst.state == "live" and inst.ph.role == "lead" and inst.started.any():
                self.prev_caret = (float(inst.caret.x[0]), float(inst.caret.x[1]), inst.ph.t1)
        self.ripples = [r for r in self.ripples if self.wall - r["t"] < 2.2][-MAX_RIPPLES:]
        self.insts = [i for i in self.insts if i.state != "dead"]
        if len(self.insts) > 12:
            for inst in self.insts[:-12]:
                inst.begin_release("soft")
        self._isolate_overlapping()

        # --- bouncing icons (instead of lyrics)
        icons_on = self.mode == "icons"
        # auto's icon comes and goes slowly, a cross-fade with the words; picking it is quicker
        w_icon = spring.omega_for(AUTO_ICON_FADE, 1.0) if self.overlay == "auto" else 9.0
        vis = self.icon_vis.update(dt, g=1.0 if icons_on else 0.0, w=w_icon)
        icon_rows = None
        if icons_on or vis > 0.02:
            room = self._room_palette()
            if self._aim and self._aim[0] == "test":
                if song_t >= self._aim[1]:
                    self.icons.corner_test()
                    self._aim = None
            elif self._aim and song_t >= self._aim[1] - 1.6:
                self.icons.update(0.0, f, None, self.dials["presence"], self._icon_palette(), self.lum_at, room)
                self.icons.aim(self._aim[0], lead=max(self._aim[1] - song_t, 0.1))
                self._aim = None
            self.icons.update(dt, f, self.plan.beat if f.get("has_beats") else None,
                              self.dials["presence"], self._icon_palette(), self.lum_at, room,
                              chroma_at=self.chroma_at, contrast=self.user_palette is not None)
            band = self.look.get("icon_clear_y")
            if band and self.icons.bodies:
                y0, y1 = float(band[0]) * self.H, float(band[1]) * self.H
                for b in self.icons.bodies:
                    if y0 < b.p[1] < y1:
                        if b.p[1] - y0 <= y1 - b.p[1]:
                            b.p[1] = y0
                            b.d[1] = -abs(float(b.d[1]))
                        else:
                            b.p[1] = y1
                            b.d[1] = abs(float(b.d[1]))
            if self._icon_log is not None and self.icons.bodies:
                b = self.icons.bodies[0]
                col = b.col if b.col is not None else (0, 0, 0)
                self._icon_log.write("%.3f %.1f %.1f %.3f %.3f %.3f %s\n" % (
                    song_t, b.p[0], b.p[1], col[0], col[1], col[2], ",".join(self.icons.events) or "-"))
            if "corner" in self.icons.events and self.icons.corner_effect == "flood":
                bar = 4 * self.plan.beat
                self._icon_flood_off = self.wall + min(max(2 * bar, 2.5), 5.0)
                self.flood_c = self.icons.flood_c.copy()
        if self.book.generation != self._atlas_gen:
            self._atlas_refresh()
        if icons_on or vis > 0.02:
            icon_rows = self.icons.instances(self.look, self.dials, INST_FLOATS)
            icon_rows[:, 10] -= 0.44 * (1.0 - min(max(vis, 0.0), 1.0)) ** 2

        word_rows = [inst.instances(song_t, self.wall) for inst in self.insts]
        parts = list(word_rows)
        self._update_flood(song_t, dt)
        idle = self._idle(song_t, dt, lyr)
        if idle is not None:
            parts.append(idle)
        if icon_rows is not None:
            parts.append(icon_rows)
        if self.look["style"] == "portal" and not icons_on:
            parts.append(self._portal(song_t, dt, f))
        else:
            self.portal_rings = None
            self.portal_ring_n = 0
            self.portal_clear = (0.0, 0.0, 0.0, 0.0)
            if self.blobs:
                self.blobs = []
        # stroke glyphs, without droplets: resolved again at output resolution
        fine_rows = []
        for inst_obj, rows in zip(self.insts, word_rows):
            if inst_obj.style != "stroke" or len(rows) == 0:
                continue
            glyph = rows[rows[:, 22] < 0.5]
            if len(glyph):
                fine_rows.append(glyph)
        fine = np.concatenate(fine_rows) if fine_rows else None
        parts = [p for p in parts if len(p)]
        inst = np.concatenate(parts) if parts else np.zeros((0, INST_FLOATS), np.float32)
        L = self.dials["liquid"]
        stroke_look = self.look["style"] == "stroke"
        self.field.render(inst, self.wall,
                          wobble=0.0 if stroke_look else 0.018 * L,
                          boil=0.0 if stroke_look else 0.012 * L,
                          fine=fine)
        # --- ghost + burn
        look = self.look
        bleed = self.dials["bleed"]
        emitting = any(i.emit > 0.01 for i in self.insts)
        ghost_amt = look.get("ghost", 0.5)
        if icon_rows is not None:
            # the icon always leaves a wake, also in looks whose letters do not (Drift has none)
            emitting = True
            bleed = max(bleed, 0.35)
            ghost_amt = max(ghost_amt, 0.5)
        gp = {
            "decay": lerp(0.4, 1.3, bleed) * (0.6 if look["release"] == "smear" else 1.0),
            "curl": lerp(0.012, 0.05, bleed) * (1.0 + 2.5 * bass * look.get("kick", 0)) * (2.2 if look["release"] == "smear" else 1.0) * float(look.get("ghost_curl", 1.0)),
            "zoom": 0.012 + 0.03 * bass * look.get("kick", 0.0),
            "rot": 0.01 * math.sin(self.wall * 0.1),
            "gain": ghost_amt * (0.35 + 0.65 * bleed),
            "hold": float(look.get("wake", 0.0)),
            # an icon is on screen all the time, where a word is there for a second or two: at a
            # word's strength its burn-in piles up and floods a feedback-heavy visual with its colour
            "burn": 0.5 * bleed * look.get("burn", 1.0) * (ICON_BURN if icon_rows is not None else 1.0),
            "melt": float(look.get("burn_melt", 0.0)),
            # a radial look's afterimage leaves outward (the zoom term), not along one shared vector
            "drift": (0.0, 0.0) if look.get("drift") == "radial" else (
                tuple(float(look.get("ghost_drift", 0.085)) * bleed * np.array(self._drift_dir(None))) if look["release"] in ("drift",) else
                ((0.0, -0.05 - 0.04 * bleed) if look["release"] == "evaporate" else (0.0, 0.0))),
        }
        if look.get("drift") == "radial":
            gp["zoom"] = gp["zoom"] + 0.045
        self.field.step_ghost(self.wall, dt, gp)
        self._burn = self.field.has_field and bleed > 0.05 and (emitting or any(i.state == "live" for i in self.insts))
        self._icons_drawn = icon_rows is not None
        self._ms = (time.perf_counter() - t_wall0) * 1000.0
        return self.field.burn if (self._burn and not os.environ.get("STAGE_NO_BURN")) else None

    def _icon_palette(self):
        from .icons import icon_palette
        key = (self.look["id"], id(self.user_palette), self.plan.track_id)
        if getattr(self, "_icon_pal_key", None) != key:
            self._icon_pal_key = key
            room = self._room_palette() if self.user_palette else None
            # user colours are used as they are: the hit picks among them, it does not spin a new hue
            own = self.look.get("icon_colors")
            if room:
                self._icon_pal = list(room)
            elif own:
                # a look with its own icon colours (Christmas: red, green, gold), in a fixed order
                # that starts at a seeded place, like icon_palette()
                cols = [np.array([int(c[i:i + 2], 16) / 255.0 for i in (1, 3, 5)]) for c in own]
                k = int(seed_of(self.plan.track_id, "icons")) % len(cols)
                self._icon_pal = cols[k:] + cols[:k]
            else:
                self._icon_pal = icon_palette(self.pal, seed_of(self.plan.track_id, "icons"))
        return self._icon_pal

    def _room_palette(self):
        """The colours of the palette message as icon colours (colour mode "room"), else None."""
        if getattr(self, "_room_key", 0) != id(self.user_palette):
            self._room_key = id(self.user_palette)
            self._room_pal = room_palette(self.user_palette)
        return self._room_pal

    def _icon_texture(self):
        """The current icon's fine distance field as a texture (made when the icon changes)."""
        ic = self.icon_lib.get(self.icons.icon_id)
        if self._ictex_id != ic.id:
            self._ictex_id = ic.id
            hi = ic.hi()
            if hi is None:
                self._ictex_ok = False
            else:
                if self._ictex is None:
                    self._ictex = self.ctx.texture((HI_SIDE, HI_SIDE), 1, dtype="f2")
                    self._ictex.repeat_x = self._ictex.repeat_y = False
                self._ictex.write(np.ascontiguousarray(hi, dtype="f2").tobytes())
                self._ictex.build_mipmaps()
                self._ictex.filter = (self.ctx.LINEAR_MIPMAP_LINEAR, self.ctx.LINEAR)
                self._ictex_ok = True
        return self._ictex if self._ictex_ok else None

    def _atlas_refresh(self):
        """The glyph atlas was wiped (it filled up): everything on screen looks its rectangles up
        again. Looking them up can itself wipe, so repeat until a pass leaves the atlas alone."""
        for _ in range(3):
            gen = self.book.generation
            for inst in self.insts:
                inst.refresh_atlas(self.book)
            if self.mode == "icons" or self.icon_vis.x > 0.02:
                self.icon_lib.get(self.icons.icon_id)
            if self.book.generation == gen:
                break
        self._atlas_gen = self.book.generation

    def _update_flood(self, t, dt):
        fp = getattr(self, "_flood_plan", None)
        diag = math.hypot(self.W, self.H)
        if self.mode == "icons":
            # corner hit: visual B floods the screen from that corner, holds, and drains
            on = self.wall < self._icon_flood_off
            self.flood.update(dt, g=1.0 if on else 0.0, w=spring.omega_for(1.3 if on else 1.8, 0.9), z=0.9)
            self._flood_r = max(0.0, self.flood.x) ** 1.7 * diag * 1.1
            return
        if fp and self.look.get("flood"):
            if fp["t_on"] <= t < fp["t_off"]:
                self.flood_c = np.array(fp["c"], dtype=np.float64)
                self.flood.update(dt, g=1.0, w=spring.omega_for(fp["bar"] * 0.9, 0.85), z=0.85)
            else:
                self.flood.update(dt, g=0.0, w=spring.omega_for(fp["bar"] * 0.8, 1.0), z=1.0)
                if t >= fp["t_off"] + 3 * fp["bar"] or t < fp["t_on"] - 8.0:
                    self._flood_plan = None
        elif self.look["style"] != "portal":
            self.flood.update(dt, g=0.0, w=4.0, z=1.0)
        self._flood_r = max(0.0, self.flood.x) ** 1.7 * diag * 1.1

    def _idle(self, t, dt, lyr):
        """Idle: during long vocal gaps a small droplet drifts, then re-forms where the next phrase starts."""
        g, p = self.idle["g"], self.idle["p"]
        # Pressure Drop's lyric frames are the giant capitals. A droplet in a gap reads as
        # the type, and it is the opposite of that.
        if self.look.get("flood") and float(self.look.get("base_size") or 0) >= 0.2:
            g.update(dt, g=0.0, w=9.0)
            return None
        active = False
        if lyr and not any(i.state == "live" for i in self.insts):
            i = bisect_left(self.plan.starts, t)
            nxt = self.plan.phrases[i] if i < len(self.plan.phrases) else None
            prev_end = max((ph.t1 for ph in self.plan.phrases[max(0, i - 3):i]), default=-1e9)
            bar = 4 * self.plan.beat
            if nxt is not None and nxt.t0 - t > 0.4 and (nxt.t0 - prev_end) > 2 * bar \
                    and t - prev_end > 0.6 * bar and nxt.t0 - t < 16 * bar:
                active = True
                cx, cy, rx, ry = self.look["region"]
                wob = np.array([math.sin(self.wall * 0.31) * 0.12 * self.W, math.cos(self.wall * 0.23) * 0.07 * self.H])
                tgt = np.array([cx * self.W, cy * self.H]) + wob
                p.update(dt, g=tgt, w=1.4 if nxt.t0 - t > bar else 3.0)
        g.update(dt, g=1.0 if active else 0.0, w=3.0 if active else 9.0)
        if not active:
            p.update(dt)
        if g.x < 0.02:
            return None
        look = self.look
        r = self.H * look["base_size"] * 0.42 * (1.0 + 0.12 * math.sin(self.wall * 1.3)) * min(1.0, 0.5 + 0.5 * g.x)
        r = min(r, self.H * 0.026)
        row = np.zeros((2, INST_FLOATS), np.float32)
        pol = 1.0
        lum = self.lum_at(p.x[0], p.x[1], 4 * r, 4 * r)
        if lum is not None and lum > 0.66:
            pol = 0.0
        for j, (ox, oy, rs) in enumerate(((0.0, 0.0, 1.0), (math.cos(self.wall * 0.9) * 1.5, math.sin(self.wall * 1.1) * 1.2, 0.5))):
            rr = r * rs
            half = rr * (1.0 + 2.0 / 3.0)
            px, py = p.x[0] + ox * r, p.x[1] + oy * r
            row[j, 0:6] = (px - half, py - half, 2 * half, 0, 0, 2 * half)
            row[j, 10] = -0.44 * (1.0 - min(g.x, 1.0))
            row[j, 11] = 5.0
            row[j, 12] = 2 * rr
            row[j, 16] = 0.0            # a clear drop: it bends the picture and has no fill
            row[j, 15] = 1.0 if look["style"] == "window" else 0.0
            row[j, 17] = 0.25
            row[j, 18:21] = self.pal[3]
            row[j, 21] = pol
            row[j, 22] = 1.0
            row[j, 31] = 0.0 if look["style"] == "window" else 1.0
        return row

    def _set_portal_rings(self, rings, clear):
        buf = np.zeros((4, 4), np.float32)
        n = 0
        for cx, cy, inner, outer in rings:
            if n >= 4 or outer < 4.0:
                continue
            buf[n] = (cx, cy, inner, outer)
            n += 1
        self.portal_rings = buf
        self.portal_ring_n = n
        x0, y0, x1, y1 = clear
        self.portal_clear = (float(x0), float(y0), float(max(x1 - x0, 0.0)), float(max(y1 - y0, 0.0)))

    def _portal_around(self, boxes, bass, pulse, en):
        """A ring whose hole contains every phrase box, or a disc beside a line too wide to ring.

        Returns (rings, clear) where each ring is (cx, cy, inner_r, outer_r) and inner_r 0 is a
        filled disc. ``clear`` is (x0, y0, x1, y1), padded, and no returned shape enters it.
        """
        W, H = float(self.W), float(self.H)
        if not boxes:
            boxes = [(W * 0.3, H * 0.4, W * 0.4, H * 0.2)]
        x0 = min(b[0] for b in boxes) - 0.035 * H
        y0 = min(b[1] for b in boxes) - 0.04 * H
        x1 = max(b[0] + b[2] for b in boxes) + 0.035 * H
        y1 = max(b[1] + b[3] for b in boxes) + 0.04 * H
        x0, y0 = max(x0, 0.0), max(y0, 0.0)
        x1, y1 = min(x1, W), min(y1, H)
        clear = (x0, y0, x1, y1)
        cx, cy = (x0 + x1) * 0.5, (y0 + y1) * 0.5
        hw, hh = (x1 - x0) * 0.5, (y1 - y0) * 0.5
        need = math.hypot(hw, hh) + 8.0
        band = H * (0.05 + 0.035 * en) * (1.0 + 0.7 * bass) * (1.0 + 0.4 * pulse)
        band = min(max(band, 0.04 * H), 0.14 * H)
        if need + band < 0.52 * H and need < 0.46 * W:
            rings = [(cx, cy, need, need + band)]
            w = self.wall
            for j, ang0 in enumerate((0.9, 2.4, 4.2)):
                a = ang0 + w * (0.22 if j % 2 == 0 else -0.18)
                orbit = need + band + 0.03 * H
                rr = 0.045 * H * (1.0 + 0.25 * math.sin(w * 0.6 + j))
                bx = cx + math.cos(a) * orbit
                by = cy + math.sin(a) * orbit * 0.72
                bx, by, rr = _shove_disc(bx, by, rr, clear, W, H)
                if rr >= 6.0:
                    rings.append((bx, by, 0.0, rr))
            return rings, clear
        above = y0
        below = H - y1
        if above >= below:
            cy2 = max(band * 0.55 + 8.0, y0 - band * 0.65 - 14.0)
        else:
            cy2 = min(H - band * 0.55 - 8.0, y1 + band * 0.65 + 14.0)
        cx2 = min(max(cx + math.sin(self.wall * 0.2) * 36.0, band + 8.0), W - band - 8.0)
        rr = min(band * (1.2 + 0.4 * bass) * (1.0 + 0.25 * pulse), 0.20 * H)
        cx2, cy2, rr = _shove_disc(cx2, cy2, rr, clear, W, H)
        rings = [(cx2, cy2, 0.0, rr)] if rr >= 6.0 else []
        return rings, clear

    def _portal(self, t, dt, f):
        """The portal look: a beat-driven liquid cluster of blobs that is a window onto B."""
        P = self.portal
        W, H = self.W, self.H
        phase = float(f.get("beat_phase", 0.0))
        bass = self.bass.x
        en = self.energy.x
        has = bool(f.get("has_audio", True))
        onset = float(f.get("onset", 0.0))
        hit = 0.0
        if phase < P["last_phase"] - 0.5:
            P["beats"] += 1
            if has and f.get("has_beats", True):
                hit = 0.55 + 0.6 * float(f.get("bass", 0.0))
        if has and not f.get("has_beats", True) and onset > 0.55 and P["last_onset"] <= 0.55:
            hit = 0.4 + 0.6 * onset                   # no beat grid: the audio's own onsets drive it
        P["last_phase"], P["last_onset"] = phase, onset
        if hit > 0.0:
            # the kick: the blob thumps outward and its satellites are flung off, then pulled back
            P["R"].v += H * 0.95 * hit * (0.6 + 0.6 * en)
            P["S"].v += 4.5 * hit
        pulse = math.exp(-4.0 * phase) if has else 0.0
        # flood on section starts (or every 16 bars when there is no section data)
        sec = self.plan.section_at(t)
        bar = 4 * self.plan.beat
        if sec is not None:
            if sec.get("t") != P["sec"]:
                P["sec"] = sec.get("t")
                if sec.get("type") in ("chorus", "drop") and t - sec["t"] < bar:
                    P["flood_at"] = t
        elif P["beats"] % 64 == 32 and phase < 0.2 and t - P["flood_at"] > 8 * bar:
            P["flood_at"] = t
        flooding = 0.0 <= t - P["flood_at"] < 2 * bar
        self.flood_c = np.array([W * 0.5, H * 0.5])
        self.flood.update(dt, g=1.0 if flooding else 0.0,
                          w=spring.omega_for(bar * (0.9 if flooding else 1.2), 0.9), z=0.9)
        live = [i for i in self.insts if i.state == "live" and i.ph.role == "lead"] if (
            self.lyrics_enabled and self.look.get("lyrics")) else []
        if live:
            # the blob must not cover the words. It becomes a ring around them (or a disc
            # slid to a free side when the line is too wide for a hole), drawn in the
            # composite, not unioned into the letter field.
            P["R"].v *= 0.5
            P["R"].update(dt, g=H * 0.06)
            P["S"].update(dt, g=1.0)
            boxes = []
            for i in live:
                c = i.centers()
                any_on = False
                for k in range(i.n):
                    if not i.started[k]:
                        continue
                    any_on = True
                    hw = float(i.width[k]) * 0.5 + float(i.size[k]) * 0.45
                    hh = float(i.size[k]) * 0.95
                    boxes.append((float(c[k, 0]) - hw, float(c[k, 1]) - hh, 2 * hw, 2 * hh))
                if not any_on:
                    boxes.append(tuple(i.box))
            rings, clear = self._portal_around(boxes, bass, pulse, en)
            self._set_portal_rings(rings, clear)
            self.blobs = []
            return np.zeros((0, INST_FLOATS), np.float32)
        self.portal_rings = None
        self.portal_ring_n = 0
        self.portal_clear = (0.0, 0.0, 0.0, 0.0)
        R = P["R"].update(dt, g=H * (0.14 + 0.11 * en) * (1.0 + 0.35 * bass))
        R = min(max(R, H * 0.05), H * 0.42)
        spread = min(max(P["S"].update(dt, g=1.0), 0.55), 1.9)
        rows = np.zeros((7, INST_FLOATS), np.float32)
        w = self.wall
        k = 5.5
        cx = W * 0.5 + math.sin(w * 0.21) * W * 0.06
        cy = H * 0.5 + math.cos(w * 0.17) * H * 0.05
        blobs = [(cx, cy, R)]
        for j in range(6):
            a = w * (0.25 + 0.07 * j) * (1 if j % 2 else -1) + j * 1.047
            orbit = R * (0.95 + 0.4 * math.sin(w * 0.4 + j * 2.1)) * (1.0 + 0.3 * en) * spread
            rr = R * (0.32 + 0.16 * math.sin(w * 0.7 + j)) * (1.0 + 0.6 * float(f.get("mid", 0.0)) * ((j % 3) == 0)
                                                             + 0.5 * float(f.get("treb", 0.0)) * ((j % 3) == 1) + 0.3 * pulse)
            bx = min(max(cx + math.cos(a) * orbit * 1.25, W * 0.06), W * 0.94)
            by = min(max(cy + math.sin(a) * orbit * 0.9, H * 0.08), H * 0.92)
            blobs.append((bx, by, max(rr, 4.0)))
        for j, (bx, by, br) in enumerate(blobs):
            half = br * (1.0 + 2.0 / 3.0)
            rows[j, 0:6] = (bx - half, by - half, 2 * half, 0, 0, 2 * half)
            rows[j, 10] = 0.0
            rows[j, 11] = k
            rows[j, 12] = 2 * br
            rows[j, 13] = pulse * 0.5
            rows[j, 15] = 1.0
            rows[j, 16] = 0.0
            rows[j, 17] = 0.2 + 0.5 * pulse
            rows[j, 18:21] = self.pal[3]
            rows[j, 21] = 1.0
            rows[j, 22] = 1.0
        self.blobs = blobs
        return rows

    # ------------------------------------------------------------------ frame: composite
    def composite(self, target_fbo, tex_a, tex_b, song_t, dt, features=None):
        t0 = time.perf_counter()
        f = features or {}
        ctx = self.ctx
        ctx.disable(ctx.DEPTH_TEST | ctx.CULL_FACE | ctx.BLEND)   # projectM has drawn since prepare()
        ctx.scissor = None
        grid = self.field.analyse(tex_a)
        if grid is not None:
            if self.grid is None:
                self.grid = grid
                self.grid_motion = np.zeros(grid.shape[:2], np.float32)
            else:
                self.grid_motion = 0.8 * self.grid_motion + 0.2 * np.abs(grid[..., 0] - self.grid[..., 0])
                blended = 0.6 * self.grid + 0.4 * grid
                if grid.shape[-1] >= 4 and self.grid.shape == grid.shape:
                    blended[..., 3] = grid[..., 3]          # hue does not blend; keep this frame's
                self.grid = blended
        look = self.look
        d = self.dials
        pal = self.pal_cur
        gr = self.grade_cur
        amount = gr.get("amount", 0.2)
        style = look["style"]
        bass = self.bass.x
        if self.user_palette:
            # light ink on a dark picture, dark ink on a light one, both taken from the ramp
            # so lyrics stay readable and sit in the user's colours. The rim uses a saturated stop.
            hi = pal[-1]
            ink_light = np.clip(0.78 + 0.22 * hi, 0, 1)
            if _luma(ink_light) < 0.72:
                ink_light = np.clip(ink_light + (0.72 - _luma(ink_light)), 0, 1)
            ink_dark = np.clip(pal[0] * 0.55 + 0.012, 0, 1)
            if _luma(ink_dark) > 0.22:
                ink_dark = ink_dark * (0.16 / max(_luma(ink_dark), 1e-4))
            span = range(1, max(2, len(pal) - 1))
            accent = pal[max(span, key=lambda i: float(np.max(pal[i]) - np.min(pal[i])))]
        else:
            ink_light = np.clip(0.80 + 0.20 * pal[4], 0, 1) * 0.985
            it = float(look.get("ink_tint", 0.0))
            if it > 0.0:        # quiet looks: the ink takes a little of the palette's light colour
                warm = pal[3] / max(_luma(pal[3]), 0.05) * 0.86
                ink_light = np.clip(ink_light * (1.0 - it) + np.clip(warm, 0, 1) * it, 0, 1)
            ink_dark = pal[0] * 0.55 + 0.012
            accent = pal[3]
        icons_on = self.mode == "icons" or self.icon_vis.x > 0.02
        deflect = look["deflect"] * lerp(0.6, 1.25, d["bleed"])
        if icons_on:
            # the distortion dial: from a gentle bend in the flow to a lens (see the shader)
            dist = self.icons.distort
            deflect = max(look["deflect"], 0.55) * lerp(0.6, 1.25, max(d["bleed"], 0.35)) * (0.6 + 1.7 * dist)
        ghost_c = max(look.get("ghost", 0.5), 0.5) if icons_on else look.get("ghost", 0.5)
        bleed_c = max(d["bleed"], 0.35) if icons_on else d["bleed"]
        scal = {
            "u_time": self.wall,
            "u_deflect": deflect,
            "u_kick": look.get("kick", 0.0) * d["punch"] * bass * 1.4,
            "u_detail": 0.0 if style == "stroke" else min(0.5, look.get("detail", 0.3)),
            "u_through": look.get("through", 0.0) if style != "glass" else 0.0,
            "u_rim": look.get("rim", 0.035),
            "u_caustic": 1.0 if style in ("glass", "window", "portal") else 0.0,
            "u_double": 1.0 if look.get("gradient") else 0.0,
            "u_ghost_gain": 0.55 * ghost_c * (0.3 + 0.7 * bleed_c) * look.get("ghost_glow", 1.0)
                         * (0.15 if style == "stroke" else 1.0),
            "u_ghost_refr": ghost_c * bleed_c,
            "u_wflow": d["liquid"],
            "u_gloss": float(look.get("gloss", 0.0)),
            "u_settle": float(look.get("settle", 0.86)),
            "u_frost": float(look.get("frost", 0.0)),
            "u_bleedhue": float(look.get("bleed_hue", 0.0)) * d["bleed"],
            "u_flood": (float(self.flood_c[0]), float(self.flood_c[1]), float(getattr(self, "_flood_r", 0.0)),
                        1.0 if getattr(self, "_flood_r", 0.0) > 1.0 else 0.0),
            "u_ink_light": tuple(float(x) for x in ink_light),
            "u_ink_dark": tuple(float(x) for x in ink_dark),
            "u_accent": tuple(float(x) for x in accent),
            "u_grade": float(amount),
            "u_user": 1.0 if self.user_palette else 0.0,
            "u_strength": float(self.strength_cur),
            "u_hue_keep": float(self.hue_keep_cur),
            "u_brightness": float(self.brightness_cur),
            "u_contrast": float(gr.get("contrast", 1.0)),
            "u_sat": float(gr.get("sat", 1.0)),
            # a look with "pulse" breathes its brightness with the bass (calm pictures that would
            # otherwise ignore the music); 0.5 is a typical bass level, so the mean stays put
            # and every look follows the song's dynamics: a loud chorus a little brighter than a
            # quiet verse (projectM's own levels are relative to the last few seconds and cannot)
            "u_gain": float(gr.get("gain", 1.0)) * (1.0 + float(look.get("pulse", 0.0)) * (min(max(bass, 0.0), 1.0) - 0.45))
                      * (1.0 + float(look.get("dynamics", DYNAMICS)) * (min(max(getattr(self, "level", 0.5), 0.0), 1.0) - 0.5)),
            "u_bmix": 1.0,
            "u_bremap": float(look.get("b_remap", 1.0)),
            "u_stroke": max(float(look.get("stroke", STROKE_EM if style == "stroke" else 0.0)),
                            STROKE_FLOOR_EM if style == "stroke" else 0.0),
            "u_has_fine": 1.0 if self.field.has_fine else 0.0,
            "u_bkeep": 1.0 if style == "portal" else 0.0,
            "u_nring": float(self.portal_ring_n),
            "u_clear": self.portal_clear,
            "u_debug": float(getattr(self, "debug", 0.0) or os.environ.get("STAGE_DEBUG", 0)),
            "u_nicon": 0.0, "u_nrip": 0.0, "u_rip_w": (0.028 if icons_on else 0.034) * self.H,
            "u_crest": 1.0 if icons_on else 0.0,     # only an icon's wall hit shades its ripple
            "u_icstyle": (0.0, 0.0, 0.0, 0.0), "u_icshape": (1.0, 1.0),
            "u_shock": (0.0, 0.0, 0.0, 0.0), "u_shock_w": 0.085 * self.H,
            "u_burst": (0.0, 0.0, 0.0, 0.0), "u_burstc": (1.0, 1.0, 1.0, 1.0),
        }
        p = {"scalars": scal, "palette": pal, "rings": self.portal_rings}
        if icons_on:
            vis = min(max(self.icon_vis.x, 0.0), 1.0)
            lens, vel, quad, cols = self.icons.lens_uniforms()
            lens[:, 3] *= vis
            vel[:, 2] *= vis
            quad[:, 3] -= 0.44 * (1.0 - vis) ** 2            # as the field instance: it grows in
            p["icons"] = (lens, vel, quad, cols)
            p["ripples"] = self.icons.ripple_uniforms()
            ictex = self._icon_texture()
            p["icon_tex"] = ictex
            ic_mode = (3.0 if style == "stroke" else 1.0 if style in ("window", "portal")
                       else 2.0 if style == "glass" else 0.0)
            scal["u_icstyle"] = (ic_mode, 1.0 if ictex is not None else 0.0,
                                 1.0 if look.get("gradient") else 0.0,
                                 1.0 if self.user_palette else 0.0)
            scal["u_icshape"] = self.icons.shape_uniform()
            scal["u_shock"], scal["u_burst"], scal["u_burstc"] = self.icons.fx_uniforms()
            scal["u_nicon"] = float(min(len(self.icons.bodies), MAX_ICONS))
            scal["u_nrip"] = float(MAX_RIPPLES)
            if tex_b is not None and self._b_frames < 2:
                tex_b = None            # B was not being rendered: use the stand-in made from A
        elif self.ripples:
            # a payoff word landing sends one displacement ring out through the picture
            rip = np.zeros((MAX_RIPPLES, 4), np.float32)
            reach = 0.5 * self.H
            for j, r in enumerate(self.ripples[-MAX_RIPPLES:]):
                age = self.wall - r["t"]
                rip[j] = (r["c"][0], r["c"][1], reach * (1.0 - math.exp(-age / 0.6)) * (0.8 + 0.2 * r["amp"]),
                          r["amp"] * (self.H / 1080.0) * 13.0 * math.exp(-age / 0.5) * min(1.0, age / 0.05))
            p["ripples"] = rip
            scal["u_nrip"] = float(MAX_RIPPLES)
        self.comp.flip_y = self.flip_y
        self.comp.draw(target_fbo, tex_a, tex_b, self.field, p, dt=dt)
        # legibility estimate for status: luminance separation of live words from the picture
        if self.grid is not None and self.insts:
            vals = []
            for inst in self.insts:
                if inst.state != "live":
                    continue
                for i in range(inst.n):
                    if inst.started[i]:
                        c = inst.c0[i] + inst.origin
                        lum = self.lum_at(c[0], c[1], inst.width[i], inst.size[i] * 0.5)
                        vals.append(abs((0.93 if inst.x[i, POL] > 0.5 else 0.04) - lum))
            if vals:
                self._legib = float(np.mean(vals))
        self._ms += (time.perf_counter() - t0) * 1000.0
