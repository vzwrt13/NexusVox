"""In-process Parakeet TDT 0.6B for CPU (ONNX, int8) through onnx-asr: v3, or Ultra (`[inference].model`).

The CPU counterpart of the Docker NeMo container: no GPU and no Docker. Each model is loaded once and shared by
every transcriber of it (`_LoadedModel`), until the app switches to another model (`release_model`). The int8 ONNX
build (~670 MB) is downloaded from Hugging Face once the user has started the download in the dashboard
(`model_download`); until then a load raises `ModelNotDownloaded`. `load_status` reports the download and the load
to the dashboard.

One model call handles roughly 20 s of audio well, so longer audio (long dictations, file uploads) is
cut at speech pauses into segments of at most `MAX_DIRECT_S` (`speech_cut.cut_ranges`) and each segment goes
through the same plain model call a short dictation uses; the segments' text and word timings are joined.
"""

from __future__ import annotations

import asyncio
import gc
import logging
import re
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from ..config import MODEL_REGISTRY, InferenceConfig, model_download_state
from ..system.logsetup import Text
from ..transcription import model_download
from ..transcription.model_download import ModelNotDownloaded
from ..transcription.transcriber import SPEAKERS_NEED_GPU, BaseTranscriber, TranscriptionResult, Word

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16_000
# Audio up to this long goes to the model in one call; longer audio is cut at pauses into segments
# that never exceed the same length.
MAX_DIRECT_S = 20.0
# A segment cut at a pause is not shorter than this unless the audio ends: the model needs a few
# seconds of context to keep the language, and onnx-asr's VAD cut far shorter pieces that drifted.
MIN_SEGMENT_S = 6.0
# A frame counts as speech only above this RMS (about -44 dBFS), on top of being louder than the
# recording's own pause level; a segment with fewer than `_MIN_SPEECH_FRAMES` such frames (0.2 s) holds
# silence, hum or room noise and is not decoded: the model would only make something up.
_SPEECH_RMS = 0.006
_MIN_SPEECH_FRAMES = 10
# Pause detection works on 20 ms frames; a pause is a run of at least this many quiet seconds.
_PAUSE_FRAME = SAMPLE_RATE // 50
_MIN_PAUSE_S = 0.2
# Each second a cut sits later in the window is worth this many seconds of pause. It only breaks ties
# between pauses of the same length (the later cut wins, so segments come out long); a real sentence
# pause always beats a gap between words.
_LATE_CUT_BONUS = 0.002
# The first load may be a 670 MB download. It does not share the transcription timeout (it would lose the first
# dictation), but it is bounded too: a stalled download must not hold a dictation, and the app with it, for good.
MODEL_LOAD_TIMEOUT_S = 300.0
# How long a dictation may queue behind another job (an upload, a kept recording) before its own timeout starts.
QUEUE_TIMEOUT_S = 300.0
# Less than this is silence for all practical purposes and trips the feature extractor.
_MIN_SAMPLES = SAMPLE_RATE // 10
# One encoder frame: a 10 ms feature step times the model's subsampling factor of 8.
FRAME_S = 0.08
# SentencePiece marks the first piece of a word with this character; onnx-asr already turns it
# into a space, and both spellings are accepted.
_WORD_START = "▁"
# onnx-asr drops the space before a character that is not a word character ("Hello ," -> "Hello,"), so
# a token like " ," or " -" belongs to the word before it, in the words as in the text.
_WORD_CHAR = re.compile(r"\w")


def words_from_tokens(tokens: list[str], timestamps: list[float], offset_s: float = 0.0) -> list[Word]:
    """Group a model's tokens into words with timing, in seconds from `offset_s`.

    A token that starts with the SentencePiece word mark (or a space) and then a word character opens
    a new word; the rest continue the current one. Punctuation stays attached to the word before it,
    also when its token carries the word mark, which is how onnx-asr writes the text too. A word
    starts when its first token is emitted and ends one frame after its last token, never later
    than the next word starts.
    """
    pieces: list[tuple[str, float, float]] = []  # (text, first token time, last token time)
    new_word = True
    for token, stamp in zip(tokens, timestamps, strict=False):
        if token.startswith((_WORD_START, " ")):
            new_word = True
        text = token.lstrip(_WORD_START + " ")
        if not text:
            continue  # a bare word mark: only the word break counts
        if not pieces or (new_word and _WORD_CHAR.match(text)):
            pieces.append((text, stamp, stamp))
        else:
            word, first, _last = pieces[-1]
            pieces[-1] = (word + text, first, stamp)
        new_word = False

    words: list[Word] = []
    for i, (text, first, last) in enumerate(pieces):
        end = last + FRAME_S
        if i + 1 < len(pieces):
            end = min(end, pieces[i + 1][1])
        words.append(Word(text, offset_s + first, offset_s + max(end, first)))
    return words


