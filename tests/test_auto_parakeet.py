"""Engine "auto" on a GPU machine: Parakeet server while reachable, CPU Parakeet otherwise."""

from __future__ import annotations

import asyncio
import logging
import threading

import pytest

from nexusvox.config import InferenceConfig
from nexusvox.transcribers import auto_parakeet
from nexusvox.transcribers.auto_parakeet import CPU, GPU, AutoParakeetTranscriber
from nexusvox.transcription.transcriber import (
    BaseTranscriber,
    OpenAIHttpTranscriber,
    TranscriptionResult,
    create_transcriber,
)


class FakeCpu(BaseTranscriber):
    needs_docker = False
    no_diarization_reason = "Speaker detection needs the GPU container"

    def __init__(self) -> None:
        self.model = "cpu-model"
        self.buffer = bytearray()
        self.is_connected = False
        self.connects = 0

    async def connect(self) -> None:
        self.connects += 1
        self.is_connected = True
        self.buffer = bytearray()

    async def send_audio_chunk(self, pcm16_bytes: bytes) -> None:
        if not self.is_connected:
            raise RuntimeError("Not connected")
        self.buffer.extend(pcm16_bytes)

    async def finish(self, timeout: float = 30.0) -> TranscriptionResult:
        if not self.is_connected:
            raise RuntimeError("Not connected")
        result = TranscriptionResult()
        result.finalize(text="from cpu")
        return result

    async def disconnect(self) -> None:
        self.is_connected = False

    @property
    def connected(self) -> bool:
        return self.is_connected


REAL_PRELOAD_CPU = AutoParakeetTranscriber._preload_cpu


@pytest.fixture(autouse=True)
def _no_warm_servers():
    """The warm state is process-wide: no test inherits a warm server from another."""
    auto_parakeet._servers.clear()
    yield
    auto_parakeet._servers.clear()


@pytest.fixture
def server(monkeypatch):
    """A switchable Parakeet server: `state["up"]` decides what the health probe sees."""
    state = {"up": True, "hang": False, "probes": 0, "clock": 100.0, "posted": 0, "preloads": 0}

    def fake_probe(url: str, timeout: float = 0.5, *, model_id: str) -> bool:
        state["probes"] += 1
        return state["up"]

    monkeypatch.setattr(auto_parakeet, "probe_server", fake_probe)
    monkeypatch.setattr(auto_parakeet.time, "monotonic", lambda: state["clock"])
    monkeypatch.setattr(
        AutoParakeetTranscriber, "_preload_cpu", lambda self: state.__setitem__("preloads", state["preloads"] + 1)
    )

    async def fake_finish(self, timeout: float = 30.0) -> TranscriptionResult:
        state["posted"] += 1
        if state.get("hold") is not None:
            # Not asyncio.sleep: the fixture freezes time.monotonic, which the loop's timers run on.
            await asyncio.get_running_loop().run_in_executor(None, state["hold"].wait)
        if not state["up"]:
            raise RuntimeError("connection refused")
        result = TranscriptionResult()
        if state["hang"]:
            return result  # the real client swallows a timeout and returns nothing
        result.finalize(text="from gpu")
        return result

    monkeypatch.setattr(OpenAIHttpTranscriber, "finish", fake_finish)
    return state


def make(warm: bool = True) -> tuple[AutoParakeetTranscriber, FakeCpu]:
    """A transcriber with a fake CPU engine; `warm=True` means the server was already warmed up."""
    cpu = FakeCpu()
    transcriber = AutoParakeetTranscriber(InferenceConfig(model="parakeet-tdt-0.6b"), cpu=cpu)
    auto_parakeet._set_warm(transcriber._server, warm)
    return transcriber, cpu


def join_warm_up(transcriber: AutoParakeetTranscriber) -> None:
    thread = transcriber._warm_thread
    if thread is not None:
        thread.join(timeout=5)
        assert not thread.is_alive()


async def cycle(transcriber: AutoParakeetTranscriber) -> str:
    await transcriber.connect()
    await transcriber.send_audio_chunk(b"\x00\x01" * 160)
    result = await transcriber.finish()
    await transcriber.disconnect()
    return result.text


