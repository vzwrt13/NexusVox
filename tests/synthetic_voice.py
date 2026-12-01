"""A made-up voice for tests: no recording and no TTS model, but Silero VAD takes it for speech.

A tone or noise is rightly rejected by the detector, so a test that needs "someone is talking" on the microphone
uses this and runs the real detector.
"""

from __future__ import annotations

from functools import lru_cache

import numpy as np

SR = 16_000
_VOWELS = ((730, 1090, 2440), (270, 2290, 3010), (570, 840, 2410), (300, 870, 2240), (530, 1840, 2480))
_SYLLABLE = SR // 5


def _resonate(x: np.ndarray, freq: float, bandwidth: float) -> np.ndarray:
    r = np.exp(-np.pi * bandwidth / SR)
    a1, a2 = 2 * r * np.cos(2 * np.pi * freq / SR), -r * r
    y = np.zeros_like(x)
    y1 = y2 = 0.0
    for i, v in enumerate(x):
        y0 = v * (1 - r) + a1 * y1 + a2 * y2
        y[i] = y0
        y2, y1 = y1, y0
    return y


@lru_cache(maxsize=16)
def _samples(seconds: float, rms: float) -> bytes:
    out = []
    phase = 0.0
    for k in range(int(np.ceil(seconds * SR / _SYLLABLE))):
        pitch = 110 + 30 * np.sin(k * 1.3)
        source = np.zeros(_SYLLABLE)  # glottal pulses
        for i in range(_SYLLABLE):
            phase += pitch / SR
            if phase >= 1:
                phase -= 1
                source[i] = 1.0
        f1, f2, f3 = _VOWELS[k % len(_VOWELS)]
        y = _resonate(source, f1, 80) + 0.5 * _resonate(source, f2, 90) + 0.25 * _resonate(source, f3, 120)
        out.append(y * np.sin(np.linspace(0.15, np.pi - 0.15, _SYLLABLE)))
    y = np.concatenate(out)[: int(seconds * SR)]
    return np.clip(y / np.sqrt(np.mean(y * y)) * rms, -32768, 32767).astype("<i2").tobytes()


def voice(seconds: float, rms: float = 3000.0) -> np.ndarray:
    """`seconds` of syllables as 16 kHz mono int16."""
    return np.frombuffer(_samples(seconds, rms), dtype="<i2")
