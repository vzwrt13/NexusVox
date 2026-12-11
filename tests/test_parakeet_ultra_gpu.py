"""Parakeet Ultra in its container, seen from the app: which model answers on the port it shares with v3, the engine,
docker compose, switching, speaker jobs and the dashboard. The container's own code: `test_parakeet_server.py`.
Docker and the network are stand-ins."""

from __future__ import annotations

import asyncio
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from nexusvox.config import Config, CustomServerConfig, InferenceConfig
from nexusvox.config_sections.inference import answers_as
from nexusvox.system import docker_ctl
from nexusvox.transcribers import auto_parakeet
from nexusvox.transcribers.auto_parakeet import CPU, GPU, AutoParakeetTranscriber
from nexusvox.transcribers.local_parakeet import LocalParakeetTranscriber
from nexusvox.transcription import model_download as md
from nexusvox.transcription import speaker_fallback as sf
from nexusvox.transcription.model_download import ModelNotDownloaded
from nexusvox.transcription.transcriber import OpenAIHttpTranscriber, TranscriptionResult

V3 = "parakeet-tdt-0.6b"
ULTRA = "parakeet-tdt-0.6b-ultra"
WHISPER = "whisper-large-v3-turbo"
CUSTOM = "custom-server"
V3_NAME = "nvidia/parakeet-tdt-0.6b-v3"
ULTRA_NAME = "moondream/parakeet-ultra"
URL = "http://127.0.0.1:8002/v1/audio/transcriptions"
HEALTH = "http://127.0.0.1:8002/health"

# What `/health` says: an image from before there was a choice, v3, Ultra.
OLD_IMAGE, V3_UP, ULTRA_UP = {"status": "ok"}, {"status": "ok", "model": V3_NAME}, {"status": "ok", "model": ULTRA_NAME}


@pytest.fixture(autouse=True)
def _clean_engine():
    LocalParakeetTranscriber._models.clear()
    auto_parakeet._servers.clear()
    yield
    LocalParakeetTranscriber._models.clear()
    auto_parakeet._servers.clear()


# ── Which model answers ─────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("reply", "model"),
    [
        (OLD_IMAGE, V3),  # no model named is v3
        (V3_UP, V3),
        (ULTRA_UP, ULTRA),
        ({"model": "my-own-build"}, V3),
        ({"model": ["odd"]}, V3),
        (None, V3),
        ("ok", V3),
    ],
)
def test_a_reply_belongs_to_one_of_the_two_models(reply, model):
    assert [m for m in (V3, ULTRA) if answers_as(m, reply)] == [model]


@pytest.mark.parametrize("reply", [OLD_IMAGE, V3_UP, ULTRA_UP, None])
def test_a_custom_server_may_run_anything(reply):
    assert answers_as(CUSTOM, reply)


@pytest.mark.parametrize(
    ("response", "seen"),
    [
        (httpx.Response(200, json=OLD_IMAGE), (True, False)),
        (httpx.Response(200, json=V3_UP), (True, False)),
        (httpx.Response(200, json=ULTRA_UP), (False, True)),
        (httpx.Response(200, text="OK"), (True, False)),
        (httpx.Response(503, json={"status": "preparing", "model": ULTRA_NAME}), (False, False)),
    ],
)
def test_the_probe_sees_the_server_of_its_own_model_only(monkeypatch, response, seen):
    monkeypatch.setattr(httpx, "get", lambda url, timeout: response)
    assert tuple(auto_parakeet.probe_server(HEALTH, model_id=model) for model in (V3, ULTRA)) == seen


