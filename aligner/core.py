"""Word timing from known lyrics and the song's audio (forced alignment).

Runs in its own virtualenv (``.venv-align``: torch, torchaudio, demucs, uroman), never inside the
portal or the render engine. Two models:

* Demucs ``htdemucs`` takes the vocals out of the mix. The aligner below was trained on speech;
  on a full band it places words badly, on the vocal stem well.
* torchaudio's ``MMS_FA`` (wav2vec2, multilingual, 20 ms frames) with a "star" token that soaks up
  audio the words do not cover (breaths, ad-libs, the band leaking through).

One line is aligned at a time, in a window from a little before its LRC start to a little after
the next line's start. That keeps every call small (a few seconds of audio), tolerates LRC stamps
that are off by up to about a second, and lets lines be aligned as soon as their audio is in.

Words are romanised for the aligner's alphabet (a-z and the apostrophe): accents dropped, Hangul
and kana through ``uroman``. A word with nothing left (a number, "&") is placed between its
neighbours afterwards.
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass

import numpy as np
import torch
import torchaudio

SR = 16000                 # the aligner's rate
FRAME = 0.02               # one MMS_FA emission frame
PRE = 1.2                  # seconds of audio before the line's stamp
POST = 0.8                 # seconds after the next line's stamp
MAX_WINDOW = 16.0

_KEEP = re.compile(r"[^a-z']+")
_NUM = {"0": "zero", "1": "one", "2": "two", "3": "three", "4": "four", "5": "five", "6": "six",
        "7": "seven", "8": "eight", "9": "nine"}


@dataclass
class Word:
    t: float
    e: float
    score: float          # mean frame probability of the word's letters, 0..1


def pick_device(want: str = "auto") -> str:
    if want == "cpu":
        return "cpu"
    if want in ("cuda", "auto") and torch.cuda.is_available():
        return "cuda"
    return "cpu"


class Aligner:
    def __init__(self, device: str = "auto", separate: bool = True, threads: int = 4) -> None:
        torch.set_num_threads(max(1, threads))
        self.device = pick_device(device)
        bundle = torchaudio.pipelines.MMS_FA
        self.model = bundle.get_model(with_star=True).to(self.device).eval()
        self.dict = bundle.get_dict(star="*")
        self.star = self.dict["*"]
        self.demucs = None
        if separate:
            from demucs.pretrained import get_model
            self.demucs = get_model("htdemucs").to(self.device).eval()
            self.vocal_idx = self.demucs.sources.index("vocals")
        self._uroman = None

    # -- text -------------------------------------------------------------------------------
    def romanise(self, word: str) -> str:
        w = word.lower().replace("ß", "ss").replace("’", "'").replace("&", "and")
        if any(ord(c) > 0x24F for c in w):          # beyond Latin Extended: Hangul, kana, Cyrillic...
            if self._uroman is None:
                import uroman
                self._uroman = uroman.Uroman()
            w = self._uroman.romanize_string(w).lower()
        w = "".join(c for c in unicodedata.normalize("NFKD", w) if not unicodedata.combining(c))
        w = "".join(_NUM.get(c, c) for c in w)
        w = _KEEP.sub("", w).strip("'")
        return w

    # -- audio ------------------------------------------------------------------------------
    @torch.inference_mode()
    def vocals(self, audio: np.ndarray, rate: int) -> np.ndarray:
        """Mono vocal stem at 16 kHz from float audio shaped (channels, samples)."""
        x = torch.from_numpy(np.ascontiguousarray(audio, dtype=np.float32))
        if x.dim() == 1:
            x = x[None]
        if self.demucs is None:
            mono = x.mean(0, keepdim=True)
            return torchaudio.functional.resample(mono, rate, SR)[0].numpy()
        sr = self.demucs.samplerate
        if x.shape[0] == 1:
            x = x.repeat(2, 1)
        x = x[:2]
        if rate != sr:
            x = torchaudio.functional.resample(x, rate, sr)
        from demucs.apply import apply_model
        ref = x.mean(0)
        mu, sd = float(ref.mean()), float(ref.std()) + 1e-8
        out = apply_model(self.demucs, ((x - mu) / sd)[None].to(self.device), device=self.device,
                          split=True, overlap=0.1, progress=False, num_workers=0)[0]
        voc = out[self.vocal_idx] * sd + mu
        mono = voc.mean(0, keepdim=True).float().cpu()
        return torchaudio.functional.resample(mono, sr, SR)[0].numpy()

    @torch.inference_mode()
    def emission(self, wave16: np.ndarray) -> torch.Tensor:
        x = torch.from_numpy(np.ascontiguousarray(wave16, dtype=np.float32))[None].to(self.device)
        em, _ = self.model(x)
        return em[0].float().cpu()

    # -- alignment --------------------------------------------------------------------------
    def align_words(self, em: torch.Tensor, words: list[str], t0: float) -> list[Word | None]:
        """Place ``words`` in an emission whose first frame is at song time ``t0``."""
        roman = [self.romanise(w) for w in words]
        keep = [i for i, r in enumerate(roman) if r]
        if not keep:
            return [None] * len(words)
        tokens = [self.star]
        bounds = []
        for i in keep:
            ids = [self.dict[c] for c in roman[i]]
            bounds.append((len(tokens), len(tokens) + len(ids)))
            tokens.extend(ids)
        tokens.append(self.star)
        frames = em.shape[0]
        if frames < len(tokens) * 2:
            return [None] * len(words)
        logp = torch.log_softmax(em, dim=-1)
        targets = torch.tensor([tokens], dtype=torch.int32)
        ali, scores = torchaudio.functional.forced_align(logp[None], targets, blank=0)
        ali, scores = ali[0], scores[0].exp()
        spans = torchaudio.functional.merge_tokens(ali, scores)
        # merge_tokens gives one span per target token, in order
        if len(spans) != len(tokens):
            return [None] * len(words)
        out: list[Word | None] = [None] * len(words)
        for (a, b), i in zip(bounds, keep):
            sp = spans[a:b]
            s = float(sum(x.score * (x.end - x.start) for x in sp) / max(1, sum(x.end - x.start for x in sp)))
            out[i] = Word(t0 + sp[0].start * FRAME, t0 + sp[-1].end * FRAME, s)
        return out

    def align_line(self, audio: np.ndarray, rate: int, a0: float, words: list[str]) -> list[Word | None]:
        """Align one line's words in a window of the mix that starts at song time ``a0``."""
        wave = self.vocals(audio, rate)
        if wave.size < SR // 2:
            return [None] * len(words)
        return self.align_words(self.emission(wave), words, a0)