async def test_gpu_used_when_server_reachable(server):
    transcriber, cpu = make()
    assert await cycle(transcriber) == "from gpu"
    assert transcriber.engine == GPU
    assert cpu.connects == 0
    assert transcriber.supports_diarization is True
    assert transcriber.no_diarization_reason == ""
    assert transcriber.needs_docker is True


async def test_cpu_used_when_server_unreachable(server):
    server["up"] = False
    transcriber, _ = make()
    assert await cycle(transcriber) == "from cpu"
    assert transcriber.engine == CPU
    assert transcriber.model == "cpu-model"
    assert transcriber.supports_diarization is False
    assert "GPU" in transcriber.no_diarization_reason
    assert server["preloads"] == 1  # the CPU model starts loading as soon as it is needed


async def test_cpu_engine_has_no_docker_profile_to_stop(server):
    server["up"] = False
    transcriber, _ = make()
    await transcriber.prepare()
    assert transcriber.needs_docker is False


async def test_server_coming_back_is_used_without_restart(server):
    server["up"] = False
    transcriber, _ = make()
    assert await cycle(transcriber) == "from cpu"
    server["up"] = True
    server["clock"] += auto_parakeet.PROBE_TTL_S + 1
    await transcriber.prepare()  # what the monitor (or a file job) does
    join_warm_up(transcriber)  # the returning server is warmed up first
    assert await cycle(transcriber) == "from gpu"
    assert transcriber.engine == GPU


async def test_prepare_caches_the_probe_without_a_monitor(server):
    transcriber, _ = make()
    await transcriber.prepare()
    await transcriber.prepare()
    assert server["probes"] == 1
    server["clock"] += auto_parakeet.PROBE_TTL_S + 0.1
    await transcriber.prepare()
    assert server["probes"] == 2


async def test_connect_does_not_wait_for_a_probe_once_one_exists(server):
    transcriber, _ = make()
    await transcriber.prepare()
    transcriber._monitor_started = True  # a monitor keeps the answer current; connect only reads it
    server["up"] = False  # changed, but nobody has noticed yet
    server["clock"] += auto_parakeet.PROBE_TTL_S + 1
    await transcriber.connect()
    assert transcriber._cycle == GPU  # the last answer, no blocking probe on the way


async def test_engine_is_pinned_for_the_whole_cycle(server):
    transcriber, cpu = make()
    await transcriber.connect()
    transcriber._apply(False)  # the monitor flips mid-take
    await transcriber.send_audio_chunk(b"\x00\x01" * 160)
    assert cpu.buffer == b""  # the chunk still went to the engine the take began on
    assert (await transcriber.finish()).text == "from gpu"


async def test_failed_gpu_take_is_replayed_on_the_cpu(server):
    transcriber, cpu = make()
    await transcriber.connect()
    await transcriber.send_audio_chunk(b"\x00\x01" * 160)
    server["up"] = False  # between the probe and the POST
    result = await transcriber.finish()
    assert result.text == "from cpu"
    assert bytes(cpu.buffer) == b"\x00\x01" * 160  # the audio was not thrown away
    assert transcriber.engine == CPU


async def test_hung_server_is_marked_unreachable(server):
    server["hang"] = True
    transcriber, cpu = make()
    assert await cycle(transcriber) == "from cpu"
    assert transcriber.engine == CPU
    assert len(cpu.buffer) == 320


async def test_warm_up_sends_silent_clip_then_uses_the_gpu(server):
    transcriber, cpu = make(warm=False)
    await transcriber.warm_up()
    assert server["posted"] == 1
    assert transcriber.engine == GPU
    assert cpu.connects == 0


