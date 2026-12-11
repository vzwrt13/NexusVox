"""A rough transcript of a meeting while it records, shown in the dashboard with speaker labels.

The recorder hands every audio block of both tracks to `LiveTranscriber.feed`. A worker thread collects each track
into windows of about `WINDOW_S` seconds, cut at the quietest moment of the window's last two seconds so a word is
rarely split, and sends one window at a time through the transcription callback. Of the microphone only detected
speech is sent, of the system track only windows that are not silent; a track the worker cannot keep up with drops
its oldest audio, and the tap never blocks the audio thread.

This transcript is only a preview: nothing is stored, the files on disk are untouched, and the job that runs after
Stop still produces the stored transcript. Live text has no echo filter, no speaker detection and no dictation
filter, so the microphone may repeat what the speakers play.
"""

from __future__ import annotations

import asyncio
import logging
import queue
import threading
import time
from collections.abc import Callable

import numpy as np

from ..config import DEFAULT_OWN_VOICE_LABEL
from ..transcription import model_download
from ..transcription.speech_cut import cut_ranges
from ..transcription.transcriber import BaseTranscriber
from .recorder import AudioFormat
from .transcribe import block_power, downmix, resample

logger = logging.getLogger("nexusvox.meeting_live")

WINDOW_S = 6.0  # audio sent per request; with the request time this is the delay of the live text
CUT_SEARCH_S = 2.0  # the window is cut at the quietest block within its last seconds
BLOCK_S = 0.05
GAP_TOLERANCE_S = 0.25  # a pause between blocks longer than this is a gap in the recording, as in `TrackWriter`
MAX_BACKLOG_S = 30.0  # a track further behind than this drops its oldest audio instead of falling behind for good
SILENCE_RMS = 100.0  # a window whose loudest 50 ms block stays below this is not sent
IDLE_WAIT_S = 0.25
LIVE_TIMEOUT_S = 20.0  # a live window the server has not answered by then is lost; the worker moves on
_SEND_CHUNK_BYTES = 4096
MAKE_RETRY_S = 5.0  # first wait before the transcriber is made again after a failed start
MAKE_RETRY_MAX_S = 60.0


# Live only: the system track has no speaker detection while recording and may hold several people, so it gets one
# neutral label. The stored transcript made after Stop numbers them (Speaker 2, 3, ...).
LIVE_OTHERS_LABEL = "Others"


def default_labels() -> dict[str, str]:
    """The microphone is the own voice (Speaker 1 unless named), everyone on the system track is `Others`."""
    return {"mic": DEFAULT_OWN_VOICE_LABEL, "system": LIVE_OTHERS_LABEL}


def _block_rms(samples: np.ndarray, block: int) -> np.ndarray:
    return np.sqrt(block_power(samples, block))


class _Pending:
    """The audio of one track that has not been sent yet (mono float32 at the device rate)."""

    def __init__(self, rate: int) -> None:
        self.rate = rate
        self.chunks: list[np.ndarray] = []
        self.frames = 0
        self.at_s = 0.0  # time of the first pending sample, seconds into the meeting

    def add(self, samples: np.ndarray, end_s: float) -> float:
        """Append a block that ended `end_s` seconds into the meeting and keep the recording's timeline: a loopback
        that sent nothing during silence leaves a gap that `TrackWriter` fills with zeros, so it is filled here too.
        A gap beyond `MAX_BACKLOG_S` drops the audio still pending instead; returns the seconds dropped."""
        start_s = max(0.0, end_s - len(samples) / self.rate)
        dropped = 0.0
        if self.frames == 0:
            self.at_s = start_s
        else:
            gap = start_s - (self.at_s + self.frames / self.rate)
            if gap > MAX_BACKLOG_S:
                dropped = self.frames / self.rate
                self.chunks, self.frames, self.at_s = [], 0, start_s
            elif gap > GAP_TOLERANCE_S:
                self.chunks.append(np.zeros(int(gap * self.rate), dtype=np.float32))
                self.frames += len(self.chunks[-1])
        self.chunks.append(samples)
        self.frames += len(samples)
        return dropped

    def take(self, frames: int) -> np.ndarray:
        data = np.concatenate(self.chunks) if len(self.chunks) > 1 else self.chunks[0]
        head, rest = data[:frames], data[frames:]
        self.chunks = [rest] if len(rest) else []
        self.frames = len(rest)
        self.at_s += frames / self.rate
        return head