def _post(monkeypatch, reply: dict) -> None:
    async def post(self, url, **kwargs):
        return httpx.Response(200, json=reply, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", post)


@pytest.mark.parametrize(
    ("model", "named", "accepted"),
    [
        (V3, None, True),
        (V3, V3_NAME, True),
        (V3, ULTRA_NAME, False),
        (ULTRA, ULTRA_NAME, True),
        (ULTRA, V3_NAME, False),
        (ULTRA, None, False),  # an image that was not rebuilt
        (CUSTOM, ULTRA_NAME, True),
    ],
)
async def test_a_text_is_taken_from_the_chosen_model_only(monkeypatch, model, named, accepted):
    """The container may have changed since the last probe, so the transcription itself is checked too."""
    _post(monkeypatch, {"text": "spoken", **({"model": named} if named else {})})
    client = OpenAIHttpTranscriber(InferenceConfig(model=model, server_url=URL, custom=CustomServerConfig(url=URL)))
    await client.connect()
    await client.send_audio_chunk(b"\0\0" * 1600)
    if accepted:
        assert (await client.finish()).text == "spoken"
    else:
        with pytest.raises(RuntimeError, match="runs another model"):
            await client.finish()


# ── The engine ──────────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def port(monkeypatch):
    """Port 8002: `port["model"]` is the registry id of what answers there, None for nothing."""
    state = {"model": None, "missing": False}

    def probe(url, timeout=0.5, *, model_id):
        return state["model"] == model_id

    monkeypatch.setattr(auto_parakeet, "probe_server", probe)
    monkeypatch.setattr(sf, "probe_server", probe)
    monkeypatch.setattr(AutoParakeetTranscriber, "_preload_cpu", lambda self: None)
    monkeypatch.setattr(AutoParakeetTranscriber, "_run_warm_up", lambda self, generation: None)
    monkeypatch.setattr(md, "missing", lambda model_id: state["missing"])
    return state


def _auto(model: str = ULTRA, *, warm: bool = True) -> AutoParakeetTranscriber:
    cpu = MagicMock(connect=AsyncMock(), model="cpu copy", no_diarization_reason="needs the GPU container")
    auto = AutoParakeetTranscriber(InferenceConfig(model=model), cpu=cpu)
    auto_parakeet._set_warm(auto._server, warm)
    return auto


async def test_ultra_runs_on_its_container_while_that_answers(port):
    port["model"] = ULTRA
    auto = _auto()
    await auto.prepare()
    assert (auto.engine, auto.needs_docker, auto.supports_diarization) == (GPU, True, True)
    assert auto.model == ULTRA_NAME


async def test_the_v3_container_is_no_server_for_ultra(port):
    port["model"] = V3
    auto = _auto()
    await auto.prepare()
    assert (auto.engine, auto.needs_docker, auto.supports_diarization) == (CPU, False, False)


def test_the_warm_state_is_kept_per_model(port):
    """v3 warmed up says nothing about Ultra: each has its own container on the one port."""
    ultra, v3 = _auto(warm=False), _auto(V3)
    assert ultra._health_url == v3._health_url
    assert auto_parakeet._is_warm(v3._server) and not auto_parakeet._is_warm(ultra._server)
    ultra._apply(False)  # no Ultra there: v3 stays warm
    assert auto_parakeet._is_warm(v3._server)


async def test_a_failed_take_goes_to_ultras_own_cpu_copy(port, monkeypatch):
    port["model"] = ULTRA
    auto = AutoParakeetTranscriber(InferenceConfig(model=ULTRA))
    auto_parakeet._set_warm(auto._server, True)
    used = []

    async def finish(self, timeout=None):
        used.append(self.local_model)
        result = TranscriptionResult()
        result.finalize(text="from the CPU")
        return result

    monkeypatch.setattr(LocalParakeetTranscriber, "connect", AsyncMock())
    monkeypatch.setattr(LocalParakeetTranscriber, "send_audio_chunk", AsyncMock())
    monkeypatch.setattr(LocalParakeetTranscriber, "finish", finish)
    _post(monkeypatch, {"text": "from v3", "model": V3_NAME})  # the container changed under the take
    await auto.connect()
    assert auto._cycle == GPU
    await auto.send_audio_chunk(b"\0\0" * 1600)
    assert (await auto.finish()).text == "from the CPU"
    assert used == [ULTRA]


@pytest.mark.parametrize("device", ["auto", "cuda"])
async def test_without_the_container_and_the_copy_a_press_asks_for_the_download(port, device):
    """As on a PC without a GPU: nothing is recorded for a server that is not there (v3's would be the wrong one)."""
    port.update(model=V3, missing=True)
    auto = AutoParakeetTranscriber(InferenceConfig(model=ULTRA, device=device))
    await auto.prepare()
    assert auto.model_missing()
    with pytest.raises(ModelNotDownloaded):
        await auto.connect()


async def test_with_the_container_the_copy_is_not_asked_for(port):
    port.update(model=ULTRA, missing=True)
    auto = _auto(warm=False)  # cold: without a copy the take waits for it
    await auto.prepare()
    assert auto.engine == GPU and not auto.model_missing()


async def test_a_slow_take_does_not_take_the_engine_off_a_container_without_a_copy(port, monkeypatch):
    """One chunk of an upload times out, or the user gives a take up: the container still answers the probes."""
    port.update(model=ULTRA, missing=True)
    auto = _auto()
    monkeypatch.setattr(OpenAIHttpTranscriber, "finish", AsyncMock(return_value=TranscriptionResult()))
    await auto.connect()
    assert not (await auto.finish()).done
    await auto.connect()  # the next chunk: no ModelNotDownloaded
    assert auto._cycle == GPU and not auto.model_missing()
    auto.abandoned()
    await auto.connect()
    assert auto._cycle == GPU
    auto._apply(False)  # a probe found it down: that is an outage
    assert auto.engine == CPU and auto.model_missing()


async def test_a_container_that_comes_back_clears_its_error(port):
    auto = _auto()
    auto.container_error = "out of memory"
    auto._apply(False)
    assert auto.container_error
    auto._apply(True)
    assert auto.container_error is None


@pytest.mark.parametrize(
    ("model", "on", "cuts"), [(ULTRA, None, True), (ULTRA, V3, True), (ULTRA, ULTRA, False), (V3, None, False)]
)
async def test_ultra_without_its_container_cuts_long_audio_itself(port, model, on, cuts):
    """As on device "cpu": its speech detection then drops the silence of a meeting's system audio."""
    port["model"] = on
    auto = _auto(model)
    await auto.prepare()
    assert auto.cuts_long_audio is cuts


async def test_v3_without_its_copy_still_waits_for_its_server(port):
    port.update(model=None, missing=True)
    auto = _auto(V3, warm=False)
    await auto.prepare()
    assert auto.engine == GPU and not auto.model_missing()


# ── docker compose ──────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def compose(monkeypatch):
    """Records the docker compose calls; `compose.result` is what they return."""
    calls = SimpleNamespace(args=[], result=subprocess.CompletedProcess([], 0, stdout="", stderr=""))

    def run(args, **kwargs):
        calls.args.append(args[2:])
        return calls.result

    monkeypatch.setattr(docker_ctl, "is_frozen", lambda: False)
    monkeypatch.setattr(docker_ctl, "subprocess", SimpleNamespace(run=run))
    return calls


def test_an_optional_container_is_started_without_a_build(compose):
    docker_ctl.start_profile("parakeet-ultra", build=False)
    assert compose.args == [["--profile", "parakeet-ultra", "up", "-d", "--no-build", "--pull", "never"]]


@pytest.mark.parametrize(("inspected", "built"), [(0, True), (1, False)])
def test_an_image_is_looked_for_without_starting_anything(monkeypatch, inspected, built):
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        if args[1] == "compose":
            return subprocess.CompletedProcess(args, 0, stdout="nexusvox-parakeet-ultra:latest\n", stderr="")
        return subprocess.CompletedProcess(args, inspected)

    monkeypatch.setattr(docker_ctl, "is_frozen", lambda: False)
    monkeypatch.setattr(docker_ctl, "subprocess", SimpleNamespace(run=run))
    assert docker_ctl.image_built("parakeet-ultra") is built
    assert calls[-1] == ["docker", "image", "inspect", "nexusvox-parakeet-ultra:latest"]


@pytest.mark.parametrize(("ids", "up"), [("", False), ("\n", False), ("3f2a\n", True)])
def test_a_running_container_is_found_whatever_its_health(compose, ids, up):
    compose.result = subprocess.CompletedProcess([], 0, stdout=ids, stderr="")
    assert docker_ctl.is_running("parakeet-ultra") is up
    assert compose.args[0][:4] == ["--profile", "parakeet-ultra", "ps", "-q"]


def test_docker_out_of_reach_says_nothing_about_a_container(compose):
    compose.result = subprocess.CompletedProcess([], 1, stdout="", stderr="daemon is not running")
    with pytest.raises(RuntimeError, match="daemon is not running"):
        docker_ctl.is_running("parakeet-ultra")


REFUSED = httpx.ConnectError("refused")


@pytest.mark.parametrize(
    ("answers", "state"),
    [
        ([REFUSED, (503, {"status": "loading", "model": ULTRA_NAME}), (200, ULTRA_UP)], "ready"),
        ([REFUSED, (503, {"status": "preparing", "model": ULTRA_NAME})], "preparing"),
        ([(500, {"status": "error", "model": ULTRA_NAME, "error": "checksum"})], "failed"),
        ([REFUSED, (200, OLD_IMAGE)], "failed"),
        ([(200, V3_UP)], "failed"),
        ([(503, {"status": "loading", "model": ULTRA_NAME})], "preparing"),  # still loading when the time is up
        ([REFUSED], "failed"),
    ],
)
def test_the_wait_for_the_container_ends_when_it_is_settled(monkeypatch, answers, state):
    clock = SimpleNamespace(now=0.0)
    queue = list(answers)

    def get(self, url):
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer[0], json=answer[1])

    def sleep(seconds):
        clock.now += seconds

    monkeypatch.setattr(httpx.Client, "get", get)
    monkeypatch.setattr(docker_ctl, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep))
    assert docker_ctl.wait_for_model(HEALTH, ULTRA_NAME) == state


