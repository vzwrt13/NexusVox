"""Parakeet Ultra next to v3: the registry entry, the pinned and checked download, two models in one
engine, every device setting, switching, and what is stored. Its container: `test_parakeet_ultra_gpu.py`. Nothing here
downloads or loads a real model."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from dashboard_js import STATIC

from nexusvox.config import (
    DEFAULT_MODEL,
    MODEL_REGISTRY,
    Config,
    InferenceConfig,
    load_config,
    model_download_state,
    model_needs_docker,
)
from nexusvox.system import hub_files, pinned_files
from nexusvox.system.pinned_files import ChecksumMismatch, PinnedFiles
from nexusvox.transcribers.auto_parakeet import AutoParakeetTranscriber
from nexusvox.transcribers.local_parakeet import LocalParakeetTranscriber
from nexusvox.transcription import model_download as md
from nexusvox.transcription import speaker_fallback
from nexusvox.transcription.model_download import ModelNotDownloaded
from nexusvox.transcription.transcriber import OpenAIHttpTranscriber, TranscriptionResult, create_transcriber

V3 = "parakeet-tdt-0.6b"
ULTRA = "parakeet-tdt-0.6b-ultra"
WHISPER = "whisper-large-v3-turbo"
REVISION = "99b09f030a5a6efeaa13cf2cf54592100ce2c3f1"
V3_URL = "http://127.0.0.1:8002/v1/audio/transcriptions"
WHISPER_URL = "http://127.0.0.1:8003/v1/audio/transcriptions"
FILES = {"config.json": b"{}", "vocab.txt": b"words", "encoder-model.int8.onnx": b"weights" * 100}


@pytest.fixture(autouse=True)
def _clean_engine():
    LocalParakeetTranscriber._models.clear()
    yield
    LocalParakeetTranscriber._models.clear()


class Hub:
    """Stands in for huggingface.co: hands out `files` into the cache the way `hub_files.download` does."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.online = True
        self.served: list[str] = []
        self.asked: list[tuple] = []

    def download(self, repo, names, revision, cache, transfer, check=True):
        folder = Path(cache) / ("models--" + repo.replace("/", "--")) / "snapshots" / revision
        for name in names:
            self.asked.append((repo, revision, name))
            path = folder / name
            if path.exists():  # a commit's file that is there is kept without asking the network
                continue
            if not self.online:
                raise ConnectionError("no route to huggingface.co")
            self.served.append(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(self.files[name])
        return folder


@pytest.fixture
def hub(monkeypatch, tmp_path) -> Hub:
    """Small files in place of Ultra's 670 MB, in a Hugging Face cache of their own."""
    hub = Hub(FILES)
    sums = {name: hashlib.sha256(data).hexdigest() for name, data in FILES.items()}
    monkeypatch.setitem(MODEL_REGISTRY[ULTRA], "download_files", sums)
    monkeypatch.setattr(hub_files, "download", hub.download)
    monkeypatch.setattr(pinned_files, "hf_hub_cache", lambda: tmp_path / "hub")
    return hub


class OnnxAsr:
    """Stands in for the onnx_asr module; a load of `blocked` waits for `release`."""

    def __init__(self, blocked: str = "") -> None:
        self.loads: list[tuple] = []
        self.blocked = blocked
        self.release = threading.Event()

    def load_model(self, name, *where, **kwargs):
        self.loads.append((name, *where))
        if name == self.blocked:
            self.release.wait(5)
        return MagicMock()


@pytest.fixture
def onnx(monkeypatch) -> OnnxAsr:
    module = OnnxAsr()
    monkeypatch.setitem(__import__("sys").modules, "onnx_asr", module)
    return module


def _pinned() -> PinnedFiles:
    pinned = PinnedFiles.of(MODEL_REGISTRY[ULTRA])
    assert pinned is not None
    return pinned


def _ultra(**kwargs) -> LocalParakeetTranscriber:
    return LocalParakeetTranscriber(InferenceConfig(model=ULTRA), **kwargs)


def _v3() -> LocalParakeetTranscriber:
    return LocalParakeetTranscriber(InferenceConfig(model=V3))


def _job(model_id: str) -> dict:
    deadline = time.monotonic() + 5
    while md.job(model_id)["state"] == "downloading" and time.monotonic() < deadline:
        time.sleep(0.01)
    return md.job(model_id)


# ── Registry ────────────────────────────────────────────────────────────────────────────────────


def test_ultra_is_in_the_registry_and_v3_stays_the_default():
    entry = MODEL_REGISTRY[ULTRA]
    assert DEFAULT_MODEL == V3 and InferenceConfig().model == V3
    assert entry["hf_name"] == "moondream/parakeet-ultra"
    assert entry["word_timestamps"] is True and entry["diarization"] is True
    assert (entry["default_url"], entry["docker_profile"]) == (V3_URL, "parakeet-ultra")  # v3's port, its own container


def test_the_download_is_pinned_to_a_commit_and_to_checksums():
    entry = MODEL_REGISTRY[ULTRA]
    assert entry["download_repo"] == "Masterx/parakeet-tdt-0.6b-ultra-onnx"
    assert entry["download_revision"] == REVISION
    assert entry["download_files"] == {
        "config.json": "666903c76b9798caf2c210afd4f6cd60b08a8dbf9800ec8d7a3bc0d2148ac466",
        "vocab.txt": "d58544679ea4bc6ac563d1f545eb7d474bd6cfa467f0a6e2c1dc1c7d37e3c35d",
        "decoder_joint-model.int8.onnx": "2276a335d4c8dc48686e931475a634595954956427d485830e1214c0d1a18d07",
        "encoder-model.int8.onnx": "46e78f85f1ae43b43bd359889c966da5c7ca401df60a42eeffc2e7699b357ba6",
    }


def test_ultra_is_offered_in_the_model_list(flask_client):
    models = {m["id"]: m for m in flask_client.get("/api/models").get_json()}
    assert models[ULTRA]["name"] == "Parakeet Ultra"
    assert models[ULTRA]["downloaded"] in (True, False)  # it runs on this PC, also when v3 runs in a container
    assert models[ULTRA]["size"] == "~670 MB"


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_the_model_overview_offers_both_ways_to_run(flask_client):
    models = {m["id"]: m for m in flask_client.get("/api/models").get_json()}
    source = (STATIC / "dashboard-settings-models.js").read_text(encoding="utf-8")
    render = re.search(r"^function renderModelOverview\(.*?^}\n", source, re.S | re.M).group(0)
    script = f"""
        const modelSpecs = {json.dumps(models)}, grid = {{}}, escapeHtml = String;
        const document = {{ getElementById: () => grid }};
        {render}
        const shown = (id) => {{ renderModelOverview(id); return grid.innerHTML; }};
        console.log(JSON.stringify([shown("{ULTRA}"), shown("{V3}")]));
    """
    out = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, encoding="utf-8", check=True, timeout=30
    )
    for shown in json.loads(out.stdout):
        assert ">CPU in-process · GPU via Docker<" in shown