class WindowTranscriber:
    """Transcribes live windows with one transcriber and one event loop that live as long as the meeting.

    Called from the live worker thread only (the loop belongs to it); `LiveTranscriber` calls `close()` when the
    worker ends. A window the server answers late or incompletely raises, so it counts as failed.
    """

    def __init__(
        self,
        make: Callable[[], BaseTranscriber],
        timeout: float = LIVE_TIMEOUT_S,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._make = make
        self._timeout = timeout
        self._clock = clock
        self._retry_at = 0.0  # no new attempt to make the transcriber before this time
        self._backoff_s = 0.0
        self._make_error: Exception | None = None
        self._transcriber: BaseTranscriber | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        # Ends the hold on the model's files: the meeting needs them between two windows too, until `close()`.
        self._end_use: Callable[[], None] | None = None

    def __call__(self, pcm: bytes) -> str:
        # The transcriber first: when `make` raises (the server is not ready yet) nothing is half set up, and the
        # next window tries again.
        if self._transcriber is None:
            self._transcriber = self._make_with_backoff()
            self._end_use = model_download.hold(getattr(self._transcriber, "local_model", None))
        if self._loop is None:
            self._loop = asyncio.new_event_loop()
        return self._loop.run_until_complete(self._one(pcm))

    def _make_with_backoff(self) -> BaseTranscriber:
        """Try to make the transcriber; after a failure the next attempts wait (`MAKE_RETRY_S`, doubling up to
        `MAKE_RETRY_MAX_S`) and raise the last error at once, so a server that stays down does not cost a new
        transcriber (and a log line) for every window."""
        if self._make_error is not None and self._clock() < self._retry_at:
            raise self._make_error
        try:
            transcriber = self._make()
        except Exception as exc:
            self._backoff_s = min(max(self._backoff_s * 2, MAKE_RETRY_S), MAKE_RETRY_MAX_S)
            self._retry_at = self._clock() + self._backoff_s
            self._make_error = exc
            raise
        self._make_error, self._backoff_s = None, 0.0
        return transcriber

    async def _one(self, pcm: bytes) -> str:
        assert self._transcriber is not None
        await self._transcriber.connect()
        for offset in range(0, len(pcm), _SEND_CHUNK_BYTES):
            await self._transcriber.send_audio_chunk(pcm[offset : offset + _SEND_CHUNK_BYTES])
        result = await self._transcriber.finish(timeout=self._timeout)
        if not result.done:
            raise TimeoutError(f"the server did not answer within {self._timeout:.0f} s")
        return result.text

    def close(self) -> None:
        loop, transcriber, end_use = self._loop, self._transcriber, self._end_use
        self._loop = self._transcriber = self._end_use = None
        try:
            if loop is None:
                return
            try:
                if transcriber is not None:
                    loop.run_until_complete(transcriber.disconnect())
            finally:
                loop.close()
        finally:
            if end_use is not None:
                end_use()


class LiveTranscriber:
    """Collects both tracks and transcribes them window by window on one worker thread.

    `transcribe(pcm)` is blocking and returns the text of 16 kHz mono PCM16 bytes (raw samples, no WAV header); it
    may raise.
    """

    def __init__(
        self,
        transcribe: Callable[[bytes], str],
        *,
        clock: Callable[[], float] = time.monotonic,
        window_s: float = WINDOW_S,
        labels: Callable[[], dict[str, str]] = default_labels,
    ) -> None:
        self._transcribe = transcribe
        self._labels = labels
        self._clock = clock
        self._window_s = window_s
        # Unbounded on purpose (`put` never blocks the audio thread): the worker drains it before every window, so it
        # holds at most the audio of one transcription call, and the backlog limit is applied on the drained audio.
        self._queue: queue.SimpleQueue[tuple[str, AudioFormat, bytes, float]] = queue.SimpleQueue()  # raw clock
        self._pause: Callable[[], bool] = lambda: False
        self._pending: dict[str, _Pending] = {}
        self._segments: list[dict] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="meeting-live", daemon=True)
        # The meeting's clock zero. Blocks are stamped with the raw clock when they arrive (the recorder feeds them
        # before `start()` runs); `start(t0)` sets the recorder's own zero, which is taken after it resolved the
        # devices, so live timestamps line up with mic.wav and system.wav.
        self._t0 = clock()
        self._busy_s = 0.0
        self._windows = 0
        self._skipped_s = 0.0
        self._error: str | None = None
        # Set once speech detection failed: the microphone is then sent by loudness like the system track.
        self._detection_error: str | None = None

    @property
    def active(self) -> bool:
        return self._thread.is_alive()

    def start(self, t0: float | None = None) -> None:
        """Start the worker. `t0` is the recording's clock zero (on this transcriber's clock); omitted, it is the
        moment the transcriber was created."""
        if t0 is not None:
            self._t0 = t0
        self._thread.start()

    def pause_while(self, paused: Callable[[], bool]) -> None:
        """Hold back new windows while `paused()` is true (a dictation take is running: it comes first)."""
        self._pause = paused

    def stop(self, timeout: float = 5.0) -> None:
        """End the worker; the window being transcribed finishes (at most `timeout` seconds are waited)."""
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout)

    def feed(self, name: str, fmt: AudioFormat, data: bytes) -> None:
        """Audio-thread entry: never blocks."""
        if not self._stop.is_set():
            self._queue.put((name, fmt, data, self._clock()))
            if self._stop.is_set():  # the worker ended between the check and the put: nobody drains this block
                self._drain_queue()

    def segments_since(self, after: int = 0) -> list[dict]:
        with self._lock:
            return list(self._segments[max(0, after) :])

    def status(self) -> dict:
        """What the dashboard needs besides the text: whether it runs, how loaded the model is, what failed."""
        elapsed = max(self._clock() - self._t0, 1e-6) if self._t0 else 0.0
        with self._lock:
            return {
                "active": self.active,
                "windows": self._windows,
                "load": round(min(1.0, self._busy_s / elapsed), 3) if elapsed else 0.0,
                "skipped_s": round(self._skipped_s, 1),
                "error": self._error or self._detection_note(),
                "count": len(self._segments),
            }

    def _detection_note(self) -> str | None:
        if self._detection_error is None:
            return None
        return f"Speech detection failed ({self._detection_error}); the microphone is sent by loudness instead."

    # ---- worker ----------------------------------------------------------------

    def _drain(self) -> None:
        """Move the fed blocks into the per-track pending audio, then drop what a track is too far behind with."""
        try:
            while True:
                name, fmt, data, arrived = self._queue.get_nowait()
                pending = self._pending.setdefault(name, _Pending(fmt.sample_rate))
                lost = pending.add(downmix(data, fmt.channels), arrived - self._t0)
                if lost:
                    with self._lock:
                        self._skipped_s += lost
        except queue.Empty:
            pass
        for pending in self._pending.values():
            if pending.frames > MAX_BACKLOG_S * pending.rate:
                lost = pending.frames - int(self._window_s * pending.rate)
                pending.take(lost)
                with self._lock:
                    self._skipped_s += lost / pending.rate

    def _cut(self, pending: _Pending) -> int:
        """Frames to send now: up to the quietest block of the window's end."""
        rate = pending.rate
        window = int(self._window_s * rate)
        data = np.concatenate(pending.chunks) if len(pending.chunks) > 1 else pending.chunks[0]
        pending.chunks, pending.frames = [data], len(data)
        search = min(window // 3, int(CUT_SEARCH_S * rate))  # a window is never cut short by more than a third
        block = max(1, int(BLOCK_S * rate))
        rms = _block_rms(data[window - search : window], block)
        if len(rms) == 0:
            return window
        return window - search + (int(np.argmin(rms)) + 1) * block

    def _ready(self) -> tuple[str, _Pending] | None:
        """The track with a full window that has waited longest."""
        ready = [(p.at_s, n, p) for n, p in self._pending.items() if p.frames >= int(self._window_s * p.rate)]
        if not ready:
            return None
        _, name, pending = min(ready, key=lambda r: r[0])
        return name, pending

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                # Drained (and trimmed) before every window, so a slow transcription never lets audio pile up unseen.
                self._drain()
                found = None if self._pause() else self._ready()
                if found is None:
                    self._stop.wait(IDLE_WAIT_S)
                    continue
                name, pending = found
                at_s = pending.at_s
                window = pending.take(self._cut(pending))
                self._transcribe_window(name, window, pending.rate, at_s)
        except Exception as exc:
            # Stopping makes `feed` drop its blocks: a dead worker must not leave the queue growing for the meeting.
            logger.exception("The live transcript worker stopped")
            with self._lock:
                self._error = f"The live transcript stopped: {exc}"
            self._stop.set()
        finally:
            self._discard_queued()
            close = getattr(self._transcribe, "close", None)
            if close is not None:
                try:
                    close()
                except Exception:
                    logger.exception("Closing the live transcriber failed")

    def _drain_queue(self) -> None:
        try:
            while True:
                self._queue.get_nowait()
        except queue.Empty:
            pass

    def _discard_queued(self) -> None:
        self._drain_queue()
        self._pending.clear()

    def _pieces(self, name: str, window: np.ndarray, rate: int) -> list[np.ndarray]:
        """What of a window goes to the model, as 16 kHz int16 arrays; empty when there is nothing to send.

        The microphone sends its detected speech only (`speech_cut`, like the stored job), so a quiet answer
        counts and noise does not. The system track, and the microphone once speech detection has failed, send the
        whole window unless it is silent: a broken detector must not send every silent window to the model.
        """
        if name == "mic" and self._detection_error is None:
            audio = resample(window, rate)
            failures: list[Exception] = []
            ranges = cut_ranges(audio, speech_only=True, on_error=failures.append)
            if not failures:
                return [audio[a:b] for a, b in ranges]
            with self._lock:  # logged once by `cut_ranges`: no later window asks the detector again
                self._detection_error = str(failures[0]) or type(failures[0]).__name__
        loudest = _block_rms(window, max(1, int(BLOCK_S * rate)))
        if len(loudest) == 0 or loudest.max() < SILENCE_RMS:
            return []
        return [resample(window, rate)]

    def _transcribe_window(self, name: str, window: np.ndarray, rate: int, at_s: float) -> None:
        started = self._clock()  # speech detection is part of the load
        pieces = self._pieces(name, window, rate)
        if not pieces:
            with self._lock:
                self._busy_s += self._clock() - started
            return
        texts: list[str] = []
        error = None
        for piece in pieces:
            try:
                texts.append(self._transcribe(piece.tobytes()).strip())
            except Exception as exc:  # the rest of the window is lost, what came back stays; the next window may work
                logger.warning("Live transcription of a %s window failed: %s", name, exc)
                error = str(exc)
                break
        text = " ".join(t for t in texts if t)
        busy = self._clock() - started
        with self._lock:
            self._busy_s += busy
            self._windows += 1
            self._error = error
            if text:
                self._segments.append(
                    {
                        "n": len(self._segments),
                        "speaker": name,
                        "label": self._labels().get(name, name),
                        "text": text,
                        "at_s": int(at_s),
                    }
                )
        logger.debug("Live window %s: %.1f s of audio in %.2f s", name, len(window) / rate, busy)
