"""Dashboard API: Home's note about Parakeet Ultra, and moving to another speech model in one click."""

from __future__ import annotations

import time
from datetime import timedelta

from ..config import (
    DEFAULT_MODEL,
    MODEL_REGISTRY,
    ULTRA_MODEL,
    model_needs_docker,
    resolve_device,
    save_config,
)
from ..storage.models import Transcription, utc_now
from ..system.paths import is_frozen
from ..transcribers.auto_parakeet import health_url_for
from ..transcription import model_download
from .api_base import DashboardState, logger

# How often a move looks whether its download is done (seconds).
MOVE_POLL_S = 0.5
# An installed app on a PC with an NVIDIA GPU that dictated through a GPU server this recently has one, also while it
# does not answer.
SERVER_MEMORY = timedelta(days=30)


class ModelMoveMixin(DashboardState):
    """Download a speech model while the current one works, then switch to it; and who is told about Ultra."""

    # ---- Home's note --------------------------------------------------------

    def get_model_note(self) -> dict:
        """Home's note that a newer, more accurate speech model (Parakeet Ultra) is available.

        `show` is True for someone who dictates with v3 on the CPU and has not closed the note, and while the move
        the note started runs. `state` is the move's: idle, downloading (with `progress` in percent, None when
        unknown, and `downloaded_mb`), switching or error (with `error`). `downloaded` says that nothing is left to
        download, `active` that the app runs on Ultra now.
        """
        move = self._model_move.state(ULTRA_MODEL)
        moving = move["state"] in ("downloading", "switching")
        closed = self._config.ultra_note_closed
        return {
            **self._move_box(ULTRA_MODEL),
            "show": moving or (not closed and self._dictates_with_v3_on_cpu()),
            "active": self._config.inference.model == ULTRA_MODEL,
        }

    def close_model_note(self) -> dict:
        """The user's ✕: the note never comes back."""
        self._config.ultra_note_closed = True
        save_config(self._config)
        return self.get_model_note()

    def _dictates_with_v3_on_cpu(self) -> bool:
        """Whether Ultra would be an improvement here: v3, chosen by the user, works on this PC's processor.

        With v3 on a GPU server Ultra on the CPU would be a step back, also while that server is down for the moment.
        From source an NVIDIA GPU means there is one (or could be); the installed app starts none, so there only a
        server that answers, or did lately, counts.
        """
        inference = self._config.inference
        if inference.model != DEFAULT_MODEL or inference.stands_in or self._local_model() != DEFAULT_MODEL:
            return False
        transcriber = self._get_transcriber() if self._get_transcriber else None
        if transcriber is not None and transcriber.needs_docker:
            return False
        if model_download.is_downloaded(DEFAULT_MODEL) is not True:
            return False
        if resolve_device(inference.device) == "cpu":
            return True
        return is_frozen() and not self._has_gpu_server()

    def _has_gpu_server(self) -> bool:
        """Whether the installed app has a GPU server for v3: it answers now, or dictations of late ran on it."""
        if self._server_answers(health_url_for(self._config.inference), DEFAULT_MODEL):
            return True
        with self._sf() as session:
            used = session.query(Transcription.id).filter(
                Transcription.model == MODEL_REGISTRY[DEFAULT_MODEL]["hf_name"],
                Transcription.transcribe_device.in_(("gpu", "local", "remote")),
                Transcription.created_at >= utc_now() - SERVER_MEMORY,
            )
            return used.first() is not None

    # ---- The move -----------------------------------------------------------

    def _move_box(self, model_id: str) -> dict:
        """The model a move goes to, and how far the move is."""
        info = MODEL_REGISTRY[model_id]
        box = {
            "model": model_id,
            "name": str(info["display_name"]),
            "size": str(info.get("download_size", "")),
            "progress": None,
            "downloaded_mb": 0,
        }
        copy: dict = {}
        self._copy_state(model_id, copy)
        move = self._model_move.state(model_id)
        if move["state"] == "downloading":
            box.update(progress=copy.get("progress"), downloaded_mb=copy.get("downloaded_mb", 0))
        return {**box, **move, "downloaded": copy["state"] == "ready"}

    def _way_out(self, model_id: str, box: dict) -> dict | None:
        """Parakeet v3, for someone whose model cannot be fetched; None when there is nothing to offer.

        Ultra's CPU copy belongs to a third party: it may be gone, or not be the file the app knows, and a new user
        would then have no speech model at all. Not for a PC that is only offline, or while Hugging Face has trouble:
        v3 could not be fetched either (unless it is on this PC already). `box` is the model's download box; the answer
        is v3's `_move_box`.
        """
        if model_id != self._config.inference.model or not MODEL_REGISTRY.get(model_id, {}).get("download_files"):
            return None
        if self._model_move.state(DEFAULT_MODEL)["state"] in ("downloading", "switching"):
            return self._move_box(DEFAULT_MODEL)
        if box["runs"] != "local" or box["state"] != "error":
            return None
        inference = self._config.inference
        if model_needs_docker(DEFAULT_MODEL, resolve_device(inference.device)) and inference.device != "auto":
            return None  # v3 would want a server, not the copy this offer downloads
        way_out = self._move_box(DEFAULT_MODEL)
        return way_out if way_out["downloaded"] or not model_download.job(model_id)["temporary"] else None

    def move_to_model(self, model_id: object) -> dict:
        """The user's click on the note's Switch, or on "Use Parakeet v3 instead": download the model if it is not on
        this PC, then switch to it. Until then the current model stays; it also stays when anything fails.

        `refused` says why it cannot start.
        """
        info = MODEL_REGISTRY.get(model_id) if isinstance(model_id, str) else None
        if info is None or info.get("inprocess_engine") != "parakeet-onnx":
            return {"refused": "This model cannot be downloaded."}
        origin = self._config.inference.model
        if model_id != origin:
            started = self._model_move.start(
                model_id, lambda: self._fetch_for_move(model_id), lambda: self._switch_for_move(model_id, origin)
            )
            if not started and self._model_move.state(model_id)["state"] not in ("downloading", "switching"):
                return {"refused": "NexusVox is switching to another speech model right now."}
        return self._move_box(model_id)

    def _fetch_for_move(self, model_id: str) -> None:
        """Wait until the model is on this PC; raises with the reason when it cannot be downloaded. Blocking."""
        box = self.start_model_download(model_id)
        while box["state"] == "downloading":
            time.sleep(MOVE_POLL_S)
            box = self.get_model_download(model_id)
        if box["state"] in ("error", "missing"):
            raise RuntimeError(box.get("error") or "The model could not be downloaded.")

    def _switch_for_move(self, model_id: str, origin: str) -> None:
        """Switch once no dictation runs; raises when the app stays on `origin`. Blocking.

        A model the user has switched to while the download ran is their choice: it stays.
        """
        inference = self._config.inference
        if inference.model != origin:
            logger.info("No move to %s: the user chose %s meanwhile", model_id, inference.model)
            return
        if self._on_model_switch is None:
            self.set_model(model_id)
            return
        # The move downloaded the CPU copy: it must not end in building or starting a container.
        switch = self._on_model_switch(model_id, wait=True, cpu_only=True)
        if switch is not None:
            switch.result()
        if inference.model == origin:
            status = self._get_switch_status() if self._get_switch_status else {}
            raise RuntimeError(status.get("error") or "The app could not switch to the model.")