async def test_cold_server_is_not_used_until_warmed_up(server):
    """The server just came back: takes go to the CPU while the warm-up request runs, then the GPU."""
    gate = threading.Event()
    server["hold"] = gate
    transcriber, cpu = make(warm=False)
    await transcriber.prepare()  # reachable, but cold: warm-up starts in the background
    assert transcriber.engine == CPU
    assert transcriber.supports_diarization is True  # a job waits for the warm-up and gets speakers
    assert await cycle(transcriber) == "from cpu"  # a dictation during the warm-up
    assert cpu.connects >= 1
    gate.set()
    join_warm_up(transcriber)
    assert transcriber.engine == GPU
    assert await cycle(transcriber) == "from gpu"


async def test_server_returning_after_an_outage_is_warmed_before_use(server):
    transcriber, _ = make(warm=True)
    server["up"] = False
    transcriber._apply(False)
    assert not auto_parakeet._is_warm(
        transcriber._server
    )  # an outage may be a restart: the server must be warmed again
    server["up"] = True
    transcriber._apply(True)
    assert transcriber.engine == CPU
    join_warm_up(transcriber)
    assert server["posted"] == 1
    assert transcriber.engine == GPU


async def test_failed_warm_up_stays_on_the_cpu_and_is_retried(server, monkeypatch):
    real = OpenAIHttpTranscriber.finish

    async def boom(self, timeout: float = 30.0):
        raise RuntimeError("model still loading")

    monkeypatch.setattr(OpenAIHttpTranscriber, "finish", boom)
    transcriber, _ = make(warm=False)
    await transcriber.warm_up()  # logged, not raised
    assert transcriber.engine == CPU
    assert transcriber._warming is False
    monkeypatch.setattr(OpenAIHttpTranscriber, "finish", real)
    transcriber._apply(True)  # the next probe starts another try
    join_warm_up(transcriber)
    assert transcriber.engine == GPU


async def test_warm_up_result_is_void_if_the_server_went_down_meanwhile(server):
    gate = threading.Event()
    server["hold"] = gate
    transcriber, _ = make(warm=False)
    await transcriber.prepare()
    transcriber._apply(False)  # seen down while the warm-up request is still running
    gate.set()
    join_warm_up(transcriber)
    assert not auto_parakeet._is_warm(transcriber._server)
    assert transcriber.engine == CPU


async def test_warm_up_request_does_not_touch_a_running_dictation(server):
    transcriber, _ = make()
    await transcriber.connect()
    await transcriber.send_audio_chunk(b"\x00\x01" * 160)
    assert await transcriber._warm_request() is True
    assert transcriber._gpu.connected is True
    assert len(transcriber._gpu._audio_buffer) == 320
    assert (await transcriber.finish()).text == "from gpu"


async def test_warm_up_with_the_server_down_starts_the_cpu_model(server):
    server["up"] = False
    transcriber, _ = make()
    await transcriber.warm_up()
    assert server["preloads"] == 1
    assert server["posted"] == 0


async def test_diarize_refused_on_cpu(server):
    server["up"] = False
    transcriber, _ = make()
    await transcriber.prepare()
    with pytest.raises(NotImplementedError):
        await transcriber.diarize(b"", 1.0)


def test_word_timestamps_follow_to_both_engines():
    transcriber, cpu = make()
    transcriber.word_timestamps = True
    assert transcriber._gpu.word_timestamps is True
    assert cpu.word_timestamps is True


def test_probe_server_false_without_url_or_on_error():
    assert auto_parakeet.probe_server("", model_id="parakeet-tdt-0.6b") is False
    assert auto_parakeet.probe_server("http://127.0.0.1:9/health", timeout=0.2, model_id="parakeet-tdt-0.6b") is False


def test_health_url_follows_the_configured_server():
    default = InferenceConfig(model="parakeet-tdt-0.6b")
    assert auto_parakeet.health_url_for(default) == "http://127.0.0.1:8002/health"
    remote = InferenceConfig(model="parakeet-tdt-0.6b", server_url="http://gpu-box.lan:9000/v1/audio/transcriptions")
    assert auto_parakeet.health_url_for(remote) == "http://gpu-box.lan:9000/health"
    secure = InferenceConfig(model="parakeet-tdt-0.6b", server_url="https://gpu.example.org/v1/audio/transcriptions")
    assert auto_parakeet.health_url_for(secure) == "https://gpu.example.org/health"


