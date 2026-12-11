"""Which transcription model runs: the startup fallback, switching at runtime and the warm-up."""

from __future__ import annotations

import asyncio
import functools
import time
from dataclasses import replace

from ..config import DEFAULT_MODEL, MODEL_REGISTRY, ULTRA_MODEL, InferenceConfig, model_needs_docker, save_config
from ..config_sections.inference import loopback_url, model_may_use_docker
from ..system import docker_ctl
from ..system.paths import DOCKER_UNAVAILABLE_MSG, is_frozen
from ..transcription import model_download
from ..transcription.model_download import ModelNotDownloaded
from ..transcription.speaker_fallback import container_in_use
from ..transcription.transcriber import create_transcriber
from .common import logger

# The URLs of the models' own containers, and the one of Parakeet (v3 and Ultra share it).
_CONTAINER_URLS = frozenset(info["default_url"] for info in MODEL_REGISTRY.values())
_DEFAULT_SERVER_URL = str(MODEL_REGISTRY[DEFAULT_MODEL]["default_url"])

# A press without the speech model opens the dashboard at most this often; the error cue sounds every time.
MODEL_HINT_INTERVAL_S = 60.0
# How often a switch that waits for a dictation to end looks again (seconds).
SWITCH_WAIT_POLL_S = 0.2
# How often a model's optional container is asked whether it gave up loading its model.
CONTAINER_WATCH_S = 10.0


def apply_startup_fallback(inference: InferenceConfig, device: str) -> None:
    """Swap a model that cannot start for Parakeet, for this session.

    The custom-server slot without a URL cannot build a client, so it falls back instead of crashing
    before the dashboard is up. The TOML is not rewritten here.
    """
    info = MODEL_REGISTRY.get(inference.model, {})
    if not (info.get("custom") and not inference.custom.url):
        return
    fallback = DEFAULT_MODEL
    logger.warning(
        "Configured model %s needs [inference.custom].url in config.toml. Falling back to %s for this session.",
        inference.model,
        fallback,
    )
    inference.model = fallback
    inference.stands_in = True
    if model_needs_docker(fallback, device):
        inference.server_url = str(MODEL_REGISTRY[fallback]["default_url"])


