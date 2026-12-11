"""Dashboard API: transcription models and the compute device."""

from __future__ import annotations

import socket
import time
from dataclasses import replace
from urllib.parse import urlsplit

from ..config import (
    CUSTOM_PROTOCOLS,
    MODEL_REGISTRY,
    ULTRA_MODEL,
    cuda_available,
    model_download_state,
    model_needs_docker,
    recommended_model,
    resolve_device,
    save_config,
)
from ..config_sections.inference import model_may_use_docker
from ..system.paths import is_frozen, models_dir
from ..transcribers.auto_parakeet import health_url_for, probe_server
from ..transcribers.local_parakeet import LocalParakeetTranscriber
from ..transcribers.local_whisper import LocalWhisperTranscriber
from ..transcription import model_download
from ..transcription.diarization import speaker_detection_models
from ..transcription.speaker_fallback import fallback_available, installed_app_notice
from .api_base import DashboardState, logger

# How long a model's downloaded-or-not answer is reused (seconds).
DOWNLOAD_STATE_TTL_S = 10.0
# How long the download box reuses the GPU server's answer: it polls every second and the probe blocks.
SERVER_PROBE_TTL_S = 3.0
# How long the custom server's card waits for its server to take a connection (seconds).
CUSTOM_PROBE_TIMEOUT_S = 1.0
_DEFAULT_PORTS = {"http": 80, "ws": 80, "https": 443, "wss": 443}


def model_kind(model_id: str) -> str:
    """Which card Settings > Models draws for `model_id`: "parakeet", "whisper" or "custom" (the user's server)."""
    info = MODEL_REGISTRY[model_id]
    if info.get("custom"):
        return "custom"
    return "parakeet" if info.get("inprocess_engine") == "parakeet-onnx" else "whisper"


def _engine_class(model_id: str):
    """The in-process engine that owns `model_id`'s copy on this PC: its loading state and its delete."""
    return LocalParakeetTranscriber if model_kind(model_id) == "parakeet" else LocalWhisperTranscriber


def server_takes_connections(url: str, timeout: float = CUSTOM_PROBE_TIMEOUT_S) -> bool:
    """Whether something accepts a connection at the host and port of `url`. Nothing is sent. Never raises."""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port or _DEFAULT_PORTS.get(parts.scheme)
    except ValueError:  # not a port number
        return False
    if not host or not port:
        return False
    try:
        socket.create_connection((host, port), timeout=timeout).close()
    except OSError:
        return False
    return True


