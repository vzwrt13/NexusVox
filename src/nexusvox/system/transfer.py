"""How far a download is, and whether its connection still delivers (`Transfer`)."""

from __future__ import annotations

import threading
import time
from collections import deque

STALL_S = 30.0  # a connection that brings (next to) nothing for this long is given up
QUIET_S = 10.0  # after this long the page says that the connection is slow
TRICKLE = 0.01  # less than this share of the download's own best speed is "next to nothing"
SPEED_WINDOW_S = 5.0  # the speed shown is the average over this long
_BUCKET_S = 0.25  # arrivals closer together than this are counted as one

_clock = time.monotonic  # replaced by the tests


class Transfer:
    """How far one download is: its phase, the bytes that arrived, their speed. Written by the download, read by the
    page's polls, so every method takes the lock."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._phase = ""
        self._total: int | None = None
        self._done = 0
        self._since = 0.0  # when the bytes of this download were first asked for
        self._arrivals: deque[list[float]] = deque()  # [when, bytes], the last `STALL_S`
        self._best = 0.0  # the best speed over `SPEED_WINDOW_S` so far, in bytes per second

    def begin(self) -> None:
        """Bytes are being asked for; how many is not known yet."""
        with self._lock:
            self._phase, self._total, self._done = "downloading", None, 0
            self._since, self._best = _clock(), 0.0
            self._arrivals.clear()

    def expect(self, total: int, done: int) -> None:
        """`total` bytes make up the model, and `done` of them are on disk already."""
        with self._lock:
            self._total, self._done = total, done

    def enter(self, phase: str) -> None:
        """ "checking" (the files' checksums) or "loading" (the model into memory)."""
        with self._lock:
            self._phase = phase

    def add(self, count: int) -> None:
        """`count` bytes arrived."""
        with self._lock:
            now = _clock()
            self._done += count
            if self._arrivals and now - self._arrivals[-1][0] < _BUCKET_S:
                self._arrivals[-1][1] += count
            else:
                self._arrivals.append([now, count])
                while now - self._arrivals[0][0] > STALL_S:
                    self._arrivals.popleft()
            self._best = max(self._best, self._received(SPEED_WINDOW_S, now) / SPEED_WINDOW_S)

    def take_back(self, count: int) -> None:
        """`count` bytes that were on disk are fetched again."""
        with self._lock:
            self._done -= count

    def lull(self, seconds: float) -> bool:
        """Whether nothing, or next to nothing for this line, arrived in the last `seconds`."""
        with self._lock:
            return self._lull(seconds, _clock())

    def accept_pace(self) -> None:
        """The pace of the last `STALL_S` is all this line gives: from now on nothing faster is expected."""
        with self._lock:
            self._best = self._received(STALL_S, _clock()) / STALL_S

    def snapshot(self) -> dict:
        """`phase` ("" before anything happened), `total` (None while unknown), `done`, `speed` in bytes per second
        (None when nothing arrives) and `stalled`: the page then says that the connection is slow."""
        with self._lock:
            now = _clock()
            waited = now - self._since
            downloading = self._phase == "downloading"
            stalled = downloading and waited >= QUIET_S and self._lull(QUIET_S, now)
            speed = self._received(SPEED_WINDOW_S, now) / min(SPEED_WINDOW_S, max(1.0, waited))
            return {
                "phase": self._phase,
                "total": self._total,
                "done": self._done,
                "speed": round(speed) or None if downloading and not stalled else None,
                "stalled": stalled,
            }

    def _received(self, seconds: float, now: float) -> float:
        total = 0.0
        for when, count in reversed(self._arrivals):
            if now - when >= seconds:
                break
            total += count
        return total

    def _lull(self, seconds: float, now: float) -> bool:
        return self._received(seconds, now) <= self._best * TRICKLE * seconds