def _frame_levels(samples: np.ndarray) -> np.ndarray:
    """RMS level of every 20 ms frame; a ragged tail shorter than a frame is dropped."""
    frames = len(samples) // _PAUSE_FRAME
    if frames == 0:
        return np.zeros(0, dtype=np.float32)
    block = samples[: frames * _PAUSE_FRAME].reshape(frames, _PAUSE_FRAME)
    return np.sqrt(np.mean(block * block, axis=1))


def _analyse(samples: np.ndarray, max_s: float | None, min_s: float | None) -> tuple[list[tuple[int, int]], np.ndarray]:
    """Segment ranges and the per-frame "speech" flags of the audio."""
    max_s = MAX_DIRECT_S if max_s is None else max_s
    min_s = MIN_SEGMENT_S if min_s is None else min_s
    min_s = min(max(min_s, 1 / 50), max_s / 2)  # at least one frame, so every cut moves forward
    total = len(samples)
    max_len = int(max_s * SAMPLE_RATE)
    min_len = max(int(min_s * SAMPLE_RATE), _PAUSE_FRAME)

    level = _frame_levels(samples)
    if len(level) == 0:
        return [(0, total)], np.zeros(0, dtype=bool)
    floor, loud = np.percentile(level, [10, 90])
    pause_level = min(max(floor * 3.0, 0.002), max(loud * 0.3, 0.002))
    quiet = level < pause_level
    speech = level >= max(pause_level, _SPEECH_RMS)
    if total <= max_len:
        return [(0, total)], speech

    min_pause = max(1, round(_MIN_PAUSE_S * SAMPLE_RATE / _PAUSE_FRAME))
    frames_per_s = SAMPLE_RATE / _PAUSE_FRAME
    ranges: list[tuple[int, int]] = []
    start = 0
    while total - start > max_len:
        lo = (start + min_len) // _PAUSE_FRAME
        # The rest after the cut keeps at least `min_len`, so the last segment is never a stub.
        hi = min((start + max_len) // _PAUSE_FRAME, (total - min_len) // _PAUSE_FRAME, len(level))
        cut = _best_cut(quiet, level, lo, hi, min_pause, frames_per_s)
        end = cut * _PAUSE_FRAME if cut is not None else start + max_len
        end = min(max(end, start + min_len), start + max_len)
        ranges.append((start, end))
        start = end
    ranges.append((start, total))
    return ranges, speech


def split_at_pauses(
    samples: np.ndarray, max_s: float | None = None, min_s: float | None = None
) -> list[tuple[int, int]]:
    """Cut mono 16 kHz audio into (start, end) sample ranges of at most `max_s`, at speech pauses.

    Audio up to `max_s` stays whole. Otherwise each cut goes into the middle of a pause (a run of quiet
    20 ms frames, quiet being a few times the recording's own noise floor) in the window `min_s`..`max_s`
    after the segment start: the longest pause, later ones winning ties. A window with no pause is cut at
    its quietest frame, so a continuous stream is still bounded. Every segment, the last one included, is
    at least `min_s` long (one frame at the least). The ranges are contiguous and cover all the audio.
    """
    return _analyse(samples, max_s, min_s)[0]


def speech_segments(
    samples: np.ndarray, max_s: float | None = None, min_s: float | None = None
) -> list[tuple[int, int]]:
    """`split_at_pauses` without the segments that hold no speech (silence, hum, room noise)."""
    ranges, speech = _analyse(samples, max_s, min_s)
    return [
        (a, b)
        for a, b in ranges
        if int(np.count_nonzero(speech[a // _PAUSE_FRAME : -(-b // _PAUSE_FRAME)])) >= _MIN_SPEECH_FRAMES
    ]


def speech_bounds(samples: np.ndarray) -> tuple[int, int]:
    """The sample range from the first to the last frame that holds speech; all of the audio when none does."""
    _ranges, speech = _analyse(samples, None, None)
    frames = np.flatnonzero(speech)
    if len(frames) == 0:
        return 0, len(samples)
    return int(frames[0]) * _PAUSE_FRAME, (int(frames[-1]) + 1) * _PAUSE_FRAME


def _best_cut(
    quiet: np.ndarray, level: np.ndarray, lo: int, hi: int, min_pause: int, frames_per_s: float
) -> int | None:
    """Frame index to cut at inside frames [lo, hi), or None when the window holds no frames."""
    if hi <= lo:
        return None
    best: tuple[float, int] | None = None
    run_start: int | None = None
    for i in range(lo, hi + 1):
        if i < hi and quiet[i]:
            if run_start is None:
                run_start = i
            continue
        if run_start is not None and i - run_start >= min_pause:
            length_s = (i - run_start) / frames_per_s
            middle = (run_start + i) // 2
            score = length_s + _LATE_CUT_BONUS * (middle - lo) / frames_per_s
            if best is None or score >= best[0]:
                best = (score, middle)
        run_start = None
    if best is not None:
        return best[1]
    return lo + int(np.argmin(level[lo:hi]))  # no pause at all: the quietest spot


class _LoadedModel:
    """What this process knows about one model: shared by every transcriber of it."""

    def __init__(self) -> None:
        # Held for the whole download and load. One per model, so loading a model never waits for another's download.
        self.lock = threading.Lock()
        self.model: object | None = None
        self.status: dict[str, str | None] = {"state": "idle", "error": None}
        # True while a background load runs, so connect() queues one at a time.
        self.preloading = False
        # False once the app switched to another model: a load that ends after that is not kept in memory.
        self.kept = True
        # The transcribers that keep a reference to the loaded model; a delete lets go of it (Windows holds the files).
        self.holders: weakref.WeakSet[LocalParakeetTranscriber] = weakref.WeakSet()


class LocalParakeetTranscriber(BaseTranscriber):
    """Transcribe with Parakeet TDT 0.6B (ONNX int8) in-process. No HTTP, no Docker, no GPU."""

    needs_docker = False
    device = "cpu"
    # Measured: 0.035 of real time on a Ryzen 7 5800X. This leaves room for a PC more than ten times slower.
    timeout_per_audio_s = 0.5
    supports_word_timestamps = True
    cuts_long_audio = True
    no_diarization_reason = SPEAKERS_NEED_GPU

    _models: dict[str, _LoadedModel] = {}  # by registry id
    # onnx-asr's decoding is plain Python over the ONNX sessions: one recognition at a time keeps a
    # dictation and an upload from fighting over the CPU cores. A single worker serialises them and
    # keeps them off the loop's default pool, which docker_ctl and Whisper use too.
    _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="parakeet")
    _state_lock = threading.Lock()

    def __init__(self, config: InferenceConfig, *, retry_failed_load: bool = True) -> None:
        self._audio_buffer = bytearray()
        self._connected = False
        self._claimed = False  # counted in `_LoadedModel.users`
        self.model = str(MODEL_REGISTRY[config.model]["hf_name"])
        self.local_model = config.model
        # The model of this instance once it was needed: a job that still runs on a model the app switched away
        # from (an upload, a meeting) keeps it, instead of loading it again for every piece of audio.
        self._model: object | None = None
        # A new transcriber (start, model switch) gets a fresh try after an earlier failed load. A background
        # preloader (`retry_failed_load=False`) does not: it is built on every flip to the CPU, and a failed
        # download would be retried each time instead of once per press.
        if retry_failed_load:
            with self._state_lock:
                if self._entry(self.local_model).status["state"] == "error":
                    self._set_status(self.local_model, "idle")

    # ---- Model loading ------------------------------------------------------

    @classmethod
    def _entry(cls, model_id: str) -> _LoadedModel:
        return cls._models.setdefault(model_id, _LoadedModel())

    def load_status(self) -> dict[str, str | None]:
        """`state` is idle, downloading, loading, ready or error; `error` says why after a failed load.

        Takes no lock: a model's lock is held for the whole download, and the dashboard polls this meanwhile.
        """
        return dict(self._entry(self.local_model).status)

    @classmethod
    def _set_status(cls, model_id: str, state: str, error: str | None = None) -> None:
        cls._entry(model_id).status = {"state": state, "error": error}

    @staticmethod
    def _is_downloaded(model_id: str) -> bool:
        # The registry says what proves the download (the same check the dashboard uses).
        downloaded = model_download_state(model_id)["downloaded"]
        return downloaded is not False  # cannot tell: report "loading" rather than a download that may not happen

    @classmethod
    def _get_model(cls, model_id: str):
        """Load or reuse the shared onnx-asr model; downloads it first once the user has started the download.

        A model that is not on disk and whose download the user has not started raises `ModelNotDownloaded`.
        """
        entry = cls._entry(model_id)
        with entry.lock:
            if entry.model is not None:
                return entry.model
            model_download.require(model_id)  # not on disk (or a broken download) and not started by the user
            cls._set_status(model_id, "loading" if cls._is_downloaded(model_id) else "downloading")
            try:
                model = cls._load(model_id)
            except Exception as exc:
                cls._set_status(model_id, "error", str(exc))
                raise
            with cls._state_lock:
                if entry.kept:
                    entry.model = model
                cls._set_status(model_id, "ready" if entry.kept else "idle")
            logger.info("Parakeet model ready")
            return model

    @classmethod
    def _load(cls, model_id: str):
        import onnx_asr

        info = MODEL_REGISTRY[model_id]
        name, quantization = str(info["onnx_model"]), str(info["onnx_quantization"])
        logger.info(
            "%s Parakeet model %s (%s)...",
            "Loading" if cls._entry(model_id).status["state"] == "loading" else "Downloading and loading (~670 MB)",
            model_id,
            quantization,
        )
        # A pinned model loads from its checked folder; the other one by its name, which onnx-asr finds in the cache
        # (and would download by itself when it is not there).
        folder = model_download.fetch_pinned(model_id)
        where = () if folder is None else (folder,)
        if folder is not None or model_download.fetch_files(model_id):
            cls._set_status(model_id, "loading")
        return onnx_asr.load_model(name, *where, quantization=quantization, providers=["CPUExecutionProvider"])

    def _own_model(self):
        """The model this instance works with; blocking until it is loaded."""
        if self._model is None:
            self._model = self._get_model(self.local_model)
            self._entry(self.local_model).holders.add(self)
        return self._model

    def _claim(self) -> None:
        """Count this transcriber as a user of its model until `_unclaim` (a take; a whole job holds its own)."""
        with self._state_lock:
            if not self._claimed:
                self._claimed = True
                model_download.acquire(self.local_model)

    def _unclaim(self) -> None:
        with self._state_lock:
            if self._claimed:
                self._claimed = False
                model_download.release(self.local_model)

    @classmethod
    def set_kept(cls, model_id: str, kept: bool) -> None:
        """Whether a loaded model stays in memory. False frees it; jobs that use it keep their own reference."""
        entry = cls._entry(model_id)
        with cls._state_lock:
            entry.kept = kept
            if not kept:
                entry.model = None
                if entry.status["state"] == "ready":
                    cls._set_status(model_id, "idle")

    def keep_model(self) -> None:
        self.set_kept(self.local_model, True)

    def release_model(self) -> None:
        self._model = None
        self.set_kept(self.local_model, False)

    @classmethod
    def in_use(cls, model_id: str) -> bool:
        """Whether a dictation, an upload or a meeting uses the model (`model_download.in_use`)."""
        return model_download.in_use(model_id)

    @classmethod
    def is_loading(cls, model_id: str) -> bool:
        """Whether the model is being downloaded or loaded right now (its lock is held for all of that)."""
        entry = cls._entry(model_id)
        return entry.lock.locked() or entry.status["state"] in ("downloading", "loading")

    @classmethod
    def delete_downloaded(cls, model_id: str) -> int:
        """Release the model from memory and delete its files; returns the bytes freed. Blocking.

        Raises `DeleteRefused` when the model is loading, downloading or in use (the dashboard checks that first;
        this is the second look, under the model's own lock), `ModelFilesLocked` when a file could not be removed.
        The model is released first: on Windows its files stay open as long as an ONNX session holds them.
        """
        entry = cls._entry(model_id)
        if not entry.lock.acquire(blocking=False):
            raise model_download.DeleteRefused("The model is being downloaded or loaded right now.")
        try:
            if model_download.in_use(model_id):
                raise model_download.DeleteRefused("A dictation, upload or meeting is using the model right now.")
            with cls._state_lock:
                entry.model = None
                for holder in list(entry.holders):
                    holder._model = None
                entry.holders.clear()
                if entry.status["state"] in ("ready", "error"):
                    cls._set_status(model_id, "idle")
            gc.collect()  # a session that is no longer referenced closes its files when it is collected
            return model_download.delete_files(model_id)
        finally:
            entry.lock.release()

    # ---- Transcription ------------------------------------------------------

    def _recognize(self, samples: np.ndarray, cancelled: threading.Event) -> tuple[str, list[Word]]:
        """Text and word timing of mono 16 kHz float samples; blocking, call from the worker thread.

        `cancelled` is set when the caller gave up (timeout); the job then stops at the next safe point, so
        abandoned work does not make the dictations behind it wait for results nobody reads.
        """
        if len(samples) < _MIN_SAMPLES or cancelled.is_set():
            return "", []
        model = self._own_model()
        if cancelled.is_set():
            return "", []
        if len(samples) <= MAX_DIRECT_S * SAMPLE_RATE:
            return self._decode(model, samples, 0.0)

        # Too long for one call: cut at pauses, then every segment is a plain call like a short dictation.
        texts: list[str] = []
        words: list[Word] = []
        for start, end in self._speech_ranges(samples):
            if cancelled.is_set():
                return "", []
            if end - start < _MIN_SAMPLES:
                continue
            text, segment_words = self._decode(model, samples[start:end], start / SAMPLE_RATE)
            texts.append(text)
            words.extend(segment_words)
        return " ".join(t for t in texts if t), words

    @staticmethod
    def _speech_ranges(samples: np.ndarray) -> list[tuple[int, int]]:
        """The pieces of long audio to decode: at most `MAX_DIRECT_S` each, silence and noise left out.

        The meeting cutter finds speech with Silero VAD, which hears a whisper where a level threshold
        (`speech_segments`) drops it. If detection fails, all of the audio is cut at pauses instead.
        """
        from ..transcription.speech_cut import cut_ranges  # lazily: speech_cut imports this module

        pcm = np.clip(samples * 32768.0, -32768, 32767).astype(np.int16)
        return cut_ranges(pcm, speech_only=True)

    def _decode(self, model, chunk: np.ndarray, offset_s: float) -> tuple[str, list[Word]]:
        """One model call on audio the model takes whole; word times are shifted by `offset_s`."""
        if not self.word_timestamps:
            return model.recognize(chunk, sample_rate=SAMPLE_RATE).strip(), []
        result = model.with_timestamps().recognize(chunk, sample_rate=SAMPLE_RATE)
        return result.text.strip(), words_from_tokens(result.tokens or [], result.timestamps or [], offset_s)

    def download_model(self) -> None:
        self._get_model(self.local_model)

    @classmethod
    def download_unloaded(cls, model_id: str) -> None:
        """Download and check a model the app is not using, and leave it out of memory.

        The user may fetch Ultra while v3 stays active; a later switch loads it from disk. A pinned model is only
        fetched and checked: loading it beside the active one could fail for lack of memory after every file had
        arrived. A model onnx-asr downloads by itself has to be loaded to be fetched; it is not kept, unless a switch
        to it comes meanwhile (`keep_model` sets `kept` again).
        """
        if model_download.fetch_pinned(model_id) is not None:
            return
        entry = cls._entry(model_id)
        with cls._state_lock:
            if entry.model is None:
                entry.kept = False
        cls._get_model(model_id)

    async def connect(self) -> None:
        # A hotkey press without the model fails here, before anything is recorded, and the app says where to get it.
        # Claim first, then look: a delete that starts meanwhile either sees the claim and refuses, or has marked the
        # model as being deleted before this looks, and the press fails here, before anything is recorded.
        self._claim()
        try:
            if model_download.is_deleting(self.local_model):
                raise ModelNotDownloaded(self.local_model)
            if not self._loaded():
                model_download.require(self.local_model)
        except BaseException:
            self._unclaim()
            raise
        self._audio_buffer = bytearray()
        self._connected = True
        # Trigger a background load so the first recording doesn't pay the full download and
        # load latency inside finish().
        if self._begin_preload():
            asyncio.get_event_loop().run_in_executor(None, self._preload)

    def _loaded(self) -> bool:
        return self._model is not None or self._entry(self.local_model).model is not None

    def _begin_preload(self) -> bool:
        """Claim the one background load; False when the model is loaded, a load runs, or the last one failed.

        After a failure the next `finish()` makes the one retry, so a press does not cost two download attempts.
        The status is set here, before the load thread starts, so the dashboard never sees a gap.
        """
        with self._state_lock:
            entry = self._entry(self.local_model)
            if self._loaded() or entry.preloading:
                return False
            # A model that is not kept would be loaded here and once more by `finish()`.
            if entry.status["state"] == "error" or not entry.kept:
                return False
            entry.preloading = True
            self._set_status(self.local_model, "loading" if self._is_downloaded(self.local_model) else "downloading")
            return True

    def _preload(self) -> None:
        try:
            self._get_model(self.local_model)
        except Exception:
            logger.exception("Loading the Parakeet model failed")
        finally:
            self._entry(self.local_model).preloading = False

    async def send_audio_chunk(self, pcm16_bytes: bytes) -> None:
        if not self._connected:
            raise RuntimeError("Not connected")
        self._audio_buffer.extend(pcm16_bytes)

    async def finish(self, timeout: float | None = None) -> TranscriptionResult:
        if not self._connected:
            raise RuntimeError("Not connected")

        pcm = bytes(self._audio_buffer)
        dictation = timeout is None
        if timeout is None:
            timeout = self.take_timeout(len(pcm))
        samples = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype=np.int16).astype(np.float32) / 32768.0
        logger.info("Running in-process Parakeet on %.1f s of audio", len(samples) / SAMPLE_RATE)

        result = TranscriptionResult()
        loop = asyncio.get_event_loop()
        cancelled = threading.Event()
        started = asyncio.Event()

        def job() -> tuple[str, list[Word]]:
            if cancelled.is_set():
                return "", []  # nobody waits any more, and the loop may be gone
            loop.call_soon_threadsafe(started.set)
            return self._recognize(samples, cancelled)

        try:
            if len(samples) >= _MIN_SAMPLES:
                # The (first) model load or download is not transcription: it gets no part of the timeout, or the
                # first dictation after a start would time out and lose its text.
                await asyncio.wait_for(
                    loop.run_in_executor(None, self._own_model),
                    timeout=max(timeout, MODEL_LOAD_TIMEOUT_S),
                )
            work = loop.run_in_executor(self._executor, job)
            if dictation:  # the wait behind another job is not its own time; a caller's timeout is for everything
                await asyncio.wait_for(started.wait(), timeout=QUEUE_TIMEOUT_S)
            text, words = await asyncio.wait_for(work, timeout=timeout)
            result.finalize(text=text)
            result.words = words
            logger.info("Transcription done: %s", Text(result.text))
        except TimeoutError:
            logger.warning("In-process transcription timed out after %.0fs", timeout)
        finally:
            # Stops a job still queued or running (a timeout, a cancelled task); a no-op once it is done.
            cancelled.set()
            # Also after a load or ONNX error, which propagates: no stale audio, no half-open recording.
            self._connected = False
            self._unclaim()
            self._audio_buffer = bytearray()
        return result

    async def disconnect(self) -> None:
        self._audio_buffer = bytearray()
        self._connected = False
        self._unclaim()

    @property
    def connected(self) -> bool:
        return self._connected