# ── Switching ───────────────────────────────────────────────────────────────────────────────────


def _docker(wait: str = "ready") -> MagicMock:
    docker = MagicMock()
    docker.image_built.return_value = True
    docker.is_running.return_value = False
    docker.unavailable_reason.return_value = None
    docker.wait_for_model.return_value = wait
    docker.wait_for_healthy.return_value = True
    return docker


def _switch(monkeypatch, old: str, new: str, docker: MagicMock, *, on_gpu: bool = False, device: str = "auto"):
    """Switch from `old` (its container in use with `on_gpu`) to `new` on a GPU PC; the app afterwards."""
    try:
        from nexusvox.app.core import NexusVoxApp
    except Exception:  # Windows-only imports (pynput hook, tray, SendInput) on other platforms
        pytest.skip("nexusvox.app.core needs the Windows runtime")
    from app_parts import patch_app

    patch_app(monkeypatch, "save_config", lambda cfg: None)
    patch_app(monkeypatch, "docker_ctl", docker)
    patch_app(monkeypatch, "is_frozen", lambda: False)
    app = NexusVoxApp.__new__(NexusVoxApp)
    app._config = Config(inference=InferenceConfig(model=old, device=device))
    app._device = "cpu" if device == "cpu" else "cuda"
    app._transcriber_lock = asyncio.Lock()
    app._switch_status, app._switch_error, app._switch_reset, app._switch_note = "idle", None, None, None
    app._transcriber = MagicMock(needs_docker=on_gpu, disconnect=AsyncMock())
    app._warms_up = lambda: False
    asyncio.run(app.switch_model(new))
    return app


