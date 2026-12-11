"""Speaker detection for a meeting or an upload, whatever model dictation uses.

Only Parakeet v3 on its GPU container detects speakers. A job that wants them while another model is active
(Parakeet Ultra, Whisper, a custom server) runs its speaker-detected audio on Parakeet v3 instead:
`speaker_detection_job` picks the config for it, starts the Parakeet container when it is not running (and stops it
again afterwards, only when it started it), and returns a short notice for the user. Dictation never sees any of this:
it keeps the active model, and the job's config is a copy.

When the container cannot be had (no NVIDIA GPU, Docker missing, not enough VRAM) the job keeps
the user's own model: Parakeet on the CPU cannot detect speakers either, so switching would only change the
language coverage. The reason is logged and shown in the notice, and the transcript has no speaker labels.

The installed app ships no containers, so it never starts one: it uses a Parakeet container that already answers,
and otherwise keeps the user's model with a notice about NexusVox Pro (none with a licensed Pro, which asks for the
speaker count itself).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace

from ..config import DEFAULT_MODEL, MODEL_REGISTRY, InferenceConfig, cuda_available, resolve_device
from ..system import docker_ctl
from ..system.paths import is_frozen
from ..transcribers.auto_parakeet import health_url_for, probe_server, warm_up_server
from .file_transcribe import NO_SPEAKER_LABELS

logger = logging.getLogger(__name__)

HEALTH_TIMEOUT_S = 120.0
INSTALLED_APP_NOTICE = f"Speaker separation comes with NexusVox Pro; {NO_SPEAKER_LABELS}"
UNLICENSED_PRO_NOTICE = f"Speaker separation needs a valid NexusVox Pro licence; {NO_SPEAKER_LABELS}"


@dataclass
class SpeakerJob:
    """What a job transcribes with: `config`, and the `notice` to show the user (empty when nothing changed)."""

    config: InferenceConfig
    notice: str = ""
    started_container: bool = False
    # The fallback was tried and failed: `notice` already says why, so the job adds no second note about it.
    failed: bool = False
    # The installed app without a running container: `notice` is all it says about speakers, even when empty.
    installed_app: bool = False


def supports_speaker_detection(config: InferenceConfig) -> bool:
    """Whether the active model detects speakers by itself (registry flag `diarization`)."""
    return bool(MODEL_REGISTRY.get(config.model, {}).get("diarization"))


def can_use_gpu_server(config: InferenceConfig) -> bool:
    """Whether `create_transcriber` would put `config` on the GPU server (when it answers): the model's flag, and a
    device that resolves to CUDA (a CPU-only machine with device "auto" runs Parakeet in-process). Never probes."""
    return supports_speaker_detection(config) and resolve_device(config.device) == "cuda"


def runs_with_speaker_detection(config: InferenceConfig) -> bool:
    """Whether the engine that will run `config` detects speakers. With device "auto" that is the GPU server only
    while it answers (blocking probe), else the CPU engine."""
    if not can_use_gpu_server(config):
        return False
    return config.device != "auto" or probe_server(health_url_for(config))


def _gpu_config(config: InferenceConfig) -> InferenceConfig:
    """`config` on the Parakeet server. Pinned to it: it is up and warm, the cold CPU engine of
    `AutoParakeetTranscriber` is not wanted."""
    url = str(MODEL_REGISTRY[DEFAULT_MODEL]["default_url"])
    return replace(config, model=DEFAULT_MODEL, server_url=url, compute_type=None, device="cuda")


def fallback_available(config: InferenceConfig, probe: Callable[[str], bool] | None = None) -> bool:
    """Whether a job of a model without speaker detection can get it from Parakeet: always offered from source (the
    container is started for the job), in the installed app only while one already answers (`probe`: a blocking
    one unless the caller passes a cached one)."""
    return not is_frozen() or (cuda_available() and (probe or probe_server)(health_url_for(_gpu_config(config))))


def installed_app_notice(pro_licensed: bool | None) -> str:
    """What the installed app says about speakers; `pro_licensed` is `ExtensionRegistry.pro_licensed()`."""
    if pro_licensed is None:
        return INSTALLED_APP_NOTICE
    return "" if pro_licensed else UNLICENSED_PRO_NOTICE


def _warm_up(config: InferenceConfig) -> None:
    """Load the model of a server this job just started (~17 s); best effort, the detection request has its own wait."""
    try:
        if not asyncio.run(warm_up_server(config)):
            logger.warning("Warming up the Parakeet server returned no result")
    except Exception as exc:
        logger.warning("Warming up the Parakeet server failed: %s", exc)


def _stop(profile: str) -> None:
    try:
        docker_ctl.stop_profile(profile)
    except Exception as exc:
        logger.warning("Could not stop the Parakeet container the job started: %s", exc)


def _start(config: InferenceConfig, profile: str, started: list[bool]) -> bool:
    """Start the container and wait for it; `started` is set before anything can fail, so it is always stopped."""
    started.append(True)
    docker_ctl.start_profile(profile)
    if not docker_ctl.wait_for_healthy(health_url_for(config), timeout=HEALTH_TIMEOUT_S):
        return False
    _warm_up(config)
    return True


def _unavailable(config: InferenceConfig, why: str, what: str) -> SpeakerJob:
    logger.warning("No speaker detection for the %s: %s", what, why)
    notice = f"Speaker detection needs the Parakeet v3 GPU container ({why}); {NO_SPEAKER_LABELS}"
    return SpeakerJob(config, notice, failed=True)


@contextmanager
def speaker_detection_job(
    config: InferenceConfig,
    *,
    wanted: bool,
    what: str = "job",
    active_model: Callable[[], str] | None = None,
    pro_licensed: Callable[[], bool | None] = lambda: None,
) -> Iterator[SpeakerJob]:
    """Settle which model audio that wants speaker detection is transcribed with; blocking.

    Unchanged (the active `config`) when the job does not want speakers or the engine that will run detects them
    (Parakeet on the CPU does not, so it takes the container path like Whisper). Else
    Parakeet on its GPU container, when it answers or can be started (stopped again on exit if started here), or
    the unchanged `config` with a notice saying why not. `what` ("meeting", "upload") goes into the notice.
    The installed app (`is_frozen`) never starts the container, it only uses one that answers; without one the job
    is `failed`, with `installed_app_notice(pro_licensed())`.
    `active_model()` names the dictation model at exit: when the user switched to Parakeet meanwhile, the
    container is now dictation's server and stays up.
    """
    if not wanted or runs_with_speaker_detection(config):
        yield SpeakerJob(config)
        return

    profile = str(MODEL_REGISTRY[DEFAULT_MODEL]["docker_profile"])
    gpu = _gpu_config(config)
    installed = is_frozen()
    started: list[bool] = []
    try:
        ready, reason = False, "it did not become healthy"
        if not cuda_available():  # the hardware, not the active model's device setting
            reason = "no NVIDIA GPU"
        else:
            try:
                ready = probe_server(health_url_for(gpu)) or (not installed and _start(gpu, profile, started))
            except Exception as exc:
                reason = str(exc) or type(exc).__name__
        if not ready:
            if installed:
                logger.info("No speaker detection for the %s in the installed app", what)
                yield SpeakerJob(config, installed_app_notice(pro_licensed()), failed=True, installed_app=True)
            else:
                yield _unavailable(config, reason, what)
            return
        logger.info("The %s uses the Parakeet container for speaker detection", what)
        yield SpeakerJob(gpu, f"This {what} uses Parakeet v3 for speaker detection.", bool(started))
    finally:
        if started:
            # No probe here: the server answers because this job started it. Only a switch of the dictation model
            # to Parakeet on the GPU makes the container dictation's; dictation that was on Parakeet already (the
            # server down, device auto) did not want it, so it goes again.
            now = active_model() if active_model is not None else config.model
            switched = now != config.model and can_use_gpu_server(replace(config, model=now))
            if switched:
                logger.info("Dictation switched to Parakeet during the job: its container stays up")
            else:
                _stop(profile)
