"""A dictation that could not be transcribed: keep its recording, say so, and transcribe it again on request."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from dataclasses import replace

import numpy as np

from ..dictation.feedback import beep_error
from ..dictation.lang_detect import stored_language
from ..dictation.overlay import ERROR
from ..dictation.pipeline import process_text
from ..extensions import ActiveApp, dictation_hook_timeout_s, loaded_extensions
from ..storage.failed_takes import FailedTakes
from ..transcription.file_transcribe import MAX_CHUNK_MS, TARGET_RATE, transcribe_file
from ..transcription.model_download import ModelNotDownloaded
from ..transcription.speech_cut import cut_ranges
from ..transcription.transcriber import TranscriptionTimedOut, pcm16_to_wav_bytes
from .common import logger
from .feedback import _play


class TranscriptionAbandoned(RuntimeError):
    """The user stopped waiting for a transcription that takes long, by a new press or a model switch."""


def chunks_at_pauses(pcm: bytes) -> list[bytes]:
    """A recording as WAV chunks of up to `MAX_CHUNK_MS`, cut at pauses, so no chunk boundary splits a word."""
    samples = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype=np.int16)
    limit = TARGET_RATE * MAX_CHUNK_MS // 1000
    bounds: list[list[int]] = []
    for start, end in cut_ranges(samples, speech_only=False):
        if bounds and end - bounds[-1][0] <= limit:
            bounds[-1][1] = end
        else:
            bounds.append([start, end])
    return [pcm16_to_wav_bytes(samples[start:end].tobytes()) for start, end in bounds]


def _protect_kept(text: str) -> tuple[str, Callable[[str], str | None]] | None:
    """The extensions' `protect` on a kept recording, with a budget of its own: the app's one belongs to the
    dictation that may be running meanwhile."""
    registry = loaded_extensions()
    if registry is None or not registry.has_protect_hook():
        return None
    budget_s = dictation_hook_timeout_s()
    answer = registry.protect(text, ActiveApp(), budget_s=budget_s)
    if answer is None:
        return None
    protected, restore = answer
    return protected, lambda restoring: restore(restoring, budget_s=budget_s)


class FailedDictations:
    """The part of `NexusVoxApp` that holds on to a dictation whose transcription failed."""

    _failed_takes: FailedTakes | None = None  # set in `__init__`; a test App built without it keeps nothing
    _remote_error = ""  # why a phone recording got no text, for its `done` message
    _retrying: frozenset[str] = frozenset()  # ids being transcribed again
    _retry_lock = threading.Lock()

    def _keep_failed_take(self, pcm: bytes | bytearray) -> bool:
        """Keep the recording of a failed transcription. Blocking (a file write); never raises."""
        if self._failed_takes is None or not pcm:
            return False
        try:
            take = self._failed_takes.keep(pcm, self._config.audio.sample_rate)
        except Exception:
            logger.exception("Could not keep the recording")
            return False
        logger.info("The recording is kept (%d ms, %s)", take.duration_ms, "on disk" if take.stored else "in memory")
        return True

    async def _report_failed_take(self, pcm: bytes | bytearray, exc: Exception, *, remote: bool, keep: bool) -> None:
        """Keep the recording and tell the user. *keep* is off for what is not a dictation: a command or an
        instruction for selected text, which cannot be run later."""
        kept = keep and await asyncio.get_running_loop().run_in_executor(None, self._keep_failed_take, pcm)
        abandoned = isinstance(exc, TranscriptionAbandoned)
        if abandoned:
            message = "The transcription was stopped before it was done."
        elif isinstance(exc, TranscriptionTimedOut):
            message = "The transcription took too long."
        else:
            message = "The transcription failed."
        if kept:
            message += " Your recording is kept: transcribe it again on the dashboard's Home tab."
        if remote:
            self._remote_error = message
        if abandoned:
            pass  # the user did it, and may already be speaking into the next recording
        elif remote:
            _play(beep_error)
        else:
            self._cue(beep_error, ERROR)
        self._notify(message)

    # ---- For the dashboard (called on its threads) ---------------------------

    def get_failed_takes(self) -> list[dict]:
        """The kept recordings, newest first."""
        if self._failed_takes is None:
            return []
        return [
            {
                "id": take.id,
                "created_at_ms": take.created_at_ms,
                "duration_ms": take.duration_ms,
                "stored": take.stored,
                "retrying": take.id in self._retrying,
            }
            for take in self._failed_takes.takes()
        ]

    def discard_failed_take(self, take_id: str) -> dict:
        with self._retry_lock:
            if take_id in self._retrying:
                return {"ok": False, "error": "This recording is being transcribed right now"}
            try:
                if self._failed_takes is None or not self._failed_takes.remove(take_id):
                    return {"ok": False, "error": "This recording is no longer there"}
            except OSError as exc:
                return {"ok": False, "error": f"The recording could not be deleted: {exc}"}
        return {"ok": True}

    def retry_failed_take(self, take_id: str) -> dict:
        """Transcribe a kept recording again with the current model (blocking).

        The text goes through the dictation pipeline and is saved like a dictation. It is not typed: the window in
        front is the dashboard. The paste key pastes it. Until it is saved, the recording stays.
        """
        with self._retry_lock:
            if take_id in self._retrying:
                return {"ok": False, "error": "This recording is being transcribed right now"}
            self._retrying |= {take_id}
        try:
            return self._retry(take_id)
        except ModelNotDownloaded as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:
            logger.exception("Transcribing a kept recording again failed")
            return {"ok": False, "error": f"The transcription failed again: {exc}"}
        finally:
            with self._retry_lock:
                self._retrying -= {take_id}

    def _retry(self, take_id: str) -> dict:
        pcm = self._failed_takes.pcm(take_id) if self._failed_takes is not None else None
        if pcm is None:
            return {"ok": False, "error": "This recording is no longer there"}
        # A transcriber of its own: the app's one belongs to the next dictation. The model is settled here, so a
        # switch meanwhile changes neither what transcribes nor what is stored with the text.
        inference, model = replace(self._config.inference), self._transcriber.model
        try:
            result = asyncio.run(transcribe_file(chunks_at_pauses(pcm), inference, cut="short", whole=True))
        except TranscriptionTimedOut:
            return {"ok": False, "error": "The transcription took too long again. The recording is still kept."}
        raw_text = result.text.strip()
        if not raw_text:
            return {"ok": False, "error": "No words were found in this recording."}
        # As for a phone recording: the text is wanted, never a PC action.
        processed = process_text(
            raw_text,
            self._config,
            self._db.get_dictionary_entries(),
            remote=True,
            protect_fn=_protect_kept,
        )
        record = self._db.save_transcription(
            text=processed.saved,
            language=stored_language(raw_text),
            duration_ms=len(pcm) // 2 * 1000 // self._config.audio.sample_rate,
            confidence=result.confidence,
            model=model,
            translated=processed.translation.translated,
            translate_source=processed.translation.source,
            translate_ms=processed.translation.ms,
            translate_error=processed.translation.error,
            cleanup_status=processed.cleanup.status,
            cleanup_ms=processed.cleanup.ms,
            llm_model=processed.cleanup.llm_model,
            llm_url=processed.cleanup.llm_url,
            cleanup_level=processed.cleanup.level,
        )
        if processed.typed:
            self._last_typed = processed.typed
            self._last_typed_rewritten = False
        self._stats_pool.submit(self._store_stat, self._db.record_dictionary_hits, processed.dictionary_hits)
        try:
            self._store_audio(bytearray(pcm), record.id)
            self._failed_takes.remove(take_id)
        except Exception:
            # The text is safe, so this is no failure. The recording stays: it may be the only copy of the audio.
            logger.exception("Could not move a kept recording to the stored ones")
        return {"ok": True, "text": processed.typed}
