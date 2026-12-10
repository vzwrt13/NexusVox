"""Recordings that could not be transcribed, kept until they were transcribed again or discarded.

They are WAV files in the `failed` folder of the audio directory, so they outlive a restart, whatever
`[database].store_audio` says: a dictation that failed is kept until it was transcribed or discarded. Only a disk that
refuses the file leaves one in memory until the app ends. Only the newest `MAX_TAKES` are kept.
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import threading
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..config_sections.storage import DatabaseConfig

logger = logging.getLogger(__name__)

FOLDER = "failed"
# More than anyone goes through by hand; a server that stays down must not fill the disk.
MAX_TAKES = 50
# "<milliseconds since 1970>-<random hex>". Checked on every id from outside: it becomes a file name.
_ID_RE = re.compile(r"\d{13}-[0-9a-f]{8}")


@dataclass(frozen=True)
class FailedTake:
    """One kept recording."""

    id: str
    duration_ms: int
    stored: bool  # a file on disk; otherwise it is gone when the app ends

    @property
    def created_at_ms(self) -> int:
        """When it was recorded, in milliseconds since 1970 (UTC)."""
        return int(self.id.split("-")[0])


class FailedTakes:
    """The kept recordings (16-bit mono PCM). Thread-safe."""

    def __init__(self, config: DatabaseConfig) -> None:
        self._config = config
        self._lock = threading.Lock()
        self._in_memory: dict[str, tuple[bytes, int]] = {}  # id -> (PCM16, sample rate)

    @property
    def folder(self) -> Path:
        return Path(self._config.path).resolve().parent / self._config.audio_dir / FOLDER

    def keep(self, pcm: bytes | bytearray, sample_rate: int) -> FailedTake:
        """Keep a recording on disk (`store_audio` does not matter). A disk that refuses it leaves it in memory."""
        take = self._add(pcm, sample_rate)
        for old in self.takes()[MAX_TAKES:]:
            try:
                self.remove(old.id)
                logger.warning("Removed the oldest kept recording: there are more than %d", MAX_TAKES)
            except OSError:
                logger.exception("Could not remove the oldest kept recording")
        return take

    def _add(self, pcm: bytes | bytearray, sample_rate: int) -> FailedTake:
        take_id = f"{time.time_ns() // 1_000_000:013d}-{secrets.token_hex(4)}"
        duration_ms = len(pcm) // 2 * 1000 // sample_rate
        try:
            self._write(take_id, pcm, sample_rate)
            return FailedTake(take_id, duration_ms, stored=True)
        except OSError:
            logger.exception("Could not write the recording to disk; keeping it in memory until the app ends")
        with self._lock:
            self._in_memory[take_id] = (bytes(pcm), sample_rate)
        return FailedTake(take_id, duration_ms, stored=False)

    def _write(self, take_id: str, pcm: bytes | bytearray, sample_rate: int) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        path = self._path(take_id)
        part = path.with_suffix(".part")  # a crash midway must not leave half a WAV that looks complete
        try:
            with wave.open(str(part), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sample_rate)
                wf.writeframes(pcm)
            os.replace(part, path)
        except OSError:
            part.unlink(missing_ok=True)
            raise

    def _path(self, take_id: str) -> Path:
        return self.folder / f"{take_id}.wav"

    def takes(self) -> list[FailedTake]:
        """The kept recordings, newest first."""
        with self._lock:
            takes = [
                FailedTake(take_id, len(pcm) // 2 * 1000 // rate, stored=False)
                for take_id, (pcm, rate) in self._in_memory.items()
            ]
        if self.folder.is_dir():
            for path in self.folder.glob("*.wav"):
                if not _ID_RE.fullmatch(path.stem):
                    continue
                try:
                    with wave.open(str(path), "rb") as wf:
                        duration_ms = wf.getnframes() * 1000 // wf.getframerate()
                except (OSError, EOFError, wave.Error, ZeroDivisionError):
                    logger.warning("Skipped an unreadable kept recording: %s", path.name)
                    continue
                takes.append(FailedTake(path.stem, duration_ms, stored=True))
        return sorted(takes, key=lambda take: take.id, reverse=True)

    def pcm(self, take_id: str) -> bytes | None:
        """The PCM16 audio of a kept recording, None when there is none of that id."""
        if not _ID_RE.fullmatch(take_id):
            return None
        with self._lock:
            if take_id in self._in_memory:
                return self._in_memory[take_id][0]
        try:
            with wave.open(str(self._path(take_id)), "rb") as wf:
                return wf.readframes(wf.getnframes())
        except FileNotFoundError:
            return None

    def remove(self, take_id: str) -> bool:
        """Forget a recording (and delete its file). False when there is none of that id."""
        if not _ID_RE.fullmatch(take_id):
            return False
        with self._lock:
            if self._in_memory.pop(take_id, None) is not None:
                return True
        try:
            self._path(take_id).unlink()
        except FileNotFoundError:
            return False
        return True
