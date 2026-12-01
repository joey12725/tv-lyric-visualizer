#!/usr/bin/env python3
"""Capture a real song the way the engine receives it, for offline work on the looks.

    .venv/bin/python scripts/capture_song.py 1 2 3            # built-in tracks (see play_test.py builtin)
    .venv/bin/python scripts/capture_song.py all --seconds 120
    .venv/bin/python scripts/capture_song.py 1123 --seconds 0   # a library track id, the whole track

Plays each track on the silent "Visualizer Preview" player (through scripts/play_test.py, so no
other player can be touched), runs the portal's own logic with the engine replaced by a recorder,
and writes to out/livecache/<slug>/ :

    audio.wav    the PCM the engine was sent, 44.1 kHz stereo, first sample at song time zero
    score.json   the last score the portal sent the engine (lyrics, tier, sections, beats)
    meta.json    title, artist, duration, lyric tier and source, what was captured, timing checks

Then:  .venv/bin/python -m vizengine.render --song out/livecache/<slug> --look marquee --stills ...

Music Assistant delivers the audio in real time (about 12 s ahead, no faster), so a capture takes
as long as the music it records. Only one process can be the "Visualizer Preview" player: a
running portal hands it over for the duration (its page shows synthetic audio meanwhile) and takes
it back when the capture ends.

out/ is not in version control. The files contain lyrics and music: keep them there.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
import unicodedata
import wave
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import play_test  # noqa: E402
from portal.app import Portal, load_config  # noqa: E402
from vizengine.audio import SR, PCMStore  # noqa: E402

OUT = ROOT / "out" / "livecache"


def slugify(artist: str, title: str) -> str:
    text = unicodedata.normalize("NFKD", f"{artist} {title}").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "track"


class Recorder:
    """Stands where the engine's control pipe is and keeps what arrives for one track."""

    def __init__(self, portal: Portal) -> None:
        self.portal = portal
        self.reset()

    def reset(self) -> None:
        self.store = PCMStore(max_seconds=3600)
        self.score: dict[str, Any] | None = None
        self.score_source: str | None = None
        self.transports = 0
        self.pcm_messages = 0
        self.first_pcm_t: float | None = None
        self.last_pcm_end = 0.0

    def send(self, msg: dict[str, Any]) -> bool:
        kind = msg.get("type")
        if kind == "pcm":
            self.pcm_messages += 1
            self.store.write_message(dict(msg, track_id=None))
            if self.first_pcm_t is None:
                self.first_pcm_t = float(msg["t"])
            self.last_pcm_end = max(self.last_pcm_end, float(msg["t"]) + len(msg["b64"]) * 3 / 4 / 4 / msg["rate"])
        elif kind == "score" and msg.get("score"):
            self.score = msg["score"]
            self.score_source = self.portal.lyrics_source   # set just before the score is sent
        elif kind == "transport":
            self.transports += 1
        return True

    def covered(self) -> list[list[float]]:
        """Stretches of song time that hold real audio, to 0.1 s."""
        spans: list[list[float]] = []
        if not self.store.span():
            return spans
        t, end = 0.0, self.store.span()[1]
        while t < end:
            _, cov = self.store.read(t, t + 0.1)
            if cov > 0.5:
                if spans and abs(spans[-1][1] - t) < 1e-6:
                    spans[-1][1] = round(t + 0.1, 1)
                else:
                    spans.append([round(t, 1), round(t + 0.1, 1)])
            t = round(t + 0.1, 1)
        return spans

    def write_wav(self, path: Path) -> float:
        end = self.store.span()[1] if self.store.span() else 0.0
        pcm, _ = self.store.read(0.0, end)
        last = np.flatnonzero(np.abs(pcm).max(axis=1) > 0)
        pcm = pcm[: int(last[-1]) + 1] if len(last) else pcm[:0]
        with wave.open(str(path), "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(SR)
            w.writeframes(np.clip(np.round(pcm * 32767.0), -32768, 32767).astype("<i2").tobytes())
        return len(pcm) / SR


async def stop_preview() -> None:
    async with play_test.connect() as remote:
        pid = play_test.check_target(await remote.read("players/all"))
        await remote.queue_command("player_queues/stop", pid)
        await remote.queue_command("player_queues/clear", pid)


async def capture_one(portal: Portal, rec: Recorder, what: str, seconds: float) -> dict[str, Any] | None:
    async with play_test.connect() as remote:
        pid = play_test.check_target(await remote.read("players/all"))
        track = await play_test.resolve(remote, what)
        title, artist = track["name"], play_test.artist_of(track)
        print(f"capturing: {artist} - {title} ({int(track.get('duration') or 0)} s)", flush=True)
        rec.reset()
        for attempt in (1, 2, 3):           # Music Assistant's own request to Plex fails now and then
            try:
                await remote.queue_command("player_queues/play_media", pid, media=track["uri"], option="replace")
                break
            except RuntimeError as err:
                print(f"  Music Assistant could not start it (try {attempt}): {str(err)[:120]}", flush=True)
                if attempt == 3:
                    return None
                await asyncio.sleep(3.0)
    started = time.time()
    checks: list[float] = []
    want = float(track.get("duration") or 0) if seconds <= 0 else seconds
    try:
        while True:
            await asyncio.sleep(1.0)
            now = time.time()
            if portal.track is None or portal.track.get("title") != title:
                if now - started > 20:
                    print("  the portal never saw the track start; skipping", flush=True)
                    return None
                continue
            if portal.playing and portal.anchor is not None and int(now - started) % 10 == 0:
                # the portal's song clock against a fresh position read from Music Assistant
                queue = await portal.ma.command("player_queues/get", queue_id=pid)
                playing, position, at, _ = portal.ma.position(queue)
                if playing and (queue.get("current_item") or {}).get("queue_item_id") == portal.track["id"]:
                    checks.append((time.time() - portal.anchor) - (position + time.time() - at))
            position = now - portal.anchor if portal.anchor is not None and portal.playing else 0.0
            if rec.last_pcm_end >= want - 0.5 or position >= want + 1.0 or (now - started > 30 and not portal.playing):
                break
            if now - started > want + 60:
                break
        for _ in range(40):     # the LRCLIB lookup may still be running
            if portal.score_state != "searching" and rec.score is not None:
                break
            await asyncio.sleep(0.5)
    finally:
        await stop_preview()
    score = rec.score
    if score is None:
        print("  no score was built; skipping", flush=True)
        return None
    folder = OUT / slugify(artist, title)
    folder.mkdir(parents=True, exist_ok=True)
    length = rec.write_wav(folder / "audio.wav")
    (folder / "score.json").write_text(json.dumps(score, ensure_ascii=False), "utf-8")
    preview = portal.sendspin.describe() if portal.sendspin else {}
    words = sum(len(line.get("words") or []) for line in score.get("lines") or [])
    meta = {
        "title": title, "artist": artist, "album": (portal.track or {}).get("album") if portal.track else None,
        "duration": track.get("duration"), "library_item_id": track.get("item_id"),
        "lyric_tier": score.get("tier"), "lyric_source": rec.score_source,
        "lines": len(score.get("lines") or []), "words": words, "sections": len(score.get("sections") or []),
        "beats": len(score.get("beats") or []), "bpm": score.get("bpm"),
        "audio_seconds": round(length, 2), "audio_covered": rec.covered(), "sample_rate": SR,
        "first_audio_song_time": rec.first_pcm_t, "pcm_messages": rec.pcm_messages, "relocks": preview.get("relocks"),
        "transport_vs_ma_position_ms": [round(c * 1000, 1) for c in checks],
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "source": "Music Assistant, Plex provider, Sendspin player",
    }
    (folder / "meta.json").write_text(json.dumps(meta, indent=1, ensure_ascii=False), "utf-8")
    print(f"  -> {folder.relative_to(ROOT)}: {length:.0f} s of audio from song time {rec.first_pcm_t}, "
          f"tier {meta['lyric_tier']} ({meta['lyric_source']}), {meta['lines']} lines", flush=True)
    return meta


async def run(args: argparse.Namespace) -> int:
    cfg = load_config()
    portal = Portal(cfg, "fake")
    if not portal.token:
        print("no Music Assistant token (config/ma_token)", file=sys.stderr)
        return 1
    rec = Recorder(portal)
    portal.engine.send = rec.send          # the engine is never started; its messages are recorded
    portal._start_ma()
    if portal.sendspin is not None:
        portal.sendspin.claim = True       # a running portal hands the player over until we are done
    if portal.sendspin is None:
        print("the silent player is switched off in the config (\"sendspin\": false)", file=sys.stderr)
        return 1
    portal.sendspin.exact_start = True     # a recording: wait for the exact position, keep every sample
    done: list[dict[str, Any]] = []
    try:
        last: Exception | None = None
        for _ in range(60):                 # a running portal needs a moment to hand the player over
            if portal.sendspin.connected:
                break
            await asyncio.sleep(0.5)
        else:
            print(f"could not become the silent player: {portal.sendspin.status} ({portal.sendspin.detail})",
                  file=sys.stderr)
            return 2
        for _ in range(30):                 # the silent player takes a moment to appear in MA
            await asyncio.sleep(0.5)
            try:
                async with play_test.connect() as remote:
                    play_test.check_target(await remote.read("players/all"))
                last = None
                break
            except play_test.Refused as err:
                last = err
        if last is not None:
            print(f"refused: {last}", file=sys.stderr)
            return 2
        wanted = [str(n) for n in range(1, len(play_test.BUILTIN) + 1)] if args.tracks == ["all"] else args.tracks
        for what in wanted:
            try:
                meta = await capture_one(portal, rec, what, args.seconds)
            except play_test.Refused as err:
                print(f"refused: {err}", file=sys.stderr)
                continue
            if meta:
                done.append(meta)
            await asyncio.sleep(2.0)
    finally:
        await portal.stop(None)
    print(f"{len(done)} captured")
    return 0 if done else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Capture songs from the silent preview player into out/livecache/.")
    ap.add_argument("tracks", nargs="+", help="'all', built-in numbers, library track ids or titles")
    ap.add_argument("--seconds", type=float, default=110.0, help="song seconds to capture per track; 0 = whole track")
    args = ap.parse_args()
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