# ── Pinned download ─────────────────────────────────────────────────────────────────────────────


def test_every_file_of_the_pinned_revision_is_fetched_and_checked(hub):
    folder = _pinned().fetch()
    assert {path.name for path in folder.iterdir()} == set(FILES)
    assert folder.name == REVISION
    assert {(repo, revision) for repo, revision, _ in hub.asked} == {("Masterx/parakeet-tdt-0.6b-ultra-onnx", REVISION)}
    assert model_download_state(ULTRA)["downloaded"] is True


def test_a_complete_copy_asks_no_server(hub):
    _pinned().fetch()
    hub.asked.clear()
    hub.online = False
    assert _pinned().fetch() == _pinned().folder
    assert hub.asked == []


def test_a_file_with_another_checksum_is_refused_removed_and_fetched_again(hub):
    hub.files["vocab.txt"] = b"swapped"
    with pytest.raises(ChecksumMismatch, match=r"vocab\.txt is not the expected file.*Retry"):
        _pinned().fetch()
    assert not (_pinned().folder / "vocab.txt").exists()
    assert model_download_state(ULTRA)["downloaded"] is False

    hub.files["vocab.txt"] = FILES["vocab.txt"]
    hub.served.clear()
    _pinned().fetch()
    assert hub.served == ["vocab.txt"]  # the good files are kept
    assert model_download_state(ULTRA)["downloaded"] is True


