"""Database session management."""

from __future__ import annotations

import json
import logging
import unicodedata
from typing import TYPE_CHECKING

from sqlalchemy import create_engine, func, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from ..config import DatabaseConfig
from .models import (
    ACCEPTED_EVENT,
    Base,
    CommandRow,
    DbFlagRow,
    DictionaryEntryRow,
    DictionarySuggestionRow,
    DictionaryUsageRow,
    FileTranscription,
    LearnEventRow,
    Transcription,
    utc_now,
)
from .vocabulary import (
    MAX_COMMAND_NAME_LENGTH,
    MAX_COMMAND_NAME_WORDS,
    STARTER_COMMANDS,
    Command,
    DictionaryEntry,
    phrase_list,
    usage_key,
)

if TYPE_CHECKING:
    from ..transcription.transcriber import Word

logger = logging.getLogger("nexusvox.db")


def _first_matching(rows, wrong: str):
    """The first row whose ``wrong`` equals the phrase ignoring case (Python folds umlauts, SQLite lower() does not)."""
    key = wrong.casefold()
    return next((r for r in rows if r.wrong.casefold() == key), None)


def _word_json(word: Word) -> dict:
    """A word as stored in ``file_transcriptions.words``; ``speaker`` only once diarization set it."""
    data: dict = {"word": word.word, "start": word.start, "end": word.end}
    if word.speaker is not None:
        data["speaker"] = word.speaker
    return data