def _compose_calls(docker: MagicMock) -> list[tuple[str, str]]:
    """The containers that were stopped and started, in order."""
    names = {"stop_profile": "stop", "start_profile": "start"}
    return [(names[name], args[0]) for name, args, _ in docker.method_calls if name in names]


@pytest.mark.parametrize("device", ["auto", "cuda"])
def test_a_switch_to_ultra_replaces_the_v3_container(monkeypatch, device):
    docker = _docker()
    app = _switch(monkeypatch, V3, ULTRA, docker, on_gpu=True, device=device)
    assert _compose_calls(docker) == [("stop", "parakeet"), ("start", "parakeet-ultra")]
    docker.start_profile.assert_called_once_with("parakeet-ultra", build=False)
    docker.wait_for_model.assert_called_once_with(HEALTH, ULTRA_NAME)
    assert (app._switch_status, app._config.inference.model, app._config.inference.server_url) == ("ready", ULTRA, URL)
    assert type(app._transcriber) is AutoParakeetTranscriber
    assert "note" not in app.get_switch_status()


def test_a_v3_container_that_is_up_unused_is_stopped_first(monkeypatch):
    """v3 on engine "auto" with a cold server counts as a CPU engine, yet its container holds the port."""
    docker = _docker()
    _switch(monkeypatch, V3, ULTRA, docker, on_gpu=False)
    assert _compose_calls(docker) == [("stop", "parakeet"), ("start", "parakeet-ultra")]


