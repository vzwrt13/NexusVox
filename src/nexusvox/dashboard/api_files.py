"""Dashboard API: file transcriptions, from the upload to the stored row and its exports."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import tempfile
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path

from ..dictation.lang_detect import stored_language
from ..extensions import HOOK_TIMEOUT_S, file_transcript_from_record
from ..file_cleanup import clean_transcript
from ..llm import config_for
from ..transcription.diarization import speaker_turns
from ..transcription.exports import NO_TIMING_HINT, SUBTITLE_TARGET_IDS
from ..transcription.file_transcribe import (
    ALLOWED_EXTENSIONS,
    MAX_DETECTION_S,
    MAX_UPLOAD_BYTES,
    MAX_UPLOAD_LABEL,
    TEMP_PREFIX,
    convert_to_wav,
    detection_too_long_note,
    file_extension,
    transcribe_file,
)
from ..transcription.speaker_fallback import speaker_detection_job
from .api_base import AUDIO_UNREACHABLE, DashboardState, logger
from .file_jobs import FileJob

# The longest title a file transcription can carry (the column is VARCHAR(255)).
MAX_TITLE_LENGTH = 255
# Names Windows will not create as a file, with or without an extension.
_RESERVED_FILENAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{n}" for n in range(1, 10)),
    *(f"LPT{n}" for n in range(1, 10)),
}
# A kept copy until its row is saved; only then it gets the `.wav` name the row gives it.
_PARTIAL_SUFFIX = ".part"
# The names `_keep_upload_audio` gives the copies.
_KEPT_NAME = re.compile(r"upload-\d{8}-\d{6}-[0-9a-f]{8}\.wav")
# Windows refuses to delete or rename a file that is open: a player that just stopped or a virus scanner lets go soon.
_HELD_TRIES = 10
_HELD_PAUSE_S = 0.2
_UNSAFE_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _safe_stem(name: str) -> str:
    """`name` as Windows accepts it for a file; empty when nothing of it is left."""
    stem = _UNSAFE_FILENAME_CHARS.sub("_", name).strip(" .")
    return "_" + stem if stem.split(".")[0].upper() in _RESERVED_FILENAMES else stem


def _export_stem(record) -> str:
    """The download name (without extension) of an export: the title when set, else the file or folder name."""
    return _safe_stem(record.title or "") or _safe_stem(Path(record.original_filename).stem) or "transcript"


def _remove(path: Path) -> None:
    """Delete a file of a job; one that is already gone, or one Windows still holds, is not an error."""
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Could not delete the file %s: %s", path, exc)


def _while_held(action: Callable[..., object], *args, **kwargs) -> None:
    """Run a delete or rename, again for up to two seconds while another program holds the file."""
    for left in reversed(range(_HELD_TRIES)):
        try:
            action(*args, **kwargs)
            return
        except PermissionError:
            if not left:
                raise
            time.sleep(_HELD_PAUSE_S)


def _save_error(exc: Exception) -> object:
    """What went wrong with a save. A database error's own text also quotes the row, and so the transcript."""
    return getattr(exc, "orig", None) or exc


