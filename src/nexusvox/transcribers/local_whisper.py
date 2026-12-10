"""In-process faster-whisper transcriber for CPU (and optional GPU) mode.

Loads the model once and caches it at the class level — switching away from
Whisper and back reuses the already-loaded instance. The model is downloaded through faster-whisper's
HuggingFace Hub integration (~/.cache/huggingface on Linux/macOS,
%USERPROFILE%\\.cache\\huggingface on Windows), but only once the user has started the download in the
dashboard (`model_download`); until then `connect` raises `ModelNotDownloaded`.
"""

from __future__ import annotations

import asyncio
import io
import logging
import threading

from ..config import MODEL_REGISTRY, InferenceConfig
from ..system.logsetup import Text
from ..system.paths import models_dir
from ..transcription import model_download
from ..transcription.transcriber import BaseTranscriber, TranscriptionResult, pcm16_to_wav_bytes

logger = logging.getLogger(__name__)

# Waiting for the (first) load of the model is bounded by this, not by the timeout of a take.
MODEL_LOAD_TIMEOUT_S = 300.0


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
                cls._model_cache[key] = WhisperModel(
                    hf_name,
                    device=device,
                    compute_type=compute_type,
                    download_root=_download_root(),
                )
                logger.info("faster-whisper model ready")
            return cls._model_cache[key]

    def _key(self) -> tuple[str, str, str]:
        return (self._hf_name, self._device, self._compute_type)

    def _require_model(self) -> None:
        """Refuse to download a model that is not on disk and whose download the user has not started."""
        if self._key() not in self._model_cache:
            model_download.require(self.local_model)

    def download_model(self) -> None:
        self._get_model(*self._key())

    async def connect(self) -> None:
        self._require_model()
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
        return result

    async def disconnect(self) -> None:
        self._audio_buffer = bytearray()
        self._connected = False

    @property
    def connected(self) -> bool:
        return self._connected