def line_window(t: float, next_t: float | None, n_words: int, duration: float | None) -> tuple[float, float]:
    """Song-time window of the audio to align a line that the LRC stamps at ``t``."""
    a0 = max(0.0, t - PRE)
    natural = 2.5 + 0.7 * n_words
    end = t + natural if next_t is None else min(next_t + POST, t + max(natural, 4.0))
    end = min(end, a0 + MAX_WINDOW)
    if duration:
        end = min(end, duration)
    return a0, max(end, a0 + 1.0)


def fill_gaps(words: list[Word | None], lo: float, hi: float) -> list[Word | None]:
    """Words the aligner could not place (no letters) go evenly between their placed neighbours."""
    n = len(words)
    out = list(words)
    i = 0
    while i < n:
        if out[i] is not None:
            i += 1
            continue
        j = i
        while j < n and out[j] is None:
            j += 1
        left = out[i - 1].e if i > 0 and out[i - 1] is not None else None
        right = out[j].t if j < n and out[j] is not None else None
        if left is None and right is None:
            return words
        if left is None:
            left = max(lo, right - 0.3 * (j - i))
        if right is None:
            right = min(hi, left + 0.3 * (j - i))
        step = max(right - left, 0.05 * (j - i)) / (j - i)
        for k in range(i, j):
            out[k] = Word(left + step * (k - i), left + step * (k - i + 1), 0.0)
        i = j
    return out


def line_ok(words: list[Word | None], stamp: float | None = None) -> bool:
    """Whether a line's alignment is trustworthy enough to replace the LRC interpolation.

    The letters' mean probability is low even for a right answer on a sung line (0.1 to 0.4), so
    the bar is low; what it throws out is a line the aligner smeared over audio it could not hear
    (a chant under the band, a line not sung where the stamp says). A start far from the line's
    stamp is not believed either.
    """
    placed = [w for w in words if w is not None]
    if not placed or len(placed) < math.ceil(0.6 * len(words)):
        return False
    mean = sum(w.score for w in placed) / len(placed)
    if mean < 0.07:
        return False
    if stamp is not None:
        off = placed[0].t - stamp
        if not -1.0 <= off <= 1.5:
            return False
        # far from the stamp needs a clearer answer than near it
        if abs(off) > 0.6 and mean < 0.12:
            return False
    # a word stretched over seconds while its neighbours are crammed is a smear, not singing
    longest = max(w.e - w.t for w in placed)
    return longest <= 4.0