def test_a_bad_copy_among_the_blobs_goes_too(hub):
    """Without links the cache may hold a file twice; the copy left in `blobs` would be handed out on Retry."""
    hub.files["vocab.txt"] = b"swapped"
    blobs = _pinned().folder.parents[1] / "blobs"
    blobs.mkdir(parents=True)
    (blobs / "etag-bad").write_bytes(b"swapped")
    (blobs / "etag-other").write_bytes(b"something else")
    with pytest.raises(ChecksumMismatch):
        _pinned().fetch()
    assert [path.name for path in blobs.iterdir()] == ["etag-other"]


def test_a_bad_file_behind_a_link_is_removed_with_its_blob(hub, tmp_path):
    folder = _pinned().folder
    blob = folder.parents[1] / "blobs" / "etag"
    blob.parent.mkdir(parents=True)
    folder.mkdir(parents=True)
    blob.write_bytes(b"swapped")
    try:
        (folder / "config.json").symlink_to(blob)
    except OSError:
        pytest.skip("no permission to create links")
    with pytest.raises(ChecksumMismatch):
        _pinned().fetch()
    assert not blob.exists() and not (folder / "config.json").is_symlink()


@pytest.mark.parametrize("missing", sorted(FILES))
def test_a_half_download_is_not_downloaded(hub, missing):
    _pinned().fetch()
    (_pinned().folder / missing).unlink()
    assert model_download_state(ULTRA)["downloaded"] is False


def test_all_files_without_a_finished_check_are_not_downloaded(hub):
    """The app was closed while it hashed: the files are there, but nothing says they are the right ones."""
    _pinned().fetch()
    _pinned()._record.unlink()
    assert model_download_state(ULTRA)["downloaded"] is False


@pytest.mark.parametrize("record", ["", "[]", "{}", '{"config.json": 1}'])
def test_a_damaged_record_proves_nothing(hub, record):
    _pinned().fetch()
    _pinned()._record.write_text(record)
    assert model_download_state(ULTRA)["downloaded"] is False


def test_a_file_that_changed_after_its_check_is_not_believed(hub):
    _pinned().fetch()
    (_pinned().folder / "encoder-model.int8.onnx").write_bytes(b"other")
    assert model_download_state(ULTRA)["downloaded"] is False


def test_new_checksums_in_the_registry_ask_for_a_new_check(hub, monkeypatch):
    _pinned().fetch()
    monkeypatch.setitem(MODEL_REGISTRY[ULTRA], "download_files", dict.fromkeys(FILES, "0" * 64))
    assert model_download_state(ULTRA)["downloaded"] is False


def test_files_under_main_are_not_the_pinned_ones(hub):
    repo = _pinned().folder.parents[1]
    (repo / "refs").mkdir(parents=True)
    (repo / "refs" / "main").write_text("abc")
    for name, data in FILES.items():
        (repo / "snapshots" / "abc").mkdir(parents=True, exist_ok=True)
        (repo / "snapshots" / "abc" / name).write_bytes(data)
    assert model_download_state(ULTRA)["downloaded"] is False


def test_the_installed_app_looks_in_its_models_folder(hub, tmp_path):
    PinnedFiles.of(MODEL_REGISTRY[ULTRA], tmp_path / "models").fetch()
    assert model_download_state(ULTRA, tmp_path / "models")["downloaded"] is True
    assert model_download_state(ULTRA)["downloaded"] is False


# ── Consent ─────────────────────────────────────────────────────────────────────────────────────


