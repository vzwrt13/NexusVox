"""Engine "auto" on a GPU machine: Parakeet on the Docker server when it answers, else on the CPU.

The pair is one transcriber to the rest of the app. The engine is decided by a health probe of the
configured server (`[inference].server_url`, same host and port) with a short timeout:

- A background monitor thread (started by `warm_up`) probes every `PROBE_TTL_S` and flips the engine, so
  a dictation never waits for a probe and a server that comes back is used within seconds, no restart.
- Without a monitor (a bare transcriber, tests) `prepare()` probes when the answer is older than the TTL.
- `connect()` pins the engine for the whole cycle, so the monitor flipping it mid-take cannot split one
  recording across two engines.

A server that has just become reachable is usually cold (its first request loads the model, ~17 s), so the
GPU engine is only chosen after a background warm-up request has succeeded; until then takes go to the CPU.

Parakeet Ultra gets this engine with device "cuda" too, because its container is optional (`docker_optional`): it
shares v3's port, so the probe also asks which model the server runs, and a server that does not run this engine's
model counts as not there. Each model has its own CPU copy and its own warm state; neither ever stands in for the other.

A GPU cycle that fails (connection error, server error, a hung server that returned nothing) is marked
unreachable and its audio is replayed through the CPU engine, so the take is not lost.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import weakref
from dataclasses import replace
from typing import BinaryIO
from urllib.parse import urlsplit, urlunsplit

from ..config import DEFAULT_MODEL, MODEL_REGISTRY, InferenceConfig
from ..config_sections.inference import answers_as
from ..transcription import model_download
from ..transcription.model_download import ModelNotDownloaded
from ..transcription.transcriber import (
    PCM16_BYTES_PER_S,
    TAKE_TIMEOUT_BASE_S,
    BaseTranscriber,
    OpenAIHttpTranscriber,
    SpeakerTurn,
    TranscriptionResult,
)

logger = logging.getLogger(__name__)

# The health check must never hold up anything for long: a server that is up answers in milliseconds.
PROBE_TIMEOUT_S = 0.5
# How often the monitor probes, and how long one answer is trusted when no monitor runs.
PROBE_TTL_S = 3.0
# The warm-up clip: half a second of silence, enough to make the server load and compile its kernels.
_WARM_UP_SILENCE_S = 0.5
_WARM_UP_TIMEOUT_S = 90.0
# What the GPU server gets per second of audio while a CPU copy stands by: a hung server must not hold up the
# replay for as long as a server without a backup is waited for.
_GPU_TIMEOUT_PER_AUDIO_S = 0.25

GPU = "gpu"
CPU = "cpu"


class _ServerState:
    """What every transcriber of this process knows about one model's server: shared, because every upload and meeting
    job builds a transcriber of its own and must not start cold on a server that has been up for hours, nor start a
    second warm-up while the dictation's is running."""

    def __init__(self) -> None:
        self.warm = False
        self.warming = False
        self.generation = 0  # bumped when the server is seen down, so a warm-up that began earlier is void
        self.thread: threading.Thread | None = None


# By health URL and model: what is known about v3's server says nothing about Ultra's on the same port.
_ServerKey = tuple[str, str]
_servers: dict[_ServerKey, _ServerState] = {}
_servers_lock = threading.Lock()


def _state(server: _ServerKey) -> _ServerState:
    """The shared state of a server; the caller holds `_servers_lock`."""
    return _servers.setdefault(server, _ServerState())


def _is_warm(server: _ServerKey) -> bool:
    with _servers_lock:
        return _state(server).warm


def _set_warm(server: _ServerKey, warm: bool) -> None:
    with _servers_lock:
        _state(server).warm = warm


async def warm_up_server(config: InferenceConfig) -> bool:
    """One silent clip through a client of its own (a dictation's buffer is never touched); True when it came back."""
    warm = OpenAIHttpTranscriber(config)
    await warm.connect()
    await warm.send_audio_chunk(bytes(int(16_000 * _WARM_UP_SILENCE_S) * 2))
    return (await warm.finish(timeout=_WARM_UP_TIMEOUT_S)).done


class _HealthProbeFilter(logging.Filter):
    """Drops httpx's one INFO line per health probe (every few seconds, all day); POST lines stay."""

    def filter(self, record: logging.LogRecord) -> bool:
        return "/health" not in record.getMessage()


