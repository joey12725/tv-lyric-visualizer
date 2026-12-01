"""Dense frames around each emphasis reason, on a real song.

    .venv/bin/python -m vizengine.tools.emphasis_audit --preset tidewater --song pop-fast
    .venv/bin/python -m vizengine.tools.emphasis_audit --preset ID,ID --song SLUG,SLUG

For one preset and one song, the stage's plan is read for the first words of each emphasis
reason (title, theme, pair, held, plain payoff / last). Around each word's onset, every
third frame of about 1.5 s is drawn, one row per word. The row label is the reason only.

The pictures contain lyric text, so they stay in out/ and out of version control. This tool
never prints a lyric.

Writes out/audit/emph_<preset>_<song>.jpg.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent

REASONS = ("title", "theme", "pair", "held", "last")
# how the row is labelled. Never a lyric.
LABELS = {
    "title": "title",
    "theme": "theme",
    "pair": "pair",
    "held": "held",
    "last": "last",
}


def emphasis_onsets(plan, per_reason=2):
    """[(reason, onset_s)] the first occurrences of each reason, in reason order.

    The label is the reason. Nothing from the lyric is returned.
    """
    found = {r: [] for r in REASONS}
    for ph in getattr(plan, "phrases", None) or []:
        if getattr(ph, "role", "lead") != "lead":
            continue
        for w in getattr(ph, "words", None) or []:
            reason = getattr(w, "focus", "") or ""
            if reason not in found or len(found[reason]) >= per_reason:
                continue
            found[reason].append(float(w.t))
    return [(r, t) for r in REASONS for t in found[r]]


def _render_one(preset, song, hits, out, every, tile, width, height, lead, span, per_reason):
    """One sheet. ``hits`` is a fallback [(reason, onset)]. The stage's own plan is preferred.
    Returns the path, or None when nothing was drawn."""
    from PIL import Image, ImageDraw
    from vizengine import presets
    from vizengine.render import Engine, parse_args

    if not hits:
        print(f"[emph] {preset} {song}: no emphasis in the plan", file=sys.stderr)
        return None
    settings = {"preset": preset, "overlay": "lyrics", "colors": [], "brightness": 0.5}
    os.environ["VIZ_SETTINGS"] = json.dumps(settings)
    os.environ.pop("VIZ_OVERLAY", None)
    look = presets.get_preset(preset)["look"]
    out.mkdir(parents=True, exist_ok=True)
    args = ["--look", look, "--width", str(width), "--height", str(height),
            "--stills", str(out / "_tmp"), "--seed", "1", "--no-control",
            "--song", str(ROOT / "out" / "livecache" / song)]
    e = Engine(parse_args(args))
    try:
        # the plan the stage actually draws from
        rows = emphasis_onsets(e.stage.plan, per_reason=per_reason) or hits
        fps = e.fps
        period = e.period
        duration = e.demo.duration if e.demo is not None else 1e9
        # windows in song time, sorted, so one forward pass covers them
        windows = []
        for reason, onset in rows:
            t0 = max(0.0, float(onset) - lead)
            t1 = min(duration - period, float(onset) + span)
            if t1 > t0:
                windows.append((reason, t0, t1))
        if not windows:
            return None
        # each word is its own short passage. A gap in song time is a seek: the stage
        # drops the old phrase and picks up the one being sung, so the minutes between
        # two reasons are not drawn.
        preroll = 2.2
        buf = bytearray(e.w * e.h * 4)
        th = round(tile * e.h / e.w)
        captured = {i: [] for i in range(len(windows))}
        shown = 0
        for i, (_reason, a, b) in enumerate(windows):
            start = max(0.0, a - preroll)
            f_start = int(round(start * fps))
            f_end = int(round(b * fps)) + 1
            for f in range(f_start, f_end):
                song_t = f * period
                if duration:
                    song_t %= duration
                media_t = shown * period
                shown += 1
                e.render_frame(media_t, song_t, True, {})
                if song_t < a - 1e-4 or song_t > b + 1e-4:
                    continue
                if int(round((song_t - a) * fps)) % every != 0:
                    continue
                e.readback.read_now(e.out.fbo, buf)
                img = Image.frombuffer("RGBX", (e.w, e.h), bytes(buf), "raw", "RGBX", 0, 1).convert("RGB")
                captured[i].append(img.resize((tile, th), Image.BILINEAR))
        lab = 88
        cols = max((len(v) for v in captured.values()), default=1)
        sheet = Image.new("RGB", (lab + cols * tile, 28 + th * len(windows)), (12, 12, 14))
        d = ImageDraw.Draw(sheet)
        d.text((8, 6), f"{preset}  {song}", fill=(230, 230, 230))
        for i, (reason, _a, _b) in enumerate(windows):
            y = 28 + i * th
            d.text((8, y + th // 2 - 6), LABELS.get(reason, reason), fill=(230, 230, 230))
            for k, im in enumerate(captured[i]):
                sheet.paste(im, (lab + k * tile, y))
        path = out / f"emph_{preset}_{song}.jpg"
        sheet.save(path, quality=84)
        counts = {r: sum(1 for reason, _t in rows if reason == r) for r in REASONS}
        print(f"{path}  " + " ".join(f"{r}={counts[r]}" for r in REASONS if counts[r]))
        return path
    finally:
        e.close()


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    ap = argparse.ArgumentParser()
    ap.add_argument("--preset", required=True, help="one id, or several separated by commas")
    ap.add_argument("--song", required=True, help="one livecache slug, or several separated by commas")
    ap.add_argument("--per-reason", type=int, default=2)
    ap.add_argument("--every", type=int, default=3)
    ap.add_argument("--lead", type=float, default=0.25, help="seconds before the onset")
    ap.add_argument("--span", type=float, default=1.25, help="seconds after the onset")
    ap.add_argument("--tile", type=int, default=280)
    ap.add_argument("--width", type=int, default=960)
    ap.add_argument("--height", type=int, default=540)
    ap.add_argument("--out", default=str(ROOT / "out" / "audit"))
    a = ap.parse_args(argv)
    sys.path.insert(0, str(ROOT))
    from vizengine.audio import load_song
    from vizengine.looks import get_look
    from vizengine.stage.planner import build_plan

    presets_ids = [s.strip() for s in a.preset.split(",") if s.strip()]
    songs = [s.strip() for s in a.song.split(",") if s.strip()]
    out = Path(a.out)
    rc = 0
    for song in songs:
        loaded = load_song(ROOT / "out" / "livecache" / song)
        score = loaded.score
        for pid in presets_ids:
            look = get_look(pid)
            sd = look["dials"].get("size")
            plan = build_plan(score, max_words=look["max_words"],
                              size_dial=0.5 if sd is None else sd,
                              line_words=look.get("line_words"),
                              emphasis=look.get("emphasis"))
            hits = emphasis_onsets(plan, per_reason=a.per_reason)
            path = _render_one(pid, song, hits, out, a.every, a.tile, a.width, a.height,
                               a.lead, a.span, a.per_reason)
            if path is None:
                rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
