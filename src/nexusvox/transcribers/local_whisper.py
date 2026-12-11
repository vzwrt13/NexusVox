"""In-process faster-whisper transcriber for CPU (and optional GPU) mode.

Loads the model once and caches it at the class level — switching away from
Whisper and back reuses the already-loaded instance. The model lives in the Hugging Face cache (the installed app's
models folder, from source huggingface_hub's own), where `model_download.fetch_files` puts its files once the user has
started the download in the dashboard, so the page shows how far it is; faster-whisper then loads them from there.
Until then `connect` raises `ModelNotDownloaded`.

The user may delete the copy in Settings > Models (`delete_downloaded`): not while it loads or while a dictation, an
upload or a meeting uses it (`model_download.acquire`, `hold`).
"""

from __future__ import annotations

import asyncio
import gc
import io
import logging
import threading

from ..config import MODEL_REGISTRY, InferenceConfig
from ..system.logsetup import Text
from ..system.paths import models_dir
from ..transcription import model_download
from ..transcription.model_download import ModelNotDownloaded
from ..transcription.transcriber import BaseTranscriber, TranscriptionResult, pcm16_to_wav_bytes

logger = logging.getLogger(__name__)

# Waiting for the (first) load of the model is bounded by this, not by the timeout of a take.
MODEL_LOAD_TIMEOUT_S = 300.0
# How long a delete waits for the model's lock: a lookup holds it for a moment, a load for as long as it takes.
DELETE_LOCK_WAIT_S = 1.0


def _download_root() -> str | None:
    """The models folder of the installed app; None from source, which keeps the Hugging Face cache."""
    folder = models_dir()
    return str(folder) if folder is not None else None


