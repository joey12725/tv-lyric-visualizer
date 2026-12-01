"""The engine process: projectM visuals + lyric stage -> H.264 fragmented MP4 on stdout.

Real time (the portal runs this):

    .venv/bin/python -m vizengine.render --width 1920 --height 1080 --fps 30 [--demo] [--look ID]

    stdin   JSON control messages, one per line (see ``Engine.handle``)
    stdout  fragmented MP4 (H.264, no B-frames), nothing else
    stderr  log text, plus status lines prefixed "@@ " (sync, stats, looks, hello)

Offline (tests and art review; no ffmpeg, deterministic, as fast as it will go):

    .venv/bin/python -m vizengine.render --demo --look ID --stills out/stills/ID \
        --start 20 --seconds 12 --every 0.5 [--strip 8 --at 31.2]

``--song DIR`` in place of ``--demo`` plays a captured real song (out/livecache/<slug>) the same way.

Timing model. Frame n has media time n / fps and a show time w(n) (unix wall clock) at which the
viewer is meant to see it. The engine renders it LEAD seconds earlier (default 0.6) so encode,
transport and decode fit inside the lead. The song time drawn in frame n is

    position + (w(n) - at) + offset          (from the last transport message, while playing)

and everything (audio fed to projectM, lyric animation) is evaluated at that song time. A "sync"
status line maps media time to show time at least once a second; the mapping only changes when the
engine falls badly behind and re-anchors.
"""

from __future__ import annotations

import argparse
import math
import os
import random
import signal
import sys
import time
from pathlib import Path

import numpy as np

from . import FONTS_DIR, PRESETS_DIR, TEXTURES_DIR
from . import gl as G
from . import trace
from .audio import AudioFeed
from .control import ControlReader, Transport, log, status
from .pm import ProjectM

if os.environ.get("VIZ_STUB_STAGE"):      # debugging aid only: visual A with no lyric stage
    from ._stub_stage import Stage
    STAGE_IS_STUB = True
else:
    from .stage import Stage
    STAGE_IS_STUB = False

B_SIZE = (640, 360)
LEAD_DEFAULT = 0.6
MAX_LATE = 0.35            # seconds behind schedule before the timeline is re-anchored
MIN_CHANGE_A = 20.0        # never change A's preset more often than this (unless the look cuts)
MIN_CHANGE_B = 8.0
IDLE_HOLD = 3.0            # nothing playing: each picture is held this many times longer...
IDLE_HOLD_MIN = 150.0      # ...and at least this long (s)
SWAP_BLEND = 1.5           # blend length (s) of the first preset change after the pool changed (look switch)
SLOW_WINDOW = 30           # frames looked at by the over-budget watchdog
SLOW_COUNT = 20            # ...of which this many over budget means the preset is too heavy
SLOW_BUDGET = 0.85         # share of the frame period
SLOW_MAX_PER_MINUTE = 4    # after this many rejections the machine is the problem, not the preset

_BUILTIN_LOOKS = [
    ("auto", "Auto", "Picks one of the eight looks for each song, from its lyrics and tempo.", True),
    ("tidewater", "Tidewater", "Dream-pop and ballads: words condense, pour into each other and drift off.", True),
    ("pressure-drop", "Pressure Drop", "Dance: huge letters as windows onto a second visual.", True),
    ("rapids", "Rapids", "Hip-hop: tight cards replaced in place, each leaving a ghost.", True),
    ("marquee", "Marquee", "Bright quirky pop: a new composition per phrase with one loud payoff word.", True),
    ("glasswork", "Glasswork", "Letters of refractive glass; the flow parts around the words.", True),
    ("low-lamp", "Low Lamp", "Ambient: one small quiet line that forms and evaporates.", True),
    ("drift", "Drift", "No lyrics. Calm, slow, dark-to-jewel-tone visuals.", False),
    ("portal", "Portal", "No lyrics. A beat-reactive liquid window onto a second visual.", False),
]


_FRAME_LOG_HEADER = (
    "media_t\twork_ms\tlate_ms\tsong_t\tprep_ms\tpreset_ms\tpm_a_ms\tpm_b_ms\t"
    "stage_ms\tconvert_ms\treadback_ms\tenc_wait_ms\tlead_ms\tgap_ms\tcause\tgc_ms\tlook\tpreset_a\n"
)

_gc_ms = [0.0]          # garbage-collection time since the frame log last read it (ms)
_gc_t0 = [0.0]


def _gc_watch(phase: str, _info: dict) -> None:
    if phase == "start":
        _gc_t0[0] = time.perf_counter()
    elif _gc_t0[0]:
        _gc_ms[0] += (time.perf_counter() - _gc_t0[0]) * 1000.0
        _gc_t0[0] = 0.0


REALTIME = False          # set by main() for a real-time engine; tools that build an Engine are offline
OFFLINE_YIELD = float(os.environ.get("VIZ_OFFLINE_YIELD", "1.0") or 0.0)
_RT_DIR = Path("/dev/shm" if os.path.isdir("/dev/shm") else "/tmp") / "vizengine-realtime"
_rt_seen = [0.0, False]   # last check (monotonic), a real-time engine was alive


def _mark_realtime() -> Path | None:
    """Leave a marker while this real-time engine runs, so offline renders yield the GPU."""
    try:
        _RT_DIR.mkdir(parents=True, exist_ok=True)
        mark = _RT_DIR / str(os.getpid())
        mark.write_text("")
        return mark
    except OSError:
        return None


def realtime_alive() -> bool:
    now = time.monotonic()
    if now - _rt_seen[0] < 0.5:
        return _rt_seen[1]
    alive = False
    try:
        for entry in os.scandir(_RT_DIR):
            if entry.name.isdigit() and os.path.exists(f"/proc/{entry.name}"):
                alive = True
                break
    except OSError:
        alive = False
    _rt_seen[0], _rt_seen[1] = now, alive
    return alive


_turn = [None]          # open lock file while this offline engine holds the shared turn


def _offline_turn() -> None:
    """Wait for the one offline turn (all offline engines on this machine share it) while a
    real-time engine runs. Held through the frame and the rest after it (see _offline_yield)."""
    if OFFLINE_YIELD <= 0 or _turn[0] is not None or not realtime_alive():
        return
    try:
        import fcntl
        fh = open(_RT_DIR / ".offline.lock", "a")
        fcntl.flock(fh, fcntl.LOCK_EX)
        _turn[0] = fh
    except OSError:
        _turn[0] = None