class ModelSwitching:
    """The model part of `NexusVoxApp`."""

    def get_switch_status(self) -> dict:
        """Return the current model-switch status for the dashboard.

        Once no switch is in flight (idle, or just ready), an in-process model that is still downloading
        or loading reports that (`downloading` / `loading`), and one that failed to load reports `error`
        with the reason, so the first start of CPU Parakeet neither looks done nor hung. One that is not
        downloaded and waits for the user to start the download reports `missing`.
        """
        if self._switch_status in ("idle", "ready"):
            load = self._transcriber.load_status()
            if load and load["state"] in ("downloading", "loading"):
                status = {"status": load["state"], "error": None}
                if self._switch_note:  # the first CPU start downloads: the reason must not vanish meanwhile
                    status["note"] = self._switch_note
                return status
            if load and load["state"] == "error":
                return {"status": "error", "error": load["error"]}
            local = getattr(self._transcriber, "local_model", None)
            if local and not self._transcriber.needs_docker:
                if model_download.job(local)["state"] == "downloading":
                    return {"status": "downloading", "error": None}
                # Never for v3 on engine "auto": its CPU copy is optional. The note of a switch is shown first.
                note_first = self._switch_note and self._switch_status == "ready"
                if not note_first and self._transcriber.model_missing() is True:
                    return {"status": "missing", "error": None}
        status = {"status": self._switch_status, "error": self._switch_error}
        if self._switch_note and self._switch_status == "ready":
            status["note"] = self._switch_note
        return status

    def _switch_in_progress(self) -> bool:
        """Whether a model switch is tearing down or building the transcriber right now."""
        return self._switch_status not in ("idle", "ready", "error")

    def _must_wait_to_switch(self) -> bool:
        """Whether a dictation that is not to be abandoned yet, or another switch, is in the way of a switch."""
        return self._switch_in_progress() or (self._transcriber_lock.locked() and not self._waits_too_long())

    def _build_transcriber(self):
        """The transcriber for `[inference]` as it stands, on the resolved device."""
        inference = self._config.inference
        return create_transcriber(inference, device=self._device, auto_fallback=inference.device == "auto")

    def _cancel_switch_reset(self) -> None:
        """Stop the timer of the last switch: its 5 s are for that switch, not for the next one."""
        if self._switch_reset is not None:
            self._switch_reset.cancel()
            self._switch_reset = None

    def _end_switch(self, status: str, error: str | None = None) -> None:
        """Settle the switch status ("ready" or "error"); the dashboard reads it for 5 s, then it goes back to idle."""
        self._switch_status = status
        self._switch_error = error
        self._cancel_switch_reset()

        async def _reset_status():
            await asyncio.sleep(5)
            self._switch_status = "idle"
            self._switch_error = None

        self._switch_reset = asyncio.ensure_future(_reset_status())

    def _cpu_fallback_ok(self, model_id: str) -> bool:
        """ "auto" may move a model that has an in-process path to the CPU when Docker is out of reach; an explicit
        device is never overridden."""
        supported = bool(MODEL_REGISTRY[model_id].get("inprocess_supported"))
        return supported and self._config.inference.device == "auto"

    def _switch_blocked_by(self, model_id: str) -> str | None:
        """Why a switch to the model cannot work, as far as that shows beforehand; blocking (it asks Docker)."""
        if MODEL_REGISTRY[model_id].get("custom"):
            return None if self._config.inference.custom.url else "The custom server has no URL yet"
        if not model_needs_docker(model_id, self._device) or self._cpu_fallback_ok(model_id):
            return None
        return DOCKER_UNAVAILABLE_MSG if is_frozen() else docker_ctl.unavailable_reason()

    def _container_optional(self, model_id: str) -> bool:
        """Whether the app may start and stop a container for a model that also runs without one (Parakeet Ultra)."""
        return model_may_use_docker(model_id, self._device) and not is_frozen()

    async def _stop_quietly(self, profile: str) -> None:
        """Stop a container that may not be running; a failure only goes to the log."""
        try:
            await asyncio.get_running_loop().run_in_executor(None, docker_ctl.stop_profile, profile)
        except Exception as exc:
            logger.info("Could not stop the %s container: %s", profile, exc)

    async def _container_runs(self, profile: str) -> bool:
        """Whether a container is up, as far as Docker says."""
        try:
            return await asyncio.get_running_loop().run_in_executor(None, docker_ctl.is_running, profile)
        except Exception as exc:
            logger.info("Could not look for the %s container: %s", profile, exc)
            return False

    async def _watch_optional_container(self) -> None:
        """Stop the active model's optional container when it gives up loading its model, and say so.

        It may do that long after the switch (its first start takes minutes), and would hold its port for good. Runs
        until another engine is active.
        """
        engine, info = self._transcriber, MODEL_REGISTRY[self._config.inference.model]
        loop = asyncio.get_running_loop()
        look = functools.partial(docker_ctl.model_state, info["health_url"], info["hf_name"])
        while self._transcriber is engine:
            state, error = await loop.run_in_executor(None, look)
            if state == "error" and self._transcriber is engine:
                message = f"The {info['display_name']} container could not get ready, using the CPU"
                logger.warning("%s: %s", message, error)
                await self._stop_quietly(str(info["docker_profile"]))
                engine.container_error = " ".join(error.split()).rstrip(".")[:200] or "unknown error"  # for the card
                self._tray.notify(message)
            await asyncio.sleep(CONTAINER_WATCH_S)

    async def _start_optional_container(self, info: dict) -> tuple[bool, str | None]:
        """Start the container of a model that also runs without it: whether it stays up, and a note for the user.

        One that is still getting its model ready stays up and is not waited for: the first start takes many minutes,
        a switch blocks dictation, and the engine moves to the container by itself once it answers.
        """
        loop = asyncio.get_running_loop()
        name, profile = info["display_name"], str(info["docker_profile"])
        self._switch_status = "starting"
        try:
            await loop.run_in_executor(None, functools.partial(docker_ctl.start_profile, profile, build=False))
            self._switch_status = "waiting"
            state = await loop.run_in_executor(None, docker_ctl.wait_for_model, info["health_url"], info["hf_name"])
        except Exception as exc:
            logger.warning("The %s container could not be started: %s", name, exc)
            state = "failed"
        if state == "ready":
            return True, None
        if state == "preparing":
            return True, f"The {name} container is getting ready, using the CPU until it is"
        await self._stop_quietly(profile)  # do not leave a half-started container behind
        return False, f"The {name} container did not start, using the CPU"

    async def switch_model(self, model_id: str, wait: bool = False, cpu_only: bool = False) -> None:
        """Switch to a different transcription model.

        In-process (Parakeet or Whisper on CPU) and custom-server switches skip Docker entirely;
        GPU-backed switches stop the old container, start the new one, and wait for health. Parakeet Ultra's container
        is optional: it is started when it can be, and without it the switch goes to the CPU (`_container_optional`).
        The switch holds `_transcriber_lock` throughout, as a dictation cycle does for its take: a switch is
        refused during a dictation (one that has waited long for its text is abandoned instead), and a press during
        a switch records nothing (`_take_during_switch`). With `wait` (a switch that follows a download, long after
        the user's click) it is not refused: it waits until the dictation or the other switch is over, or until the
        dictation may be abandoned. A model the user has chosen by then stays: the wait ends without a switch. With
        `cpu_only` no container is started: a model that can run on the CPU does (engine "auto" still moves to a server
        that answers).
        """
        if model_id not in MODEL_REGISTRY:
            raise ValueError(f"Unknown model: {model_id}")
        chosen = self._config.inference.model
        while wait and self._must_wait_to_switch():
            await asyncio.sleep(SWITCH_WAIT_POLL_S)
        if (
            model_id != chosen
            and self._config.inference.model == chosen
            and not self._switch_in_progress()
            and self._waits_too_long()
        ):
            # A take stuck on a hung engine must not keep the user from a working one. It is not given up for a
            # switch that is refused anyway.
            blocked = await asyncio.get_running_loop().run_in_executor(None, self._switch_blocked_by, model_id)
            if blocked:
                raise RuntimeError(blocked)
            await self._free_transcriber()
        if wait and self._config.inference.model != chosen:
            return
        if self._switch_in_progress():
            raise RuntimeError("Model switch already in progress")
        if wait and (model_download.is_deleting(model_id) or model_download.is_downloaded(model_id) is False):
            # It was there when the wait began: the model that works stays.
            raise RuntimeError("The model was deleted from this PC meanwhile")

        old_model = self._config.inference.model
        if old_model == model_id:
            return
        self._switch_note = None  # a note belongs to the switch that set it
        if self._transcriber_lock.locked():
            # A dictation holds the live transcriber. The dashboard reads the refusal from the switch status.
            self._end_switch("error", "Cannot switch the model during a dictation")
            raise RuntimeError(self._switch_error)
        old_url = self._config.inference.server_url

        new_info = MODEL_REGISTRY[model_id]
        old_info = MODEL_REGISTRY[old_model]
        loop = asyncio.get_event_loop()

        new_needs_docker = model_needs_docker(model_id, self._device)
        old_was_docker = self._transcriber.needs_docker
        cpu_fallback_ok = self._cpu_fallback_ok(model_id)
        if new_needs_docker and is_frozen() and not cpu_fallback_ok:
            raise RuntimeError(DOCKER_UNAVAILABLE_MSG)
        # Set once the switch runs on the CPU although Docker was wanted. Checked before the old container
        # is stopped: with Docker out of reach `compose stop` would fail first.
        cpu_reason = None
        skips_docker = cpu_only and new_needs_docker and cpu_fallback_ok
        if skips_docker:
            new_needs_docker = False
        elif new_needs_docker and cpu_fallback_ok:
            cpu_reason = docker_ctl.unavailable_reason()
        if cpu_reason:
            new_needs_docker = False
            old_was_docker = False  # nothing of ours can be running without Docker

        new_optional = self._container_optional(model_id) and not cpu_only
        old_optional = self._container_optional(old_model)
        old_note_closed, old_stands_in = self._config.ultra_note_closed, self._config.inference.stands_in

        self._cancel_switch_reset()
        started = ""  # the profile this switch started, stopped again if the switch fails
        old_ran = False  # whether the old model's optional container was up although the engine was on the CPU
        replaced = False  # whether `self._transcriber` already serves the new model
        old_transcriber = self._transcriber
        # Free (checked above, and nothing was awaited since), so this takes it at once.
        async with self._transcriber_lock:
            try:
                self._switch_status = "stopping"
                if new_optional or old_optional or (old_was_docker and not new_needs_docker):
                    # A model that runs without Docker needs none to switch to: out of reach, there is nothing to stop.
                    gone = await loop.run_in_executor(None, docker_ctl.unavailable_reason)
                    if gone:
                        logger.info("No container of %s or %s is stopped or started: %s", old_model, model_id, gone)
                        old_was_docker = old_optional = new_optional = False
                shares_port = new_optional or old_optional
                # Asked before anything is stopped: without the image the model runs on the CPU, without a word (the
                # user never asked for the container).
                if new_optional and not await loop.run_in_executor(
                    None, docker_ctl.image_built, new_info["docker_profile"]
                ):
                    logger.info("The image of the %s container is not built; it runs on the CPU", model_id)
                    new_optional = False

                new_profile = str(new_info["docker_profile"]) if new_needs_docker or new_optional else ""
                leftovers = []
                if old_optional:  # it may be up although the engine is on the CPU: still getting ready
                    leftovers.append(str(old_info["docker_profile"]))
                if new_profile:  # whatever else could hold the port of the new one
                    leftovers += [
                        str(info["docker_profile"])
                        for info in MODEL_REGISTRY.values()
                        if info["default_url"] == new_info["default_url"]
                    ]
                old_profile = str(old_info["docker_profile"]) if old_was_docker else ""
                leftovers = [p for p in dict.fromkeys(leftovers) if p not in (old_profile, new_profile)]
                if shares_port and any(container_in_use(p) for p in (old_profile, *leftovers)):
                    # Stopping it would end a meeting's or an upload's transcription.
                    self._end_switch("error", "A recording is being transcribed with speakers; switch when it is done")
                    return
                await self._transcriber.disconnect()
                if old_optional and not old_was_docker:
                    old_ran = await self._container_runs(str(old_info["docker_profile"]))
                if old_was_docker:
                    await loop.run_in_executor(None, docker_ctl.stop_profile, old_profile)
                for profile in leftovers:
                    await self._stop_quietly(profile)

                optional_note = None
                if new_optional:
                    started = new_profile
                    stays, optional_note = await self._start_optional_container(new_info)
                    if not stays:
                        started = ""
                if new_needs_docker:
                    self._switch_status = "starting"
                    started = new_profile
                    await loop.run_in_executor(None, docker_ctl.start_profile, new_info["docker_profile"])
                    self._switch_status = "waiting"
                    healthy = await loop.run_in_executor(None, docker_ctl.wait_for_healthy, new_info["health_url"])
                    if not healthy:
                        if not cpu_fallback_ok:
                            raise RuntimeError(f"Container for {model_id} did not become healthy")
                        cpu_reason = "The Docker container did not become healthy"
                        new_needs_docker = False
                        started = ""
                        try:  # do not leave a half-started container behind
                            await loop.run_in_executor(None, docker_ctl.stop_profile, new_info["docker_profile"])
                        except Exception:
                            logger.info("Could not stop the unhealthy %s container", model_id)

                self._config.inference.model = model_id
                if new_needs_docker or (new_optional and started):
                    self._config.inference.server_url = str(new_info["default_url"])
                elif new_info.get("docker_optional") and loopback_url(old_url) in _CONTAINER_URLS:
                    # Its container is looked for there, and an older version, which does not know this model, starts
                    # v3 at the URL it finds: not at Whisper's. A config saved before the URLs became 127.0.0.1 says
                    # localhost.
                    self._config.inference.server_url = _DEFAULT_SERVER_URL
                if cpu_reason:
                    self._switch_note = f"{cpu_reason}, using the CPU"
                    logger.info("Model %s runs on the CPU: %s", model_id, cpu_reason)
                    self._transcriber = self._create_cpu_fallback_transcriber()
                elif skips_docker:
                    self._transcriber = self._create_cpu_fallback_transcriber()
                else:
                    self._switch_note = optional_note
                    self._transcriber = self._build_transcriber()
                replaced = True
                if ULTRA_MODEL in (old_model, model_id):  # whoever used Ultra needs no note about it
                    self._config.ultra_note_closed = True
                self._config.inference.stands_in = False
                # The last step that can fail: once the file names the new model the switch stands, so memory
                # and file never disagree on the model.
                save_config(self._config)
                self._end_switch("ready")

            except Exception as exc:
                self._switch_note = None
                logger.exception("Model switch failed")
                # Keep the config on the model that is actually serving.
                self._config.inference.model = old_model
                self._config.inference.server_url = old_url
                self._config.inference.stands_in = old_stands_in
                self._config.ultra_note_closed = old_note_closed
                # Fallback: restart the old container if it was Docker-backed. The old transcriber was only
                # disconnected and serves again; it is rebuilt only when the new one had already replaced it.
                # The lock stays held meanwhile, so no dictation starts against a transcriber about to change.
                try:
                    if started:  # it may hold the port of the old one, and one GPU container runs at a time
                        await self._stop_quietly(started)
                    if old_was_docker or old_ran:
                        start = docker_ctl.start_profile
                        if old_optional:
                            start = functools.partial(start, build=False)
                        await loop.run_in_executor(None, start, old_info["docker_profile"])
                    if old_was_docker:
                        await loop.run_in_executor(None, docker_ctl.wait_for_healthy, old_info["health_url"])
                    if replaced:
                        self._transcriber = self._build_transcriber()
                        if self._warms_up():  # else the next dictation pays the cold load
                            self._warm_up_engine()
                except Exception:
                    logger.exception("Fallback restart also failed")
                self._end_switch("error", str(exc))
                return

            finally:
                if self._switch_in_progress():
                    # Cancelled, or a BaseException out of Docker: neither branch above settled the status, and
                    # one left at "waiting" would refuse every later switch.
                    self._end_switch("error", "The model switch was interrupted")

        logger.info("Switched to model: %s", model_id)
        old_transcriber.release_model()  # before the new model loads: the two are never both needed in memory
        self._transcriber.keep_model()
        if self._warms_up():
            self._warm_up_engine()

    def _create_cpu_fallback_transcriber(self):
        """The transcriber for a switch that Docker could not serve.

        Parakeet from source keeps the "auto" engine: it runs on the CPU now and returns to the server once
        one answers. Otherwise (installed app, Whisper) it is plain CPU, with a GPU compute-type override dropped.
        """
        inference = self._config.inference
        if not is_frozen() and MODEL_REGISTRY[inference.model].get("inprocess_engine") == "parakeet-onnx":
            return create_transcriber(inference, device=self._device, auto_fallback=True)
        return create_transcriber(replace(inference, compute_type=None), device="cpu")

    def _is_inprocess(self) -> bool:
        """Whether the active model runs in this process; a custom server is remote and has nothing to load."""
        return not self._transcriber.needs_docker and not MODEL_REGISTRY[self._config.inference.model].get("custom")

    def _warms_up(self) -> bool:
        """Whether the active engine is warmed up in the background: in-process models load, "auto" warms the server."""
        return self._is_inprocess() or self._transcriber.warms_up_at_start

    def _warm_up_engine(self) -> None:
        """Start what the active engine needs in the background (`_warms_up`)."""
        self._spawn(self._preload_transcriber())
        if self._container_optional(self._config.inference.model):
            self._spawn(self._watch_optional_container())

    async def _preload_transcriber(self) -> None:
        """Warm up an in-process transcriber so the first hotkey press is snappy.

        A model that is not downloaded is left alone: nothing is downloaded until the user starts it in the dashboard.
        """
        try:
            logger.info("Preloading in-process transcriber model")
            await self._transcriber.warm_up()
            logger.info("Preload complete")
        except ModelNotDownloaded:
            logger.info("The speech model is not downloaded yet; it waits for the user to download it in the dashboard")
        except Exception:
            logger.exception("Preloading transcriber failed")

    def _hint_model_download(self, model_id: str | None = None) -> None:
        """A press without the speech model `model_id`: say where to get it, instead of downloading it unasked.

        The error cue is the caller's. A notification says it in the words of the model's card, and the dashboard opens
        where the Download button is (the first-run setup while it is not done, else Settings > Models), both at most
        once a minute, so repeated presses do not pile up windows.
        """
        logger.warning("No dictation: %s", model_download.MISSING_MESSAGE)
        now = time.monotonic()
        if self._model_hint_at is not None and now - self._model_hint_at < MODEL_HINT_INTERVAL_S:
            return
        self._model_hint_at = now
        self._notify(model_download.missing_notice(model_id))
        tab = "models" if self._config.setup_done else ""  # the page shows Settings > Models; the setup opens itself
        self._loop.run_in_executor(None, self._open_dashboard_logged, tab)
