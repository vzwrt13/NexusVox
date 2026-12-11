"""Moving to another speech model in one click: download it while the current one keeps working, then switch.

Home's note about Parakeet Ultra and the way back to v3 when Ultra cannot be fetched both use it. The work runs in a
thread of the app, so it goes on when the dashboard page is closed; when the app is closed it is simply over, and the
current model stays. One move at a time.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

logger = logging.getLogger(__name__)

_IDLE = {"state": "idle", "error": None}


class ModelMove:
    """The one move that runs, or the last one that failed."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._model = ""
        self._state: dict = dict(_IDLE)

    def state(self, model_id: str) -> dict:
        """The move to `model_id`: `state` is idle, downloading, switching or error (with `error`)."""
        with self._lock:
            return dict(self._state if model_id == self._model else _IDLE)

    def _running(self) -> bool:
        return self._state["state"] in ("downloading", "switching")

    def start(self, model_id: str, download: Callable[[], object], switch: Callable[[], object]) -> bool:
        """Run `download`, then `switch`, in a thread; each raises on failure. False when a move runs already."""
        with self._lock:
            if self._running():
                return False
            self._model = model_id
            self._state = {"state": "downloading", "error": None}
        logger.info("Moving to the speech model %s, started by the user", model_id)
        threading.Thread(target=self._run, args=(download, switch), name="model-move", daemon=True).start()
        return True

    def _run(self, download: Callable[[], object], switch: Callable[[], object]) -> None:
        try:
            download()
            self._set("switching")
            switch()
        except Exception as exc:
            logger.warning("Could not move to the speech model %s: %s", self._model, exc)
            self._set("error", str(exc))
        else:
            self._set("idle")

    def _set(self, state: str, error: str | None = None) -> None:
        with self._lock:
            self._state = {"state": state, "error": error}
