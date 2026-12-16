"""Cut a meeting track into the pieces a model gets: at detected speech, and never longer than 20 s.

One cutter for two problems:

- A microphone is silent or only noisy for long stretches. A model now and then makes words up from that, and
  loses a short answer inside a quiet minute. With `speech_only` only what Silero VAD (bundled with
  faster-whisper, no download) hears as speech is transcribed.
- The Parakeet server decodes whatever it gets in one call and drifts into another language on a long stretch.
  A piece is therefore at most `MAX_DIRECT_S`, cut at pauses (`split_at_pauses`, not `speech_segments`, which
  drops quiet speech).

All audio here is 16 kHz mono PCM16.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

import numpy as np

from ..transcribers.local_parakeet import SAMPLE_RATE, speech_bounds, split_at_pauses

logger = logging.getLogger(__name__)

# Silero's speech probability above which audio counts as speech. Lower values let far more noise through. With
# the fresh start per block below a short word scores 0.8 or more, so 0.6 finds every lone answer of the test
# audio where one pass over a minute at 0.5 missed one in nine, and takes fewer noises for speech.
VAD_THRESHOLD = 0.6
# Added on both sides of detected speech, so the first and last sound of a word are not cut off.
VAD_PAD_S = 0.5
# Speech separated by less than this stays one piece.
VAD_JOIN_GAP_S = 1.0
# Silero carries its state through the audio it is given, and after a long quiet stretch a lone short word scores far
# lower (0.29 against 0.92 in a short clip). The detector therefore starts afresh on overlapping blocks of this length.
VAD_BLOCK_S = 10.0
VAD_BLOCK_OVERLAP_S = 2.0  # longer than a short word, so every one lies whole inside a block
# A speech range that ends closer than this to the end of the audio heard so far may still grow.
_OPEN_SAMPLES = int((VAD_JOIN_GAP_S + VAD_PAD_S) * SAMPLE_RATE)


def detect_speech(samples: np.ndarray) -> list[tuple[int, int]]:
    """(start, end) sample ranges of speech in float samples, padded and with short gaps joined.

    Needs faster-whisper 1.2.1 or later (the Silero v6 model, which the settings here were measured with).
    """
    from faster_whisper.vad import VadOptions, get_speech_timestamps  # lazily: it loads CTranslate2

    options = VadOptions(
        threshold=VAD_THRESHOLD,
        min_speech_duration_ms=0,  # a lone "ja" counts
        min_silence_duration_ms=int(VAD_JOIN_GAP_S * 1000),
        speech_pad_ms=int(VAD_PAD_S * 1000),
    )
    block = int(VAD_BLOCK_S * SAMPLE_RATE)
    overlap = int(VAD_BLOCK_OVERLAP_S * SAMPLE_RATE)
    found = []
    for at in range(0, max(1, len(samples) - overlap), block - overlap):
        heard = get_speech_timestamps(samples[at : at + block], options)
        found.extend((at + int(s["start"]), at + int(s["end"])) for s in heard)
    ranges: list[tuple[int, int]] = []
    for start, end in sorted(found):  # what two blocks both heard is one range
        if ranges and start <= ranges[-1][1]:
            ranges[-1] = (ranges[-1][0], max(ranges[-1][1], end))
        else:
            ranges.append((start, end))
    return ranges


def cut_ranges(
    pcm: np.ndarray, *, speech_only: bool, on_error: Callable[[Exception], None] | None = None
) -> list[tuple[int, int]]:
    """The (start, end) sample ranges of int16 audio to transcribe, each at most `MAX_DIRECT_S`, in order.

    With `speech_only` silence and noise are left out; without it the ranges cover all the audio. A speech
    detection that fails costs no audio: everything is returned and `on_error` is told.
    """
    if len(pcm) == 0:
        return []
    samples = pcm.astype(np.float32) / 32768.0
    regions = [(0, len(samples))]
    if speech_only:
        try:
            regions = detect_speech(samples)
        except Exception as exc:
            logger.warning("Speech detection failed; transcribing all of the audio", exc_info=True)
            if on_error:
                on_error(exc)
    return [(a + start, a + end) for a, b in regions for start, end in split_at_pauses(samples[a:b]) if end > start]


def speech_span(pcm: bytes) -> tuple[float, float]:
    """(start, end) in seconds of the speech in PCM16 audio, by loudness; all of it when none stands out."""
    start, end = speech_bounds(np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0)
    return start / SAMPLE_RATE, end / SAMPLE_RATE


class TrackCutter:
    """`cut_ranges` over a track that arrives window by window.

    A piece that may still grow waits for the next window, so no cut falls on a window boundary.
    """

    def __init__(self, *, speech_only: bool) -> None:
        self.speech_only = speech_only
        # Why speech detection failed, once it has; the audio of such a window is transcribed whole.
        self.error: Exception | None = None
        self._pending = np.zeros(0, dtype=np.int16)
        self._pending_start = 0  # position of the first pending sample on the track

    def feed(self, pcm: bytes, *, final: bool) -> list[tuple[float, bytes]]:
        """The pieces that are complete after this window, as (seconds from the track start, PCM16 bytes).

        `final` marks the track's last window: everything still pending is cut and returned.
        """
        audio = np.concatenate([self._pending, np.frombuffer(pcm, dtype="<i2")])
        ranges = cut_ranges(audio, speech_only=self.speech_only, on_error=self._failed)
        if final:
            ready, keep = ranges, len(audio)
        elif self.speech_only:
            horizon = max(0, len(audio) - _OPEN_SAMPLES)
            ready = [r for r in ranges if r[1] <= horizon]
            rest = ranges[len(ready) :]
            # From the speech that is still open, else the last stretch: a word may start right at the boundary.
            keep = min(rest[0][0], horizon) if rest else horizon
            keep = max(keep, ready[-1][1] if ready else 0)
        else:
            ready = ranges[:-1]
            keep = ranges[-1][0] if ranges else len(audio)
        pieces = [((self._pending_start + a) / SAMPLE_RATE, audio[a:b].tobytes()) for a, b in ready]
        self._pending = audio[keep:].copy()  # a copy, so the window before is released
        self._pending_start += keep
        return pieces

    def _failed(self, exc: Exception) -> None:
        self.error = exc