@pytest.mark.parametrize("on_gpu", [True, False])  # False: the container is still getting ready
@pytest.mark.parametrize(("new", "started"), [(V3, "parakeet"), (WHISPER, "whisper")])
def test_a_switch_away_stops_the_ultra_container_first(monkeypatch, new, started, on_gpu):
    docker = _docker()
    app = _switch(monkeypatch, ULTRA, new, docker, on_gpu=on_gpu)
    assert _compose_calls(docker) == [("stop", "parakeet-ultra"), ("start", started)]
    assert app._switch_status == "ready"


def test_the_first_start_is_not_cut_off(monkeypatch):
    """Minutes of download and conversion: the container stays up, and the switch does not block dictation for it."""
    docker = _docker(wait="preparing")
    app = _switch(monkeypatch, WHISPER, ULTRA, docker)
    assert ("stop", "parakeet-ultra") not in _compose_calls(docker)
    assert app._switch_status == "ready" and app._config.inference.model == ULTRA
    monkeypatch.setattr(md, "missing", lambda model_id: True)
    assert app.get_switch_status()["note"] == (
        "The Parakeet Ultra container is getting ready, using the CPU until it is"
    )


@pytest.mark.parametrize("error", [None, RuntimeError("port is already allocated")])
def test_a_container_that_does_not_start_leaves_ultra_on_the_cpu(monkeypatch, error):
    docker = _docker(wait="failed")
    docker.start_profile.side_effect = error
    app = _switch(monkeypatch, V3, ULTRA, docker, on_gpu=True, device="cuda")
    assert _compose_calls(docker)[-1] == ("stop", "parakeet-ultra")  # not left half-started on the port
    assert app._switch_status == "ready" and app._config.inference.model == ULTRA
    assert app.get_switch_status()["note"] == "The Parakeet Ultra container did not start, using the CPU"


def test_without_the_image_ultra_runs_on_the_cpu_and_says_nothing(monkeypatch):
    docker = _docker()
    docker.image_built.return_value = False
    app = _switch(monkeypatch, V3, ULTRA, docker, on_gpu=True)
    assert app._switch_status == "ready" and "note" not in app.get_switch_status()
    docker.start_profile.assert_not_called()


def test_the_cpu_device_starts_no_container(monkeypatch):
    docker = _docker()
    app = _switch(monkeypatch, V3, ULTRA, docker, device="cpu")
    assert _compose_calls(docker) == []
    assert type(app._transcriber) is LocalParakeetTranscriber