def test_a_half_download_is_never_fetched_unasked_after_a_restart(hub, onnx, ask_before_download):
    _pinned().fetch()
    (_pinned().folder / "encoder-model.int8.onnx").unlink()
    hub.served.clear()

    with pytest.raises(ModelNotDownloaded):
        asyncio.run(_ultra().connect())
    with pytest.raises(ModelNotDownloaded):
        LocalParakeetTranscriber._get_model(ULTRA)
    with pytest.raises(ModelNotDownloaded):
        md.fetch_pinned(ULTRA)
    assert hub.served == [] and onnx.loads == []


def test_the_click_downloads_checks_and_loads_ultra(hub, onnx, ask_before_download):
    t = _ultra()
    md.start(t.local_model, t.download_model)
    assert _job(ULTRA)["state"] == "ready"
    assert set(hub.served) == set(FILES)
    assert onnx.loads == [("nemo-conformer-tdt", _pinned().folder)]
    assert md.job(V3)["state"] == "idle" and not md.is_allowed(V3)  # consent is per model


def test_a_wrong_checksum_shows_on_the_page_and_retry_works(hub, onnx, ask_before_download):
    hub.files["encoder-model.int8.onnx"] = b"tampered"
    t = _ultra()
    md.start(t.local_model, t.download_model)
    job = _job(ULTRA)
    assert job["state"] == "error" and "encoder-model.int8.onnx is not the expected file" in job["error"]
    assert not job["offline"]
    assert onnx.loads == []  # nothing of it is used
    assert md.missing(ULTRA)

    hub.files["encoder-model.int8.onnx"] = FILES["encoder-model.int8.onnx"]
    md.start(t.local_model, t.download_model)  # Retry
    assert _job(ULTRA)["state"] == "ready" and len(onnx.loads) == 1


def test_a_download_without_a_network_says_so(hub, onnx, ask_before_download):
    hub.online = False
    t = _ultra()
    md.start(t.local_model, t.download_model)
    assert _job(ULTRA)["offline"] is True


async def test_a_complete_copy_starts_offline(hub, onnx, ask_before_download):
    _pinned().fetch()
    hub.asked.clear()
    hub.online = False
    await _ultra().warm_up()  # what the app does at start
    await asyncio.sleep(0.1)
    assert onnx.loads == [("nemo-conformer-tdt", _pinned().folder)]
    assert hub.asked == []


def test_the_download_box_shows_download_again_after_a_half_download(
    hub, onnx, ask_before_download, db, session_factory, patch_api
):
    from nexusvox.dashboard.api import DashboardAPI

    _pinned().fetch()
    (_pinned().folder / "vocab.txt").unlink()
    patch_api("cuda_available", lambda: True)
    engine = _ultra()
    config = Config(inference=InferenceConfig(model=ULTRA, device="auto"))
    api = DashboardAPI(session_factory, config, db=db, get_transcriber=lambda: engine)

    box = api.get_model_download()
    assert (box["name"], box["runs"], box["backup"], box["state"]) == ("Parakeet Ultra", "local", False, "missing")
    hub.served.clear()
    api.start_model_download()
    _job(ULTRA)
    assert hub.served == ["vocab.txt"]
    assert api.get_model_download()["state"] == "ready"


# ── Two models in one engine ────────────────────────────────────────────────────────────────────


def test_each_model_loads_its_own_weights(hub, onnx):
    assert LocalParakeetTranscriber._get_model(V3) is not LocalParakeetTranscriber._get_model(ULTRA)
    assert onnx.loads == [("nemo-parakeet-tdt-0.6b-v3",), ("nemo-conformer-tdt", _pinned().folder)]
    assert (_v3().model, _ultra().model) == ("nvidia/parakeet-tdt-0.6b-v3", "moondream/parakeet-ultra")


def test_the_load_status_is_per_model():
    LocalParakeetTranscriber._set_status(ULTRA, "error", "offline")
    LocalParakeetTranscriber._set_status(V3, "loading")
    assert _ultra(retry_failed_load=False).load_status() == {"state": "error", "error": "offline"}
    assert _v3().load_status() == {"state": "loading", "error": None}
    _v3()  # a new engine of one model does not clear the other's failure
    assert _ultra(retry_failed_load=False).load_status()["state"] == "error"