def test_factory_wraps_only_for_auto_fallback_on_gpu():
    config = InferenceConfig(model="parakeet-tdt-0.6b")
    assert isinstance(create_transcriber(config, device="cuda", auto_fallback=True), AutoParakeetTranscriber)
    assert isinstance(create_transcriber(config, device="cuda"), OpenAIHttpTranscriber)
    assert not isinstance(create_transcriber(config, device="cpu", auto_fallback=True), AutoParakeetTranscriber)
    whisper = InferenceConfig(model="whisper-large-v3-turbo")
    assert not isinstance(create_transcriber(whisper, device="cuda", auto_fallback=True), AutoParakeetTranscriber)


def test_health_probe_lines_are_dropped_from_the_httpx_log_but_posts_stay():
    flt = next(f for f in logging.getLogger("httpx").filters if isinstance(f, auto_parakeet._HealthProbeFilter))

    def record(msg: str) -> logging.LogRecord:
        return logging.LogRecord("httpx", logging.INFO, __file__, 1, msg, None, None)

    assert flt.filter(record('HTTP Request: GET http://127.0.0.1:8002/health "HTTP/1.1 200 OK"')) is False
    post = 'HTTP Request: POST http://127.0.0.1:8002/v1/audio/transcriptions "HTTP/1.1 200 OK"'
    assert flt.filter(record(post)) is True


async def test_state_change_mid_cycle_keeps_the_running_cycle_on_its_engine(server, monkeypatch):
    """The server comes back while a take records on the CPU: the take finishes there with all its audio."""
    server["up"] = False
    transcriber, cpu = make(warm=False)
    await transcriber.prepare()
    await transcriber.connect()
    await transcriber.send_audio_chunk(b"\x00\x01" * 100)

    loaders = []

    class Loader:
        """Stands in for the throw-away preload instance; the shared CPU engine must not be touched."""

        def __init__(self, config, *, retry_failed_load=True):
            self.retry_failed_load = retry_failed_load
            loaders.append(self)
            self.connected_ = False

        async def connect(self):
            self.connected_ = True

        async def disconnect(self):
            self.connected_ = False

    import nexusvox.transcribers.local_parakeet as lp

    monkeypatch.setattr(lp, "LocalParakeetTranscriber", Loader)
    monkeypatch.setattr(AutoParakeetTranscriber, "_preload_cpu", REAL_PRELOAD_CPU)
    gate = threading.Event()
    server["hold"] = gate  # the warm-up of the returned server is still running
    server["up"] = True
    transcriber._apply(True)  # "reachable but cold" fires mid-recording; preload starts
    transcriber._preload_thread.join(timeout=5)
    await transcriber.send_audio_chunk(b"\x00\x01" * 100)
    assert cpu.is_connected is True  # the running cycle's engine was not disconnected
    assert (await transcriber.finish()).text == "from cpu"
    assert len(cpu.buffer) == 400  # both chunks, nothing lost
    assert len(loaders) == 1  # the model load went through its own instance
    assert loaders[0].retry_failed_load is False  # a failed download is not retried on every flip to the CPU
    gate.set()
    join_warm_up(transcriber)
    await transcriber.disconnect()
    assert transcriber.engine == GPU  # the new state applies from the next cycle
    assert await cycle(transcriber) == "from gpu"


async def test_a_fresh_transcriber_uses_a_server_an_earlier_one_warmed(server):
    """Every upload and meeting builds its own transcriber: a warm server must not look cold to it."""
    first, _ = make(warm=False)
    await first.prepare()
    join_warm_up(first)  # the first instance's own warm-up request is what makes the server warm
    assert first.engine == GPU
    cpu = FakeCpu()
    second = AutoParakeetTranscriber(InferenceConfig(model="parakeet-tdt-0.6b"), cpu=cpu)  # as a job builds it
    assert not second._warm_thread  # never warmed by itself
    await second.prepare()
    assert second.engine == GPU
    assert second.supports_diarization is True
    assert server["posted"] == 1  # only the first instance warmed the server
    assert cpu.connects == 0