_httpx_logger = logging.getLogger("httpx")
if not any(isinstance(f, _HealthProbeFilter) for f in _httpx_logger.filters):
    _httpx_logger.addFilter(_HealthProbeFilter())


def health_url_for(config: InferenceConfig) -> str:
    """The server's health URL: the registry's path on the host and port of `[inference].server_url`.

    `localhost` becomes 127.0.0.1: on Windows it also tries ::1 first, which a refused connection makes slow.
    """
    registry_url = str(MODEL_REGISTRY[config.model].get("health_url") or "")
    if not registry_url:
        return ""
    server = urlsplit(config.server_url)
    host = server.hostname
    if not host:
        return registry_url
    if host == "localhost":
        host = "127.0.0.1"
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{server.port}" if server.port else host
    scheme = "https" if server.scheme in ("https", "wss") else "http"
    return urlunsplit((scheme, netloc, urlsplit(registry_url).path or "/health", "", ""))


def probe_server(health_url: str, timeout: float = PROBE_TIMEOUT_S, *, model_id: str) -> bool:
    """Whether the server's health endpoint answers 2xx within `timeout`, and as `model_id`. Never raises."""
    if not health_url:
        return False
    try:
        import httpx

        response = httpx.get(health_url, timeout=timeout)
        if not response.is_success:
            return False
        try:
            reply = response.json()
        except ValueError:  # no JSON: it names no model
            reply = None
        return answers_as(model_id, reply)
    except Exception:
        return False


def _monitor(ref: weakref.ReferenceType[AutoParakeetTranscriber], server: _ServerKey) -> None:
    """Probe until the transcriber is gone (weak reference, so a switched-away model ends its monitor)."""
    health_url, model_id = server
    while True:
        time.sleep(PROBE_TTL_S)
        owner = ref()
        if owner is None:
            return
        owner._apply(probe_server(health_url, model_id=model_id))
        del owner