def test_a_model_loads_while_the_other_is_still_downloading(hub, monkeypatch):
    """A switch back to v3 during Ultra's download must not wait for it."""
    onnx = OnnxAsr(blocked="nemo-conformer-tdt")
    monkeypatch.setitem(__import__("sys").modules, "onnx_asr", onnx)
    slow = threading.Thread(target=LocalParakeetTranscriber._get_model, args=(ULTRA,), daemon=True)
    slow.start()
    quick = threading.Thread(target=LocalParakeetTranscriber._get_model, args=(V3,), daemon=True)
    quick.start()
    quick.join(2)
    assert not quick.is_alive() and slow.is_alive()
    onnx.release.set()
    slow.join(2)


async def test_both_models_preload(hub, onnx):
    await _ultra().connect()
    await _v3().connect()
    await asyncio.sleep(0.2)
    assert sorted(load[0] for load in onnx.loads) == ["nemo-conformer-tdt", "nemo-parakeet-tdt-0.6b-v3"]


# ── Memory ──────────────────────────────────────────────────────────────────────────────────────


def test_a_released_model_leaves_the_memory(hub, onnx):
    t = _ultra()
    t._own_model()
    t.release_model()
    entry = LocalParakeetTranscriber._entry(ULTRA)
    assert entry.model is None and t._model is None
    assert t.load_status()["state"] == "idle"


def test_a_running_job_keeps_the_model_it_works_with(hub, onnx):
    t, job = _ultra(), _ultra()
    model = job._own_model()
    t.release_model()
    assert job._own_model() is model and len(onnx.loads) == 1  # not loaded again for the next piece
    LocalParakeetTranscriber._get_model(ULTRA)  # a job that starts later loads it, but it does not stay
    assert LocalParakeetTranscriber._entry(ULTRA).model is None


async def test_a_job_on_a_released_model_does_not_preload_it(hub, onnx):
    _ultra().release_model()
    job = _ultra()
    await job.connect()
    await asyncio.sleep(0.1)
    assert onnx.loads == []  # `finish()` loads it, once


def test_a_load_that_ends_after_the_switch_is_not_kept(hub, monkeypatch):
    onnx = OnnxAsr(blocked="nemo-conformer-tdt")
    monkeypatch.setitem(__import__("sys").modules, "onnx_asr", onnx)
    t = _ultra()
    load = threading.Thread(target=t.download_model, daemon=True)
    load.start()
    while not onnx.loads:
        time.sleep(0.01)
    t.release_model()  # the user switched to another model while it downloaded
    onnx.release.set()
    load.join(2)
    assert LocalParakeetTranscriber._entry(ULTRA).model is None
    assert t.load_status()["state"] == "idle"


def test_a_model_the_user_switched_back_to_is_kept_again(hub, onnx):
    _ultra().release_model()
    t = _ultra()
    t.keep_model()
    t._own_model()
    assert LocalParakeetTranscriber._entry(ULTRA).model is t._model


def test_the_auto_engine_gives_its_cpu_copy_back(hub, onnx):
    auto = AutoParakeetTranscriber(InferenceConfig(model=V3))
    LocalParakeetTranscriber._get_model(V3)  # its background preload
    auto.release_model()
    assert LocalParakeetTranscriber._entry(V3).model is None
    auto.keep_model()
    LocalParakeetTranscriber._get_model(V3)
    assert LocalParakeetTranscriber._entry(V3).model is not None


# ── Device settings ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("auto_fallback", [True, False])
@pytest.mark.parametrize("device", ["auto", "cuda", "cpu"])
def test_ultra_has_its_cpu_copy_with_every_device_setting(monkeypatch, device, auto_fallback):
    """Never the plain server client: without the container Ultra runs on the CPU, with "cuda" too."""
    resolved = lambda asked: "cuda" if asked in ("auto", "cuda") else "cpu"  # noqa: E731  a PC with an NVIDIA GPU
    monkeypatch.setattr("nexusvox.transcription.transcriber.resolve_device", resolved)
    config = InferenceConfig(model=ULTRA, device=device, server_url=V3_URL)

    t = create_transcriber(config, device=resolved(device), auto_fallback=auto_fallback)

    assert type(t) is (LocalParakeetTranscriber if device == "cpu" else AutoParakeetTranscriber)
    assert (t.needs_docker, t.local_model) == (False, ULTRA)
    assert not model_needs_docker(ULTRA, resolved(device))


