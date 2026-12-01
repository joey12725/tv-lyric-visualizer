"""Burn experiment: does projectm_opengl_burn_texture give controllable, low-strength burns?

For each preset this renders the same deterministic sequence several times (no burn, then one
burn per requested strength at frame ``--at``) and writes a contact sheet:

    rows    : no burn, then each strength
    columns : the burn frame, +1, +5, +15, +45 frames

plus a text table of mean absolute difference from the unburned run, which shows how linear the
strength control is and how long each preset retains the mark. It also writes orientation and
offset probes (``probe_*.png``).

    .venv/bin/python -m vizengine.tools.burn_test --out out/burn [--mode add|premult|copy]
        [--strengths 0.1,0.25,0.5,1] [--presets a.milk b.milk ...] [--when before|after]
"""

from __future__ import annotations

import argparse
import math
import random
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .. import FONTS_DIR, PRESETS_DIR, TEXTURES_DIR
from .. import gl as G
from ..pm import ProjectM

W, H, FPS = 1280, 720, 30
OFFSETS = (0, 1, 5, 15, 45)


def synth(frame: int) -> np.ndarray:
    """Deterministic test audio for one frame: kick every 0.5 s, noise, a slow tone."""
    n = 44100 // FPS
    t = (frame * n + np.arange(n)) / 44100.0
    beat = np.mod(t, 0.5)
    kick = np.exp(-beat * 18.0) * np.sin(2 * math.pi * 55 * t)
    rng = np.random.default_rng(frame)
    noise = rng.uniform(-1, 1, n) * 0.12 * (0.5 + 0.5 * np.sin(2 * math.pi * 0.13 * t))
    mel = 0.25 * np.sin(2 * math.pi * (220 + 180 * np.sin(2 * math.pi * 0.21 * t)) * t)
    out = np.empty((n, 2), np.float32)
    out[:, 0] = 0.7 * kick + noise + mel
    out[:, 1] = 0.7 * kick - noise + 0.8 * mel
    return out


def glyph_image() -> Image.Image:
    """Premultiplied white text, deliberately asymmetric: big word upper-left, small lower-right."""
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    font_path = next(iter(sorted(FONTS_DIR.glob("anton/*.ttf"))), None)
    big = ImageFont.truetype(str(font_path), 220) if font_path else ImageFont.load_default()
    small = ImageFont.truetype(str(font_path), 70) if font_path else ImageFont.load_default()
    d.text((70, 40), "BURN", font=big, fill=(255, 255, 255, 255))
    d.text((W - 420, H - 130), "lower right", font=small, fill=(255, 255, 255, 255))
    return img


def default_presets(n: int = 6) -> list[Path]:
    rnd = random.Random(7)
    picks: list[Path] = []
    for cat in ("Fractal", "Geometric", "Reaction", "Dancer", "Waveform", "Particles", "Hypnotic", "Drawing"):
        files = sorted((PRESETS_DIR / cat).rglob("*.milk"))
        if files:
            picks.append(rnd.choice(files))
    return picks[:n]


class Rig:
    def __init__(self, ctx):
        self.ctx = ctx
        self.target = G.make_target(ctx, (W, H))
        self.blit = G.blit_program(ctx)
        self.out = G.make_target(ctx, (W, H))
        img = glyph_image()
        self.glyph_img = img
        # upload in GL orientation (bottom row first)
        self.glyph = G.make_texture(ctx, (W, H), 4, data=img.transpose(Image.FLIP_TOP_BOTTOM).tobytes())

    def run(self, preset: Path, at: int, total: int, burn=None, when="before"):
        """Render ``total`` frames; ``burn(pm)`` is invoked for frame ``at``. Returns {offset: array}."""
        pm = ProjectM(W, H, FPS, texture_paths=[str(TEXTURES_DIR)])
        ok, msg = pm.load_preset(str(preset), smooth=False)
        frames = {}
        try:
            if not ok:
                raise RuntimeError(f"preset failed: {msg}")
            for f in range(total):
                pm.pcm_add_float(synth(f))
                pm.set_frame_time(f / FPS)
                if burn and f == at and when == "before":
                    burn(pm)
                pm.render(self.target.fbo.glo)
                if burn and f == at and when == "after":
                    burn(pm)
                G.reclaim(self.ctx)
                if f - at in OFFSETS:
                    self.blit.set(flip_y=1.0, opaque=1.0)
                    self.blit.render(self.out.fbo, tex=self.target.tex)
                    data = self.out.fbo.read(components=3)
                    frames[f - at] = np.frombuffer(data, np.uint8).reshape(H, W, 3).copy()
        finally:
            pm.destroy()
            G.reclaim(self.ctx)
        return frames