async def test_an_outage_makes_the_server_cold_for_every_instance(server):
    hold = threading.Event()
    server["hold"] = hold  # keeps the warm-up that the cold server starts from finishing under the assertion
    first, _ = make(warm=True)
    second, _ = make(warm=True)
    first._apply(False)
    second._apply(True)
    try:
        assert second.engine == CPU
    finally:
        hold.set()
        join_warm_up(second)


async def test_properties_never_probe(server):
    transcriber, _ = make(warm=False)
    _ = (
        transcriber.engine,
        transcriber.needs_docker,
        transcriber.supports_diarization,
        transcriber.no_diarization_reason,
    )
    assert server["probes"] == 0


async def test_diarize_never_probes(server, monkeypatch):
    async def fake_diarize(self, wav, timeout):
        return []

    monkeypatch.setattr(OpenAIHttpTranscriber, "diarize", fake_diarize)
    transcriber, _ = make(warm=True)
    assert await transcriber.diarize(b"", 1.0) == []  # engine defaults to the GPU until a probe says otherwise
    assert server["probes"] == 0


async def test_a_job_waits_for_a_cold_server_to_warm_up(server):
    gate = threading.Event()
    server["hold"] = gate
    transcriber, _ = make(warm=False)
    await transcriber.prepare()
    assert transcriber.engine == CPU
    assert "warming up" in transcriber.no_diarization_reason
    threading.Timer(0.2, gate.set).start()
    await transcriber.wait_until_warm()
    assert transcriber.engine == GPU
    assert transcriber.supports_diarization is True


async def test_waiting_does_nothing_when_the_server_is_down(server):
    server["up"] = False
    transcriber, _ = make(warm=False)
    await transcriber.prepare()
    await transcriber.wait_until_warm()
    assert transcriber.engine == CPU
    assert "warming up" not in transcriber.no_diarization_reason


async def test_only_one_warm_up_runs_for_all_the_transcribers_of_a_server(server):
    gate = threading.Event()
    server["hold"] = gate
    dictation, _ = make(warm=False)
    upload, _ = make(warm=False)
    meeting, _ = make(warm=False)
    for transcriber in (dictation, upload, meeting):
        await transcriber.prepare()
    gate.set()
    join_warm_up(dictation)
    assert server["posted"] == 1


async def test_a_job_does_not_preload_the_cpu_model_when_it_waits_for_the_gpu(server):
    transcriber, _ = make(warm=False)
    transcriber.preload_cpu = False
    await transcriber.prepare()
    assert server["preloads"] == 0


async def test_a_failed_take_on_a_busy_server_does_not_make_it_cold_for_the_others(server):
    job, _ = make(warm=True)
    dictation, _ = make(warm=True)
    server["hang"] = True
    await job.connect()
    await job.send_audio_chunk(b"\x00\x01" * 100)
    await job.finish()  # no result: this instance goes to the CPU
    assert job.engine == CPU
    assert auto_parakeet._is_warm(job._server)  # but the server is not cold for the dictation
    dictation._apply(True)
    assert dictation.engine == GPU


async def test_one_instances_outage_voids_anothers_running_warm_up(server):
    gate = threading.Event()
    server["hold"] = gate
    a, _ = make(warm=False)
    b, _ = make(warm=False)
    await a.prepare()  # starts the warm-up
    b._apply(False)  # an outage seen by another instance
    gate.set()
    join_warm_up(a)
    assert not auto_parakeet._is_warm(a._server)


async def test_a_failed_warm_up_is_not_waited_for_again_and_keeps_the_cpu_reason(server, monkeypatch):
    async def boom(self, timeout: float = 30.0):
        raise RuntimeError("model still loading")

    monkeypatch.setattr(OpenAIHttpTranscriber, "finish", boom)
    transcriber, _ = make(warm=False)
    await transcriber.prepare()
    await transcriber.wait_until_warm()
    assert server["posted"] == 0  # the failing finish never counted as a posted request
    assert transcriber.engine == CPU
    assert transcriber.supports_diarization is False
    assert "warming up" not in transcriber.no_diarization_reason  # nothing is warming up any more
    assert transcriber._warm_thread is not None
    assert transcriber._warming is False  # and wait_until_warm started no second warm-up