@pytest.mark.parametrize("device", ["auto", "cuda"])
async def test_ultras_audio_never_reaches_the_v3_server(monkeypatch, device):
    """A meeting or an upload while v3's container is up: its health check is asked, nothing else."""
    import io
    import wave

    import httpx

    from nexusvox.transcription.file_transcribe import transcribe_file

    model = MagicMock()
    model.recognize.return_value = "spoken"
    model.with_timestamps.return_value.recognize.return_value = MagicMock(text="spoken", tokens=[], timestamps=[])
    monkeypatch.setattr("nexusvox.transcription.transcriber.resolve_device", lambda d: "cpu" if d == "cpu" else "cuda")
    monkeypatch.setattr(OpenAIHttpTranscriber, "connect", AsyncMock(side_effect=AssertionError("the server was used")))
    v3_is_up = httpx.Response(200, json={"status": "ok"})
    monkeypatch.setattr(httpx, "get", lambda url, timeout: v3_is_up)
    monkeypatch.setattr(AutoParakeetTranscriber, "_preload_cpu", lambda self: None)
    monkeypatch.setattr(LocalParakeetTranscriber, "_get_model", classmethod(lambda cls, *a: model))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16_000)
        wf.writeframes(b"\x10\x00" * 16_000)

    config = InferenceConfig(model=ULTRA, device=device, server_url=V3_URL)
    result = await transcribe_file([buf.getvalue()], config, word_timestamps=True)

    assert result.text == "spoken"


def test_v3_on_auto_keeps_its_own_cpu_copy_after_a_switch():
    """The app's config object is live: after a switch it names Ultra, but v3's backup stays v3."""
    live = InferenceConfig(model=V3)
    auto = AutoParakeetTranscriber(live)
    live.model = ULTRA
    cpu = auto._cpu_transcriber()
    assert (cpu.local_model, cpu.model) == (V3, "nvidia/parakeet-tdt-0.6b-v3")
    assert auto.model == "nvidia/parakeet-tdt-0.6b-v3"


def test_v3_still_uses_the_server_on_a_gpu_pc(monkeypatch):
    assert type(create_transcriber(InferenceConfig(model=V3), device="cuda")) is OpenAIHttpTranscriber
    assert type(create_transcriber(InferenceConfig(model=V3), device="cuda", auto_fallback=True)) is (
        AutoParakeetTranscriber
    )


# ── Speakers ────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("what", ["upload", "meeting"])
def test_a_job_that_wants_speakers_runs_on_the_v3_container(monkeypatch, what):
    monkeypatch.setattr(speaker_fallback, "cuda_available", lambda: True)
    monkeypatch.setattr(speaker_fallback, "probe_server", lambda url, *, model_id: model_id == V3)
    config = InferenceConfig(model=ULTRA, device="auto")
    with speaker_fallback.speaker_detection_job(config, wanted=True, what=what) as job:
        assert (job.config.model, job.config.device, job.config.server_url) == (V3, "cuda", V3_URL)
        assert job.notice == f"This {what} uses Parakeet v3 for speaker detection."
    assert config.model == ULTRA


def test_without_the_container_a_job_stays_on_ultra(monkeypatch):
    monkeypatch.setattr(speaker_fallback, "cuda_available", lambda: False)
    monkeypatch.setattr(speaker_fallback, "resolve_device", lambda requested: "cpu")
    config = InferenceConfig(model=ULTRA, device="auto")
    with speaker_fallback.speaker_detection_job(config, wanted=True, what="upload") as job:
        assert job.config is config and job.failed
        assert "Parakeet v3 GPU container (no NVIDIA GPU)" in job.notice


