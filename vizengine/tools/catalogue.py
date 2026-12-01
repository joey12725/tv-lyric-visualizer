"""Review sheets for the preset catalogue.

    .venv/bin/python -m vizengine.tools.catalogue sheets [--only id,id] [--jobs 3]
        one contact sheet per preset: out/looks/<id>.jpg (rows: lyrics on three songs, icon, none)
    .venv/bin/python -m vizengine.tools.catalogue overview
        out/looks/catalogue.jpg: every preset with its name, lyrics on
    .venv/bin/python -m vizengine.tools.catalogue matrix [--only id,id]
        universal presets x 8 palettes x 3 overlays: out/looks/universal_<id>.jpg
    .venv/bin/python -m vizengine.tools.catalogue palettes --only id [--overlay lyrics]
        one preset under the 8 test palettes (any preset, not only the universal ones)

Each tile is an offline still (vizengine.render --stills) with the preset applied through the
``VIZ_SETTINGS`` environment variable, exactly as the settings message would apply it. Stills are
cached under out/catalogue/ by (preset, overlay, colours, song, time); --fresh renders again.
The sheets hold lyric text, so they stay in out/ (not in git).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
OUT = ROOT / "out" / "looks"
CACHE = ROOT / "out" / "catalogue"
SONGS = ROOT / "out" / "livecache"
PY = str(ROOT / ".venv" / "bin" / "python")
W, H = 960, 540

# (label, source, start, seconds, every): a source is a livecache slug or "demo"
LYRIC_SHOTS = [
    ("demo", "demo", 22.0, 6.0, 2.0),
    ("pop-fast", "pop-fast", 30.0, 6.0, 2.0),
    ("german-rock", "german-rock", 42.0, 6.0, 2.0),
    ("dream-pop", "dream-pop", 62.0, 6.0, 2.0),
]
ICON_SHOT = ("rap-fast", "rap-fast", 30.0, 9.0, 3.0)
NONE_SHOT = ("kpop", "kpop", 40.0, 9.0, 3.0)

PALETTES = {
    "warm": ["#2b1a0e", "#8c3b1e", "#e07a3a", "#ffd9a0"],
    "cool": ["#0b1d33", "#1f5f8b", "#4fb3bf", "#d9f4ff"],
    "pastel": ["#5b5f97", "#b8b8f3", "#ffc1cf", "#fff4e0"],
    "neon": ["#0d0221", "#ff00a0", "#00f0ff", "#f9f871"],
    "earthy": ["#2e2a1f", "#6b5b3e", "#a68a64", "#e3d5b8"],
    "mono": ["#111111", "#555555", "#aaaaaa", "#f5f5f5"],
    "complementary": ["#0a1f44", "#1d4ed8", "#f59e0b", "#fff7e6"],
    "dark-jewel": ["#0b0f1a", "#3a0ca3", "#7209b7", "#4cc9f0"],
}


def _font(size):
    from PIL import ImageFont
    for p in (ROOT / "third_party" / "fonts" / "NotoSans[wdth,wght].ttf",
              ROOT / "third_party" / "fonts" / "notosans" / "NotoSans[wdth,wght].ttf"):
        if p.is_file():
            try:
                f = ImageFont.truetype(str(p), size)
                try:
                    f.set_variation_by_axes([100, 600])
                except Exception:
                    pass
                return f
            except Exception:
                pass
    return ImageFont.load_default()


def catalogue():
    sys.path.insert(0, str(ROOT))
    from vizengine import presets
    return presets.PRESETS


def render(preset, overlay, colors, shot, fresh=False, brightness=0.5, seed=1):
    """Render one shot's stills; returns the list of PNG paths (cached)."""
    label, src, start, seconds, every = shot
    settings = {"preset": preset["id"], "overlay": overlay, "colors": list(colors or []),
                "brightness": brightness}
    key = hashlib.sha1(json.dumps([settings, shot, seed, W, H], sort_keys=True).encode()).hexdigest()[:12]
    d = CACHE / preset["id"] / f"{overlay}_{label}_{key}"
    pngs = sorted(d.glob("t*.png")) if d.is_dir() else []
    if pngs and not fresh:
        return pngs
    d.mkdir(parents=True, exist_ok=True)
    for p in pngs:
        p.unlink()
    cmd = [PY, "-m", "vizengine.render", "--look", preset["look"], "--stills", str(d),
           "--start", str(start), "--seconds", str(seconds), "--every", str(every),
           "--width", str(W), "--height", str(H), "--seed", str(seed)]
    cmd += ["--demo"] if src == "demo" else ["--song", str(SONGS / src)]
    if overlay != "lyrics":
        cmd.append("--no-lyrics")
    env = dict(os.environ)
    env["VIZ_SETTINGS"] = json.dumps(settings)
    if overlay == "icon":
        env["VIZ_OVERLAY"] = "icons"
    r = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True, timeout=600)
    (d / "log.txt").write_text(r.stderr[-6000:])
    if r.returncode != 0:
        print(f"[catalogue] {preset['id']} {overlay} {label}: exit {r.returncode}\n{r.stderr[-1500:]}", file=sys.stderr)
    return sorted(d.glob("t*.png"))