def test_a_failed_switch_gives_the_port_back(monkeypatch):
    """The new container is stopped before the old one starts again: both want port 8002."""
    docker = _docker()
    docker.wait_for_healthy.return_value = False
    app = _switch(monkeypatch, ULTRA, V3, docker, on_gpu=True, device="cuda")
    assert app._switch_status == "error" and app._config.inference.model == ULTRA
    assert _compose_calls(docker) == [
        ("stop", "parakeet-ultra"),
        ("start", "parakeet"),
        ("stop", "parakeet"),
        ("start", "parakeet-ultra"),
    ]


@pytest.mark.parametrize("new", [V3, WHISPER])
def test_a_failed_switch_restarts_a_container_that_was_getting_ready(monkeypatch, new):
    docker = _docker()
    docker.is_running.return_value = True
    failing = RuntimeError("port is already allocated")
    docker.start_profile.side_effect = lambda profile, **kw: None if profile == "parakeet-ultra" else _raise(failing)
    app = _switch(monkeypatch, ULTRA, new, docker, on_gpu=False)
    assert app._switch_status == "error" and app._config.inference.model == ULTRA
    assert _compose_calls(docker)[-1] == ("start", "parakeet-ultra")
    assert docker.start_profile.call_args.kwargs == {"build": False}
    docker.wait_for_healthy.assert_not_called()  # it is still getting ready


def test_a_failed_switch_starts_no_container_that_was_not_there(monkeypatch):
    docker = _docker()
    docker.wait_for_healthy.return_value = False
    _switch(monkeypatch, ULTRA, V3, docker, on_gpu=False, device="cuda")
    assert ("start", "parakeet-ultra") not in _compose_calls(docker)


def _raise(exc: Exception) -> None:
    raise exc


def test_without_the_image_a_switch_stops_nothing_for_it(monkeypatch):
    """Whisper dictates while a meeting runs on the v3 container: Ultra goes to the CPU, v3 stays up."""
    docker = _docker()
    docker.image_built.return_value = False
    with sf._claim("parakeet"):
        app = _switch(monkeypatch, WHISPER, ULTRA, docker)
    assert _compose_calls(docker) == []
    assert app._switch_status == "ready" and app._config.inference.model == ULTRA


@pytest.mark.parametrize(
    ("old", "new", "on_gpu", "used"),
    [
        (WHISPER, ULTRA, False, "parakeet"),  # a job borrowed v3's container
        (V3, ULTRA, True, "parakeet"),
        (ULTRA, V3, True, "parakeet-ultra"),
        (ULTRA, WHISPER, True, "parakeet-ultra"),
    ],
)
def test_a_container_a_speaker_job_uses_is_not_stopped(monkeypatch, old, new, on_gpu, used):
    docker = _docker()
    with sf._claim(used):
        app = _switch(monkeypatch, old, new, docker, on_gpu=on_gpu)
    assert _compose_calls(docker) == []
    assert app._switch_status == "error" and "transcribed with speakers" in app._switch_error
    assert app._config.inference.model == old and app._transcriber.needs_docker is on_gpu
    app._transcriber.disconnect.assert_not_called()


def test_a_switch_between_other_models_is_as_before(monkeypatch):
    docker = _docker()
    with sf._claim("parakeet"):
        app = _switch(monkeypatch, V3, WHISPER, docker, on_gpu=True)
    assert app._switch_status == "ready"
    assert _compose_calls(docker) == [("stop", "parakeet"), ("start", "whisper")]


# ── A container that gives up later ──────────────────────────────────────────────────────────────