# ── What is stored ──────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("switched_to", [None, V3])
def test_an_upload_stores_the_model_that_made_it(
    db, session_factory, sample_wav_bytes, monkeypatch, tmp_path, switched_to
):
    from nexusvox.dashboard.api import DashboardAPI

    api = DashboardAPI(session_factory, Config(inference=InferenceConfig(model=ULTRA)), db=db)
    used = []

    async def transcribe(wav_chunks, inference, **kwargs):
        if switched_to:
            api._config.inference.model = switched_to  # the user switches while the upload runs
        used.append(inference.model)
        result = TranscriptionResult()
        result.finalize(text="hello")
        return result

    monkeypatch.setattr("nexusvox.dashboard.api_files.transcribe_file", transcribe)
    source = tmp_path / "talk.wav"
    source.write_bytes(sample_wav_bytes)

    assert api.upload_and_transcribe(source, "talk.wav")["ok"]
    assert used == [ULTRA]
    assert db.get_file_transcriptions(limit=1)[0].model == ULTRA


# ── The app: switching ──────────────────────────────────────────────────────────────────────────


def _app(monkeypatch, old, *, model: str = V3, device: str = "auto", docker: MagicMock | None = None):
    try:
        from nexusvox.app.core import NexusVoxApp
    except Exception:  # Windows-only imports (pynput hook, tray, SendInput) on other platforms
        pytest.skip("nexusvox.app.core needs the Windows runtime")
    from app_parts import patch_app

    if docker is None:
        docker = MagicMock()
        docker.unavailable_reason.return_value = None
    patch_app(monkeypatch, "save_config", lambda cfg: None)
    patch_app(monkeypatch, "docker_ctl", docker)
    app = NexusVoxApp.__new__(NexusVoxApp)
    app._config = Config(inference=InferenceConfig(model=model, device=device))
    app._device = "cuda"
    app._transcriber_lock = asyncio.Lock()
    app._switch_status, app._switch_error, app._switch_reset, app._switch_note = "idle", None, None, None
    app._transcriber = old
    app._warms_up = lambda: False
    return app


def _docker_out_of_reach() -> MagicMock:
    docker = MagicMock()
    docker.unavailable_reason.return_value = "Docker is not running"
    docker.stop_profile.side_effect = RuntimeError("Failed to stop profile parakeet")
    return docker


@pytest.mark.parametrize("frozen", [False, True])
@pytest.mark.parametrize("device", ["auto", "cuda"])
def test_the_switch_to_ultra_works_with_docker_out_of_reach(monkeypatch, ask_before_download, device, frozen):
    """NVIDIA GPU, auto and no v3 CPU copy: the v3 engine counts as a Docker one, and stopping it would fail."""
    monkeypatch.setattr(md, "model_download_state", lambda model_id, cache_dir=None: {"downloaded": False, "size": ""})
    old = AutoParakeetTranscriber(InferenceConfig(model=V3)) if device == "auto" else MagicMock(disconnect=AsyncMock())
    docker = _docker_out_of_reach()
    app = _app(monkeypatch, old, device=device, docker=docker)
    from app_parts import patch_app

    patch_app(monkeypatch, "is_frozen", lambda: frozen)
    assert old.needs_docker

    asyncio.run(app.switch_model(ULTRA))

    assert (app._switch_status, app._switch_error) == ("ready", None)
    assert not app._transcriber.needs_docker and app._config.inference.model == ULTRA
    docker.stop_profile.assert_not_called()
    docker.start_profile.assert_not_called()
    assert "note" not in app.get_switch_status()  # a PC that never had the container is told nothing about it


def test_a_switch_frees_the_old_model_and_keeps_the_new_one(hub, onnx, monkeypatch):
    old = LocalParakeetTranscriber(InferenceConfig(model=V3, device="cpu"))
    old._own_model()
    app = _app(monkeypatch, old, device="cpu")
    app._device = "cpu"

    asyncio.run(app.switch_model(ULTRA))
    app._transcriber._own_model()
    assert LocalParakeetTranscriber._entry(V3).model is None
    assert LocalParakeetTranscriber._entry(ULTRA).model is not None

    asyncio.run(app.switch_model(V3))
    app._transcriber._own_model()
    assert LocalParakeetTranscriber._entry(ULTRA).model is None
    assert LocalParakeetTranscriber._entry(V3).model is not None


