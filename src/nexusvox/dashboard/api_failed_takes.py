"""Dashboard API: dictations whose transcription failed, kept so they can be transcribed again."""

from __future__ import annotations

from .api_base import DashboardState

NOT_AVAILABLE = {"ok": False, "error": "The app is not running"}


class FailedTakesMixin(DashboardState):
    """The kept recordings; the app holds them (`app/failed_takes.py`)."""

    def get_failed_takes(self) -> list[dict]:
        return self._failed_dictations.get_failed_takes() if self._failed_dictations is not None else []

    def retry_failed_take(self, take_id: str) -> dict:
        """Transcribe a kept recording again (blocking) and save its text as a dictation."""
        if self._failed_dictations is None:
            return dict(NOT_AVAILABLE)
        return self._failed_dictations.retry_failed_take(take_id)

    def discard_failed_take(self, take_id: str) -> dict:
        if self._failed_dictations is None:
            return dict(NOT_AVAILABLE)
        return self._failed_dictations.discard_failed_take(take_id)