def sheet(rows: list[tuple[str, dict]], path: Path, scale: int = 4) -> None:
    tw, th = W // scale, H // scale
    img = Image.new("RGB", (tw * len(OFFSETS), th * len(rows)), (0, 0, 0))
    d = ImageDraw.Draw(img)
    for r, (label, frames) in enumerate(rows):
        for c, off in enumerate(OFFSETS):
            if off in frames:
                tile = Image.fromarray(frames[off]).resize((tw, th), Image.BILINEAR)
                img.paste(tile, (c * tw, r * th))
            d.text((c * tw + 4, r * th + 2), f"{label}  +{off}", fill=(255, 255, 0))
    img.save(path)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="out/burn")
    ap.add_argument("--mode", default="add", choices=["add", "premult", "copy"])
    ap.add_argument("--strengths", default="0.1,0.25,0.5,1.0")
    ap.add_argument("--presets", nargs="*")
    ap.add_argument("--at", type=int, default=120)
    ap.add_argument("--when", default="before", choices=["before", "after"])
    ap.add_argument("--probes", action="store_true", help="also write orientation / offset probes")
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    strengths = [float(s) for s in args.strengths.split(",") if s]
    presets = [Path(p) for p in args.presets] if args.presets else default_presets()

    ctx = G.create_context()
    rig = Rig(ctx)
    rig.glyph_img.save(out / "glyph.png")
    total = args.at + max(OFFSETS) + 1
    print(f"mode={args.mode} when={args.when} at=frame {args.at}")
    print(f"{'preset':52s} {'strength':>8s} " + " ".join(f"{'+%d' % o:>7s}" for o in OFFSETS) + "   (mean |diff| in 8-bit levels)")

    for i, preset in enumerate(presets):
        name = preset.stem[:50]
        try:
            base = rig.run(preset, args.at, total)
            base2 = rig.run(preset, args.at, total)
        except RuntimeError as exc:
            print(f"{name:52s} SKIP {exc}")
            continue
        noise = [float(np.abs(base[o].astype(np.int16) - base2[o].astype(np.int16)).mean()) for o in OFFSETS]
        print(f"{name:52s} {'rerun':>8s} " + " ".join(f"{v:7.2f}" for v in noise))
        rows = [("none", base)]
        for s in strengths:
            frames = rig.run(preset, args.at, total,
                             burn=lambda pm, s=s: pm.burn(rig.glyph.glo, mode=args.mode, strength=s),
                             when=args.when)
            diff = [float(np.abs(frames[o].astype(np.int16) - base[o].astype(np.int16)).mean()) for o in OFFSETS]
            print(f"{'':52s} {s:8.2f} " + " ".join(f"{v:7.2f}" for v in diff))
            rows.append((f"{args.mode} {s:g}", frames))
        sheet(rows, out / f"burn_{args.mode}_{args.when}_{i:02d}.png")
        print(f"{'':52s} -> {out / f'burn_{args.mode}_{args.when}_{i:02d}.png'}   [{preset.name}]")

        if args.probes and i == 0:
            probes = [
                ("no-blend-copy", lambda pm: pm.burn(rig.glyph.glo, mode="copy")),
                ("premult-upright", lambda pm: pm.burn(rig.glyph.glo, mode="premult")),
                ("premult-flip_y", lambda pm: pm.burn(rig.glyph.glo, mode="premult", flip_y=True)),
                ("raw-half-size", lambda pm: (_blend_on(), pm.burn_raw(rig.glyph.glo, 0, 0, W // 2, H // 2))),
                ("raw-left200-top100", lambda pm: (_blend_on(), pm.burn_raw(rig.glyph.glo, 200, 100, W // 2, H // 2))),
            ]
            for label, fn in probes:
                frames = rig.run(preset, args.at, total, burn=fn, when=args.when)
                Image.fromarray(frames[0]).resize((W // 2, H // 2)).save(out / f"probe_{label}.png")
                print(f"{'':52s} -> {out / f'probe_{label}.png'}")
    rig.target.release()
    rig.out.release()


def _blend_on() -> None:
    g = G.raw
    g.glViewport(0, 0, W, H)
    g.glEnable(G.GL_BLEND)
    g.glBlendFunc(G.GL_ONE, G.GL_ONE_MINUS_SRC_ALPHA)


if __name__ == "__main__":
    main()
