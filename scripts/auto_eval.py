#!/usr/bin/env python3
"""Evaluate Auto preset selection on real library tracks (read-only; no playback).

    .venv/bin/python scripts/auto_eval.py collect [--random 120 --seed 7] [--christmas]
    .venv/bin/python scripts/auto_eval.py rank [--date 2026-11-30] [--out research/auto-select-eval.md]

collect: picks library tracks through Music Assistant (``music/tracks/library_items``, ``music/item``,
``music/search``: read commands only), gathers song facts (portal/songinfo.py), finds lyrics (MA,
then LRCLIB, both cached) and builds the score the portal would send. Captured songs in
out/livecache/<slug>/ (audio.wav + score.json) are added with audio features. Everything is kept
in cache/auto_eval/ (git-ignored: scores hold lyrics).

rank: runs vizengine.auto_select over the collected set in listening order (variety penalties
apply as in a session), and writes a table (titles and artists only, never lyrics).
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import datetime as dt
import json
import random
import sys
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

STORE = ROOT / "cache" / "auto_eval"


def _shape(item: dict) -> dict:
    artists = [a.get("name") for a in item.get("artists") or [] if isinstance(a, dict) and a.get("name")]
    album = item.get("album") if isinstance(item.get("album"), dict) else {}
    return {"id": f"library:{item.get('item_id')}", "title": item.get("name") or "",
            "first_artist": artists[0] if artists else "", "artist": ", ".join(artists),
            "album": album.get("name"), "duration": float(item.get("duration") or 0) or None,
            "item_id": item.get("item_id"), "provider": item.get("provider") or "library",
            "media_type": "track", "_media_item": item}


async def collect(args) -> int:
    import aiohttp
    from portal.app import load_config, read_token
    from portal.lyrics import LyricsFetcher, lyrics_from_ma
    from portal.ma import MAClient
    from portal.score import build_score
    from portal.songinfo import gather

    cfg = load_config()
    token = read_token(cfg)
    client = MAClient(cfg["ma_url"], token, lambda *a: None)
    task = asyncio.create_task(client.run())
    for _ in range(100):
        if client.status == "connected":
            break
        await asyncio.sleep(0.1)
    if client.status != "connected":
        print("Music Assistant:", client.status, file=sys.stderr)
        return 1

    async def read(cmd, **kw):
        return await client.command(cmd, **kw)     # the read allow-list (portal/ma.py)

    total = await read("music/tracks/count")
    rng = random.Random(args.seed)
    offsets = sorted(rng.sample(range(int(total)), args.random)) if args.random else []
    items = []
    for off in offsets:
        got = await read("music/tracks/library_items", limit=1, offset=off)
        if got:
            items.append(got[0])
    if args.christmas:
        for q in ("christmas", "snow", "holiday"):
            res = await read("music/search", search_query=q, media_types=["track"], limit=12, library_only=True)
            items += list((res or {}).get("tracks") or [])[:8]
    seen, tracks = set(), []
    for it in items:
        if it.get("item_id") in seen:
            continue
        seen.add(it.get("item_id"))
        tracks.append(_shape(it))
    STORE.mkdir(parents=True, exist_ok=True)
    lyr = LyricsFetcher(ROOT / "cache" / "lyrics")
    done_path = STORE / "set.json"
    rows = [r for r in (json.loads(done_path.read_text("utf-8")) if done_path.is_file() else [])
            if not r.get("captured")]
    done = {r["track"]["id"] for r in rows}
    async with aiohttp.ClientSession(headers={"User-Agent": "tv-visualizer/0.1"}) as session:
        for n, tr in enumerate(tracks):
            if tr["id"] in done:
                continue
            info = await gather(tr, client, cache_dir=ROOT / "cache" / "songinfo", session=session)
            best = None
            try:
                plain, lrc = await client.get_lyrics(tr)
                best = lyrics_from_ma(lrc, plain)
            except Exception:
                best = None
            if best is None or best.tier != "word":
                try:
                    found = await lyr.lrclib(tr["first_artist"], tr["title"], tr["album"], tr["duration"])
                except Exception:
                    found = None
                if found is not None and (best is None or found.tier == "word"):
                    best = found
            public = {k: tr[k] for k in ("id", "title", "artist", "first_artist", "album", "duration")}
            score = build_score(public, best, None)
            score["info"] = info
            rows.append({"track": public, "score": score})
            done_path.write_text(json.dumps(rows, ensure_ascii=False), "utf-8")     # resumable
            print(f"{n + 1}/{len(tracks)} {tr['first_artist'][:24]} — {tr['title'][:40]}: "
                  f"tier {score['tier']}, families {list((info.get('families') or {}))[:3]}", flush=True)
    # captured songs: audio features from the PCM the engine was sent
    from vizengine import songaudio
    for d in sorted((ROOT / "out" / "livecache").glob("*/")):
        sp, wp, mp = d / "score.json", d / "audio.wav", d / "meta.json"
        if not (sp.is_file() and wp.is_file()):
            continue
        score = json.loads(sp.read_text("utf-8"))
        meta = json.loads(mp.read_text("utf-8")) if mp.is_file() else {}
        with wave.open(str(wp)) as w:
            pcm = np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float32) / 32768.0
            pcm = pcm.reshape(-1, w.getnchannels())
        feats = songaudio.features(pcm, 44100)
        tr = score.get("track") or {}
        tr.setdefault("title", meta.get("title"))
        tr.setdefault("artist", meta.get("artist"))
        tr["id"] = f"capture:{d.name}"
        info = await gather({**tr, "first_artist": (tr.get("artist") or "").split(",")[0]}, None,
                            cache_dir=ROOT / "cache" / "songinfo", session=None)
        info["audio"] = feats
        score["info"] = info
        rows.append({"track": tr, "score": score, "captured": True})
        print("capture", d.name, {k: feats.get(k) for k in ("bpm", "energy", "brightness")})
    (STORE / "set.json").write_text(json.dumps(rows, ensure_ascii=False), "utf-8")
    task.cancel()
    print(f"{len(rows)} tracks -> {STORE / 'set.json'}")
    return 0


def _fmt_fam(fams: dict) -> str:
    top = sorted(fams.items(), key=lambda kv: -kv[1])[:2]
    return ", ".join(f"{k} {v:.2f}" for k, v in top) or "-"


def rank(args) -> int:
    from vizengine import auto_select, presets

    rows = json.loads((STORE / "set.json").read_text("utf-8"))
    now = dt.datetime.fromisoformat(args.date)
    recent = []
    out = []
    for row in rows:
        score = row["score"]
        settings = {"overlay": args.overlay, "colors": args.colors.split(",") if args.colors else []}
        d = auto_select.choose(score, settings=settings, recent=list(recent), now=now,
                               audio=(score.get("info") or {}).get("audio"))
        alone = auto_select.choose(score, settings=settings, recent=None, now=now)
        prof = d["profile"]
        tags = presets.PRESETS_BY_ID[d["preset"]].get("tags") or {}
        recent.append({"preset": d["preset"], "album": score["track"].get("album"), "kind": tags.get("kind")})
        out.append((row, d, alone, prof))
    counts = collections.Counter(d["preset"] for _, d, _, _ in out)
    counts_alone = collections.Counter(a["preset"] for _, _, a, _ in out)
    kinds = collections.Counter((presets.PRESETS_BY_ID[d["preset"]].get("tags") or {}).get("kind") for _, d, _, _ in out)
    lines = [f"# Auto selection: evaluation ({len(out)} tracks, date {args.date}, overlay {args.overlay}"
             + (f", colours {args.colors}" if args.colors else "") + ")", "",
             "Generated by `scripts/auto_eval.py rank`. Titles and artists only. Picks are made in this order",
             "as one listening session (variety penalties apply); \"alone\" is the pick with no history.", "",
             "| # | Artist — Title | Year | Genre families | Energy | BPM | Lyrics | Pick | Alone | Reason |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for i, (row, d, alone, prof) in enumerate(out, 1):
        tr = row["track"]
        en = prof.get("energy")
        lyr = f"{prof.get('tier')} {prof['density']:.1f} w/s" if prof.get("has_lyrics") and prof.get("density") else (prof.get("tier") or "none")
        cap = " (audio)" if row.get("captured") else ""
        lines.append(f"| {i} | {(tr.get('artist') or '')[:28]} — {(tr.get('title') or '')[:40]}{cap} | {prof.get('year') or ''} | "
                     f"{_fmt_fam(prof.get('families') or {})} | {'' if en is None else f'{en:.2f}'} | "
                     f"{'' if not prof.get('tempo_bpm') else round(prof['tempo_bpm'])} | {lyr} | {d['preset']} | "
                     f"{'' if alone['preset'] == d['preset'] else alone['preset']} | {d['reason']} |")
    lines += ["", "## Distribution", "", "| Preset | Session | Alone |", "|---|---|---|"]
    for p in presets.PRESETS:
        lines.append(f"| {p['id']} | {counts.get(p['id'], 0)} | {counts_alone.get(p['id'], 0)} |")
    lines += ["", f"Kinds (session): {dict(kinds)}", ""]
    Path(args.out).write_text("\n".join(lines) + "\n", "utf-8")
    print("\n".join(lines[-len(presets.PRESETS) - 6:]))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect")
    c.add_argument("--random", type=int, default=120)
    c.add_argument("--seed", type=int, default=7)
    c.add_argument("--christmas", action="store_true")
    r = sub.add_parser("rank")
    r.add_argument("--date", default="2026-11-30T20:00")
    r.add_argument("--overlay", default="lyrics")
    r.add_argument("--colors", default="")
    r.add_argument("--out", default=str(ROOT / "out" / "auto-select-eval.md"))
    args = ap.parse_args()
    if args.cmd == "collect":
        return asyncio.run(collect(args))
    return rank(args)


if __name__ == "__main__":
    sys.exit(main())
