#!/usr/bin/env python3
"""Read-only coverage of library tracks: families, year, mood. No playback and no lyrics.

    .venv/bin/python scripts/songinfo_probe.py --limit 40 --offset 0

Music Assistant is only asked for ``music/tracks/library_items`` and ``music/item``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import sys
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from portal.app import load_config, read_token  # noqa: E402
from portal.ma import MAClient  # noqa: E402
from portal.songinfo import USER_AGENT, gather  # noqa: E402


def shape(item: dict) -> dict:
    artists = [a.get("name") for a in item.get("artists") or [] if isinstance(a, dict) and a.get("name")]
    album = item.get("album") if isinstance(item.get("album"), dict) else {}
    return {
        "title": item.get("name") or "",
        "first_artist": artists[0] if artists else "",
        "artist": ", ".join(artists),
        "album": album.get("name") if isinstance(album, dict) else None,
        "duration": item.get("duration"),
        "item_id": item.get("item_id"),
        "provider": item.get("provider") or "library",
        "media_type": item.get("media_type") or "track",
    }


async def run(limit: int, offset: int) -> int:
    cfg = load_config()
    token = read_token(cfg)
    if not token:
        print("no Music Assistant token (config/ma_token)", file=sys.stderr)
        return 1
    client = MAClient(cfg["ma_url"], token, lambda *a: None)
    task = asyncio.create_task(client.run())
    try:
        for _ in range(100):
            if client.status == "connected":
                break
            if client.status in {"auth_failed", "no_token"}:
                break
            await asyncio.sleep(0.1)
        if client.status != "connected":
            print(f"music assistant {client.status}", file=sys.stderr)
            return 1
        raw = await client.command("music/tracks/library_items", limit=limit, offset=offset)
        tracks = [item for item in (raw or []) if isinstance(item, dict)][:limit]
        cache = ROOT / "cache" / "songinfo"
        counts = {name: 0 for name in (
            "n", "genre", "genre_ma", "genre_mb", "year", "mood", "families",
            "ma_ok", "ma_none", "ma_error", "ma_off",
            "mb_ok", "mb_none", "mb_skipped", "mb_offline", "mb_error")}
        timeout = aiohttp.ClientTimeout(total=5)
        async with aiohttp.ClientSession(headers={"User-Agent": USER_AGENT}, timeout=timeout) as session:
            for item in tracks:
                track = shape(item)
                info = await gather(track, client, cache_dir=cache, session=session)
                sources = info.get("sources") or {}
                families = info.get("families") or {}
                fam = ",".join(f"{name}:{weight:.2f}" for name, weight in families.items()) or "-"
                moods = ",".join((info.get("moods") or [])[:8]) or "-"
                year = info.get("year") or "-"
                artist = (track["first_artist"] or "?")[:60]
                title = (track["title"] or "?")[:80]
                print(f"{artist} — {title} | {fam} | {year} | {moods} | "
                      f"ma={sources.get('ma')} mb={sources.get('musicbrainz')}", flush=True)
                counts["n"] += 1
                if info.get("genres"):
                    counts["genre"] += 1
                if info.get("genres") and sources.get("musicbrainz") == "skipped":
                    counts["genre_ma"] += 1
                if info.get("genres") and sources.get("musicbrainz") == "ok":
                    counts["genre_mb"] += 1
                if info.get("year"):
                    counts["year"] += 1
                if info.get("moods"):
                    counts["mood"] += 1
                if families:
                    counts["families"] += 1
                ma_key = f"ma_{sources.get('ma')}"
                mb_key = f"mb_{sources.get('musicbrainz')}"
                if ma_key in counts:
                    counts[ma_key] += 1
                if mb_key in counts:
                    counts[mb_key] += 1
        print("---")
        print(f"tracks {counts['n']}")
        print(f"any_genre {counts['genre']}")
        print(f"genre_from_ma {counts['genre_ma']}")
        print(f"genre_from_musicbrainz {counts['genre_mb']}")
        print(f"year {counts['year']}")
        print(f"mood {counts['mood']}")
        print(f"families {counts['families']}")
        print("sources ma_ok {ma_ok} ma_none {ma_none} ma_error {ma_error} ma_off {ma_off} "
              "mb_ok {mb_ok} mb_none {mb_none} mb_skipped {mb_skipped} mb_offline {mb_offline} "
              "mb_error {mb_error}".format(**counts))
        return 0 if counts["n"] else 1
    except Exception as err:
        text = f"{type(err).__name__}: {err}"
        if token and token in text:
            text = text.replace(token, "***")
        print(f"failed: {text}", file=sys.stderr)
        return 1
    finally:
        await client.stop()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only genre coverage for library tracks. Prints no lyrics.")
    parser.add_argument("--limit", type=int, default=40)
    parser.add_argument("--offset", type=int, default=0)
    args = parser.parse_args(argv)
    return asyncio.run(run(max(1, args.limit), max(0, args.offset)))


if __name__ == "__main__":
    sys.exit(main())