def _offline_yield(ctx, started: float) -> None:
    """An offline render (stills, the audit and reactivity tools) shares the GPU with the TVs'
    and the preview's real-time engines, which sync with the GPU every frame (the flash limiter
    reads its measurement back). Drawing flat out, it stretched their frames until they
    re-anchored. While a real-time engine runs, offline engines take turns (one lock for all of
    them), finish the frame and rest as long as it took before passing the turn on, so all
    offline rendering together uses at most about half the GPU (``VIZ_OFFLINE_YIELD`` times the
    frame; 0 turns it off)."""
    try:
        if OFFLINE_YIELD <= 0 or not realtime_alive():
            return
        ctx.finish()
        time.sleep(min(0.25, (time.perf_counter() - started) * OFFLINE_YIELD))
    finally:
        fh, _turn[0] = _turn[0], None
        if fh is not None:
            try:
                fh.close()          # releases the flock
            except OSError:
                pass


def _settle_gc() -> None:
    """Move the warmed-up heap out of the collector so a collection is not a frame hitch."""
    import gc
    gc.collect()
    gc.freeze()
    gc.set_threshold(100_000, 50, 50)


def _frame_cause(ms: dict) -> str:
    if ms.get("gap", 0.0) >= 8.0 or ms.get("preset", 0.0) >= 8.0:
        return "preset"
    keys = ("readback", "convert", "stage", "pm_a", "pm_b", "prep", "enc_wait")
    return max(keys, key=lambda k: ms.get(k, 0.0))