def test_a_failed_switch_keeps_the_old_model_in_memory(hub, onnx, monkeypatch):
    old = LocalParakeetTranscriber(InferenceConfig(model=V3, device="cpu"))
    model = old._own_model()
    app = _app(monkeypatch, old)
    app._build_transcriber = MagicMock(side_effect=RuntimeError("no"))
    asyncio.run(app.switch_model(ULTRA))
    assert app._switch_status == "error" and app._config.inference.model == V3
    assert LocalParakeetTranscriber._entry(V3).model is model


def test_a_switch_during_a_download_is_safe(hub, monkeypatch, ask_before_download):
    onnx = OnnxAsr(blocked="nemo-conformer-tdt")
    monkeypatch.setitem(__import__("sys").modules, "onnx_asr", onnx)
    monkeypatch.setattr(
        "nexusvox.transcription.model_download.is_downloaded", lambda model_id: model_id == V3 or _pinned().checked()
    )
    ultra = _ultra()
    app = _app(monkeypatch, ultra, model=ULTRA, device="cpu")
    app._device = "cpu"
    md.start(ULTRA, ultra.download_model)

    asyncio.run(app.switch_model(V3))  # while Ultra is on its way
    app._transcriber._own_model()  # v3 works at once
    assert app.get_switch_status()["status"] == "ready"
    assert md.job(ULTRA)["state"] == "downloading"
    onnx.release.set()

    assert _job(ULTRA)["state"] == "ready"
    assert model_download_state(ULTRA)["downloaded"] is True
    assert LocalParakeetTranscriber._entry(ULTRA).model is None  # on disk, but not in the memory
    assert LocalParakeetTranscriber._entry(V3).model is not None


def test_a_switch_to_ultra_during_a_dictation_is_refused(monkeypatch):
    old = MagicMock(needs_docker=False, disconnect=AsyncMock())
    app = _app(monkeypatch, old)
    app._waits_too_long = lambda: False

    async def during_a_take():
        async with app._transcriber_lock:
            await app.switch_model(ULTRA)

    with pytest.raises(RuntimeError, match="during a dictation"):
        asyncio.run(during_a_take())
    assert app._transcriber is old and app._config.inference.model == V3
    old.release_model.assert_not_called()


# ── Older versions ──────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("url", "kept"),
    [
        (WHISPER_URL, V3_URL),
        (WHISPER_URL.replace("127.0.0.1", "localhost"), V3_URL),  # saved before the URLs became 127.0.0.1
        (V3_URL, V3_URL),
        ("http://gpu-box:8002/v1", None),
        ("http://gpu-box:8003/v1/audio/transcriptions", None),
    ],
)
def test_a_switch_to_ultra_leaves_a_server_url_an_older_version_can_use(monkeypatch, url, kept):
    old = MagicMock(needs_docker=False, disconnect=AsyncMock())
    app = _app(monkeypatch, old, model=WHISPER, docker=_docker_out_of_reach())
    app._config.inference.server_url = url
    asyncio.run(app.switch_model(ULTRA))
    assert app._config.inference.server_url == (kept or url)


def test_a_config_that_names_ultra_starts_an_older_version_on_v3(monkeypatch, tmp_path):
    from nexusvox.config import save_config

    path = tmp_path / "config.toml"
    save_config(Config(inference=InferenceConfig(model=ULTRA)), path)
    assert load_config(path).inference.model == ULTRA

    older = {model_id: info for model_id, info in MODEL_REGISTRY.items() if model_id != ULTRA}
    monkeypatch.setattr("nexusvox.config.MODEL_REGISTRY", older)
    config = load_config(path)
    assert (config.inference.model, config.inference.server_url) == (V3, V3_URL)
