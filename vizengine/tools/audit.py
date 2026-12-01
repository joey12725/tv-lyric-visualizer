"""Motion audit for one preset: a 30 fps clip and dense frame sheets of a passage, offline.

    .venv/bin/python -m vizengine.tools.audit --preset ID --song SLUG|demo --start 30 --seconds 8
        [--overlay lyrics|icon|none] [--colors "#a,#b,#c,#d"] [--audio real|meta|idle]
        [--every 3] [--width 960] [--height 540] [--out out/audit] [--mp4]

Every frame of the passage is rendered at the engine's frame rate exactly as the real-time loop
would draw it (same springs, same dt), so a sheet of every third frame shows the motion that a
viewer sees: word entrances, joins, releases, emphasis, icon bounces and section changes.

``--audio`` picks what the visuals listen to:
    real   the captured song's audio (default)
    meta   metadata only: the score (lyrics, beats) but no audio, so the engine's tempo-driven
           synthetic stand-in drives the picture (what the hub does for a room it cannot hear)
    idle   nothing playing: no song, no score, the transport stopped

Writes <out>/<preset>_<song>_<start>_<overlay>_<audio>[_pal].jpg (sheet; 8 frames per row, a time
label on each) and, with --mp4, the same name .mp4 (libx264, for a person to watch).
The sheets show lyric text, so they stay in out/ (not in git).

    .venv/bin/python -m vizengine.tools.audit suite [--only id,id] [--jobs 4] [--colors ...]
        one sheet per preset, out/audit/suite_<id>.jpg: a row of 8 frames 0.4 s apart across a
        section change on each of SUITE (lyrics on the demo and four real songs, the icon, nothing,
        metadata-only audio, idle). Small tiles on purpose: words that read there read on a sofa.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent


# (label, song, start, overlay, audio): each row starts 1.4 s before a section change
# Songs other than "demo" are your own captures: folders in out/livecache (scripts/capture_song.py),
# renamed to these slugs. Pick songs of different character; none are shipped.
SUITE = [
    ("demo lyrics", "demo", 32.2, "lyrics", "real"),
    ("pop lyrics", "pop-fast", 25.6, "lyrics", "real"),
    ("german lyrics", "german-rock", 56.6, "lyrics", "real"),
    ("dream-pop lyrics", "dream-pop", 27.6, "lyrics", "real"),
    ("rap lyrics", "rap-fast", 66.6, "lyrics", "real"),
    ("kpop icon", "kpop", 35.6, "icon", "real"),
    ("dance none", "dance", 63.6, "none", "real"),
    ("pop meta-only", "pop-fast", 25.6, "lyrics", "meta"),
    ("idle", "demo", 3.0, "none", "idle"),
]


def suite(argv):
    from concurrent.futures import ThreadPoolExecutor
    from PIL import Image, ImageDraw
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--colors", default="")
    ap.add_argument("--every", type=int, default=12)
    ap.add_argument("--tile", type=int, default=320)
    ap.add_argument("--out", default=str(ROOT / "out" / "audit"))
    ap.add_argument("--tag", default="")
    a = ap.parse_args(argv)
    sys.path.insert(0, str(ROOT))
    from vizengine import presets
    ids = [s.strip() for s in a.only.split(",") if s.strip()] or [p["id"] for p in presets.PRESETS]
    tmp = Path(a.out) / "_rows"
    jobs = []
    for pid in ids:
        for k, (label, song, start, ov, audio) in enumerate(SUITE):
            name = f"{pid}{a.tag}_{k}"
            cmd = [sys.executable, "-m", "vizengine.tools.audit", "--preset", pid, "--song", song,
                   "--start", str(start), "--seconds", str(8 * a.every / 30.0), "--overlay", ov,
                   "--audio", audio, "--every", str(a.every), "--cols", "8", "--tile", str(a.tile),
                   "--out", str(tmp), "--name", name, "--colors", a.colors]
            jobs.append((pid, k, label, cmd, tmp / f"{name}.jpg"))

    def run(j):
        r = subprocess.run(j[3], cwd=ROOT, capture_output=True, text=True, timeout=900)
        if r.returncode != 0:
            print(f"[audit] {j[0]} {j[2]}: exit {r.returncode}\n{r.stderr[-800:]}", file=sys.stderr)
        return j
    with ThreadPoolExecutor(a.jobs) as ex:
        list(ex.map(run, jobs))
    lab = 130
    for pid in ids:
        rows = [j for j in jobs if j[0] == pid]
        ims = [Image.open(j[4]) if j[4].is_file() else None for j in rows]
        w = max((im.width for im in ims if im), default=8 * a.tile)
        h = max((im.height for im in ims if im), default=180)
        sheet = Image.new("RGB", (lab + w, 40 + h * len(rows)), (12, 12, 14))
        d = ImageDraw.Draw(sheet)
        name = presets.get_preset(pid)["name"]
        d.text((8, 8), f"{pid}: {name}{'  colours ' + a.colors if a.colors else ''}", fill=(240, 240, 240))
        for i, (j, im) in enumerate(zip(rows, ims)):
            d.text((6, 40 + i * h + h // 2 - 6), j[2], fill=(220, 220, 220))
            if im:
                sheet.paste(im, (lab, 40 + i * h))
        p = Path(a.out) / f"suite_{pid}{a.tag}.jpg"
        sheet.save(p, quality=86)
        print(p)
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "suite":
        return suite(argv[1:])
    ap = argparse.ArgumentParser()
    ap.add_argument("--preset", required=True)
    ap.add_argument("--song", default="demo")
    ap.add_argument("--start", type=float, default=30.0)
    ap.add_argument("--seconds", type=float, default=8.0)
    ap.add_argument("--overlay", default="lyrics", choices=("lyrics", "icon", "none"))
    ap.add_argument("--colors", default="")
    ap.add_argument("--audio", default="real", choices=("real", "meta", "idle"))
    ap.add_argument("--every", type=int, default=3, help="sheet: every Nth frame")
    ap.add_argument("--cols", type=int, default=8)
    ap.add_argument("--tile", type=int, default=400)
    ap.add_argument("--width", type=int, default=960)
    ap.add_argument("--height", type=int, default=540)
    ap.add_argument("--preroll", type=float, default=6.0)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--out", default=str(ROOT / "out" / "audit"))
    ap.add_argument("--name", default="")
    ap.add_argument("--mp4", action="store_true")
    ap.add_argument("--milk", default="", help="lock visual A to this .milk file (pool candidates)")
    a = ap.parse_args(argv)

    colors = [c.strip() for c in a.colors.split(",") if c.strip()]
    settings = {"preset": a.preset, "overlay": a.overlay, "colors": colors, "brightness": 0.5}
    os.environ["VIZ_SETTINGS"] = json.dumps(settings)
    if a.overlay == "icon":
        os.environ["VIZ_OVERLAY"] = "icons"

    sys.path.insert(0, str(ROOT))
    from PIL import Image, ImageDraw
    from vizengine import presets
    from vizengine.render import Engine, parse_args

    look = presets.get_preset(a.preset)["look"]
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    args = ["--look", look, "--width", str(a.width), "--height", str(a.height),
            "--stills", str(out / "_tmp"), "--seed", str(a.seed), "--no-control"]
    if a.audio != "idle":
        args += ["--demo"] if a.song == "demo" else ["--song", str(ROOT / "out" / "livecache" / a.song)]
    if a.overlay != "lyrics":
        args.append("--no-lyrics")
    if a.milk:
        args += ["--preset", a.milk]
    e = Engine(parse_args(args))
    if a.audio == "meta":
        e.feed.store.clear(e.feed.store.track_id)      # keep the score, drop the audio
    fps = e.fps
    period = e.period
    duration = e.demo.duration if (e.mode == "demo" and e.demo is not None) else None
    f_start = int(round(a.start * fps))
    f_end = f_start + int(round(a.seconds * fps))
    first = max(0, f_start - int(round(a.preroll * fps)))
    buf = bytearray(e.w * e.h * 4)
    tag = a.name or f"{a.preset}_{a.song}_{int(a.start)}_{a.overlay}_{a.audio}" + ("_pal" if colors else "")
    ff = None
    if a.mp4:
        ff = subprocess.Popen(["ffmpeg", "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgba",
                               "-s", f"{e.w}x{e.h}", "-r", str(fps), "-i", "-", "-c:v", "libx264", "-crf", "20",
                               "-pix_fmt", "yuv420p", str(out / f"{tag}.mp4")], stdin=subprocess.PIPE)
    tiles = []
    th = round(a.tile * e.h / e.w)
    for f in range(first, f_end):
        song_t = f * period
        if duration:
            song_t %= duration
        media_t = (f - first) * period
        e.render_frame(media_t, song_t, a.audio != "idle", {})
        if f < f_start:
            continue
        need_tile = (f - f_start) % a.every == 0
        if not (need_tile or ff):
            continue
        e.readback.read_now(e.out.fbo, buf)
        if ff:
            ff.stdin.write(bytes(buf))
        if need_tile:
            img = Image.frombuffer("RGBX", (e.w, e.h), bytes(buf), "raw", "RGBX", 0, 1).convert("RGB")
            img = img.resize((a.tile, th), Image.BILINEAR)
            ImageDraw.Draw(img).text((4, 2), f"{f / fps:.2f}", fill=(255, 255, 0))
            tiles.append(img)
    if ff:
        ff.stdin.close()
        ff.wait()
    cols = min(a.cols, max(1, len(tiles)))
    rows = (len(tiles) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * a.tile, rows * th))
    for i, t in enumerate(tiles):
        sheet.paste(t, ((i % cols) * a.tile, (i // cols) * th))
    p = out / f"{tag}.jpg"
    sheet.save(p, quality=85)
    st = e._stage("status") or {}
    print(f"{p}  A={e.deck_a.label!r} limiter={st.get('limiter')}")
    e.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
