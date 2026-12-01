"""Organic census: find flowing, soft, liquid presets in the pack (the counterpart of `census geo`).

    .venv/bin/python -m vizengine.tools.organic run [--jobs 3]       # -> vizengine/data/census_organic.json
    .venv/bin/python -m vizengine.tools.organic rank [--top 240]     # -> out/census/organic/rank_*.jpg + .txt
    .venv/bin/python -m vizengine.tools.organic families              # one sheet per pack family

`run` renders every preset in the organic families of the pack (Reaction, Supernova gas and
shimmer, Hypnotic, Drawing liquid/dunes/growth/whirlpools, the soft Dancer families, blobby
particles) with the same renderer, audio and per-preset metrics as `census geo` (see census.py for
each metric), thumbnails into out/census/organic/thumbs.

`rank` scores each measured preset for organic flow:

  organic_score   high = smooth flowing colour fields with soft gradients and visible motion:
                  + soft      1 - edge_sharp           (gradients are ramps, not steps)
                  + unlined   1 - line_frac / 0.04     (little thin-line content)
                  + smooth    1 - noise / 0.014        (no speckle or hash)
                  + filled    1 - black_frac           (fills the frame; some dark is fine)
                  + moving    tchange_coarse in 0.006 .. 0.09 (large-area motion, not static,
                              not strobing)
                  + colour    chroma up to 0.25
                  + follows   bass_sync (the picture moves with the music)
                  - mirrored  sym above 0.8 (kaleidoscope folds read as geometric)
                  - flashy    flash_hz above 2
                  - extremes  lum_mean outside 0.08 .. 0.55, white_frac above 0.05
  Weights live in `organic_score`.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import census as C

ORG_JSON = C.DATA_DIR / "census_organic.json"
OUT = C.OUT_DIR / "organic"
THUMBS = OUT / "thumbs"

FAMILIES = (
    "Reaction/", "Supernova/Gas", "Supernova/Shimmer", "Hypnotic/",
    "Drawing/Liquid", "Drawing/Dunes", "Drawing/Growth", "Drawing/Whirlpools", "Drawing/Viscera",
    "Drawing/Rorschach",
    "Dancer/Aurora", "Dancer/Blobby", "Dancer/Murky", "Dancer/Wake", "Dancer/Whirl", "Dancer/Serpent",
    "Dancer/Streamers", "Dancer/Jello", "Dancer/Infect", "Dancer/Comet",
    "Particles/Blobby", "Sparkle/Glimmer",
)


def organic_paths() -> list[str]:
    out = []
    for p in sorted(C.PRESETS_DIR.rglob("*.milk")):
        r = p.relative_to(C.PRESETS_DIR).as_posix()
        if r.startswith(FAMILIES):
            out.append(r)
    return out


def _clip(x, a=0.0, b=1.0):
    return a if x < a else b if x > b else x


def organic_score(p: dict) -> float:
    soft = 1.0 - _clip(p["edge_sharp"] / 0.35)
    unlined = 1.0 - _clip(p["line_frac"] / 0.04)
    smooth = 1.0 - _clip(p["noise"] / 0.014)
    filled = 1.0 - _clip((p["black_frac"] - 0.15) / 0.7)
    tc = p["tchange_coarse"]
    moving = _clip((tc - 0.004) / 0.012) * (1.0 - _clip((tc - 0.09) / 0.08))
    colour = _clip(p["chroma"] / 0.25)
    follows = _clip(p.get("bass_sync", 0.0) / 0.5)
    mirrored = _clip((p.get("sym", 0.0) - 0.8) / 0.2)
    flashy = _clip((p.get("flash_hz", 0.0) - 2.0) / 4.0)
    lum = p["lum_mean"]
    extreme = _clip((0.08 - lum) / 0.06) + _clip((lum - 0.55) / 0.2) + _clip((p["white_frac"] - 0.05) / 0.1)
    s = (1.3 * soft + 1.2 * unlined + 1.0 * smooth + 0.8 * filled + 1.0 * moving + 0.5 * colour
         + 0.5 * follows - 0.8 * mirrored - 1.0 * flashy - 1.0 * extreme)
    return round(s / 6.3, 4)


def load_all() -> dict[str, dict]:
    recs: dict[str, dict] = {}
    for f in (C.GEO_JSON, ORG_JSON):
        if f.exists():
            for p in json.loads(f.read_text())["presets"].values():
                if p.get("ok") and "edge_sharp" in p:
                    recs[p["path"]] = p
    return recs


def run_main(args) -> int:
    scratch = Path(args.scratch)
    scratch.mkdir(parents=True, exist_ok=True)
    todo = organic_paths()
    if args.limit:
        todo = todo[: args.limit]
    listfile = scratch / f"census_organic_{os.getpid()}.txt"
    listfile.write_text("\n".join(todo) + "\n")
    print(f"organic: {len(todo)} presets", flush=True)
    a = argparse.Namespace(
        scratch=str(scratch), seconds=C.GEO_SECONDS, skip=C.GEO_SKIP, thumb_at=args.thumb_at,
        geometry=True, as_dict=True, only_missing=True, thumbs_dir=str(THUMBS), out=str(ORG_JSON),
        paths_file=str(listfile), resume=ORG_JSON.exists(), resume_path=str(ORG_JSON),
        jobs=min(args.jobs, 3), batch=20, timeout=22.0, seed=0, count=0, checkpoint=True,
        merge_census=False)
    rc = C.run_main(a)
    listfile.unlink(missing_ok=True)
    return rc


def _sheet(paths, recs, out, label):
    from PIL import Image, ImageDraw, ImageFont
    tw, th, pad, cap, cols = 320, 180, 4, 28, 6
    rows = (len(paths) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * (tw + pad) + pad, 24 + rows * (th + cap + pad) + pad), (24, 24, 24))
    d = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.truetype("/usr/share/fonts/TTF/DejaVuSans-Bold.ttf", 15)
        small = ImageFont.truetype("/usr/share/fonts/TTF/DejaVuSans.ttf", 11)
    except OSError:
        font = small = ImageFont.load_default()
    d.text((pad, 3), label, fill=(255, 255, 255), font=font)
    for n, p in enumerate(paths):
        x = pad + (n % cols) * (tw + pad)
        y = 24 + pad + (n // cols) * (th + cap + pad)
        f = THUMBS / C.thumb_name(p)
        if f.exists():
            sheet.paste(Image.open(f).convert("RGB").resize((tw, th)), (x, y))
        d.rectangle((x, y, x + 40, y + 20), fill=(0, 0, 0))
        d.text((x + 4, y + 2), str(n), fill=(255, 255, 0), font=font)
        s = recs.get(p, {})
        d.text((x + 2, y + th + 1), "/".join(p.split("/")[:2])[:30] + " | " + Path(p).stem[:22],
               fill=(220, 220, 220), font=small)
        if s:
            d.text((x + 2, y + th + 14),
                   f"o{s.get('organic_score', 0):.2f} e{s['edge_sharp']:.2f} L{s['line_frac']:.3f} "
                   f"n{s['noise']:.3f} t{s['tchange_coarse']:.3f} B{s.get('bass_sync', 0):.2f} "
                   f"f{s.get('flash_hz', 0):.1f}", fill=(170, 170, 170), font=small)
    out.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out, quality=85)


def rank_main(args) -> int:
    recs = {p: r for p, r in load_all().items() if (THUMBS / C.thumb_name(p)).exists()}
    for r in recs.values():
        r["organic_score"] = organic_score(r)
    ranked = sorted(recs, key=lambda p: -recs[p]["organic_score"])[: args.top]
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "rank.txt").write_text("".join(f"{recs[p]['organic_score']:.3f}\t{p}\n" for p in ranked))
    per = 48
    for k in range(0, len(ranked), per):
        o = OUT / f"rank_{k // per}.jpg"
        _sheet(ranked[k:k + per], recs, o, f"organic rank {k}..{k + per - 1} (tile number + {k})")
        print(o)
    return 0


def families_main(args) -> int:
    recs = {p: r for p, r in load_all().items() if (THUMBS / C.thumb_name(p)).exists()}
    for r in recs.values():
        r["organic_score"] = organic_score(r)
    fam: dict[str, list[str]] = {}
    for p in recs:
        fam.setdefault("/".join(p.split("/")[:2]), []).append(p)
    for k, ps in sorted(fam.items()):
        ps = sorted(ps, key=lambda p: -recs[p]["organic_score"])[: args.per]
        o = OUT / "families" / (k.replace("/", "_").replace(" ", "-") + ".jpg")
        _sheet(ps, recs, o, f"{k}: best {len(ps)} by organic score")
        print(o)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--jobs", type=int, default=3)
    r.add_argument("--limit", type=int, default=0)
    r.add_argument("--thumb-at", type=float, default=3.4)
    r.add_argument("--scratch", default=os.environ.get("TMPDIR", "/tmp"))
    k = sub.add_parser("rank")
    k.add_argument("--top", type=int, default=240)
    f = sub.add_parser("families")
    f.add_argument("--per", type=int, default=24)
    a = ap.parse_args()
    return {"run": run_main, "rank": rank_main, "families": families_main}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