def _rss_mb() -> float:
    try:
        with open("/proc/self/statm") as fh:
            return round(int(fh.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1e6, 1)
    except Exception:
        return 0.0


def looks_catalog() -> list[dict]:
    try:
        from . import looks
        return list(looks.public_looks())
    except Exception:
        return [{"id": i, "name": n, "description": d, "lyrics": l} for i, n, d, l in _BUILTIN_LOOKS]


def look_policy(look_id: str | None) -> dict:
    """Preset-change policy of a look (blend time, what it cuts on). Defaults if unknown."""
    out = {"blend_seconds": 4.0, "cut_on": "none", "period_a": 50.0, "period_b": 30.0}
    try:
        from . import looks
        look = looks.LOOKS_BY_ID.get(look_id) if look_id else None
        if look:
            for key in out:
                if key in look:
                    out[key] = look[key]
    except Exception:
        pass
    return out


# --------------------------------------------------------------------------- presets

_all_presets: list[str] | None = None


def all_presets() -> list[str]:
    global _all_presets
    if _all_presets is None:
        root = Path(os.environ.get("VIZ_PRESETS", str(PRESETS_DIR)))
        _all_presets = sorted(str(p) for p in root.rglob("*.milk") if "! Transition" not in p.parts)
    return _all_presets


def resolve_pool(entries) -> list[str]:
    """Turn a pool spec into preset paths.

    Entries may be .milk paths, directories, or case-insensitive substrings matched against the
    preset path below the pack root (e.g. "Reaction/Liquid"). Unknown entries match nothing.
    """
    out: list[str] = []
    seen = set()
    lowered = None
    for e in entries or []:
        e = str(e)
        found: list[str] = []
        if e.lower().endswith(".milk") and os.path.isfile(e):
            found = [e]
        elif e.lower().endswith(".milk") and (PRESETS_DIR / e).is_file():
            found = [str(PRESETS_DIR / e)]      # curated pools: paths relative to the pack root
        elif os.path.isdir(e):
            found = sorted(str(p) for p in Path(e).rglob("*.milk"))
        else:
            if lowered is None:
                root = str(PRESETS_DIR)
                lowered = [(p, p[len(root):].lower()) for p in all_presets()]
            key = e.lower()
            found = [p for p, low in lowered if key in low]
        for p in found:
            if p not in seen:
                seen.add(p)
                out.append(p)
    return out


class Deck:
    """One projectM instance with its preset pool, shuffle bag and change rules."""

    def __init__(self, pm: ProjectM, name: str, min_interval: float, seed: int) -> None:
        self.pm = pm
        self.name = name
        self.min_interval = min_interval
        self.rng = random.Random(seed)
        self.pool: list[str] = []
        self.bag: list[str] = []
        self.bad: set[str] = set()
        self.current: str | None = None
        self.locked: str | None = None     # --preset: never change
        self.last_change = -1e9            # media time of the last successful change
        self.period = 50.0
        self.blend = 4.0
        self.pending = False               # a change is wanted as soon as allowed
        self.load_ms = 0.0
        self.resting = False               # nothing playing: hold each picture longer (IDLE_HOLD)

    @property
    def hold(self) -> float:
        """Seconds a picture is kept. With nothing playing (stopped or paused) a TV can sit on
        this for hours: pictures change slowly, so the screen reads as calm, not restless."""
        return max(self.period * IDLE_HOLD, IDLE_HOLD_MIN) if self.resting else self.period

    def set_pool(self, paths: list[str]) -> None:
        if paths == self.pool:
            return
        self.pool = list(paths)
        self.bag = []
        if self.current not in self.pool:
            self.pending = True
            self.last_change = min(self.last_change, -1e9)   # the pool changed: switch right away
            # ...and blend out of the old pool's preset quickly: a quiet look's own long blend
            # (10 s and more) would otherwise leave the previous look's bright picture up
            self.swap_fast = True

    def _draw(self) -> str | None:
        for _ in range(2):
            while self.bag:
                p = self.bag.pop()
                if p not in self.bad and p != self.current:
                    return p
            self.bag = [p for p in self.pool if p not in self.bad]
            self.rng.shuffle(self.bag)
        return None

    def change(self, now: float, smooth: bool = True) -> bool:
        """Load the next preset from the bag, skipping ones that fail. True if one loaded."""
        if self.locked:
            return False
        self.pending = False
        for _ in range(6):
            path = self._draw()
            if path is None:
                return False
            t0 = time.perf_counter()
            fast = getattr(self, "swap_fast", False) and self.blend > SWAP_BLEND
            if fast:        # projectM latches the blend length when the transition starts
                self.pm.set_soft_cut_duration(SWAP_BLEND)
            ok, msg = self.pm.load_preset(path, smooth=smooth and self.current is not None)
            if fast:
                self.pm.set_soft_cut_duration(self.blend)
            self.load_ms = (time.perf_counter() - t0) * 1000.0
            if ok:
                self.swap_fast = False
                self.current = path
                self.last_change = now
                log(f"{self.name}: preset {os.path.basename(path)!r} ({self.load_ms:.0f} ms)")
                return True
            self.bad.add(path)
            log(f"{self.name}: preset failed, skipped: {os.path.basename(path)!r}: {msg[:160]}")
        return False

    def lock(self, path: str) -> None:
        ok, msg = self.pm.load_preset(path, smooth=False)
        if not ok:
            raise SystemExit(f"preset failed to load: {path}: {msg}")
        self.current = self.locked = path

    def due_within(self, now: float, horizon: float) -> bool:
        """True when a preset change would fall due inside the next ``horizon`` seconds.

        projectM compiles the preset inside ``load_preset`` (there is no preload that does not
        start the blend). The realtime loop uses this to start that compile in the gap before the
        frame that would otherwise stall on it. Offline rendering does not call it.
        """
        del horizon  # the caller passes the media time tick() is about to see; one frame ahead
        if self.locked or not self.pool or self.current is None:
            return False
        since = now - self.last_change
        if self.pending:
            return since >= self.min_interval
        return since >= self.hold

    def tick(self, now: float, boundary: bool = False, allow_boundary_cut: bool = False) -> None:
        if self.locked or not self.pool:
            return
        since = now - self.last_change
        if self.current is None or (self.pending and since >= self.min_interval):
            self.change(now)
        elif since >= self.hold:
            self.change(now)
        elif boundary and allow_boundary_cut and since >= self.min_interval:
            self.change(now)

    def reject_current(self, now: float, why: str) -> bool:
        """Drop the running preset for good (it is too heavy here) and hard-cut to another."""
        if self.locked or self.current is None:
            return False
        log(f"{self.name}: preset {os.path.basename(self.current)!r} {why}; skipping it for this run")
        self.bad.add(self.current)
        return self.change(now, smooth=False)

    @property
    def label(self) -> str | None:
        return os.path.basename(self.current)[:-5] if self.current else None


# --------------------------------------------------------------------------- engine


class Engine:
    def __init__(self, args) -> None:
        self.args = args
        self.w, self.h, self.fps = args.width, args.height, args.fps
        self.period = 1.0 / self.fps
        self.offline = bool(args.stills or args.strip)

        # real time competes with offline renders and benchmarks for the GPU: ask to go first
        self.ctx = G.create_context(priority="high" if (REALTIME and not self.offline) else "low")
        log(f"GL: {G.describe(self.ctx)} (priority {G.CONTEXT_PRIORITY or 'default'})")
        if STAGE_IS_STUB:
            log("VIZ_STUB_STAGE is set: no lyric stage, visual A only")

        tex_paths = [str(TEXTURES_DIR)]
        self.target_a = G.make_target(self.ctx, (self.w, self.h))
        self.target_b = G.make_target(self.ctx, B_SIZE)
        self.final = G.make_target(self.ctx, (self.w, self.h))
        self.out = G.make_target(self.ctx, (self.w, self.h))
        self.blit = G.blit_program(self.ctx)
        self.readback = G.Readback(self.ctx, (self.w, self.h), depth=2)
        self.nv12 = None            # realtime only: GPU BT.709 NV12 conversion (offline stays RGB)
        self.nv12_rb = None
        self.last_stage: dict = {}
        self._gap_ms = 0.0

        mesh = tuple(int(v) for v in args.mesh.split("x"))
        self.pm_a = ProjectM(self.w, self.h, self.fps, mesh=mesh, texture_paths=tex_paths, name="A")
        self.pm_b = None if args.no_b else ProjectM(B_SIZE[0], B_SIZE[1], self.fps, mesh=(32, 24),
                                                    texture_paths=tex_paths, name="B")
        G.reclaim(self.ctx)
        seed = args.seed
        self.deck_a = Deck(self.pm_a, "A", MIN_CHANGE_A, seed)
        self.deck_b = Deck(self.pm_b, "B", MIN_CHANGE_B, seed + 1) if self.pm_b else None

        self.stage = Stage(self.ctx, self.w, self.h, str(FONTS_DIR))
        self._stage_errors = 0
        G.reclaim(self.ctx)

        self.feed = AudioFeed()
        try:
            self.stage.pcm_store = self.feed.store     # Auto's audio refinement reads it (stage.py)
        except Exception:
            pass
        self.transport = Transport()
        self.mode = "live"
        self.score: dict | None = None
        self.look: str | None = None
        self.policy = look_policy(None)
        self._policy_for = None
        self.demo = None
        self.demo_anchor: float | None = None   # show time at which the demo song (last) started
        self.quit = False
        self.force_next = False
        self._sections: list[float] = []
        self._phrases: list[float] = []
        self._last_song_t: float | None = None
        self._b_was_on = False
        self.lyrics_on = not args.no_lyrics
        self.here = True          # the music is on this room's own speaker (see the "here" message)
        self.palette: list | None = None

        if args.no_lyrics:
            self._stage("set_lyrics_enabled", False)
        try:                                   # synthesised once and cached; loading it later would
            from . import demo                 # cost a visible hitch on the first switch to demo mode
            t0 = time.perf_counter()
            self.demo = demo.load()
            log(f"demo song ready ({(time.perf_counter() - t0) * 1000:.0f} ms)")
        except Exception as exc:
            log(f"demo song unavailable: {exc!r}")
        if args.song:                          # a captured real song stands in for the demo song
            from .audio import load_song
            self.demo = load_song(args.song)
            log(f"song {args.song}: {self.demo.duration:.0f} s of audio, lyric tier {self.demo.score.get('tier')}")
        if args.look:
            self.set_look(args.look)       # omitted: leave the stage's look (VIZ_SETTINGS may have set one)
        self.set_source("demo" if (args.demo or args.song) else "live")
        if args.preset:
            self.deck_a.lock(args.preset)
        if args.preset_b and self.deck_b:
            self.deck_b.lock(args.preset_b)
        G.reclaim(self.ctx)

    # ------------------------------------------------------------------ stage plumbing
    def _stage(self, method: str, *a):
        """Call a stage method; a stage exception must never take the stream down."""
        try:
            return getattr(self.stage, method)(*a)
        except Exception as exc:
            self._stage_errors += 1
            if self._stage_errors <= 5 or self._stage_errors % 300 == 0:
                import traceback
                log(f"stage.{method} raised ({self._stage_errors}x): {exc!r}\n" + traceback.format_exc(limit=6))
            try:
                G.reclaim(self.ctx)
            except Exception:
                pass
            return None

    def refresh_pools(self) -> None:
        pools = self._stage("preset_pools") or {}
        a = resolve_pool(pools.get("a"))
        b = resolve_pool(pools.get("b"))
        if not a:
            a = all_presets()
        if not b:
            b = a
        self.deck_a.set_pool(a)
        if self.deck_b:
            self.deck_b.set_pool(b)

    def set_look(self, look_id: str | None) -> None:
        self.look = look_id
        self._stage("set_look", look_id)
        self._apply_policy()

    def _apply_policy(self) -> None:
        """Blend lengths, change periods and preset pools of the look the stage is showing
        (with the "auto" look that can change with every score)."""
        st = self._stage("status") or {}
        look_id = self.look
        if st.get("look") == self._policy_for:
            self.refresh_pools()
            return
        self._policy_for = st.get("look")
        self.policy = look_policy(st.get("look") or look_id)
        blend = float(self.policy["blend_seconds"])
        self.pm_a.set_soft_cut_duration(blend)
        self.deck_a.blend = blend
        self.deck_a.period = float(self.policy["period_a"])
        if self.deck_b:
            self.pm_b.set_soft_cut_duration(min(blend, 3.0))
            self.deck_b.blend = min(blend, 3.0)
            self.deck_b.period = float(self.policy["period_b"])
        self.refresh_pools()

    def _beats_only_change(self, score) -> bool:
        """True when ``score`` is the current score with nothing but its beat grid changed."""
        old = self.score
        if not isinstance(old, dict) or not isinstance(score, dict):
            return False
        try:
            return all(old.get(k) == score.get(k) for k in (set(old) | set(score)) - {"beats", "downbeats"})
        except Exception:
            return False

    @staticmethod
    def _words_of(score) -> list | None:
        try:
            return [[str(w.get("w")) for w in ln.get("words") or []] for ln in score.get("lines") or []]
        except Exception:
            return None

    def _retime_only_change(self, score) -> bool:
        """True when ``score`` is the current song with the same words and only new timings."""
        old = self.score
        if not isinstance(old, dict) or not isinstance(score, dict) or not score.get("lines"):
            return False
        same_track = (old.get("track") or {}).get("id") == (score.get("track") or {}).get("id")
        words = self._words_of(score)
        return same_track and words is not None and words == self._words_of(old)

    def set_score(self, score: dict | None) -> None:
        if not self._beats_only_change(score) and self._retime_only_change(score):
            # Word times found from the audio while the song plays (portal/align.py): plan the
            # rest of the song on them without disturbing what is on screen.
            self.score = score
            self.feed.set_score(score)
            self._stage("retime", score)
            secs = score.get("sections") or []
            self._sections = sorted(float(s.get("t", 0.0)) for s in secs if isinstance(s, dict))
            downs = score.get("downbeats") or []
            self._phrases = [float(d) for d in downs[::8]]
            return
        if self._beats_only_change(score):
            # The portal re-sends the score as live beats arrive. Same words: take the beats and
            # leave the lyrics alone (a full set_score releases every phrase on screen).
            self.score = score
            self.feed.set_score(score)
            self._stage("update_beats", score)
            downs = score.get("downbeats") or []
            self._phrases = [float(d) for d in downs[::8]]
            return
        self.score = score
        self.feed.set_score(score)
        self._stage("set_score", score)
        secs = (score or {}).get("sections") or []
        self._sections = sorted(float(s.get("t", 0.0)) for s in secs if isinstance(s, dict))
        downs = (score or {}).get("downbeats") or []
        self._phrases = [float(d) for d in downs[::8]]
        self._apply_policy()     # a stage in "auto" look may pick a different look per score

    def set_source(self, mode: str) -> None:
        self.mode = "demo" if mode == "demo" else "live"
        self.feed.store.clear()
        self.feed.analyzer.reset()
        if self.mode == "demo":
            if self.demo is None:
                from . import demo
                self.demo = demo.load()
            self.feed.store.clear("demo")
            self.feed.store.write(0.0, self.demo.pcm)
            self.set_score(self.demo.score)
            self.demo_anchor = None
        else:
            offset = self.transport.offset      # the viewer's lyric offset outlives a source switch
            self.transport = Transport()
            self.transport.offset = offset
            self.set_score(None)

    # ------------------------------------------------------------------ control
    def handle(self, msg: dict) -> None:
        """Apply one control message.

        {"type":"source","mode":"demo"|"live"}
        {"type":"transport","playing":bool,"position":sec,"at":unix_sec,"track_id":str}
        {"type":"score","track_id":str,"score":{...}|null}
        {"type":"pcm","t":sec,"rate":44100,"channels":1,"format":"u8"|"s16"|"f32","b64":str[,"track_id":str]}
        {"type":"look","id":str}        {"type":"dials","values":{name: 0..1 | null}}
        {"type":"settings","preset":id|"auto","overlay":"auto"|"lyrics"|"icon"|"none","colors":[...],"brightness":0..1,
         "no_lyrics_icon":bool}
        {"type":"palette","colors":[...]|null,"amount":0..1}   {"type":"lyrics","enabled":bool}
        {"type":"offset","ms":number}   {"type":"next_preset"}   {"type":"quit"}
        {"type":"here","here":bool}     false: the music is another room's (the "auto" overlay shows the icon)

        In demo mode the engine owns the transport, so transport, score and pcm are ignored.
        A transport message with a new track_id drops stored PCM unless PCM tagged with that
        track_id has already arrived.
        """
        typ = msg.get("type")
        try:
            if typ == "pcm":
                if self.mode == "live":
                    self.feed.store.write_message(msg)
                    self.feed.note_pcm()
            elif typ == "transport":
                if self.mode == "live":
                    if self.transport.update(msg) and self.feed.store.track_id != self.transport.track_id:
                        self.feed.store.clear(self.transport.track_id)
                        self.feed.analyzer.reset()
                        self.feed.on_track_change()
            elif typ == "score":
                if self.mode == "live":
                    self.set_score(msg.get("score"))
            elif typ == "source":
                self.set_source(msg.get("mode", "live"))
                self.feed.on_track_change()
            elif typ == "look":
                self.set_look(msg.get("id"))
            elif typ == "dials":
                self._stage("set_dials", dict(msg.get("values") or {}))
            elif typ == "palette":
                self._stage("set_palette", msg.get("colors"), float(msg.get("amount", 1.0) or 0.0))
                self.palette = list(msg.get("colors") or []) or None
            elif typ == "lyrics":
                self.lyrics_on = bool(msg.get("enabled", True))
                self._stage("set_lyrics_enabled", self.lyrics_on)
            elif typ == "overlay":
                # {"type":"overlay","mode":"lyrics"|"icons"|"off"|"auto","icon":id,"count":1..6,"distort":0..1,
                #  "corner":"flood"|"shockwave"|"burst"|"off","color":"random"|"cycle"|"room"|"off"}
                self._stage("set_overlay", msg.get("mode"), msg.get("icon"), msg.get("count"), msg.get("distort"),
                            msg.get("corner"), msg.get("color"))
                if msg.get("mode") in ("lyrics", "icons", "off", "auto"):
                    self.lyrics_on = msg.get("mode") in ("lyrics", "auto")
            elif typ == "icon_test":
                # {"type":"icon_test","what":"corner"}: steer an icon into a corner, to show the effect
                self._stage("icon_test", msg.get("what") or "corner")
            elif typ == "calm":
                # {"type":"calm","enabled":bool}: the flash limiter (on by default)
                self._stage("set_calm", bool(msg.get("enabled", True)))
            elif typ == "settings":
                # {"type":"settings","preset","overlay","colors","brightness"}: every field optional
                from . import presets as preset_mod
                current = self._stage("apply_settings", msg)
                if not isinstance(current, dict):
                    current = preset_mod.normalize(msg, getattr(self, "settings", None))
                self.settings = current
                ov = current.get("overlay")
                if ov in ("lyrics", "auto"):
                    self.lyrics_on = True
                elif ov in ("icon", "none"):
                    self.lyrics_on = False
                self.palette = list(current.get("colors") or []) or None
                if current.get("preset"):
                    self.look = current.get("preset")
                self._apply_policy()
                look = (self._stage("status") or {}).get("look")
                status({"type": "settings", "preset": current.get("preset"), "overlay": current.get("overlay"),
                        "no_lyrics_icon": current.get("no_lyrics_icon", True),
                        "colors": list(current.get("colors") or []), "brightness": current.get("brightness"),
                        "look": look})
            elif typ == "here":
                self.here = bool(msg.get("here", True))
            elif typ == "offset":
                self.transport.offset = float(msg.get("ms", 0.0) or 0.0) / 1000.0
            elif typ == "next_preset":
                self.force_next = True
            elif typ in ("quit", "_eof"):
                self.quit = True
            else:
                log(f"control: unknown message type {typ!r}")
        except Exception as exc:
            log(f"control: {typ!r} failed: {exc!r}")

    # ------------------------------------------------------------------ time
    def song_time(self, show_wall: float) -> tuple[float, bool]:
        """(song time for a frame shown at ``show_wall``, whether the song is advancing)."""
        if self.mode == "demo":
            if self.demo_anchor is None:
                # real time: --start begins the song part-way in (for recording a clip of a passage)
                self.demo_anchor = show_wall - max(0.0, float(getattr(self.args, "start", 0.0) or 0.0))
            t = (show_wall - self.demo_anchor) % self.demo.duration
            return t + self.transport.offset, True
        return self.transport.song_time(show_wall), self.transport.playing

    def _crossed(self, marks: list[float], t0: float | None, t1: float) -> bool:
        if t0 is None or not marks or not (0.0 < t1 - t0 < 1.0):
            return False
        import bisect
        return bisect.bisect_right(marks, t1) > bisect.bisect_right(marks, t0)

    # ------------------------------------------------------------------ one frame
    def render_frame(self, media_t: float, song_t: float, advancing: bool, timing: dict | None = None) -> None:
        """Render the frame for ``song_t`` into ``self.out`` (top-down rows, ready to read)."""
        dt = self.period
        bench = timing is not None and self.args.bench
        clock = time.perf_counter
        if not (REALTIME and not self.offline):
            _offline_turn()        # before t0: the wait for the turn is not this frame's work
        t0 = clock()

        loaded = self.mode == "demo" or self.transport.track_id is not None or bool(self.score)
        pcm, feats = self.feed.frame(song_t, dt, playing=advancing, clock=media_t, track_loaded=loaded)
        feats["playing"] = advancing
        feats["here"] = self.here
        # The stage integrates its springs over dt. Normally that is one frame period; after the
        # timeline slipped (a slow preset load) the song moved further than that, and the springs
        # must cover the same span or the animation would trail the song by the slip.
        sdt = dt
        if advancing and self._last_song_t is not None:
            step = song_t - self._last_song_t
            if 1.5 * dt < step < 0.75:
                sdt = step
        burn = self._stage("prepare", song_t, sdt, feats)
        if getattr(getattr(self, "stage", None), "look", {}).get("id", self._policy_for) != self._policy_for:
            self._apply_policy()      # Auto refined its pick mid-song: follow with the pools
        wants_b = bool(self.deck_b) and (self.args.force_b or bool(self._stage("wants_b")))
        if bench:
            self.ctx.finish()
        t1 = clock()

        # preset changes
        sec_cut = self._crossed(self._sections, self._last_song_t, song_t)
        phr_cut = self._crossed(self._phrases, self._last_song_t, song_t)
        self._last_song_t = song_t
        cut_on = self.policy.get("cut_on", "none")
        self.deck_a.resting = not advancing
        if self.deck_b:
            self.deck_b.resting = not advancing
        if self.force_next:
            self.force_next = False
            self.deck_a.change(media_t)
            if wants_b:
                self.deck_b.change(media_t)
        self.deck_a.tick(media_t, boundary=sec_cut, allow_boundary_cut=cut_on in ("section", "phrase"))
        if wants_b:
            if not self._b_was_on and self.deck_b.current is None:
                self.deck_b.change(media_t, smooth=False)
            self.deck_b.tick(media_t, boundary=sec_cut or (phr_cut and cut_on == "phrase"),
                             allow_boundary_cut=cut_on in ("section", "phrase"))
        self._b_was_on = wants_b
        t2 = clock()

        # visual A (with burn-in of the stage's texture into its feedback image)
        self.pm_a.pcm_add_float(pcm)
        self.pm_a.set_frame_time(media_t)
        if burn is not None:
            try:
                self.pm_a.burn(burn.glo, mode=getattr(self.stage, "burn_mode", "premult"),
                               strength=float(getattr(self.stage, "burn_strength", 1.0)))
            except Exception as exc:
                self._stage_errors += 1
                if self._stage_errors <= 5:
                    log(f"burn failed: {exc!r}")
        self.pm_a.render(self.target_a.fbo.glo)
        if bench:
            G.raw.glFinish()
        t3 = clock()
        if wants_b:
            self.pm_b.pcm_add_float(pcm)
            self.pm_b.set_frame_time(media_t)
            self.pm_b.render(self.target_b.fbo.glo)
            if bench:
                G.raw.glFinish()
        t4 = clock()
        G.reclaim(self.ctx)

        # lyric stage + composite. Offline then flips into self.out (top-down RGB). Real time
        # converts to top-down NV12 instead, and that cost is timed on its own.
        before = self._stage_errors
        self._stage("composite", self.final.fbo, self.target_a.tex, self.target_b.tex, song_t, sdt, feats)
        if self._stage_errors != before:      # the stage failed this frame: show A without it
            self._show_a_without_stage(sdt)
        self.ctx.enable_only(G.moderngl.NOTHING)
        if self.nv12 is None:
            self.blit.set(flip_y=1.0, opaque=1.0)
            self.blit.render(self.out.fbo, tex=self.final.tex)
        if bench:
            self.ctx.finish()
        t5 = clock()
        convert_s = 0.0
        if self.nv12 is not None:
            c0 = clock()
            self.nv12.convert(self.final.tex)
            if bench:
                self.ctx.finish()
            convert_s = clock() - c0
        stage = {
            "prep": t1 - t0, "preset": t2 - t1, "pm_a": t3 - t2, "pm_b": t4 - t3,
            "stage": t5 - t4, "convert": convert_s, "b_on": wants_b,
        }
        self.last_stage = stage
        if timing is not None:
            for key in ("prep", "preset", "pm_a", "pm_b", "stage", "convert"):
                timing[key] = timing.get(key, 0.0) + stage[key]
            timing["b_on"] = wants_b
            timing["has_audio"] = bool(feats.get("has_audio"))
            timing["song_t"] = song_t
            timing["drive"] = feats.get("drive")
            timing["coverage"] = float(feats.get("coverage") or 0.0)
            if trace.ON:
                timing["pcm_rms"] = float(np.sqrt(np.mean(np.asarray(pcm, dtype=np.float32) ** 2)))
                timing["onset"] = float(feats.get("onset") or 0.0)
                timing["bass"] = float(feats.get("bass") or 0.0)
        if not (REALTIME and not self.offline):
            _offline_yield(self.ctx, t0)

    def _show_a_without_stage(self, dt: float) -> None:
        """Visual A straight to the output picture. It still goes through the stage's flash
        limiter when that can be reached: a raw preset is what the limiter exists for."""
        comp = getattr(self.stage, "comp", None)
        if comp is not None and hasattr(comp, "passthrough"):
            try:
                comp.passthrough(self.final.fbo, self.target_a.tex, dt)
                return
            except Exception as exc:
                if self._stage_errors <= 5:
                    log(f"limited fallback failed: {type(exc).__name__}")
                try:
                    G.reclaim(self.ctx)
                except Exception:
                    pass
        self.blit.set(flip_y=0.0, opaque=1.0)
        self.blit.render(self.final.fbo, tex=self.target_a.tex)

    # ------------------------------------------------------------------ real time
    def run_realtime(self) -> int:
        from .encode import Encoder

        args = self.args
        lead = args.lead
        from . import presets as preset_mod
        cur = self._stage("current_settings")
        if not isinstance(cur, dict):
            cur = preset_mod.normalize({})
        catalogue = preset_mod.public_catalogue()
        status({"type": "hello", "width": self.w, "height": self.h, "fps": self.fps, "lead": lead,
                "stage_stub": STAGE_IS_STUB, "pid": os.getpid(),
                "presets": catalogue, "settings": cur})
        if self.w % 2 == 0 and self.h % 2 == 0:
            self.nv12 = G.NV12Convert(self.ctx, (self.w, self.h))
            self.nv12_rb = G.NV12Readback(self.ctx, (self.w, self.h), depth=2)
            # realtime never reads the RGBA picture; drop those buffers
            self.readback.release()
            self.out.release()
            pixel_format = "nv12"
        else:
            log(f"odd frame size {self.w}x{self.h}; reading RGBX instead of NV12")
            pixel_format = "rgb0"
        encoder = Encoder(self.w, self.h, self.fps, bitrate_k=args.bitrate, codec=args.codec,
                          gop=args.gop or None, renditions=args.renditions,
                          rendition_fds=args.rendition_fds, pixel_format=pixel_format)
        status(encoder.describe())
        status({"type": "looks", "looks": looks_catalog(), "presets": catalogue})
        status({"type": "icons", "icons": self._stage("icon_catalog") or [],
                "default": self._stage("icon_default")})
        if encoder.failed:
            log("encoder failed to start")
            return 1
        _settle_gc()
        rt_mark = _mark_realtime()
        control = None if args.no_control else ControlReader(0).start()

        def _stop(_sig, _frm):
            self.quit = True

        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)

        period = self.period
        n = 0
        anchor = time.time() + lead            # show time of frame 0
        timing: dict = {}
        acc_frames = 0
        acc_work = 0.0
        acc_wait = 0.0
        worst = 0.0
        last_report = time.time()
        last_sync = -1e9
        reanchors = 0
        frame_log = open(args.frame_log, "w") if args.frame_log else None
        if frame_log:
            frame_log.write(_FRAME_LOG_HEADER)
            import gc
            gc.callbacks.append(_gc_watch)
        slow = [False] * SLOW_WINDOW           # over-budget flags of the last frames
        slow_rejects: list[float] = []         # media times of recent rejections
        late_max = 0.0                         # worst start-of-render lateness in this report
        lead_min = lead                        # smallest (show time - hand-off to encoder) in this report
        deadline = (time.time() + args.seconds) if args.seconds else None

        while not self.quit:
            if control:
                for msg in control.drain():
                    self.handle(msg)
                if self.quit:
                    break
            show = anchor + n * period
            now = time.time()
            wait = (show - lead) - now
            if wait > 0:
                time.sleep(wait)
            elif -wait > MAX_LATE:
                anchor += -wait                 # fell behind (e.g. a slow preset load): slip the timeline
                show = anchor + n * period
                reanchors += 1
                last_sync = -1e9
                log(f"fell {-wait * 1000:.0f} ms behind; timeline re-anchored ({reanchors}x)")
            else:
                late_max = max(late_max, -wait)
            media_t = n * period
            if media_t - last_sync >= 1.0 - 1e-6:
                status({"type": "sync", "media_time": round(media_t, 6), "show_wall": round(show, 6)})
                last_sync = media_t

            w0 = time.perf_counter()
            song_t, advancing = self.song_time(show)
            self.render_frame(media_t, song_t, advancing, timing)
            # async readback: start this frame's transfer, hand the previous frame to the encoder
            rb0 = time.perf_counter()
            frame = None
            if self.nv12 is not None:
                if self.nv12_rb.pending:
                    frame = self.nv12_rb.collect(encoder.buffer())
                self.nv12_rb.submit(self.nv12.y.fbo, self.nv12.uv.fbo)
            elif self.readback.pending:
                frame = self.readback.collect(encoder.buffer())
                self.readback.submit(self.out.fbo)
            else:
                self.readback.submit(self.out.fbo)
            rb_s = time.perf_counter() - rb0
            w1 = time.perf_counter()
            enc_wait = encoder.write(frame) if frame is not None else 0.0
            acc_wait += enc_wait
            timing["readback"] = timing.get("readback", 0.0) + rb_s
            work = w1 - w0
            # A preset compile cannot be preloaded (projectM compiles inside load_preset and the
            # blend starts then). Do it in the gap before the frame that would have stalled.
            gap_s = 0.0
            slack = (anchor + (n + 1) * period - lead) - time.time()
            if slack > 0.003:
                upcoming = media_t + period
                loaded = False
                g0 = time.perf_counter()
                if self.deck_a.due_within(upcoming, period):
                    loaded = self.deck_a.change(upcoming) or loaded
                if self.deck_b and self._b_was_on and self.deck_b.due_within(upcoming, period):
                    loaded = self.deck_b.change(upcoming) or loaded
                if loaded:
                    G.reclaim(self.ctx)
                    gap_s = time.perf_counter() - g0
            self._gap_ms = gap_s * 1000.0
            lead_min = min(lead_min, show - time.time())
            if trace.ON:
                trace.track_id = "demo" if self.mode == "demo" else self.transport.track_id
                trace.event("f", m=round(media_t, 4), s=round(song_t, 4), w=round(show, 4), p=bool(advancing),
                            a=bool(timing.get("has_audio")), ms=round(work * 1000.0, 2),
                            drive=timing.get("drive"), cov=round(float(timing.get("coverage") or 0.0), 4),
                            rms=round(float(timing.get("pcm_rms") or 0.0), 5),
                            onset=round(float(timing.get("onset") or 0.0), 4),
                            bass=round(float(timing.get("bass") or 0.0), 4))
            if frame_log:
                stg = self.last_stage
                ms = {
                    "prep": stg.get("prep", 0.0) * 1000.0,
                    "preset": stg.get("preset", 0.0) * 1000.0,
                    "pm_a": stg.get("pm_a", 0.0) * 1000.0,
                    "pm_b": stg.get("pm_b", 0.0) * 1000.0,
                    "stage": stg.get("stage", 0.0) * 1000.0,
                    "convert": stg.get("convert", 0.0) * 1000.0,
                    "readback": rb_s * 1000.0,
                    "enc_wait": enc_wait * 1000.0,
                    "gap": self._gap_ms,
                }
                cause = _frame_cause(ms)
                frame_log.write(
                    f"{media_t:.4f}\t{work * 1000:.3f}\t{max(0.0, -wait) * 1000:.1f}\t{song_t:.4f}\t"
                    f"{ms['prep']:.3f}\t{ms['preset']:.3f}\t{ms['pm_a']:.3f}\t{ms['pm_b']:.3f}\t"
                    f"{ms['stage']:.3f}\t{ms['convert']:.3f}\t{ms['readback']:.3f}\t{ms['enc_wait']:.3f}\t"
                    f"{(show - time.time()) * 1000:.1f}\t{ms['gap']:.3f}\t{cause}\t{_gc_ms[0]:.3f}\t"
                    f"{self.look or ''}\t{self.deck_a.label or ''}\n"
                )
                _gc_ms[0] = 0.0
            # Watchdog: a preset that cannot be drawn inside the frame period would push every frame
            # late and force a re-anchor a second; drop it and cut to another.
            slow[n % SLOW_WINDOW] = work > SLOW_BUDGET * period
            if sum(slow) >= SLOW_COUNT and media_t - self.deck_a.last_change > 1.0:
                slow_rejects = [t for t in slow_rejects if media_t - t < 60.0]
                if len(slow_rejects) < SLOW_MAX_PER_MINUTE:
                    if self.deck_a.reject_current(media_t, f"takes over {SLOW_BUDGET * period * 1000:.0f} ms a frame"):
                        slow_rejects.append(media_t)
                slow = [False] * SLOW_WINDOW
            acc_work += work
            worst = max(worst, work)
            acc_frames += 1
            n += 1

            if encoder.failed:
                log("encoder stopped (output closed?); exiting")
                break
            now = time.time()
            if now - last_report >= 1.0:
                st = self._stage("status") or {}
                span = now - last_report
                k = 1000.0 / max(1, acc_frames)
                status({
                    "type": "stats",
                    "fps": round(acc_frames / span, 2),
                    "frame_ms": round(acc_work * k, 2),
                    "frame_ms_max": round(worst * 1000.0, 2),
                    "look": st.get("look", self.look),
                    "look_mode": st.get("look_mode", "pinned"),
                    "auto": st.get("auto"),
                    "preset_a": self.deck_a.label,
                    "preset_b": self.deck_b.label if (self.deck_b and timing.get("b_on")) else None,
                    "tier": st.get("tier", "none"),
                    "glyphs": st.get("glyphs"),            # glyph instances drawn this frame (0 = no text on screen)
                    "phrase_index": st.get("phrase_index"),
                    "dials": st.get("dials", {}),
                    "track_id": "demo" if self.mode == "demo" else self.transport.track_id,
                    "source": self.mode,
                    "lyrics": self.lyrics_on,
                    "overlay": st.get("overlay"), "overlay_shown": st.get("overlay_shown"),
                    "icon": st.get("icon"), "icon_count": st.get("icon_count"),
                    "icon_distort": st.get("icon_distort"), "icon_hits": st.get("icon_hits"),
                    "icon_corner": st.get("icon_corner"), "icon_color": st.get("icon_color"),
                    "limiter": st.get("limiter"), "atlas_wipes": st.get("atlas_wipes"),
                    "offset_ms": round(self.transport.offset * 1000.0, 1),
                    "palette": self.palette,
                    "song_time": round(timing.get("song_t", 0.0), 3),
                    "playing": bool(advancing),
                    "has_audio": timing.get("has_audio", False),
                    "pcm_seconds": round(self.feed.store.seconds_stored, 1) if self.mode == "live" else None,
                    "codec": encoder.codec,
                    "reanchors": reanchors,
                    "late_ms_max": round(late_max * 1000.0, 1),
                    "lead_ms_min": round(lead_min * 1000.0, 1),
                    "rss_mb": _rss_mb(),
                    "load_ms": {"a": round(self.deck_a.load_ms, 1),
                                "b": round(self.deck_b.load_ms, 1) if self.deck_b else None},
                    "ms": {key: round(timing.get(key, 0.0) * k, 2)
                          for key in ("prep", "preset", "pm_a", "pm_b", "stage", "convert", "readback")}
                          | {"encoder_wait": round(acc_wait * k, 2)},
                    "stage_errors": self._stage_errors,
                    "stage_stub": STAGE_IS_STUB,
                })
                timing = {}
                acc_frames = 0
                acc_work = acc_wait = worst = 0.0
                late_max = 0.0
                lead_min = lead
                last_report = now
            if deadline and now >= deadline:
                break

        if not encoder.failed:
            if self.nv12_rb is not None and self.nv12_rb.pending:
                encoder.write(self.nv12_rb.collect(encoder.buffer()))
            elif self.readback.pending:
                encoder.write(self.readback.collect(encoder.buffer()))
        encoder.close()
        if rt_mark is not None:
            try:
                rt_mark.unlink()
            except OSError:
                pass
        if frame_log:
            frame_log.close()
        if trace.ON:
            trace.dump_pcm(self.feed.store._blocks, self.feed.store.track_id, 44100, 44100, wait=True)
            trace.flush()
        log(f"stopped after {n} frames")
        return 0

    # ------------------------------------------------------------------ offline
    def run_offline(self) -> int:
        from PIL import Image

        _settle_gc()
        args = self.args
        out_dir = Path(args.stills or f"out/stills/{self.look or 'default'}")
        out_dir.mkdir(parents=True, exist_ok=True)
        period = self.period

        shots: dict[int, str] = {}
        if args.stills:
            k = 0
            while k * args.every < args.seconds - 1e-9:
                t = args.start + k * args.every
                shots[int(round(t * self.fps))] = f"t{t:07.2f}.png"
                k += 1
        strip_frames: list[int] = []
        if args.strip:
            at = args.at if args.at is not None else args.start
            f0 = int(round(at * self.fps))
            strip_frames = list(range(f0, f0 + args.strip))
        wanted = sorted(set(shots) | set(strip_frames))
        if not wanted:
            log("nothing to render")
            return 1
        first = max(0, wanted[0] - int(round(args.preroll * self.fps)))
        last = wanted[-1]

        duration = self.demo.duration if self.mode == "demo" else None
        buf = bytearray(self.w * self.h * 4)
        tiles: list = []
        timing: dict = {}
        t_start = time.perf_counter()
        written = 0
        for f in range(first, last + 1):
            song_t = f * period
            if duration:
                song_t %= duration
            media_t = (f - first) * period
            self.render_frame(media_t, song_t, True, timing)
            if f in shots or f in strip_frames:
                self.readback.read_now(self.out.fbo, buf)
                img = Image.frombuffer("RGBX", (self.w, self.h), bytes(buf), "raw", "RGBX", 0, 1).convert("RGB")
                if f in shots:
                    img.save(out_dir / shots[f], compress_level=3)
                    written += 1
                if f in strip_frames:
                    tw = args.strip_width
                    tiles.append(img.resize((tw, round(tw * self.h / self.w)), Image.BILINEAR))
        if tiles:
            cols = min(len(tiles), args.strip_cols)
            rows = math.ceil(len(tiles) / cols)
            tw, th = tiles[0].size
            sheet = Image.new("RGB", (cols * tw, rows * th))
            for i, tile in enumerate(tiles):
                sheet.paste(tile, ((i % cols) * tw, (i // cols) * th))
            at = strip_frames[0] / self.fps
            sheet.save(out_dir / f"strip_{at:07.2f}.png", compress_level=3)
        total = last - first + 1
        el = time.perf_counter() - t_start
        st = self._stage("status") or {}
        k = 1000.0 / total
        log(f"offline: {total} frames in {el:.1f} s ({el * k:.2f} ms/frame), {written} stills"
            f"{', 1 strip' if tiles else ''} -> {out_dir}")
        log("  per frame ms: " + ", ".join(f"{key}={timing.get(key, 0.0) * k:.2f}" for key in ("prep", "preset", "pm_a", "pm_b", "stage"))
            + f" | A={self.deck_a.label!r} B={(self.deck_b.label if self.deck_b else None)!r} look={st.get('look', self.look)!r}"
            + f" tier={st.get('tier')} stage_errors={self._stage_errors} stub={STAGE_IS_STUB}"
            + f" limiter={st.get('limiter')}")
        return 0

    def close(self) -> None:
        try:
            self.pm_a.destroy()
            if self.pm_b:
                self.pm_b.destroy()
        except Exception:
            pass


def parse_args(argv=None):
    ap = argparse.ArgumentParser(prog="python -m vizengine.render", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--width", type=int, default=1920)
    ap.add_argument("--height", type=int, default=1080)
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--demo", action="store_true", help="start in demo mode (engine owns the transport)")
    ap.add_argument("--song", help="directory with audio.wav and score.json (scripts/capture_song.py): "
                                   "play it exactly as --demo plays the demo song")
    ap.add_argument("--look", default=None, help="look id (default: the stage's default)")
    ap.add_argument("--lead", type=float, default=LEAD_DEFAULT, help="seconds a frame is rendered before its show time")
    ap.add_argument("--bitrate", type=int, default=0,
                    help="kbit/s for the single default rendition (0 = the ladder for this size)")
    ap.add_argument("--codec", choices=["h264_nvenc", "hevc_nvenc", "libx264"], default=None,
                    help="default: h264_nvenc, libx264 if it cannot open")
    ap.add_argument("--gop", type=int, default=0, help="keyframe interval in frames (0 = one second)")
    ap.add_argument("--renditions", default=None,
                    help="comma-separated WxH@KBPS. Default: one rendition at the engine size. "
                         "Rendition 0 is stdout; the rest use --rendition-fds")
    ap.add_argument("--rendition-fds", default="",
                    help="inherited fds for renditions 1, 2, ... (rendition 0 is stdout)")
    ap.add_argument("--mesh", default="48x32", help="projectM warp mesh for visual A")
    ap.add_argument("--no-b", action="store_true", help="never create the second projectM instance")
    ap.add_argument("--force-b", action="store_true", help="render visual B every frame even if the look does not use it (benchmarks)")
    ap.add_argument("--no-lyrics", action="store_true")
    ap.add_argument("--no-control", action="store_true", help="do not read stdin (otherwise EOF on stdin quits)")
    ap.add_argument("--preset", help="lock visual A to this .milk file")
    ap.add_argument("--preset-b", help="lock visual B to this .milk file")
    ap.add_argument("--seed", type=int, default=1, help="preset shuffle seed")
    ap.add_argument("--frame-log", help="real time: per-frame stage times (see the header row) to this file")
    ap.add_argument("--bench", action="store_true", help="glFinish between stages so the per-stage ms are GPU-accurate")
    ap.add_argument("--seconds", type=float, default=0.0, help="real time: stop after this long. offline: span of --stills")
    # offline
    ap.add_argument("--stills", help="directory: write PNG stills instead of streaming")
    ap.add_argument("--start", type=float, default=0.0,
                    help="offline: song time of the first still. real time with --demo/--song: start the song here")
    ap.add_argument("--every", type=float, default=0.5)
    ap.add_argument("--strip", type=int, default=0, help="also write N consecutive frames tiled into one PNG")
    ap.add_argument("--at", type=float, default=None, help="song time of the first strip frame")
    ap.add_argument("--strip-width", type=int, default=640)
    ap.add_argument("--strip-cols", type=int, default=4)
    ap.add_argument("--preroll", type=float, default=6.0, help="offline: seconds simulated before the first still")
    args = ap.parse_args(argv)
    if args.stills and args.seconds <= 0:
        args.seconds = 10.0
    return args


def main(argv=None) -> int:
    global REALTIME
    args = parse_args(argv)
    REALTIME = not (args.stills or args.strip)
    engine = Engine(args)
    try:
        if engine.offline:
            return engine.run_offline()
        return engine.run_realtime()
    finally:
        engine.close()


if __name__ == "__main__":
    sys.exit(main())