class ModelsMixin(DashboardState):
    """The model list, model switching and the compute device."""

    # ---- Models -------------------------------------------------------------

    def _download_state(self, model_id: str, resolved: str) -> dict:
        """`downloaded`/`size` of the in-process copy; no verdict when the model runs in a container.

        On a GPU the model lives in the container's own volume, which this process cannot see, so a mark
        from the local cache would mislead. The cache probe is kept for a few seconds (every dashboard load
        asks) and dropped when a model finishes loading (`get_model_status`).
        """
        if MODEL_REGISTRY[model_id].get("custom") or model_needs_docker(model_id, resolved):
            return {"downloaded": None, "size": ""}
        cached = self._download_cache.get(model_id)
        if cached and time.monotonic() - cached[0] < DOWNLOAD_STATE_TTL_S:
            return cached[1]
        state = model_download_state(model_id, models_dir())
        self._download_cache[model_id] = (time.monotonic(), state)
        return state

    def get_available_models(self) -> list[dict]:
        """Every speech model, the recommended one first (the list of Settings > Models)."""
        custom = self._config.inference.custom
        resolved = resolve_device(self._config.inference.device)
        best = recommended_model()
        rows = [
            {
                "id": model_id,
                "name": info["display_name"],
                # A custom server reports the protocol it is configured to speak.
                "protocol": CUSTOM_PROTOCOLS[custom.protocol] if info.get("custom") else info["protocol"],
                "custom": bool(info.get("custom", False)),
                "server_url": custom.url if info.get("custom") else "",
                "description": info.get("description", ""),
                "parameters": info.get("parameters", "—"),
                "architecture": info.get("architecture", "—"),
                "languages": info.get("languages", "—"),
                "streaming": custom.protocol == "realtime"
                if info.get("custom")
                else info.get("streaming", "false") == "true",
                "vram_gb": info.get("vram_gb", "—"),
                "hf_name": info["hf_name"],
                # The card Settings > Models draws under the speech model list when this model is chosen there.
                "kind": model_kind(model_id),
                # The model new installs get: first in the list.
                "recommended": model_id == best,
                "inprocess_supported": bool(info.get("inprocess_supported", False)),
                # `downloaded` (None: not applicable or unknown) and `size` of the in-process copy.
                **self._download_state(model_id, resolved),
            }
            for model_id, info in MODEL_REGISTRY.items()
        ]
        return sorted(rows, key=lambda row: not row["recommended"])  # stable: the registry's order otherwise

    def get_current_model(self) -> dict:
        model = self._config.inference.model
        info = MODEL_REGISTRY.get(model, {})
        optional = bool(info.get("docker_optional"))
        # Whether the engine that is running can do it: Parakeet's speaker detection is part of its Docker
        # container, so the in-process CPU engine cannot. Without a running app, assume the container.
        transcriber = self._get_transcriber() if self._get_transcriber else None
        engine_can = transcriber.supports_diarization if transcriber else not optional
        # A model whose container is optional (Ultra) counts as one that has no speaker detection until it runs.
        flagged = bool(info.get("diarization")) and (engine_can or not optional)
        hint = transcriber.no_diarization_reason if flagged and not engine_can else ""
        fallback = not flagged and fallback_available(self._config.inference)
        if not flagged and not fallback:  # the installed app without a running container
            hint = installed_app_notice(self.extensions.pro_licensed()) or "Speaker detection needs the GPU container."
        # `diarization`: the upload dialog's speaker detection works with this model; `diarization_models`
        # names the models it works with, and `diarization_hint` says why it is off for a model that has it.
        return {
            "model": model,
            "diarization": flagged and engine_can,
            # A model without the flag still gets speakers on an upload when the job can run on Parakeet instead.
            "diarization_fallback": fallback,
            "diarization_models": speaker_detection_models(),
            "diarization_hint": hint,
        }

    def set_model(self, model_id: str) -> dict:
        if model_id not in MODEL_REGISTRY:
            return {"ok": False, "error": f"Unknown model: {model_id}"}
        info = MODEL_REGISTRY[model_id]
        if self._on_model_switch:
            try:
                self._on_model_switch(model_id)
            except Exception as exc:
                logger.error("Model switch to %s could not start: %s", model_id, exc)
                return {"ok": False, "error": f"The model switch could not start: {exc}"}
            return {"ok": True, "status": "switching"}
        # No callback — update config directly (fallback for tests / no app)
        self._config.inference.model = model_id
        default_url = info.get("default_url")
        if default_url:
            self._config.inference.server_url = str(default_url)
        if model_id == ULTRA_MODEL:  # whoever used Ultra needs no note about it (`NexusVoxApp.switch_model`)
            self._config.ultra_note_closed = True
        save_config(self._config)
        return {"ok": True, "model": model_id}

    # ---- Download of the speech model ---------------------------------------

    def _server_answers(self, url: str, model_id: str) -> bool:
        """`probe_server`, asked once per `SERVER_PROBE_TTL_S`, server and model."""
        cached = self._server_probes.get((url, model_id))
        if cached and time.monotonic() - cached[0] < SERVER_PROBE_TTL_S:
            return cached[1]
        answers = probe_server(url, model_id=model_id)
        self._server_probes[url, model_id] = (time.monotonic(), answers)
        return answers

    def _optional_engine(self, model_id: str):
        """The running engine of `model_id` when that is active and its container optional (Parakeet Ultra)."""
        if model_id != self._config.inference.model or not self._get_transcriber:
            return None
        return self._get_transcriber() if MODEL_REGISTRY.get(model_id, {}).get("docker_optional") else None

    def _on_optional_container(self, model_id: str) -> bool:
        """Whether a model that runs with or without its container is on it right now."""
        engine = self._optional_engine(model_id)
        return engine is not None and engine.needs_docker

    def _local_model(self) -> str | None:
        """The model this PC loads in-process and may have to download: the running engine's, or the config's."""
        transcriber = self._get_transcriber() if self._get_transcriber else None
        if transcriber is not None:
            return transcriber.local_model
        inference = self._config.inference
        info = MODEL_REGISTRY.get(inference.model, {})
        needs_docker = model_needs_docker(inference.model, resolve_device(inference.device))
        return None if info.get("custom") or needs_docker else inference.model

    def get_model_download(self, model_id: str | None = None) -> dict:
        """What the setup's model step and Settings > Models show before anything is downloaded.

        `model_id` is another model than the active one (a card of Settings > Models): it is answered the way it would
        be if it were active, so its card says what a switch to it would do.

        `hardware` is "gpu" (an NVIDIA GPU) or "cpu"; `docker_possible` that Docker can be used here (source, with
        that GPU), the only place the page speaks of containers. `runs` is "local" (in this process), "docker" (the
        model's container), "custom" (the user's server) or "no_server" (the installed app, a model with no copy to run
        here and no GPU server answering); `backup` is set for engine "auto" on a GPU, whose CPU copy transcribes
        while the container is down. The installed app never starts a container, so it says "docker" or `backup` only
        while a GPU server answers (blocking probe, cached). `state` is "none" (nothing to download here), "missing",
        "downloading" (with the `model_download.figures`), "ready" or "error" (with `error`, and `offline` when there
        was no connection). `way_out` is the model to use instead when the copy cannot be fetched (`_way_out`), else
        None.
        """
        inference = self._config.inference
        resolved = resolve_device(inference.device)
        if model_id is None or model_id == inference.model:
            model_id = inference.model
            local = self._local_model()
        else:
            local = model_id if self._has_copy_here(model_id, resolved) else None
        info = MODEL_REGISTRY.get(model_id, {})
        backup = bool(local) and (model_needs_docker(model_id, resolved) or self._on_optional_container(model_id))
        if info.get("custom"):
            runs = "custom"
        else:
            runs = "local" if local and not backup else "docker"
        if (
            runs == "docker"
            and is_frozen()
            and not self._server_answers(health_url_for(replace(inference, model=model_id)), model_id)
        ):
            runs, backup = ("local" if local else "no_server"), False
        result = {**self._download_base(model_id), "runs": runs, "backup": backup}
        if local:
            self._copy_state(local, result)
        result["way_out"] = self._way_out(model_id, result)
        return result

    @staticmethod
    def _has_copy_here(model_id: str, resolved: str) -> bool:
        """Whether `model_id`, were it active, would use a copy on this PC: Parakeet always (on a GPU as the backup of
        its container), Whisper only on the processor (on a GPU it runs in its container alone), a custom server
        never."""
        kind = model_kind(model_id)
        return kind == "parakeet" or (kind == "whisper" and not model_needs_docker(model_id, resolved))

    def _copy_state(self, model_id: str, result: dict) -> None:
        """Put the state of `model_id`'s in-process copy into `result` (`state`, a download's figures, an error)."""
        job = model_download.job(model_id)
        if job["state"] == "downloading":
            result.update(state="downloading", **model_download.figures(model_id))
        elif job["state"] == "error":
            # Before the probe: a download that broke off may have left the probe file, but not the rest.
            result.update(state="error", error=job["error"], offline=job["offline"])
        elif job["state"] == "ready" or model_download.is_downloaded(model_id) is not False:
            result["state"] = "ready"
            if job["state"] == "ready":
                self._download_cache.pop(model_id, None)  # the Settings list marks it downloaded at once
        else:
            result["state"] = "missing"

    def _speaker_fallback(self) -> bool:
        """Whether a job of a model without speaker detection gets it from Parakeet's GPU container.

        `fallback_available` says yes for every source run; without an NVIDIA GPU the container cannot start, so the
        job would end without labels. The installed app's server probe is the cached one: the cards poll every second.
        """
        return cuda_available() and fallback_available(self._config.inference, probe=self._server_answers)

    def _speaker_lines(self, on_server: bool, fallback: bool) -> list[str]:
        """What a card says about speaker detection: on the CPU, and on an NVIDIA GPU where this PC can have that.

        `on_server`: the model itself runs on a GPU server that detects speakers; `fallback`: the installed app has
        Parakeet v3's GPU server for a job that wants speakers (`_speaker_fallback`). From source, with an NVIDIA GPU,
        such a job always gets a container (the model's own, or v3's, which is started for it); the installed app starts
        none, so there only a server that answers counts. Without a GPU nothing is said of one.
        """
        pro = {
            None: "with NexusVox Pro.",
            False: "needs a valid NexusVox Pro licence.",
            True: "included in your NexusVox Pro.",
        }[self.extensions.pro_licensed()]
        lines = [f"Speaker detection on the CPU: {pro}"]
        if is_frozen():
            where = "on the GPU server" if on_server or fallback else ""
        else:
            where = "with the Docker container" if cuda_available() else ""
        if where:
            lines.append(f"Speaker detection on an NVIDIA GPU: up to 4 people, {where}.")
        return lines

    @staticmethod
    def _card_text(model_id: str, recommended: bool) -> dict:
        """The badge and the one sentence of a card: `recommended` is the model new installs get. Only the Parakeet
        cards, which stand side by side, have a badge."""
        info = MODEL_REGISTRY[model_id]
        size = str(info.get("download_size", "")).lstrip("~")
        if model_kind(model_id) != "parakeet":
            return {"badge": "", "summary": str(info.get("card_summary", "")).format(size=size)}
        if recommended:
            badge, summary = "Recommended", str(info.get("card_summary", ""))
        else:
            badge = str(info.get("card_badge_alt", "Other model"))
            summary = str(info.get("card_summary_alt") or info.get("card_summary", ""))
        return {"badge": badge, "summary": summary.format(size=size)}

    def get_model_downloads(self) -> list[dict]:
        """One row per speech model for the cards of Settings > Models: `get_model_download` for each, so Ultra can be
        downloaded while v3 stays active and a card says what a switch to its model would do. The page shows the cards
        of the kind chosen in its list (`kind`): both Parakeet models, Whisper, or the custom server.

        Each row adds `id`, `kind`, `active`, `optional_container` (a source run on a GPU, where the model also has a
        container that is not in use now: Ultra), `container_error` (why the active model's optional container gave up)
        and `speaker_lines` (what the card says about speaker detection, `_speaker_lines`; Parakeet's only).
        `recommended` marks the model new installs get (`config.example.toml`), which comes first; `badge` and `summary`
        are the card's own words. The custom server's row has its `server_url` and, while it is the model in use,
        `answers` (whether the server takes a connection; None otherwise: it is not asked).
        """
        inference = self._config.inference
        best = recommended_model()
        fallback = is_frozen() and self._speaker_fallback()  # once per list: it may probe the server
        pro_tab = self.extensions.pro_panel()
        rows = []
        for model_id, info in MODEL_REGISTRY.items():
            kind = model_kind(model_id)
            active = model_id == inference.model
            row = self.get_model_download(model_id)
            may_use_docker = model_may_use_docker(model_id, resolve_device(inference.device)) and not is_frozen()
            # What is on disk also when the copy is not (or no longer) complete: a half-deleted one can be removed.
            disk_bytes = model_download.size_on_disk(model_id) if row["state"] in ("ready", "missing", "error") else 0
            blocked, busy = self._delete_block(model_id, row) if disk_bytes else ("", False)
            extra: dict = {}
            if kind == "custom":
                url = inference.custom.url
                extra = {"server_url": url, "answers": self._custom_answers(url) if active and url else None}
            rows.append(
                {
                    **row,
                    "id": model_id,
                    "kind": kind,
                    "active": active,
                    "recommended": model_id == best,
                    **self._card_text(model_id, model_id == best),
                    "optional_container": may_use_docker and row["runs"] != "docker",
                    "container_error": getattr(self._optional_engine(model_id), "container_error", None),
                    "speaker_lines": self._speaker_lines(
                        bool(info.get("diarization")) and row["runs"] == "docker", fallback
                    )
                    if kind == "parakeet"
                    else [],
                    # The Pro tab the words "NexusVox Pro" of a speaker line link to; None: they stay plain text.
                    "pro_tab": pro_tab if kind == "parakeet" else None,
                    # Delete: the bytes it frees, why it cannot be deleted now ("" when it can), whether the model is
                    # the active one running in its container (dictation then needs the container), and whether it is
                    # the active one dictating with this copy (dictation then waits for a new download: Whisper).
                    "disk_bytes": disk_bytes,
                    "delete_blocked": blocked,
                    "delete_busy": busy,
                    "delete_needs_docker": active and bool(row["backup"]),
                    "delete_stops_dictation": active and row["runs"] == "local" and row["state"] == "ready",
                    **extra,
                }
            )
        return sorted(rows, key=lambda row: not row["recommended"])  # stable: the registry's order otherwise

    def _custom_answers(self, url: str) -> bool:
        """`server_takes_connections`, asked once per `SERVER_PROBE_TTL_S`: the cards poll while something runs."""
        cached = self._server_probes.get((url, "custom-server"))
        if cached and time.monotonic() - cached[0] < SERVER_PROBE_TTL_S:
            return cached[1]
        answers = server_takes_connections(url)
        self._server_probes[url, "custom-server"] = (time.monotonic(), answers)
        return answers

    def _switch_running(self) -> bool:
        """Whether a model switch is tearing down or starting an engine right now."""
        status = self._get_switch_status() if self._get_switch_status else {"status": "idle"}
        return status.get("status") in ("stopping", "starting", "waiting")

    def _on_server_now(self, model_id: str) -> bool:
        """Whether the active model's dictation runs on its GPU server right now, so the CPU copy is only a backup.

        `backup` in a card's box only says that the model needs Docker on this GPU, not that the container answers:
        with Docker down the engine is on the CPU and that copy is what dictates."""
        transcriber = self._get_transcriber() if self._get_transcriber else None
        return model_id == self._config.inference.model and transcriber is not None and bool(transcriber.needs_docker)

    def _delete_block(self, model_id: str, row: dict) -> tuple[str, bool]:
        """Why the copy of `model_id` cannot be deleted right now ("" when it can), and whether that reason is a passing
        one (a job, a switch, a download: the cards look again soon) and not one that lasts until the user acts.
        `row` is the model's box."""
        name = str(MODEL_REGISTRY[model_id]["display_name"])
        if self._switch_running():
            return "A model switch is running. Delete it when the switch is done.", True
        if self._model_move.state(model_id)["state"] in ("downloading", "switching"):
            return f"NexusVox is about to switch to {name}.", True
        if row["state"] == "downloading" or _engine_class(model_id).is_loading(model_id):
            return f"{name} is downloading or loading right now.", True
        # A copy that is not complete (missing, error) dictates nothing, so what is left of it may go. Whisper's card
        # shows only while it is the model chosen, so the copy in use may go too; dictation then waits for a download.
        active = model_id == self._config.inference.model and row["state"] not in ("missing", "error")
        if active and model_kind(model_id) == "parakeet" and not self._on_server_now(model_id):
            return f"{name} is the model in use. Switch to another model first.", False
        if model_download.in_use(model_id):
            return f"A dictation, upload or meeting is using {name} right now.", True
        return "", False

    def delete_model(self, model_id: object) -> dict:
        """The user's click on Delete: remove the downloaded copy of one speech model (Parakeet, Whisper) from this PC.

        The same refusals as the card shows are made here, so the page is not the only guard. `refused` says why a
        model may not be deleted; `error` (with `locked`) that files are left because another program has them open.
        Nothing is downloaded afterwards: the card offers Download again.
        """
        info = MODEL_REGISTRY.get(model_id) if isinstance(model_id, str) else None
        if info is None or model_download.repo_dir(model_id) is None:
            return {"refused": "This model has no copy on this PC that can be deleted."}
        row = self.get_model_download(model_id)
        refused, _busy = self._delete_block(model_id, row)
        if not refused and not model_download.size_on_disk(model_id):
            refused = f"{info['display_name']} is not on this PC."
        if not refused and not model_download.begin_delete(model_id):
            refused = f"{info['display_name']} is downloading or being deleted right now."
        if refused:
            return {"refused": refused}
        try:
            freed = _engine_class(model_id).delete_downloaded(model_id)
        except model_download.DeleteRefused as exc:
            return {"refused": str(exc)}
        except model_download.ModelFilesLocked as exc:
            logger.warning("Deleting the speech model %s was incomplete: %s", model_id, exc)
            return {"error": str(exc), "locked": True}
        finally:
            model_download.end_delete(model_id)
            self._download_cache.pop(model_id, None)
        logger.info("The user deleted the speech model %s (%d bytes freed)", model_id, freed)
        return {"ok": True, "freed": freed}

    def _download_base(self, model_id: str) -> dict:
        """The fields of a download box that do not depend on where the model runs."""
        info = MODEL_REGISTRY.get(model_id, {})
        return {
            "hardware": "gpu" if cuda_available() else "cpu",
            # Docker is offered only where it can run: from source, with an NVIDIA GPU. The page names it nowhere else.
            "docker_possible": not is_frozen() and cuda_available(),
            "model": model_id,
            "name": str(info.get("display_name", model_id)),
            "size": str(info.get("download_size", "")),
            "backup": False,
            "state": "none",
            "progress": None,
            "error": None,
            "offline": False,
        }

    def start_model_download(self, model_id: str | None = None) -> dict:
        """The user's click on Download (or Retry): the one way a speech model gets downloaded.

        `model_id` names another model than the active one (Ultra while v3 stays active); it is downloaded and
        checked, not loaded into memory.
        """
        if model_id and model_id != self._config.inference.model:
            return self._start_other_download(model_id)
        transcriber = self._get_transcriber() if self._get_transcriber else None
        local = transcriber.local_model if transcriber is not None else None
        if not local:
            return {**self.get_model_download(), "refused": "This model has nothing to download on this PC"}
        if self.get_model_download()["state"] in ("ready", "downloading"):
            return self.get_model_download()
        model_download.start(local, transcriber.download_model)
        return self.get_model_download()

    def _start_other_download(self, model_id: str) -> dict:
        resolved = resolve_device(self._config.inference.device)
        if model_id not in MODEL_REGISTRY or not self._has_copy_here(model_id, resolved):
            return {**self.get_model_download(), "refused": "This model has nothing to download on this PC"}
        box = self.get_model_download(model_id)
        if box["state"] in ("missing", "error"):
            if model_kind(model_id) == "parakeet":
                model_download.start(model_id, lambda: LocalParakeetTranscriber.download_unloaded(model_id))
            else:  # Whisper: its files only; the switch to it loads them
                model_download.start(model_id, lambda: model_download.fetch_files(model_id))
            box = self.get_model_download(model_id)
        return box

    def get_model_status(self) -> dict:
        status = self._get_switch_status() if self._get_switch_status else {"status": "idle"}
        if status.get("status") == "ready":
            self._download_cache.clear()  # a model just finished loading, so it is on disk now
        return status

    # ---- Device ------------------------------------------------------------

    def get_device(self) -> dict:
        requested = self._config.inference.device
        return {
            "requested": requested,
            "resolved": resolve_device(requested),
            "cuda_available": cuda_available(),
            "active": self._active_device(),
        }

    def _active_device(self) -> str | None:
        """Where the running transcriber really works: "cpu" or "gpu", None when unknown.

        `resolved` is the device the config asks for. Auto-detect on a GPU PC without a running container, or a
        model with only a CPU path, still runs on the CPU; a custom server's hardware is not ours to name.
        """
        transcriber = self._get_transcriber() if self._get_transcriber else None
        device = getattr(transcriber, "device", None)
        if device in ("cpu", "gpu"):
            return device
        return "gpu" if device == "local" else None  # "local": the model's Docker container on this PC

    def set_device(self, requested: str) -> dict:
        if requested not in ("auto", "cuda", "cpu"):
            return {"ok": False, "error": "device must be 'auto', 'cuda', or 'cpu'"}
        self._config.inference.device = requested
        save_config(self._config)
        return {
            "ok": True,
            "requires_restart": True,
            **self.get_device(),
        }