async def test_the_dashboard_view_while_cold_allows_speakers_because_a_job_waits(server):
    gate = threading.Event()
    server["hold"] = gate
    transcriber, _ = make(warm=False)
    await transcriber.prepare()
    assert transcriber.supports_diarization is True  # warming: a job waits and gets them
    assert "ran on the CPU" not in transcriber.no_diarization_reason
    gate.set()
    join_warm_up(transcriber)


async def test_an_unprobed_transcriber_does_not_claim_the_gpu_or_docker(server):
    """The CPU-fallback transcriber (Docker down) must not make a model switch stop a profile before its first probe."""
    transcriber = AutoParakeetTranscriber(InferenceConfig(model="parakeet-tdt-0.6b"), cpu=FakeCpu())
    assert transcriber.needs_docker is False
    assert transcriber.supports_diarization is False
    assert server["probes"] == 0


async def test_a_restarted_engine_warms_the_server_again(server):
    """A container stopped and started again (a model switch back) is cold: warm_up does not trust old state."""
    old, _ = make(warm=True)
    assert auto_parakeet._is_warm(old._server)
    fresh = AutoParakeetTranscriber(InferenceConfig(model="parakeet-tdt-0.6b"), cpu=FakeCpu())
    await fresh.warm_up()
    assert server["posted"] == 1
    assert fresh.engine == GPU


# ---- No CPU copy downloaded: the engine is the plain server client ------------------------------


@pytest.fixture
def no_cpu_copy(ask_before_download, monkeypatch):
    """The CPU copy of Parakeet was never downloaded (the user runs on Docker)."""
    monkeypatch.setattr(ask_before_download, "model_download_state", lambda *a, **k: {"downloaded": False})
    return ask_before_download


async def test_a_cold_server_still_takes_the_dictation_without_a_cpu_copy(server, no_cpu_copy):
    gate = threading.Event()
    server["hold"] = gate
    transcriber, cpu = make(warm=False)
    await transcriber.prepare()  # reachable but cold: the CPU would take it, but there is none
    assert transcriber.engine == GPU
    await transcriber.connect()  # no ModelNotDownloaded: a Docker user is never asked for the backup
    gate.set()
    await transcriber.send_audio_chunk(b"\x00\x01" * 160)
    assert (await transcriber.finish()).text == "from gpu"
    assert cpu.connects == 0
    assert transcriber.model_missing() is False  # the dashboard reports no "missing" either
    join_warm_up(transcriber)


async def test_a_failed_gpu_take_without_a_cpu_copy_fails_like_a_server_client(server, no_cpu_copy, caplog):
    transcriber, cpu = make()
    await transcriber.connect()
    await transcriber.send_audio_chunk(b"\x00\x01" * 160)
    server["up"] = False
    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError, match="connection refused"):
        await transcriber.finish()
    assert cpu.connects == 0
    assert "No CPU copy of Parakeet to replay the take on" in caplog.text


async def test_a_hung_server_without_a_cpu_copy_returns_nothing_and_asks_for_nothing(server, no_cpu_copy):
    server["hang"] = True
    transcriber, cpu = make()
    await transcriber.connect()
    await transcriber.send_audio_chunk(b"\x00\x01" * 160)
    result = await transcriber.finish()
    assert result.done is False and result.text == ""
    assert cpu.connects == 0


async def test_once_the_cpu_copy_is_downloaded_the_outage_goes_to_the_cpu_again(server, no_cpu_copy):
    no_cpu_copy.start("parakeet-tdt-0.6b", lambda: None)  # the user's click
    transcriber, cpu = make()
    await transcriber.connect()
    await transcriber.send_audio_chunk(b"\x00\x01" * 160)
    server["up"] = False
    assert (await transcriber.finish()).text == "from cpu"