def _watch(monkeypatch, *states: tuple[str, str]):
    """Run the watcher over `states`, then another engine becomes active; the engine, docker and the app."""
    docker = _docker()
    app = _switch(monkeypatch, WHISPER, ULTRA, docker)
    docker.reset_mock()
    engine, queue = app._transcriber, list(states)
    app._tray = MagicMock()

    def look(url, model):
        assert (url, model) == (HEALTH, ULTRA_NAME)
        state = queue.pop(0)
        return state

    async def sleep(seconds):
        if not queue:
            app._transcriber = MagicMock()  # the user switched

    docker.model_state.side_effect = look
    from nexusvox.app import models

    monkeypatch.setattr(models, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": sleep}))
    asyncio.run(app._watch_optional_container())
    return engine, docker, app


def test_a_container_that_gives_up_after_the_switch_is_stopped_with_a_note(monkeypatch):
    engine, docker, app = _watch(monkeypatch, ("preparing", ""), ("error", "out of memory"), ("down", ""))
    assert _compose_calls(docker) == [("stop", "parakeet-ultra")]
    assert engine.container_error == "out of memory"
    app._tray.notify.assert_called_once_with("The Parakeet Ultra container could not get ready, using the CPU")


def test_a_container_that_gets_ready_is_left_alone(monkeypatch):
    engine, docker, app = _watch(monkeypatch, ("preparing", ""), ("loading", ""), ("ready", ""), ("other", ""))
    assert _compose_calls(docker) == [] and engine.container_error is None
    app._tray.notify.assert_not_called()


@pytest.mark.parametrize(
    ("model", "frozen", "watched"), [(ULTRA, False, True), (ULTRA, True, False), (V3, False, False)]
)
def test_only_an_optional_container_is_watched(monkeypatch, model, frozen, watched):
    app = _switch(monkeypatch, WHISPER, model, _docker())
    from app_parts import patch_app

    patch_app(monkeypatch, "is_frozen", lambda: frozen)
    started = []
    app._spawn = lambda coro: (started.append(coro.__name__), coro.close())
    app._warm_up_engine()
    assert started == ["_preload_transcriber"] + ["_watch_optional_container"] * watched


# ── Speaker jobs ────────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def docker_jobs(monkeypatch, port):
    docker = _docker()
    docker.model_state.return_value = ("preparing", "")
    monkeypatch.setattr(sf, "docker_ctl", docker)
    monkeypatch.setattr(sf, "_warm_up", MagicMock())
    monkeypatch.setattr(sf, "is_frozen", lambda: False)
    monkeypatch.setattr(sf, "cuda_available", lambda: True)
    monkeypatch.setattr(sf, "resolve_device", lambda requested: "cpu" if requested == "cpu" else "cuda")
    return docker


@pytest.mark.parametrize("device", ["auto", "cuda"])
@pytest.mark.parametrize("what", ["upload", "meeting"])
def test_ultras_container_detects_the_speakers_itself(docker_jobs, port, what, device):
    port["model"] = ULTRA
    config = InferenceConfig(model=ULTRA, device=device)
    with sf.speaker_detection_job(config, wanted=True, what=what) as job:
        assert job.config is config and job.notice == ""
    docker_jobs.start_profile.assert_not_called()


@pytest.mark.parametrize("device", ["auto", "cuda", "cpu"])
def test_ultra_on_the_cpu_borrows_the_v3_container_and_says_so(docker_jobs, port, device):
    config = InferenceConfig(model=ULTRA, device=device)
    with sf.speaker_detection_job(config, wanted=True, what="meeting", active_model=lambda: ULTRA) as job:
        assert (job.config.model, job.started_container) == (V3, True)
        assert job.notice == "This meeting uses Parakeet v3 for speaker detection."
    docker_jobs.start_profile.assert_called_once_with("parakeet")
    docker_jobs.stop_profile.assert_called_once_with("parakeet")


@pytest.mark.parametrize("model", [ULTRA, V3, WHISPER])
def test_v3_is_never_started_while_ultras_container_holds_the_port(docker_jobs, port, model):
    """It is up but does not answer (still getting ready, or busy): the job goes on without speakers."""
    docker_jobs.is_running.side_effect = lambda profile: profile == "parakeet-ultra"
    config = InferenceConfig(model=model, device="auto")
    with sf.speaker_detection_job(config, wanted=True, what="upload") as job:
        assert job.config is config and job.failed
        assert "(the Parakeet Ultra container is running instead)" in job.notice
        assert "no speaker labels" in job.notice
    docker_jobs.start_profile.assert_not_called()
    docker_jobs.stop_profile.assert_not_called()


def test_a_container_that_gave_up_makes_way_for_v3(docker_jobs, port):
    docker_jobs.is_running.side_effect = lambda profile: profile == "parakeet-ultra"
    docker_jobs.model_state.return_value = ("error", "out of memory")
    with sf.speaker_detection_job(InferenceConfig(model=ULTRA), wanted=True) as job:
        assert job.config.model == V3 and not job.failed
    assert _compose_calls(docker_jobs)[:2] == [("stop", "parakeet-ultra"), ("start", "parakeet")]


@pytest.mark.parametrize(("on", "used"), [(ULTRA, "parakeet-ultra"), (None, "parakeet")])
def test_a_job_claims_the_container_it_uses(docker_jobs, port, on, used):
    port["model"] = on
    seen = []
    docker_jobs.start_profile.side_effect = lambda profile: seen.append(sf.container_in_use(profile))
    with pytest.raises(OSError), sf.speaker_detection_job(InferenceConfig(model=ULTRA), wanted=True):
        assert sf.container_in_use(used)
        raise OSError("the job fails")
    assert all(seen) and not sf.container_in_use(used)


def test_a_job_without_the_container_claims_none(docker_jobs, port):
    docker_jobs.start_profile.side_effect = RuntimeError("no Docker")
    with sf.speaker_detection_job(InferenceConfig(model=WHISPER), wanted=True) as job:
        assert job.failed and not sf.container_in_use("parakeet")


def test_the_v3_container_goes_when_dictation_switched_to_ultra_meanwhile(docker_jobs, port):
    with sf.speaker_detection_job(InferenceConfig(model=WHISPER), wanted=True, active_model=lambda: ULTRA):
        pass
    docker_jobs.stop_profile.assert_called_once_with("parakeet")  # it is not Ultra's server


def test_a_recommendation_for_speakers_names_v3_only():
    from nexusvox.transcription.diarization import speaker_detection_models

    assert speaker_detection_models() == ["Parakeet TDT 0.6B"]  # Ultra has it in its container only


# ── Dashboard ───────────────────────────────────────────────────────────────────────────────────


def _dashboard(session_factory, transcriber):
    from nexusvox.dashboard.api import DashboardAPI

    config = Config(inference=InferenceConfig(model=ULTRA, device="auto"))
    return DashboardAPI(session_factory, config, get_transcriber=lambda: transcriber)


@pytest.mark.parametrize("on", [ULTRA, V3, None])
async def test_the_upload_page_knows_where_the_speakers_come_from(session_factory, monkeypatch, port, on):
    port["model"] = on
    monkeypatch.setattr("nexusvox.dashboard.api_models.fallback_available", lambda config: True)
    auto = _auto()
    await auto.prepare()
    current = _dashboard(session_factory, auto).get_current_model()
    assert (current["diarization"], current["diarization_fallback"]) == (
        (True, False) if on == ULTRA else (False, True)
    )


@pytest.mark.parametrize(
    ("on", "missing", "expected"),
    [
        (ULTRA, True, ("docker", True, "missing")),
        (ULTRA, False, ("docker", True, "ready")),
        (None, True, ("local", False, "missing")),
        (V3, True, ("local", False, "missing")),
    ],
)
async def test_the_download_box_says_where_ultra_runs(session_factory, monkeypatch, port, on, missing, expected):
    port.update(model=on, missing=missing)
    monkeypatch.setattr("nexusvox.dashboard.api_models.is_frozen", lambda: False)
    monkeypatch.setattr(md, "is_downloaded", lambda model_id: not missing)
    auto = _auto()
    await auto.prepare()
    box = _dashboard(session_factory, auto).get_model_download()
    assert (box["runs"], box["backup"], box["state"]) == expected
