"""Frame proof for a TV that cannot screenshot its video plane.

The hub keeps the Annex-B access units it sent, asks the TV which one is on
screen, and decodes that picture to ``out/proof/<room>/``.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .hub_api import PREVIEW_ROOM, canonical_room

ROOT = Path(__file__).resolve().parents[1]
PROOF_ROOT = ROOT / "out" / "proof"
PROOF_WINDOW_S = 4.0
PROOF_MAX_BYTES = 64 * 1024 * 1024
PROOF_KEEP = 50
PROOF_DECODE_S = 10.0

_PROOF_NAME = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}\.\d{6}Z-e\d+--?\d+\.png\Z"
)


@dataclass(frozen=True)
class KeptAU:
    """One access unit the hub has handed to a TV."""

    epoch: int
    media_us: int
    show_us: int
    keyframe: bool
    payload: bytes
    codec: str
    width: int
    height: int
    sent_at: float


def _nbytes(rows: list[KeptAU]) -> int:
    return sum(len(au.payload) for au in rows)


class FrameRing:
    """Access units from the last few seconds, always opening on a keyframe.

    A frame inside the window keeps the keyframe that starts its GOP, even when
    that keyframe is slightly older than the window. The byte cap drops whole
    GOPs from the front and never splits one.
    """

    def __init__(self, window_s: float = PROOF_WINDOW_S, max_bytes: int = PROOF_MAX_BYTES) -> None:
        self.window_s = float(window_s)
        self.max_bytes = int(max_bytes)
        self._aus: list[KeptAU] = []

    @property
    def aus(self) -> tuple[KeptAU, ...]:
        return tuple(self._aus)

    def add(self, au: KeptAU, now: float | None = None) -> None:
        self._aus.append(au)
        self.trim(au.sent_at if now is None else now)

    def trim(self, now: float) -> None:
        aus = self._aus
        if not aus:
            return
        cutoff = now - self.window_s
        first = next((i for i, au in enumerate(aus) if au.sent_at >= cutoff), None)
        if first is None:
            self._aus = []
            return
        epoch = aus[first].epoch
        start = first
        while start > 0 and not (aus[start].keyframe and aus[start].epoch == epoch):
            start -= 1
        if not (aus[start].keyframe and aus[start].epoch == epoch):
            start = next((i for i in range(first, len(aus)) if aus[i].keyframe), len(aus))
        aus = aus[start:]
        while aus and _nbytes(aus) > self.max_bytes:
            nxt = next((i for i in range(1, len(aus)) if aus[i].keyframe), None)
            if nxt is None:
                break
            aus = aus[nxt:]
        self._aus = aus

    def lookup(self, epoch: int, media_us: int) -> tuple[KeptAU | None, list[KeptAU]]:
        """The exact access unit, and the slice from its keyframe through it.

        The slice is empty when the unit is there but its keyframe is not, which
        the caller reports as a failed decode.
        """
        for index, au in enumerate(self._aus):
            if au.epoch != epoch or au.media_us != media_us:
                continue
            start = index
            while start > 0 and not (self._aus[start].keyframe and self._aus[start].epoch == epoch):
                start -= 1
            if not (self._aus[start].keyframe and self._aus[start].epoch == epoch):
                return au, []
            return au, list(self._aus[start:index + 1])
        return None, []


def proof_filename(when: float, epoch: int, media_us: int) -> str:
    """UTC clock time, then the epoch and media timestamp."""
    stamp = datetime.fromtimestamp(when, timezone.utc).strftime("%Y-%m-%dT%H-%M-%S.%fZ")
    return f"{stamp}-e{int(epoch)}-{int(media_us)}.png"


def proof_name_ok(name: str) -> bool:
    """A generated proof file name: no directories, no extra suffix."""
    if not name or name != Path(name).name:
        return False
    return _PROOF_NAME.match(name) is not None


def proof_file(room: str, name: str, root: Path | None = None) -> Path | None:
    """The PNG path for this room, or None when the name could leave the directory."""
    canonical = canonical_room(room)
    if canonical is None or canonical == PREVIEW_ROOM or not proof_name_ok(name):
        return None
    base = (root if root is not None else PROOF_ROOT).joinpath(canonical).resolve()
    path = (base / name).resolve()
    if path.parent != base:
        return None
    return path


def prune_proofs(room: str, keep: int = PROOF_KEEP, root: Path | None = None) -> None:
    """Leave the newest ``keep`` PNGs in the room directory, and their sidecars."""
    canonical = canonical_room(room)
    if canonical is None:
        return
    directory = (root if root is not None else PROOF_ROOT) / canonical
    if not directory.is_dir():
        return
    pngs = sorted(directory.glob("*.png"), key=lambda item: item.name)
    if len(pngs) <= keep:
        return
    for old in pngs[:len(pngs) - keep]:
        old.unlink(missing_ok=True)
        old.with_suffix(".json").unlink(missing_ok=True)


def decode_annexb(blob: bytes, codec: str, dest: Path, timeout: float = PROOF_DECODE_S) -> None:
    """Decode Annex-B and keep the last picture. Runs in a worker thread."""
    fmt = "hevc" if codec == "hevc" else "h264"
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
             "-f", fmt, "-i", "pipe:0", "-update", "1", str(dest)],
            input=blob, capture_output=True, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("ffmpeg timed out") from exc
    except OSError as exc:
        raise RuntimeError(str(exc)) from exc
    if proc.returncode != 0 or not dest.is_file() or dest.stat().st_size < 8:
        detail = (proc.stderr or b"").decode("utf-8", "replace").strip()
        raise RuntimeError(detail or f"ffmpeg exited {proc.returncode}")