class Database:
    def __init__(self, config: DatabaseConfig) -> None:
        self._engine = create_engine(f"sqlite:///{config.path}")
        Base.metadata.create_all(self._engine)
        self._migrate()
        self._session_factory = sessionmaker(bind=self._engine)
        self._migrate_presets_to_commands()
        self._seed_starter_commands()

    def _migrate(self) -> None:
        """Add columns that may be missing from older databases."""
        migrations = [
            "ALTER TABLE transcriptions ADD COLUMN flagged INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE transcriptions ADD COLUMN corrected_text TEXT",
            "ALTER TABLE transcriptions ADD COLUMN model VARCHAR(100)",
            "ALTER TABLE transcriptions ADD COLUMN audio_path VARCHAR(500)",
            "ALTER TABLE transcriptions ADD COLUMN reviewed INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE transcriptions ADD COLUMN translated INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE transcriptions ADD COLUMN translate_source VARCHAR(5)",
            "ALTER TABLE transcriptions ADD COLUMN translate_ms INTEGER",
            "ALTER TABLE transcriptions ADD COLUMN translate_error VARCHAR(200)",
            "ALTER TABLE transcriptions ADD COLUMN transcribe_ms INTEGER",
            "ALTER TABLE transcriptions ADD COLUMN latency_ms INTEGER",
            "ALTER TABLE transcriptions ADD COLUMN cleanup_status VARCHAR(10)",
            "ALTER TABLE transcriptions ADD COLUMN cleanup_ms INTEGER",
            "ALTER TABLE transcriptions ADD COLUMN app VARCHAR(100)",
            "ALTER TABLE transcriptions ADD COLUMN polish_status VARCHAR(10)",
            "ALTER TABLE transcriptions ADD COLUMN polish_ms INTEGER",
            "ALTER TABLE transcriptions ADD COLUMN llm_model VARCHAR(100)",
            "ALTER TABLE transcriptions ADD COLUMN llm_url VARCHAR(200)",
            "ALTER TABLE transcriptions ADD COLUMN cleanup_level VARCHAR(10)",
            "ALTER TABLE transcriptions ADD COLUMN transcribe_device VARCHAR(10)",
            "ALTER TABLE snippets ADD COLUMN options TEXT",
            "ALTER TABLE commands ADD COLUMN starter VARCHAR(200)",
            "ALTER TABLE file_transcriptions ADD COLUMN words TEXT",
            "ALTER TABLE file_transcriptions ADD COLUMN cleaned_text TEXT",
            "ALTER TABLE file_transcriptions ADD COLUMN cleanup_level VARCHAR(10)",
            "ALTER TABLE file_transcriptions ADD COLUMN kind VARCHAR(20) NOT NULL DEFAULT 'upload'",
            "ALTER TABLE file_transcriptions ADD COLUMN audio_path VARCHAR(500)",
            "ALTER TABLE file_transcriptions ADD COLUMN speaker_names TEXT",
            "ALTER TABLE file_transcriptions ADD COLUMN processing_ms INTEGER",
            "ALTER TABLE file_transcriptions ADD COLUMN title VARCHAR(255)",
            "ALTER TABLE file_transcriptions ADD COLUMN speaker_note TEXT",
            "ALTER TABLE file_transcriptions ADD COLUMN timing_note TEXT",
        ]
        with self._engine.connect() as conn:
            for sql in migrations:
                try:
                    conn.execute(text(sql))
                    conn.commit()
                except OperationalError as exc:
                    conn.rollback()
                    if "duplicate column" not in str(exc).lower():
                        logger.warning("Schema migration failed (%s): %s", sql, exc)
                except Exception:
                    conn.rollback()
                    logger.exception("Schema migration failed: %s", sql)

    def save_transcription(
        self,
        text: str,
        language: str,
        duration_ms: int,
        confidence: float | None = None,
        model: str | None = None,
        audio_path: str | None = None,
        translated: bool = False,
        translate_source: str | None = None,
        translate_ms: int | None = None,
        translate_error: str | None = None,
        transcribe_ms: int | None = None,
        latency_ms: int | None = None,
        cleanup_status: str | None = None,
        cleanup_ms: int | None = None,
        app: str | None = None,
        polish_status: str | None = None,
        polish_ms: int | None = None,
        llm_model: str | None = None,
        llm_url: str | None = None,
        cleanup_level: str | None = None,
        transcribe_device: str | None = None,
    ) -> Transcription:
        """Save a transcription record to the database."""
        with self._session_factory() as session:
            record = Transcription(
                text=text,
                language=language,
                duration_ms=duration_ms,
                created_at=utc_now(),
                confidence=confidence,
                model=model,
                audio_path=audio_path,
                translated=int(translated),
                translate_source=translate_source,
                translate_ms=translate_ms,
                translate_error=translate_error,
                transcribe_ms=transcribe_ms,
                latency_ms=latency_ms,
                cleanup_status=cleanup_status,
                cleanup_ms=cleanup_ms,
                app=app,
                polish_status=polish_status,
                polish_ms=polish_ms,
                llm_model=llm_model,
                llm_url=llm_url,
                cleanup_level=cleanup_level,
                transcribe_device=transcribe_device,
            )
            session.add(record)
            session.commit()
            session.refresh(record)
            return record

    def get_recent(self, limit: int = 20) -> list[Transcription]:
        """Get the most recent transcriptions."""
        with self._session_factory() as session:
            return (
                session.query(Transcription)
                .order_by(Transcription.created_at.desc(), Transcription.id.desc())
                .limit(limit)
                .all()
            )

    def get_transcription_text(self, tid: int) -> str | None:
        """Return the stored text of a transcription, or None when it does not exist."""
        with self._session_factory() as session:
            row = session.get(Transcription, tid)
            return row.text if row is not None else None

    def flag_transcription(self, tid: int) -> bool:
        """Mark a transcription as incorrectly recognized."""
        with self._session_factory() as session:
            row = session.get(Transcription, tid)
            if row is None:
                return False
            row.flagged = 1
            session.commit()
            return True

    def update_correction(self, tid: int, corrected_text: str) -> bool:
        """Store the user-provided correct text for a transcription."""
        with self._session_factory() as session:
            row = session.get(Transcription, tid)
            if row is None:
                return False
            row.corrected_text = corrected_text
            session.commit()
            return True

    def get_flagged(self, limit: int = 50) -> list[Transcription]:
        """Get flagged transcriptions, newest first."""
        with self._session_factory() as session:
            return (
                session.query(Transcription)
                .filter(Transcription.flagged == 1)
                .order_by(Transcription.created_at.desc(), Transcription.id.desc())
                .limit(limit)
                .all()
            )

    def update_audio_path(self, tid: int, audio_path: str) -> None:
        """Store the audio file path for a transcription."""
        with self._session_factory() as session:
            row = session.get(Transcription, tid)
            if row:
                row.audio_path = audio_path
                session.commit()

    def has_dictation_audio(self) -> bool:
        """Whether any dictation still points to a stored audio file."""
        with self._session_factory() as session:
            return session.query(Transcription.id).filter(Transcription.audio_path.isnot(None)).first() is not None

    def dictation_audio_paths(self) -> list[tuple[int, str]]:
        """``(id, audio_path)`` of every dictation that points to a stored audio file."""
        with self._session_factory() as session:
            rows = session.query(Transcription.id, Transcription.audio_path).filter(
                Transcription.audio_path.isnot(None)
            )
            return [(row[0], row[1]) for row in rows]

    def clear_audio_paths(self, ids: list[int]) -> None:
        """Forget the audio file of these dictations; the rows (text, review, correction) stay."""
        with self._session_factory() as session:
            for start in range(0, len(ids), 500):  # SQLite caps the variables of one statement
                session.query(Transcription).filter(Transcription.id.in_(ids[start : start + 500])).update(
                    {Transcription.audio_path: None}, synchronize_session=False
                )
            session.commit()

    def get_last_transcription_id(self) -> int | None:
        """Return the id of the most recent transcription."""
        with self._session_factory() as session:
            row = (
                session.query(Transcription.id)
                .order_by(Transcription.created_at.desc(), Transcription.id.desc())
                .first()
            )
            return row[0] if row else None

    # ---- Review -------------------------------------------------------------

    def get_unreviewed(self, limit: int = 50) -> list[Transcription]:
        """Get unreviewed transcriptions that have audio, newest first."""
        with self._session_factory() as session:
            return (
                session.query(Transcription)
                .filter(Transcription.reviewed == 0, Transcription.audio_path.isnot(None))
                .order_by(Transcription.created_at.desc(), Transcription.id.desc())
                .limit(limit)
                .all()
            )

    def submit_review(self, tid: int, is_correct: bool, corrected_text: str | None = None) -> bool:
        """Record a manual review for a transcription."""
        with self._session_factory() as session:
            row = session.get(Transcription, tid)
            if row is None:
                return False
            row.reviewed = 1 if is_correct else 2
            if not is_correct and corrected_text is not None:
                row.corrected_text = corrected_text
            session.commit()
            return True

    # ---- Correction dictionary ----------------------------------------------

    def list_dictionary(self) -> list[dict]:
        """All dictionary entries, newest first, as plain dicts."""
        with self._session_factory() as session:
            rows = session.query(DictionaryEntryRow).order_by(DictionaryEntryRow.id.desc()).all()
            return [{"id": r.id, "wrong": r.wrong, "right": r.right} for r in rows]

    def get_dictionary_entries(self) -> list[DictionaryEntry]:
        """Dictionary entries ready for ``apply_dictionary``."""
        with self._session_factory() as session:
            rows = session.query(DictionaryEntryRow).all()
            return [DictionaryEntry(wrong=r.wrong, right=r.right) for r in rows]

    def add_dictionary_entry(self, wrong: str, right: str) -> dict | None:
        """Insert or update an entry. Returns the entry, or None when either side is blank."""
        wrong = " ".join(wrong.split())
        right = right.strip()
        if not wrong or not right:
            return None
        with self._session_factory() as session:
            key = wrong.casefold()
            same = [r for r in session.query(DictionaryEntryRow).all() if r.wrong.casefold() == key]
            if not same:
                row = DictionaryEntryRow(wrong=wrong, right=right)
                session.add(row)
            else:
                row = same[0]
                for duplicate in same[1:]:  # case variants stored before matching folded umlauts
                    session.delete(duplicate)
                session.flush()  # free the unique `wrong` before the survivor takes the new spelling
                row.wrong = wrong
                row.right = right
            session.commit()
            return {"id": row.id, "wrong": row.wrong, "right": row.right}

    def delete_dictionary_entry(self, entry_id: int) -> bool:
        with self._session_factory() as session:
            row = session.get(DictionaryEntryRow, entry_id)
            if row is None:
                return False
            session.delete(row)
            session.commit()
            return True

    # ---- Dictionary suggestions (learned from edits) ------------------------

    def add_dictionary_suggestions(self, entries: list[DictionaryEntry]) -> int:
        """Queue suggestions, skipping ones already pending or in the dictionary. Returns how many were added."""
        added = 0
        with self._session_factory() as session:
            entry_keys = {r.wrong.casefold() for r in session.query(DictionaryEntryRow).all()}
            pending = {(r.wrong.casefold(), r.right) for r in session.query(DictionarySuggestionRow).all()}
            for entry in entries:
                wrong = " ".join(entry.wrong.split())
                right = entry.right.strip()
                if not wrong or not right:
                    continue
                key = wrong.casefold()
                if key in entry_keys or (key, right) in pending:
                    continue
                session.add(DictionarySuggestionRow(wrong=wrong, right=right))
                pending.add((key, right))
                added += 1
            session.commit()
        return added

    def list_dictionary_suggestions(self) -> list[dict]:
        """Pending suggestions, newest first."""
        with self._session_factory() as session:
            rows = session.query(DictionarySuggestionRow).order_by(DictionarySuggestionRow.id.desc()).all()
            return [{"id": r.id, "wrong": r.wrong, "right": r.right} for r in rows]

    def accept_dictionary_suggestion(self, suggestion_id: int) -> dict | None:
        """Turn a suggestion into a dictionary entry. Returns the entry, or None when it is gone.

        Other pending suggestions for the same `wrong` are dropped too: accepting one of
        them later would silently overwrite the entry just added.
        """
        with self._session_factory() as session:
            row = session.get(DictionarySuggestionRow, suggestion_id)
            if row is None:
                return None
            wrong, right = row.wrong, row.right
        entry = self.add_dictionary_entry(wrong, right)
        if entry is not None:
            with self._session_factory() as session:
                for stale in session.query(DictionarySuggestionRow).all():
                    if stale.wrong.casefold() == wrong.casefold():
                        session.delete(stale)
                session.add(LearnEventRow(outcome=ACCEPTED_EVENT))
                session.commit()
        return entry

    # ---- Dictionary statistics ----------------------------------------------

    def record_dictionary_hits(self, hits: dict[DictionaryEntry, int]) -> None:
        """Add today's applications of dictionary entries to the per-entry, per-day counters (local day)."""
        if not hits:
            return
        with self._session_factory() as session:
            # SQLite's `localtime` converts the naive UTC clock with the offset of that date.
            now = utc_now().isoformat(sep=" ")
            day = session.query(func.strftime("%Y-%m-%d", now, "localtime")).scalar()
            for entry, count in hits.items():
                key = usage_key(entry.wrong)
                row = session.query(DictionaryUsageRow).filter_by(wrong=key, day=day).first()
                if row is None:
                    session.add(DictionaryUsageRow(wrong=key, right=entry.right, day=day, hits=count))
                else:
                    row.right = entry.right
                    row.hits += count
            session.commit()

    def record_learn_event(self, outcome: str) -> None:
        """Store how a paste ended for learning from edits (a key of `edit_watch.OUTCOMES`)."""
        with self._session_factory() as session:
            session.add(LearnEventRow(outcome=outcome))
            session.commit()

    def delete_dictionary_suggestion(self, suggestion_id: int) -> bool:
        with self._session_factory() as session:
            row = session.get(DictionarySuggestionRow, suggestion_id)
            if row is None:
                return False
            session.delete(row)
            session.commit()
            return True

    # ---- Commands -----------------------------------------------------------

    def _flag_set(self, session, key: str) -> bool:
        return session.get(DbFlagRow, key) is not None

    def _migrate_presets_to_commands(self) -> None:
        """Copy the rows of the old ``polish_presets`` table into ``commands``, once.

        A preset name is read as phrases, like a command's ("email/formal" is two). A phrase that a command already
        has (any case) is dropped from the preset, so every phrase still selects one command only; a preset left
        with no phrase stays behind. The old table is left as it is."""
        with self._session_factory() as session:
            if self._flag_set(session, "commands_migrated"):
                return
            try:
                old = session.execute(
                    text("SELECT name, instruction, is_default FROM polish_presets ORDER BY id")
                ).all()
            except OperationalError:  # a database that never had presets
                old = []
            existing = session.query(CommandRow).all()
            taken = {p.casefold() for r in existing for p in phrase_list(r.name)}
            default_set = any(r.is_default for r in existing)
            added = 0
            for name, instruction, is_default in old:
                phrases = []
                for phrase in phrase_list(name):
                    if phrase.casefold() not in taken:
                        taken.add(phrase.casefold())
                        phrases.append(phrase)
                if not phrases or not instruction.strip():
                    logger.warning("Preset %r not migrated: its phrases belong to other commands", name)
                    continue
                make_default = bool(is_default) and not default_set
                default_set = default_set or make_default
                session.add(CommandRow(name=" / ".join(phrases), instruction=instruction, is_default=make_default))
                added += 1
            session.add(DbFlagRow(key="commands_migrated"))
            session.commit()
            if old:
                logger.info("Migrated %d of %d polish presets into commands", added, len(old))

    def _seed_starter_commands(self) -> None:
        """Add `STARTER_COMMANDS` to a database that has not had them, once. They are ordinary rows afterwards.

        A starter that shares a phrase with an existing command is skipped, so a migrated preset wins. Every row
        is linked to its starter (``CommandRow.starter``), and a database seeded before the link existed gets it
        once (`_link_starters`)."""
        with self._session_factory() as session:
            try:
                self._seed_and_link(session)
                session.commit()
            except OperationalError as exc:
                # The `starter` column could not be added (the file is locked by another program): start anyway and
                # try again on the next start, because no flag was written.
                session.rollback()
                logger.warning("Starter commands not seeded or linked this start, will retry: %s", exc)

    def _seed_and_link(self, session) -> None:
        if not self._flag_set(session, "commands_seeded"):
            taken = {p.casefold() for r in session.query(CommandRow).all() for p in phrase_list(r.name)}
            for starter in STARTER_COMMANDS:
                if any(p.casefold() in taken for p in starter.phrases):
                    continue
                session.add(
                    CommandRow(
                        name=starter.name, instruction=starter.instruction, is_default=False, starter=starter.name
                    )
                )
            session.add(DbFlagRow(key="commands_seeded"))
            session.flush()
        if not self._flag_set(session, "starters_linked"):
            self._link_starters(session)
            session.add(DbFlagRow(key="starters_linked"))

    @staticmethod
    def _link_starters(session) -> None:
        """Mark each row that stands for a starter: the row shares a phrase with it or has its instruction.

        A starter that no row matches was deleted and gets no row, so it is no longer listed as built in. A row
        that is edited, renamed or extended ("bullet points / als Stichpunkte / test") still matches on the phrase
        or on the instruction it kept."""
        rows = session.query(CommandRow).order_by(CommandRow.id).all()
        linked = {r.starter for r in rows if r.starter}
        for starter in STARTER_COMMANDS:
            if starter.name in linked:
                continue
            phrases = {p.casefold() for p in starter.phrases}
            for row in rows:
                if row.starter:
                    continue
                same_instruction = row.instruction.strip() == starter.instruction.strip()
                if same_instruction or phrases & {p.casefold() for p in phrase_list(row.name)}:
                    row.starter = starter.name
                    break

    def list_starters(self) -> list[str]:
        """The names of the built-in commands the user still has, in the order of `STARTER_COMMANDS`."""
        with self._session_factory() as session:
            present = {s for (s,) in session.query(CommandRow.starter).filter(CommandRow.starter.is_not(None))}
        return [c.name for c in STARTER_COMMANDS if c.name in present]

    @staticmethod
    def _command_dict(row: CommandRow) -> dict:
        return {"id": row.id, "name": row.name, "instruction": row.instruction, "is_default": row.is_default}

    def list_commands(self) -> list[dict]:
        """All commands, sorted by name, as plain dicts."""
        with self._session_factory() as session:
            rows = session.query(CommandRow).all()
            # Sorted in Python: SQLite's lower() folds ASCII only, and a decomposed key puts "über" with the u's.
            rows.sort(key=lambda r: unicodedata.normalize("NFKD", r.name.casefold()))
            return [self._command_dict(r) for r in rows]

    def get_commands(self) -> list[Command]:
        """Commands ready for ``commands.resolve_instruction``."""
        with self._session_factory() as session:
            return [Command(r.name, r.instruction, r.is_default) for r in session.query(CommandRow).all()]

    def command_refusal(self, command_id: int | None, command: Command) -> str | None:
        """Why `save_command` would refuse *command*, in words for the dashboard; None when it would save it."""
        phrases = phrase_list(command.name)
        if not phrases or not command.instruction.strip():
            return "A phrase and an instruction are required."
        if len(" / ".join(phrases)) > MAX_COMMAND_NAME_LENGTH:
            return f"The phrase is too long: {MAX_COMMAND_NAME_LENGTH} characters at most."
        if any(len(p.split()) > MAX_COMMAND_NAME_WORDS for p in phrases):
            return f"A phrase can have {MAX_COMMAND_NAME_WORDS} words at most."
        keys = [p.casefold() for p in phrases]
        if len(set(keys)) != len(keys):
            return "The same phrase is listed twice in this command."
        with self._session_factory() as session:
            if command_id is not None and session.get(CommandRow, command_id) is None:
                return "This command no longer exists."
            # Compared in Python: SQLite's lower() folds ASCII only, so "ÜBER" and "über" would both be saved.
            for other in session.query(CommandRow).all():
                if other.id != command_id:
                    for phrase in phrases:
                        if phrase.casefold() in {p.casefold() for p in phrase_list(other.name)}:
                            return f'The phrase "{phrase}" is already used by another command.'
        return None

    def save_command(self, command_id: int | None, command: Command) -> dict | None:
        """Add a command (``command_id`` None) or change one. Making it the default clears the old default.

        Returns the command, or None when `command_refusal` has a reason: a blank or too long name, a phrase with
        more words than a spoken phrase can match (`MAX_COMMAND_NAME_WORDS`), a phrase twice or one that belongs to
        another command (any case), a blank instruction, or a ``command_id`` that does not exist.
        """
        if self.command_refusal(command_id, command) is not None:
            return None
        name = " / ".join(phrase_list(command.name))
        with self._session_factory() as session:
            row = CommandRow() if command_id is None else session.get(CommandRow, command_id)
            if row is None:
                return None
            if command.is_default:
                session.query(CommandRow).update({CommandRow.is_default: False})
            row.name, row.instruction, row.is_default = name, command.instruction.strip(), command.is_default
            if command_id is None:
                session.add(row)
            session.commit()
            return self._command_dict(row)

    def delete_command(self, command_id: int) -> bool:
        with self._session_factory() as session:
            row = session.get(CommandRow, command_id)
            if row is None:
                return False
            session.delete(row)
            session.commit()
            return True

    # ---- File transcriptions ------------------------------------------------

    def save_file_transcription(
        self,
        text: str,
        language: str,
        duration_ms: int,
        original_filename: str,
        model: str | None = None,
        confidence: float | None = None,
        words: list[Word] | None = None,
        cleaned_text: str | None = None,
        cleanup_level: str | None = None,
        kind: str = "upload",
        audio_path: str | None = None,
        speaker_names: dict[int, str] | None = None,
        processing_ms: int | None = None,
        speaker_note: str | None = None,
        timing_note: str | None = None,
    ) -> FileTranscription:
        """Save a file-upload transcription record, with per-word timing when there is any.

        `cleaned_text` is the LLM-cleaned version of `text` (which stays as transcribed).
        """
        with self._session_factory() as session:
            record = FileTranscription(
                text=text,
                language=language,
                duration_ms=duration_ms,
                original_filename=original_filename,
                created_at=utc_now(),
                model=model,
                confidence=confidence,
                words=json.dumps([_word_json(w) for w in words]) if words else None,
                cleaned_text=cleaned_text,
                cleanup_level=cleanup_level if cleaned_text else None,
                kind=kind,
                audio_path=audio_path,
                speaker_names=json.dumps(speaker_names) if speaker_names else None,
                processing_ms=processing_ms,
                speaker_note=speaker_note,
                timing_note=timing_note,
            )
            session.add(record)
            session.commit()
            session.refresh(record)
            return record

    def get_file_transcription(self, transcription_id: int) -> FileTranscription | None:
        """Get one file transcription, or None for an unknown id."""
        with self._session_factory() as session:
            return session.get(FileTranscription, transcription_id)

    def get_file_transcriptions(self, limit: int = 50, kind: str | None = None) -> list[FileTranscription]:
        """Get file transcriptions, newest first; `kind` (`upload` / `meeting`) narrows them."""
        with self._session_factory() as session:
            query = session.query(FileTranscription)
            if kind is not None:
                query = query.filter(FileTranscription.kind == kind)
            return query.order_by(FileTranscription.created_at.desc(), FileTranscription.id.desc()).limit(limit).all()

    def set_file_transcription_title(self, transcription_id: int, title: str | None) -> FileTranscription | None:
        """Rename one file transcription (None clears the title); None for an unknown id."""
        with self._session_factory() as session:
            row = session.get(FileTranscription, transcription_id)
            if row is None:
                return None
            row.title = title
            session.commit()
            session.refresh(row)
            return row

    def meeting_folder_names(self) -> set[str]:
        """Folder names of the meetings that have a stored transcript (their `original_filename`)."""
        with self._session_factory() as session:
            rows = session.query(FileTranscription.original_filename).filter(FileTranscription.kind == "meeting")
            return {name for (name,) in rows}

    def upload_audio_paths(self) -> list[str]:
        """The stored `audio_path` of every upload that has one."""
        with self._session_factory() as session:
            rows = session.query(FileTranscription.audio_path).filter(
                FileTranscription.kind == "upload", FileTranscription.audio_path.is_not(None)
            )
            return [path for (path,) in rows]

    def delete_file_transcription(self, transcription_id: int) -> bool:
        """Remove one file transcription row; False for an unknown id."""
        with self._session_factory() as session:
            row = session.get(FileTranscription, transcription_id)
            if row is None:
                return False
            session.delete(row)
            session.commit()
            return True
