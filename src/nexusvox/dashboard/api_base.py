"""Dashboard API: what the topic mixins share."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sqlalchemy.orm import sessionmaker

    from ..app.failed_takes import FailedDictations
    from ..audio.meter import LevelMeter
    from ..config import Config
    from ..extensions import ExtensionRegistry
    from ..meetings.session import MeetingSession
    from ..storage.db import Database
    from ..system.update_install import UpdateInstaller
    from ..transcription.transcriber import BaseTranscriber
    from .file_jobs import FileJobs
    from .model_move import ModelMove

# All of DashboardAPI logs under one name, the one its log lines have always carried.
logger = logging.getLogger("nexusvox.dashboard.api")

# The answer of a deletion while the drive or share of the audio is not connected.
AUDIO_UNREACHABLE = "The audio folder cannot be reached (is its drive connected?). Nothing was deleted."


class DashboardState:
    """What a topic mixin may use without defining it, so that the split stays checkable.

    The names are declarations only. No type checker runs on this code, so `tests/test_dashboard_api_contract.py`
    holds it true: it fails when a mixin uses a name that is not declared here, and when a name here no longer exists
    or nothing uses it any more.
    """

    # Set by `DashboardAPI.__init__`.
    _sf: sessionmaker
    _config: Config
    _db: Database | None
    _on_model_switch: Callable[..., Future | None] | None
    _get_switch_status: Callable[[], dict] | None
    _get_learn_status: Callable[[], dict] | None
    _get_transcriber: Callable[[], BaseTranscriber] | None
    _on_feedback_mode: Callable[[str], None] | None
    _failed_dictations: FailedDictations | None
    _benchmarks_dir: Path
    _file_jobs: FileJobs
    _level_meter: LevelMeter
    _download_cache: dict[str, tuple[float, dict]]
    _server_probes: dict[tuple[str, str], tuple[float, bool]]
    _model_move: ModelMove
    _llm_server_cache: dict[tuple[str, str, str], tuple[float, dict]]
    extensions: ExtensionRegistry
    _meeting: MeetingSession
    _meeting_lock: threading.RLock
    _updates: UpdateInstaller

    # Defined by `SettingsMixin`.
    get_settings: Callable[[], dict]
    _audio_roots: Callable[[], list[Path]]
    _audio_folder_unreachable: Callable[..., bool]
    # The report the Feedback tab last previewed: (token, (kind, message, include_log), url, report).
    _feedback_preview: tuple[str, tuple, str, dict[str, str]] | None = None

    # Defined by `ModelsMixin`.
    get_model_status: Callable[[], dict]
    get_device: Callable[[], dict]
    get_model_download: Callable[..., dict]
    start_model_download: Callable[..., dict]
    set_model: Callable[[str], dict]
    _local_model: Callable[[], str | None]
    _server_answers: Callable[[str, str], bool]
    _copy_state: Callable[[str, dict], None]

    # Defined by `ModelMoveMixin`.
    _way_out: Callable[[str, dict], dict | None]

    # Defined by `FilesMixin`.
    _store_file_transcription: Callable[..., dict]
    _transcribe_wav_chunks: Callable[..., Any]

    # Defined by `MeetingsMixin`.
    _meetings_dir: Callable[[], Path]
    _meeting_folder: Callable[[str], Path | None]
    _remove_meeting_files: Callable[[Any], None]

    # Defined by `MeetingTranscriptMixin`.
    start_meeting_transcription: Callable[[str | Path], dict]
    _stored_audio_path: Callable[[Path], str]

    def _db_dir(self) -> Path:
        """The folder of the database file, which recordings' relative `audio_path`s are relative to."""
        return Path(self._config.database.path).resolve().parent