class AutoParakeetTranscriber(BaseTranscriber):
    """Parakeet on the GPU server while it is reachable, in-process on the CPU otherwise."""

    supports_word_timestamps = True
    warms_up_at_start = True

    def __init__(self, config: InferenceConfig, cpu: BaseTranscriber | None = None) -> None:
        # A copy: the caller's is the app's live one, and after a switch to another model the CPU side (built late)
        # and a monitor still probing would load that model instead of their own.
        config = replace(config)
        self._health_url = health_url_for(config)
        self._server: _ServerKey = (self._health_url, config.model)
        info = MODEL_REGISTRY[config.model]
        # The CPU copy is what this model runs on, and its container the bonus; for v3 it is the other way round.
        self._container_optional = bool(info.get("docker_optional"))
        self._name = "Parakeet" if config.model == DEFAULT_MODEL else str(info["display_name"])  # in the log
        self._config = config
        self._gpu: BaseTranscriber = OpenAIHttpTranscriber(config)
        self._cpu = cpu
        self._engine = CPU  # until the first probe says otherwise (`_current_engine` reads the shared state meanwhile)
        # Whether a take on the CPU may start loading the CPU model; a job that waits for the GPU turns it off.
        self.preload_cpu = True
        self._last_logged: tuple[str, str] | None = None
        # Reachable and warmed up (`_is_warm`, process-wide): the only state in which the GPU engine is chosen.
        self._reachable = False
        # What the last probe said. `_reachable` is also False after a failed take, which proves no outage.
        self._answers = False
        # Why a model's optional container gave up (the app sets it); shown in Settings > Models.
        self.container_error: str | None = None
        self._warm_thread: threading.Thread | None = None
        self._preload_thread: threading.Thread | None = None
        self._probed_at: float | None = None  # None: never probed
        self._word_timestamps = False
        self._monitor_started = False
        self._lock = threading.Lock()
        # The running cycle: the engine pinned by connect() and the audio, kept for a replay on the CPU.
        self._cycle = GPU
        self._pcm = bytearray()
        self.model = self._gpu.model
        self.device = self._gpu.device
        # The CPU side loads Parakeet in this process: its download waits for the user, like the CPU engine's. Until
        # it is on disk the CPU engine is out (`_usable`) and this engine is the plain server client it wraps.
        self.local_model = config.model

    # ---- Engine choice ------------------------------------------------------

    @property
    def engine(self) -> str:
        """`gpu` or `cpu`: what the next cycle uses."""
        return self._current_engine()

    def _current_engine(self) -> str:
        """The engine the last probe chose; never probes, so it never blocks the loop.

        Before the first probe it follows the shared state: the GPU only for a server that has been warmed up.
        """
        if self._probed_at is None:
            return self._usable(GPU if _is_warm(self._server) else CPU)
        return self._usable(self._engine)

    def _cpu_missing(self) -> bool:
        """Whether the CPU copy is not downloaded (and not being downloaded): the CPU engine cannot serve then."""
        return model_download.missing(self.local_model)

    def _usable(self, engine: str) -> str:
        """`engine`, or the GPU when it is the CPU and its copy is missing: a Docker user who never downloaded the
        backup keeps dictating to the server (a cold one answers slowly, a down one fails like a plain client),
        and is never asked for a download they do not need. A model whose container is optional goes there only
        while it answers the probes (a take that failed on it says nothing): else its user needs the CPU copy."""
        if engine == GPU or not self._cpu_missing() or (self._container_optional and not self._answers):
            return engine
        return GPU

    def model_missing(self) -> bool:
        """Never for v3: the CPU copy is an optional backup, the Docker server does the work. True for a model whose
        container is optional when it has neither of the two."""
        return self._container_optional and self._current_engine() == CPU and self._cpu_missing()

    @property
    def _warming(self) -> bool:
        with _servers_lock:
            return _state(self._server).warming

    def _probe(self) -> bool:
        health_url, model_id = self._server
        return probe_server(health_url, model_id=model_id)

    def _stale(self) -> bool:
        return self._probed_at is None or time.monotonic() - self._probed_at >= PROBE_TTL_S

    def _apply(self, reachable: bool, *, outage: bool = True, probed: bool = True) -> None:
        """Take a probe answer: choose the engine, log a change, load the CPU model or warm the server as needed.

        The GPU needs the server reachable *and* warmed up; a reachable cold server starts a background warm-up
        (one per server in the process) and takes go to the CPU until it has succeeded. `outage=False` is a failed
        request on a server that may be fine (a busy one): this instance goes to the CPU, the shared state stays.
        `probed=False`: no probe said so, the app concluded it from a take.
        """
        start_warm = False
        server = f"{self._name} server"
        with _servers_lock:
            state = _state(self._server)
            self._probed_at = time.monotonic()
            self._reachable = reachable
            if probed:
                self._answers = reachable
            if reachable:
                self.container_error = None
            if not reachable:
                if outage:
                    state.warm = False
                    state.generation += 1
                engine, note = CPU, f"{server} not reachable, transcribing on the CPU (no speakers)"
            elif state.warm:
                engine, note = GPU, f"{server} warmed up, transcribing on the GPU"
            else:
                engine, note = CPU, f"{server} reachable but cold, transcribing on the CPU until it is warmed up"
                if not state.warming:
                    state.warming = True
                    start_warm = True
            generation = state.generation
            self._engine = engine
            changed = self._last_logged != (engine, note)
            self._last_logged = (engine, note)
            if start_warm:
                thread = threading.Thread(
                    target=self._run_warm_up, args=(generation,), name="auto-engine-warm-up", daemon=True
                )
                state.thread = self._warm_thread = thread
        if changed:
            logger.info("Auto engine: %s", note)
            if engine == CPU and self.preload_cpu:
                self._preload_cpu()
        if start_warm:
            thread.start()

    async def _warm_request(self) -> bool:
        return await warm_up_server(self._config)

    def _run_warm_up(self, generation: int) -> None:
        """Warm the server (thread), then let `_apply` switch to the GPU. A failure is retried by the next probe."""
        ok = False
        try:
            ok = asyncio.run(self._warm_request())
            if not ok:
                logger.warning("Parakeet server warm-up returned no result; staying on the CPU")
        except Exception:
            logger.warning("Parakeet server warm-up failed; staying on the CPU", exc_info=True)
        with _servers_lock:
            state = _state(self._server)
            state.warming = False
            current = generation == state.generation  # the server was not seen down meanwhile
            if ok and current:
                state.warm = True
        if ok and current:
            self._apply(True)

    def _preload_cpu(self) -> None:
        """Start loading (or downloading) the CPU model in the background, so a take on it is not lost to a load."""

        def run() -> None:
            # A throw-away instance: the loaded model is shared at class level, but the instance a running take
            # uses must never be connected or disconnected from here (that wiped its buffer mid-recording).
            try:
                from .local_parakeet import LocalParakeetTranscriber

                loader = LocalParakeetTranscriber(self._config, retry_failed_load=False)
                asyncio.run(loader.connect())  # begins the model load in its own thread and returns
                asyncio.run(loader.disconnect())
            except ModelNotDownloaded:
                logger.info("The CPU Parakeet model is not downloaded; it is not preloaded until the user downloads it")
            except Exception:
                logger.warning("Preloading the CPU Parakeet model failed", exc_info=True)

        self._preload_thread = threading.Thread(target=run, name="auto-cpu-preload", daemon=True)
        self._preload_thread.start()

    def _cpu_transcriber(self) -> BaseTranscriber:
        with self._lock:
            if self._cpu is None:
                from .local_parakeet import LocalParakeetTranscriber

                self._cpu = LocalParakeetTranscriber(self._config)
                self._cpu.word_timestamps = self._word_timestamps
            return self._cpu

    def _start_monitor(self) -> None:
        if self._monitor_started:
            return
        self._monitor_started = True
        threading.Thread(
            target=_monitor, args=(weakref.ref(self), self._server), name="auto-engine-monitor", daemon=True
        ).start()

    async def prepare(self) -> None:
        """Settle the engine for what follows, so the flags below describe it.

        With a monitor running its answer is current; otherwise an answer older than the TTL is refreshed.
        """
        if self._probed_at is None or (not self._monitor_started and self._stale()):
            reachable = await asyncio.get_running_loop().run_in_executor(None, self._probe)
            self._apply(reachable)
        engine = self._usable(self._engine)
        self.model = self._gpu.model if engine == GPU else self._cpu_transcriber().model
        self.device = self._gpu.device if engine == GPU else CPU  # the server's: local or remote

    async def wait_until_warm(self, timeout: float = _WARM_UP_TIMEOUT_S) -> None:
        """For a job that needs speaker detection: let a reachable but cold server finish warming, then take the GPU.

        Waits for the warm-up that runs (this instance's or another's); starts none. Does nothing when the server
        is down or warm. A failed warm-up leaves the engine on the CPU, with the reason of the CPU engine.
        """
        if self._engine == GPU or not self._reachable:
            return
        with _servers_lock:
            thread = _state(self._server).thread
        if thread is not None:
            await asyncio.get_running_loop().run_in_executor(None, thread.join, timeout)
        if _is_warm(self._server):
            self._apply(True)
            await self.prepare()

    # ---- Properties that follow the engine ----------------------------------

    @property
    def needs_docker(self) -> bool:  # type: ignore[override]
        """Only the GPU engine has a Docker profile to stop on a model switch."""
        return self._current_engine() == GPU

    @property
    def cuts_long_audio(self) -> bool:  # type: ignore[override]
        """Like the CPU engine, for a model whose container is optional and does not answer: it is that engine then.
        v3 keeps the pieces its server needs on its CPU backup too, as the server may be back at any moment."""
        return self._container_optional and not self._answers and self._current_engine() == CPU

    @property
    def word_timestamps(self) -> bool:  # type: ignore[override]
        return self._word_timestamps

    @word_timestamps.setter
    def word_timestamps(self, value: bool) -> None:
        self._word_timestamps = value
        self._gpu.word_timestamps = value
        if self._cpu is not None:
            self._cpu.word_timestamps = value

    @property
    def supports_diarization(self) -> bool:  # type: ignore[override]
        """The GPU server detects speakers; a job waits for one that is warming up (`wait_until_warm`) and gets them."""
        return self._current_engine() == GPU or (self._reachable and self._warming)

    @property
    def no_diarization_reason(self) -> str:  # type: ignore[override]
        if self._current_engine() == GPU:
            return ""
        if self._reachable and self._warming:
            return "The Parakeet server is still warming up"
        return self._cpu_transcriber().no_diarization_reason

    def load_status(self) -> dict[str, str | None] | None:
        return self._cpu.load_status() if self._engine == CPU and self._cpu is not None else None

    def download_model(self) -> None:
        """The CPU copy: what takes run on while the Docker server is down."""
        self._cpu_transcriber().download_model()

    def keep_model(self) -> None:
        from .local_parakeet import LocalParakeetTranscriber

        LocalParakeetTranscriber.set_kept(self._config.model, True)

    def release_model(self) -> None:
        """The CPU copy, which a background preload may have loaded without this instance building its CPU engine."""
        from .local_parakeet import LocalParakeetTranscriber

        with self._lock:
            cpu = self._cpu
        if cpu is not None:
            cpu.release_model()
        LocalParakeetTranscriber.set_kept(self._config.model, False)

    # ---- Cycle --------------------------------------------------------------

    @property
    def _cycle_transcriber(self) -> BaseTranscriber:
        return self._gpu if self._cycle == GPU else self._cpu_transcriber()

    async def connect(self) -> None:
        if self._probed_at is None:
            await self.prepare()
        elif self._stale() and not self._monitor_started:
            # No monitor: refresh in the background, this cycle goes with the last answer.
            threading.Thread(target=lambda: self._apply(self._probe()), name="auto-engine-probe", daemon=True).start()
        self._cycle = self._usable(self._engine)
        self._pcm = bytearray()
        self.model = self._gpu.model if self._cycle == GPU else self._cpu_transcriber().model
        self.device = self._gpu.device if self._cycle == GPU else CPU
        await self._cycle_transcriber.connect()

    async def send_audio_chunk(self, pcm16_bytes: bytes) -> None:
        if self._cycle == GPU:
            self._pcm.extend(pcm16_bytes)
        await self._cycle_transcriber.send_audio_chunk(pcm16_bytes)

    async def finish(self, timeout: float | None = None) -> TranscriptionResult:
        if self._cycle != GPU:
            return await self._cpu_transcriber().finish(timeout=timeout)
        pcm = bytes(self._pcm)
        gpu_timeout = timeout
        if timeout is None and not self._cpu_missing():
            gpu_timeout = TAKE_TIMEOUT_BASE_S + _GPU_TIMEOUT_PER_AUDIO_S * len(pcm) / PCM16_BYTES_PER_S
        failure: Exception | None = None
        result = TranscriptionResult()
        try:
            result = await self._gpu.finish(timeout=gpu_timeout)
            if result.done:
                return result
            # The client swallows a timeout and returns nothing: a hung server counts as unreachable.
            logger.warning("Parakeet server returned no result; replaying the take on the CPU")
        except Exception as exc:
            failure = exc
            logger.warning("Parakeet server failed; replaying the take on the CPU", exc_info=True)
        self._apply(False, outage=False, probed=False)
        try:
            if self._cpu_missing():
                raise ModelNotDownloaded(str(self.local_model))
            self.device = CPU  # the take is stored with the engine that produced its text
            cpu = self._cpu_transcriber()
            await cpu.connect()
            await cpu.send_audio_chunk(pcm)
            return await cpu.finish(timeout=timeout)
        except ModelNotDownloaded:
            # No CPU copy to replay on: the take fails as it would with a plain server client, with the server's
            # error. No download hint: the copy is an optional backup (Settings > Models offers it).
            logger.warning(
                "No CPU copy of Parakeet to replay the take on; it can be downloaded under Settings > Models"
            )
            if failure is not None:
                raise failure from None
            return result

    def abandoned(self) -> None:
        """The server is as good as hung: the next takes go to the CPU until a warm-up request succeeded, because
        the health probe alone would bring it right back."""
        if self._cycle == GPU:
            self._apply(False, probed=False)

    async def disconnect(self) -> None:
        self._pcm = bytearray()
        await self._gpu.disconnect()
        if self._cpu is not None:
            await self._cpu.disconnect()

    @property
    def connected(self) -> bool:
        return self._cycle_transcriber.connected

    async def diarize(self, wav: bytes | BinaryIO, timeout: float) -> list[SpeakerTurn]:
        if self._current_engine() != GPU:
            raise NotImplementedError("Speaker detection needs the GPU server")
        return await self._gpu.diarize(wav, timeout)

    # ---- Start-up warm-up ---------------------------------------------------

    async def warm_up(self) -> None:
        """Make the first dictation fast: start the monitor and warm the server (or let the CPU model load).

        The warm-up request runs in a thread through a client of its own, so a dictation during the (cold,
        ~17 s) warm-up keeps its buffer and goes to the CPU. Never raises; the app runs it as a background task.
        """
        try:
            with _servers_lock:
                state = _state(self._server)
                if not state.warming:
                    state.warm = False  # a (re)started engine: the container may have been restarted, warm it again
            await self.prepare()
            self._start_monitor()
            with _servers_lock:
                thread = _state(self._server).thread
            if thread is not None:
                await asyncio.get_running_loop().run_in_executor(None, thread.join)
        except Exception:
            logger.warning("Warm-up of the auto engine failed; first dictation may be slow", exc_info=True)