class FilesMixin(DashboardState):
    """Uploads, the jobs that transcribe them, and the rows uploads and meetings share."""

    def sweep_upload_leftovers(self) -> None:
        """Delete the temporary upload and conversion files and the audio copies without a row that a quit or crash
        left behind (job threads are daemons, so their cleanup never runs then). A copy whose row was saved gets its
        `.wav` name instead, and kept audio is never touched. Runs at start, when no job of this process exists and a
        second instance is refused; never raises."""
        try:
            for kind in ("upload", "convert"):
                for path in Path(tempfile.gettempdir()).glob(f"{TEMP_PREFIX}{kind}-*"):
                    if path.is_file():
                        _remove(path)
            self._sweep_partial_copies()
        except Exception:
            logger.exception("Sweeping the leftover upload files failed")

    def _sweep_partial_copies(self) -> None:
        """Finish or delete the copies that still carry their `.part` name; without the rows, none is touched."""
        if self._db is None:
            return
        named = {(self._db_dir() / stored).resolve() for stored in self._db.upload_audio_paths()}
        # Also where `audio_dir` pointed before: the rows still name those folders.
        folders = {self._uploads_dir().resolve(), *(p.parent for p in named if _KEPT_NAME.fullmatch(p.name))}
        for folder in folders:
            for partial in folder.glob(f"upload-*{_PARTIAL_SUFFIX}"):
                kept = partial.with_suffix(".wav")
                if kept in named and not kept.exists():
                    try:
                        _while_held(os.replace, partial, kept)
                    except OSError as exc:  # the next start tries again
                        logger.warning("Could not finish the stored audio %s: %s", kept, exc)
                else:
                    _remove(partial)

    def _uploads_dir(self) -> Path:
        """Where the app keeps its own copies of uploaded audio: `uploads/` inside the audio directory."""
        return self._db_dir() / self._config.database.audio_dir / "uploads"

    def _keep_upload_audio(self, audio: Path) -> Path:
        """Copy a job's converted audio (16 kHz mono WAV, which every browser plays and seeks in) into the uploads
        folder and return the path its row names. The file keeps its `.part` name until the row is saved, so a quit
        in between leaves nothing the start-up sweep cannot place. Raises when the copy cannot be written, and then
        leaves nothing behind."""
        folder = self._uploads_dir()
        folder.mkdir(parents=True, exist_ok=True)
        kept = folder / f"upload-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}.wav"
        partial = kept.with_suffix(_PARTIAL_SUFFIX)
        try:
            shutil.copyfile(audio, partial)
        except BaseException:
            _remove(partial)
            raise
        return kept

    def start_file_transcription(
        self, source: Path, filename: str, *, diarize: bool = False, cleanup_level: str = ""
    ) -> dict:
        """Check an uploaded file and transcribe it in the background; `{"ok": True, "job_id"}` at once.

        `source` is the upload saved to disk (never read into memory); this call owns it and deletes it when the
        job ends or fails, or at once when the file is refused.

        A `cleanup_level` of `light` or `medium` also runs the transcript through the [llm] model;
        anything else is no cleanup.

        Progress and the outcome are read with `get_file_job` / `get_current_file_job`.
        """
        job = None
        try:
            error = self.check_upload_name(filename) or self._check_upload_size(source)
            if error:
                return {"ok": False, "error": error}

            def work(job: FileJob) -> dict:
                try:
                    return self.upload_and_transcribe(
                        source, filename, diarize=diarize, cleanup_level=cleanup_level, job=job
                    )
                finally:
                    _remove(source)

            job = self._file_jobs.start(filename, work)
        finally:
            if job is None:  # refused, busy or failed to start: no job will remove the file
                _remove(source)
        if job is None:
            return {"ok": False, "busy": True, "error": "Another file is still being transcribed"}
        return {"ok": True, "job_id": job.id}

    def get_file_job(self, job_id: str) -> dict | None:
        return self._file_jobs.get(job_id)

    def get_current_file_job(self) -> dict | None:
        """The running file job, or the latest one whose ending no client has read yet."""
        return self._file_jobs.current()

    def check_upload_name(self, filename: str) -> str:
        """Why a file of this name cannot be transcribed (checked before its body is saved), or an empty string."""
        if self._db is None:
            return "DB not available"
        ext = file_extension(filename)
        if ext not in ALLOWED_EXTENSIONS:
            return f"Unsupported format: {ext}"
        return ""

    @staticmethod
    def _check_upload_size(source: Path) -> str:
        """Why a saved upload is too big, or an empty string."""
        if source.stat().st_size > MAX_UPLOAD_BYTES:
            return f"File too large (max {MAX_UPLOAD_LABEL})"
        return ""

    def upload_and_transcribe(
        self,
        source: Path,
        filename: str,
        *,
        diarize: bool = False,
        cleanup_level: str = "",
        job: FileJob | None = None,
    ) -> dict:
        """Convert an uploaded audio file on disk, transcribe it, and save to DB (blocking); the file is already
        checked and is left in place (the caller removes it).

        With `diarize`, the saved and returned text is labelled by speaker when the model supports it.
        With a `cleanup_level`, the transcript is also cleaned up by the [llm] model; that text is saved
        beside the transcript, never in place of it. `job` receives the stage as the work moves on.

        With `[meeting].store_audio` on, a copy of the converted audio is kept for playback with the saved row.
        """
        started = time.monotonic()
        store_audio = self._config.meeting.store_audio  # read once: a switch mid-job applies from the next one
        progress = job.update if job else None
        logger.info("File transcription started: %d KB", source.stat().st_size // 1024)
        if not diarize:
            logger.info("Speaker detection was not requested for this upload (the Detect speakers switch was off)")
        if progress:
            progress("converting")

        try:
            audio = convert_to_wav(source)
        except Exception as exc:
            logger.error("Audio conversion failed for %s: %s", filename, exc)
            return {"ok": False, "error": f"Audio conversion failed: {exc}"}

        # The converted audio (a temporary file) is deleted when the job ends, however it ends: after the extension
        # hooks have returned, because `on_file_transcribed` may read it (`FileTranscript.audio_path`).
        try:
            duration_ms = audio.duration_ms
            # A recording over the cap skips speaker detection: no switch to Parakeet (its container would start for
            # nothing), and the job says why there are no speakers.
            detect = diarize and duration_ms / 1000 <= MAX_DETECTION_S
            # A model without speaker detection runs this upload on Parakeet (see `speaker_fallback`). The container,
            # if the job started it, is stopped as soon as the transcription is done: the cleanup may need the VRAM.
            # A copy: a model switch during the upload changes neither what transcribes it nor the model stored with it.
            inference = replace(self._config.inference)
            try:
                with speaker_detection_job(
                    inference,
                    wanted=detect,
                    what="upload",
                    active_model=lambda: self._config.inference.model,
                    pro_licensed=self.extensions.pro_licensed,
                ) as speakers:
                    result = self._transcribe_wav_chunks(
                        audio,
                        word_timestamps=True,
                        diarize=detect,
                        on_progress=progress,
                        inference=speakers.config,
                        explain_no_speakers=not speakers.failed,
                    )
            except Exception as exc:
                logger.error("Transcription failed for %s: %s", filename, exc)
                return {"ok": False, "error": f"Transcription failed: {exc}"}

            notes = [speakers.notice, *result.notes] if speakers.notice else list(result.notes)
            speaker_note = result.speaker_note or (speakers.notice if speakers.failed else "")
            if diarize and not detect:
                speaker_note = detection_too_long_note()
                notes.append(speaker_note)
            cleaned_text = None
            if cleanup_level and result.text:
                try:
                    cleaned = clean_transcript(
                        result.text, cleanup_level, config_for(self._config.llm, "file_cleanup"), progress
                    )
                except Exception as exc:  # clean_transcript reports model failures itself; this is a bug
                    logger.exception("Cleaning up the transcript of %s failed: %s", filename, exc)
                    notes.append("Text cleanup failed; the transcript is saved as transcribed.")
                else:
                    if cleaned.note:
                        notes.append(cleaned.note)
                    if cleaned.text != result.text:
                        cleaned_text = cleaned.text

            processing_ms = int((time.monotonic() - started) * 1000)
            kept: Path | None = None
            if store_audio:
                if progress:
                    progress("saving")
                try:
                    kept = self._keep_upload_audio(audio.path)
                except Exception as exc:  # disk full, no permission: the transcript is saved without audio
                    logger.error("Keeping the audio of %s failed: %s", filename, exc)
                    reason = getattr(exc, "strerror", None) or exc
                    notes.append(f"The audio could not be stored, so this upload cannot be played back: {reason}")
            return self._store_file_transcription(
                filename,
                notes,
                progress,
                kept_audio=kept,
                text=result.text,
                duration_ms=duration_ms,
                confidence=result.confidence,
                words=result.words,
                model=speakers.config.model,
                cleaned_text=cleaned_text,
                cleanup_level=cleanup_level,
                processing_ms=processing_ms,
                hook_audio_path=audio.path,
                speaker_detection_ran=result.speaker_detection_ran,
                speaker_note=speaker_note or None,
                timing_note=(result.timing_note if result.words else "") or None,
            )
        finally:
            audio.close()

    def _store_file_transcription(
        self,
        filename: str,
        notes: list[str],
        progress,
        *,
        kept_audio: Path | None = None,
        hook_audio_path: Path | None = None,
        speaker_detection_ran: bool = False,
        **fields,
    ) -> dict:
        """Save a finished file transcription, run the extension hook and build the job result (blocking).

        `fields` go to `Database.save_file_transcription`; the language is detected from the text.
        `kept_audio` is an upload's copy (`_keep_upload_audio`): the saved row names it. When the row cannot be saved
        with it, the copy goes and the row is saved without audio: the copy may have taken the last free space.
        `hook_audio_path` is the audio file the extension hooks may read (`FileTranscript.audio_path`); it is not
        stored (the row's own `audio_path` is one of `fields`), and the caller keeps it until this returns.
        `speaker_detection_ran` goes to the hooks the same way.
        """
        if progress:
            progress("saving")

        def save(**audio):
            return self._db.save_file_transcription(
                language=stored_language(fields.get("text", ""), strip_labels=True),
                original_filename=filename,
                **{"model": self._config.inference.model, **fields, **audio},
            )

        try:
            if kept_audio is None:
                record = save()
            else:
                try:
                    record = save(audio_path=self._stored_audio_path(kept_audio))
                except Exception as exc:
                    reason = _save_error(exc)
                    logger.warning("Saving %s with its audio failed, trying without: %s", filename, reason)
                    _remove(kept_audio.with_suffix(_PARTIAL_SUFFIX))
                    record = save()
                    notes.append(f"The audio could not be stored, so this upload cannot be played back: {reason}")
                else:
                    self._finish_kept_audio(kept_audio, notes)
        except Exception as exc:
            logger.error("Saving the transcription of %s failed: %s", filename, _save_error(exc))
            return {"ok": False, "error": f"Saving the transcript failed: {_save_error(exc)}"}
        logger.info(
            "Transcription saved: id=%s, kind=%s, %.1f s of audio",
            record.id,
            record.kind,
            (record.duration_ms or 0) / 1000,
        )

        extension_results: dict = {}
        try:
            transcript = replace(
                file_transcript_from_record(record),
                audio_path=hook_audio_path,
                speaker_detection_ran=speaker_detection_ran,
            )
            extension_results, extension_notes = self.extensions.file_transcribed(transcript)
            notes.extend(extension_notes)
        except Exception as exc:  # the transcript is stored; extensions are an extra
            logger.exception("Extensions could not process the transcription of %s: %s", filename, exc)
            notes.append(f"Extensions could not process this transcript: {exc}")

        return {
            "ok": True,
            "notes": notes,
            "extensions": extension_results,
            "id": record.id,
            "kind": record.kind,
            "text": record.text,
            "cleaned_text": record.cleaned_text,
            "cleanup_level": record.cleanup_level,
            "language": record.language,
            "duration_ms": record.duration_ms,
            "model": record.model,
            "original_filename": record.original_filename,
            "created_at": record.created_at.isoformat() if record.created_at else None,
        }

    @staticmethod
    def _finish_kept_audio(kept: Path, notes: list[str]) -> None:
        """Give a copy its final name once its row is saved; when that fails, the next start does it."""
        try:
            _while_held(os.replace, kept.with_suffix(_PARTIAL_SUFFIX), kept)
        except OSError as exc:
            logger.warning("Could not finish the stored audio %s: %s", kept, exc)
            notes.append("The audio can be played back after the next start of NexusVox.")

    def _delete_upload_audio(self, stored: str) -> str:
        """Delete the app's copy of an upload. Why its row has to stay (the file is still there, or may be), or an
        empty string. A copy that is already gone is fine."""
        path = (self._db_dir() / stored).resolve()
        # A copy made before `audio_dir` was changed lies outside today's folders; its folder and name tell it.
        ours = path.parent.name == "uploads" and _KEPT_NAME.fullmatch(path.name)
        if ours or any(path.is_relative_to(r) for r in (*self._audio_roots(), self._uploads_dir().resolve())):
            for file in (path, path.with_suffix(_PARTIAL_SUFFIX)):
                _while_held(file.unlink, missing_ok=True)
        elif path.exists():
            logger.warning("Left a stored audio path outside the data folders alone: %s", path)
            return "The audio file is outside the app's audio folders. Nothing was deleted."
        # A file on a drive that is not connected looks like one that is gone.
        return AUDIO_UNREACHABLE if self._audio_folder_unreachable(path.parent.parent) else ""

    def delete_file_transcription(self, tid: int) -> dict:
        """Delete an upload or a meeting with its audio: the app's copy of an upload, a meeting's whole folder
        (whatever is left of `mic.wav`, `system.wav`, `meeting.wav` and `meeting.json`).
        A file that is already gone does not stop it; one that cannot be deleted or reached keeps the row."""
        record = self._db.get_file_transcription(tid) if self._db else None
        if record is None:
            return {"ok": False, "error": "Unknown file transcription"}
        try:
            if (record.kind or "upload") == "meeting":
                self._remove_meeting_files(record)
            elif record.audio_path:
                error = self._delete_upload_audio(record.audio_path)
                if error:
                    return {"ok": False, "error": error}
        except OSError as exc:
            logger.error("Deleting the audio of file transcription %s failed: %s", tid, exc)
            return {"ok": False, "error": f"Could not delete the audio files: {exc}"}
        self._db.delete_file_transcription(tid)
        self.extensions.forget_upload(tid)
        return {"ok": True}

    def get_file_audio_path(self, tid: int) -> str | None:
        """Absolute path of the playable audio kept for a meeting (its mix) or an upload (its copy), if any."""
        record = self._db.get_file_transcription(tid) if self._db else None
        if record is None or not record.audio_path:
            return None
        path = self._db_dir() / record.audio_path
        return str(path) if path.is_file() else None

    def _transcribe_wav_chunks(
        self,
        wav_chunks: Sequence[bytes],
        *,
        word_timestamps: bool = False,
        diarize: bool = False,
        on_progress: Callable[..., None] | None = None,
        inference=None,
        explain_no_speakers: bool = True,
        cut=None,
    ):
        """Transcribe WAV chunks with the current model, or with `inference` when a job brings its own (blocking)."""
        return asyncio.run(
            transcribe_file(
                wav_chunks,
                inference or self._config.inference,
                word_timestamps=word_timestamps,
                diarize=diarize,
                on_progress=on_progress,
                explain_no_speakers=explain_no_speakers,
                cut=cut,
            )
        )

    def rename_file_transcription(self, tid: int, title: object) -> dict:
        """Give an upload or meeting a title (trimmed, at most 255 characters); an empty or null one clears it.

        A failure carries the HTTP `status` that fits it."""
        if title is not None and not isinstance(title, str):
            return {"ok": False, "status": 400, "error": "title must be a string or null"}
        title = (title or "").strip()
        if len(title) > MAX_TITLE_LENGTH:
            return {"ok": False, "status": 400, "error": f"title is longer than {MAX_TITLE_LENGTH} characters"}
        record = self._db.set_file_transcription_title(tid, title or None) if self._db else None
        if record is None:
            return {"ok": False, "status": 404, "error": "Unknown file transcription"}
        return {"ok": True, "id": record.id, "title": record.title}

    def get_file_transcriptions(self, limit: int = 50, kind: str | None = None) -> list[dict]:
        """Return file transcription records; `kind` (`upload` / `meeting`) narrows them."""
        if self._db is None:
            return []
        rows = self._db.get_file_transcriptions(limit, kind)
        # One budget for the whole list, so a slow extension delays it by one timeout, not one per row.
        deadline = time.monotonic() + HOOK_TIMEOUT_S
        out = []
        for r in rows:
            text, cleaned_text = self._displayed(r, deadline)
            out.append(
                {
                    "id": r.id,
                    "text": text,
                    "cleaned_text": cleaned_text,
                    "cleanup_level": r.cleanup_level,
                    "language": r.language,
                    "duration_ms": r.duration_ms,
                    "model": r.model,
                    "original_filename": r.original_filename,
                    "title": r.title,
                    "kind": r.kind or "upload",
                    "has_audio": bool(r.audio_path),
                    "speaker_note": self._speaker_note(r, deadline),
                    "timing_note": r.timing_note,
                    "confidence": r.confidence,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                    "exports_unavailable": self._unavailable_exports(r, deadline),
                    "actions_unavailable": self.extensions.unavailable_actions(r.id, deadline=deadline),
                }
            )
        return out

    def get_speaker_turns(self, tid: int) -> list[dict] | None:
        """`[{speaker, start, end}]` (seconds) for each speaker paragraph of a stored row, in text order; empty when
        the row has no speaker-labelled word timing. None for an unknown id. The Recordings tab puts the start
        next to each paragraph and sums the talk time per speaker."""
        record = self._db.get_file_transcription(tid) if self._db else None
        if record is None:
            return None
        words = list(file_transcript_from_record(record).words)
        return [
            {"speaker": speaker, "start": round(start, 2), "end": round(end, 2)}
            for speaker, start, end in speaker_turns(words)
        ]

    def _displayed(self, record, deadline: float) -> tuple[str, str | None]:
        """A row's `text` and `cleaned_text` as the extensions' `display_text` hook shows them, in one call."""
        if not self.extensions.extensions:  # nothing to ask: skip building the hook view (parses the word timings)
            return record.text, record.cleaned_text
        texts = [record.text, *([record.cleaned_text] if record.cleaned_text else [])]
        shown = self.extensions.display_texts(file_transcript_from_record(record), texts, deadline=deadline)
        return shown[0], shown[1] if len(shown) > 1 else record.cleaned_text

    def _speaker_note(self, record, deadline: float) -> str | None:
        """Why the row's speakers were not told apart, unless an extension says that this is settled."""
        if not record.speaker_note or not self.extensions.extensions:
            return record.speaker_note
        transcript = file_transcript_from_record(record)
        return self.extensions.speaker_note(transcript, record.speaker_note, deadline=deadline) or None

    def _unavailable_exports(self, record, deadline: float | None = None) -> dict[str, str | dict]:
        """`{target id: reason}` for the export targets that cannot export this row: the extensions' own checks,
        plus the built-in subtitle targets when no word timing is stored."""
        unavailable = self.extensions.unavailable_exports(record.id, deadline=deadline)
        if not record.words or record.words.strip() == "[]":
            for target_id in SUBTITLE_TARGET_IDS:
                if self.extensions.export_target(target_id) is not None:
                    unavailable.setdefault(target_id, NO_TIMING_HINT)
        return unavailable

    def export_file_transcription(self, transcription_id: int, target_id: str) -> dict:
        """Export a stored file transcription with an export target (built in or an extension's).

        `{"ok": True, "filename", "mimetype", "data": bytes}`; `status` says which HTTP error fits a failure.
        """
        target = self.extensions.export_target(target_id)
        if target is None:
            return {"ok": False, "status": 404, "error": "Unknown export target"}
        record = self._db.get_file_transcription(transcription_id) if self._db else None
        if record is None:
            return {"ok": False, "status": 404, "error": "Unknown file transcription"}
        try:
            data = target.export(file_transcript_from_record(record))
            if isinstance(data, str):
                data = data.encode("utf-8")
            if not isinstance(data, bytes):
                raise TypeError(f"expected bytes or str, got {type(data).__name__}")
        except Exception as exc:
            logger.exception("Export target %s failed on file transcription %s", target_id, transcription_id)
            return {"ok": False, "status": 500, "error": f"Export failed: {exc}"}
        stem = _export_stem(record)
        return {"ok": True, "filename": stem + target.extension, "mimetype": target.mimetype, "data": data}