def grid(rows, out, title, tile_w=480, row_labels=None):
    """rows: list of lists of image paths. Writes a JPEG with a title bar and row labels."""
    from PIL import Image, ImageDraw
    tile_h = round(tile_w * H / W)
    cols = max((len(r) for r in rows), default=1)
    lab_w = 150 if row_labels else 0
    bar = 64
    sheet = Image.new("RGB", (lab_w + cols * tile_w, bar + len(rows) * tile_h), (12, 12, 14))
    dr = ImageDraw.Draw(sheet)
    dr.text((14, 14), title, fill=(240, 240, 240), font=_font(30))
    small = _font(20)
    for i, r in enumerate(rows):
        if row_labels:
            dr.text((10, bar + i * tile_h + tile_h // 2 - 12), row_labels[i], fill=(220, 220, 220), font=small)
        for j, p in enumerate(r):
            try:
                im = Image.open(p).convert("RGB").resize((tile_w, tile_h), Image.LANCZOS)
            except Exception:
                continue
            sheet.paste(im, (lab_w + j * tile_w, bar + i * tile_h))
    out.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out, quality=88)
    return out


def _pick(presets, only):
    if not only:
        return presets
    want = [s.strip() for s in only.split(",") if s.strip()]
    return [p for p in presets if p["id"] in want]


def sheets_main(a):
    ps = _pick(catalogue(), a.only)
    jobs = []
    for p in ps:
        sup = p.get("overlays") or ["lyrics", "icon", "none"]
        # a different seed per row, so each row shows a different visual from the pool
        if "lyrics" in sup:
            jobs += [(p, "lyrics", s, k + 1) for k, s in enumerate(LYRIC_SHOTS)]
        if "icon" in sup:
            jobs.append((p, "icon", ICON_SHOT, 5))
        if "none" in sup:
            jobs.append((p, "none", NONE_SHOT, 6))
    with ThreadPoolExecutor(a.jobs) as ex:
        res = list(ex.map(lambda j: render(j[0], j[1], [], j[2], a.fresh, seed=j[3]), jobs))
    by = {}
    for (p, ov, s, _seed), pngs in zip(jobs, res):
        by.setdefault(p["id"], []).append((f"{ov}\n{s[0]}", pngs))
    for p in ps:
        rows = by.get(p["id"], [])
        flags = [p["flash"] + " flash"] + (["universal"] if p.get("universal") else []) + \
                (["geometric"] if p.get("geometric") else [])
        out = grid([r[1] for r in rows], OUT / f"{p['id']}.jpg",
                   f"{p['name']}   [{p['id']} · {', '.join(flags)}]", row_labels=[r[0] for r in rows])
        print(out)
    return 0


def overview_main(a):
    from PIL import Image, ImageDraw
    ps = catalogue()
    shot = ("pop-fast", "pop-fast", 31.0, 2.0, 1.0)
    shot2 = ("german-rock", "german-rock", 44.0, 2.0, 1.0)
    jobs = [(p, s) for p in ps for s in (shot, shot2)]
    ov = lambda p: "lyrics" if "lyrics" in (p.get("overlays") or ["lyrics"]) else "icon"
    with ThreadPoolExecutor(a.jobs) as ex:
        res = list(ex.map(lambda j: render(j[0], ov(j[0]), [], j[1], a.fresh), jobs))
    tw, th = 640, 360
    cols = 4
    cap = 58
    n = len(ps)
    rows = (n + cols - 1) // cols
    sheet = Image.new("RGB", (cols * tw, 70 + rows * (th + cap)), (12, 12, 14))
    dr = ImageDraw.Draw(sheet)
    dr.text((16, 16), f"Preset catalogue: {n} presets (lyrics on where supported)", fill=(240, 240, 240), font=_font(32))
    f = _font(19)
    for i, p in enumerate(ps):
        pngs = res[2 * i] + res[2 * i + 1]
        pick = pngs[len(pngs) // 2] if pngs else None
        x, y = (i % cols) * tw, 70 + (i // cols) * (th + cap)
        if pick:
            sheet.paste(Image.open(pick).convert("RGB").resize((tw, th), Image.LANCZOS), (x, y))
        tag = f"{i + 1}. {p['name']}"
        flags = p["flash"] + (" · universal" if p.get("universal") else "") + (" · geometric" if p.get("geometric") else "")
        dr.text((x + 8, y + th + 4), tag[:70], fill=(235, 235, 235), font=f)
        dr.text((x + 8, y + th + 30), f"{p['id']} · {flags}", fill=(160, 160, 165), font=_font(16))
    out = OUT / "catalogue.jpg"
    sheet.save(out, quality=86)
    print(out)
    return 0


def _palette_sheet(p, overlays, fresh, jobs_n, name=None):
    shot = {"lyrics": ("pop-fast", "pop-fast", 31.0, 2.0, 2.0),
            "icon": ("rap-fast", "rap-fast", 33.0, 2.0, 2.0),
            "none": ("german-rock", "german-rock", 44.0, 2.0, 2.0)}
    jobs = [(ov, pal) for ov in overlays for pal in [None] + list(PALETTES)]
    with ThreadPoolExecutor(jobs_n) as ex:
        res = list(ex.map(lambda j: render(p, j[0], PALETTES.get(j[1]) or [], shot[j[0]], fresh), jobs))
    rows = []
    for k, ov in enumerate(overlays):
        chunk = res[k * 9:(k + 1) * 9]
        rows.append([c[0] if c else None for c in chunk])
    rows = [[x for x in r if x] for r in rows]
    out = grid(rows, OUT / (name or f"universal_{p['id']}.jpg"),
               f"{p['name']}: own colours, then " + ", ".join(PALETTES), tile_w=360, row_labels=overlays)
    print(out)


def matrix_main(a):
    ps = [p for p in _pick(catalogue(), a.only) if p.get("universal") or a.only]
    for p in ps:
        _palette_sheet(p, ["lyrics", "icon", "none"], a.fresh, a.jobs)
    return 0


def palettes_main(a):
    ps = _pick(catalogue(), a.only)
    for p in ps:
        _palette_sheet(p, [a.overlay], a.fresh, a.jobs, name=f"palettes_{p['id']}.jpg")
    if not a.only:
        # every preset's palette row, stacked: out/looks/palettes_all.jpg
        from PIL import Image
        rows = [Image.open(OUT / f"palettes_{p['id']}.jpg").convert("RGB") for p in ps]
        w = max(r.width for r in rows)
        rows = [r.resize((w // 2, round(r.height * (w // 2) / r.width))) for r in rows]
        sheet = Image.new("RGB", (w // 2, sum(r.height for r in rows)), (12, 12, 14))
        y = 0
        for r in rows:
            sheet.paste(r, (0, y))
            y += r.height
        sheet.save(OUT / "palettes_all.jpg", quality=86)
        print(OUT / "palettes_all.jpg")
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("sheets", "overview", "matrix", "palettes"):
        s = sub.add_parser(name)
        s.add_argument("--only", default="")
        s.add_argument("--jobs", type=int, default=3)
        s.add_argument("--fresh", action="store_true")
        s.add_argument("--overlay", default="lyrics")
    a = ap.parse_args()
    return {"sheets": sheets_main, "overview": overview_main, "matrix": matrix_main,
            "palettes": palettes_main}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