class LocalWhisperTranscriber(BaseTranscriber):
    """Transcribe with faster-whisper in-process. No HTTP, no Docker."""

    needs_docker = False
    device = "cpu"
    timeout_per_audio_s = 3.0  # far slower than Parakeet, and slow PCs run it slower than real time

    _model_cache: dict[tuple[str, str, str], object] = {}
    _cache_lock = threading.Lock()
    _loading: set[str] = set()  # Hugging Face names of the models being loaded (or downloaded by faster-whisper)

    def __init__(
        self,
        config: InferenceConfig,
        device: str,
        compute_type: str,
    ) -> None:
        registry = MODEL_REGISTRY[config.model]
        self._hf_name = str(registry["hf_name"])
        self._device = device
        self.device = "gpu" if device.startswith("cuda") else "cpu"
        self._compute_type = compute_type
        self._audio_buffer = bytearray()
        self._sample_rate = 16_000
        self._connected = False
        self._claimed = False
        self._claim_lock = threading.Lock()
        self.model = self._hf_name
        self.local_model = config.model

    @classmethod
    def _get_model(cls, hf_name: str, device: str, compute_type: str):
        """Load or reuse a cached WhisperModel for the given parameters."""
        key = (hf_name, device, compute_type)
        with cls._cache_lock:
            if key not in cls._model_cache:
                from faster_whisper import WhisperModel

                logger.info(
                    "Loading faster-whisper model %s on %s (%s)...",
                    hf_name,
                    device,
                    compute_type,
                )
                cls._loading.add(hf_name)
                try:
                    cls._model_cache[key] = WhisperModel(
                        hf_name,
                        device=device,
                        compute_type=compute_type,
                        download_root=_download_root(),
                    )
                finally:
                    cls._loading.discard(hf_name)
                logger.info("faster-whisper model ready")
            return cls._model_cache[key]

    def _key(self) -> tuple[str, str, str]:
        return (self._hf_name, self._device, self._compute_type)

    def _require_model(self) -> None:
        """Refuse to download a model that is not on disk and whose download the user has not started."""
        if self._key() not in self._model_cache:
            model_download.require(self.local_model)

    def download_model(self) -> None:
        """The user's Download: fetch the files with their progress (`fetch_files`), then load them. Blocking."""
        model_download.fetch_files(self.local_model)
        self._get_model(*self._key())

    @classmethod
    def is_loading(cls, model_id: str) -> bool:
        """Whether the model is being loaded right now."""
        return str(MODEL_REGISTRY[model_id]["hf_name"]) in cls._loading

    @classmethod
    def delete_downloaded(cls, model_id: str) -> int:
        """Drop the model from memory and delete its files; returns the bytes freed. Blocking.

        Raises `DeleteRefused` when it is loading or in use (the dashboard checks that first; this is the second look,
        under the cache's lock, so no load starts meanwhile), `ModelFilesLocked` when a file could not be removed.
        """
        hf_name = str(MODEL_REGISTRY[model_id]["hf_name"])
        if not cls._cache_lock.acquire(timeout=DELETE_LOCK_WAIT_S):  # a load holds it from start to end
            raise model_download.DeleteRefused("The model is being downloaded or loaded right now.")
        try:
            if model_download.in_use(model_id):
                raise model_download.DeleteRefused("A dictation, upload or meeting is using the model right now.")
            for key in [key for key in cls._model_cache if key[0] == hf_name]:
                del cls._model_cache[key]
            gc.collect()  # the model's memory, and any file it still holds, go with its last reference
            return model_download.delete_files(model_id)
        finally:
            cls._cache_lock.release()

    def _claim(self) -> None:
        """Count this transcriber as a user of its model until `_unclaim`: a delete waits for the take to end."""
        with self._claim_lock:
            if not self._claimed:
                self._claimed = True
                model_download.acquire(self.local_model)

    def _unclaim(self) -> None:
        with self._claim_lock:
            if self._claimed:
                self._claimed = False
                model_download.release(self.local_model)

    async def connect(self) -> None:
        # Claim first, then look: a delete that starts meanwhile either sees the claim and refuses, or has marked the
        # model as being deleted, and the press fails here, before anything is recorded.
        self._claim()
        try:
            if model_download.is_deleting(self.local_model):
                raise ModelNotDownloaded(self.local_model)
            self._require_model()
        except BaseException:
            self._unclaim()
            raise
        self._audio_buffer = bytearray()
        self._connected = True
        # Trigger a background load so the first recording doesn't pay the
        # full model-load latency inside finish().
        loop = asyncio.get_event_loop()
        if self._key() not in self._model_cache:
            loop.run_in_executor(None, self._get_model, self._hf_name, self._device, self._compute_type)

    async def send_audio_chunk(self, pcm16_bytes: bytes) -> None:
        if not self._connected:
            raise RuntimeError("Not connected")
        self._audio_buffer.extend(pcm16_bytes)

    async def finish(self, timeout: float | None = None) -> TranscriptionResult:
        if not self._connected:
            raise RuntimeError("Not connected")
        if timeout is None:
            timeout = self.take_timeout(len(self._audio_buffer))

        wav_bytes = pcm16_to_wav_bytes(bytes(self._audio_buffer), sample_rate=self._sample_rate)
        logger.info("Running in-process Whisper on %d bytes of WAV", len(wav_bytes))

        result = TranscriptionResult()
        loop = asyncio.get_event_loop()
        cancelled = threading.Event()

        def _transcribe() -> str:
            if cancelled.is_set():
                return ""
            model = self._get_model(self._hf_name, self._device, self._compute_type)
            segments, _info = model.transcribe(
                io.BytesIO(wav_bytes),
                beam_size=1,
            )
            texts = []
            for segment in segments:  # decoded one by one, so a job nobody waits for stops between two
                if cancelled.is_set():
                    break
                texts.append(segment.text.strip())
            return " ".join(texts).strip()

        try:
            # Loading the model is not transcription: it gets no part of the timeout.
            await asyncio.wait_for(
                loop.run_in_executor(None, self._get_model, self._hf_name, self._device, self._compute_type),
                timeout=max(timeout, MODEL_LOAD_TIMEOUT_S),
            )
            text = await asyncio.wait_for(loop.run_in_executor(None, _transcribe), timeout=timeout)
            result.finalize(text=text)
            logger.info("Transcription done: %s", Text(result.text))
        except TimeoutError:
            logger.warning("In-process transcription timed out after %.0fs", timeout)
        finally:
            cancelled.set()
            self._connected = False
            self._audio_buffer = bytearray()
            self._unclaim()
        return result

    async def disconnect(self) -> None:
        self._audio_buffer = bytearray()
        self._connected = False
        self._unclaim()

    @property
    def connected(self) -> bool:
        return self._connected
