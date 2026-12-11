"""No speech model is downloaded until the user starts it: the consent, the download job, the engines, app start,
a hotkey press, and the dashboard's Download box. Nothing here downloads: the model loaders are fakes."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from dashboard_js import STATIC

from nexusvox.config import Config, InferenceConfig
from nexusvox.transcribers import auto_parakeet
from nexusvox.transcribers.local_parakeet import LocalParakeetTranscriber
from nexusvox.transcribers.local_whisper import LocalWhisperTranscriber
from nexusvox.transcription.model_download import MISSING_MESSAGE, OFFLINE_MESSAGE, ModelNotDownloaded

PARAKEET = "parakeet-tdt-0.6b"
WHISPER = "whisper-large-v3-turbo"
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")


@pytest.fixture(autouse=True)
def _clean_parakeet():
    LocalParakeetTranscriber._models.clear()
    LocalWhisperTranscriber._model_cache.clear()
    yield
    LocalParakeetTranscriber._models.clear()
    LocalWhisperTranscriber._model_cache.clear()


def _on_disk(monkeypatch, md, present: bool | None) -> None:
    """Whether the models are in the cache, for every check: the consent's and the Parakeet engine's own."""
    state = {"downloaded": present, "size": "~670 MB"}
    monkeypatch.setattr(md, "model_download_state", lambda model_id, cache_dir=None: state)
    monkeypatch.setattr("nexusvox.transcribers.local_parakeet.model_download_state", lambda model_id: state)


class _OnnxAsr:
    """Stands in for the onnx_asr module: records each load instead of downloading."""

    def __init__(self, error: Exception | None = None) -> None:
        self.loads: list[str] = []
        self.error = error

    def load_model(self, name, **kwargs):
        self.loads.append(name)
        if self.error is not None:
            raise self.error
        return object()


def _parakeet() -> LocalParakeetTranscriber:
    return LocalParakeetTranscriber(InferenceConfig(model=PARAKEET, device="cpu"))


def _wait_for(md, model_id: str, timeout: float = 2.0) -> dict:
    deadline = time.monotonic() + timeout
    while md.job(model_id)["state"] == "downloading" and time.monotonic() < deadline:
        time.sleep(0.01)
    return md.job(model_id)


# ── Consent ─────────────────────────────────────────────────────────────────────────────────────


def test_a_missing_model_is_refused_until_the_user_starts_its_download(ask_before_download, monkeypatch):
    md = ask_before_download
    _on_disk(monkeypatch, md, False)

    assert md.missing(PARAKEET)
    with pytest.raises(ModelNotDownloaded, match="not downloaded yet"):
        md.require(PARAKEET)

    assert md.start(PARAKEET, lambda: None)
    assert _wait_for(md, PARAKEET)["state"] == "ready"
    assert not md.missing(PARAKEET)
    md.require(PARAKEET)  # allowed now


def test_a_model_on_disk_or_one_that_cannot_be_checked_needs_no_consent(ask_before_download, monkeypatch):
    md = ask_before_download
    for present in (True, None):
        _on_disk(monkeypatch, md, present)
        assert not md.missing(PARAKEET)
    assert not md.missing(None)  # a server engine has no model of its own


def test_a_download_that_fails_offline_says_so_and_takes_the_permission_back(ask_before_download, monkeypatch):
    md = ask_before_download
    _on_disk(monkeypatch, md, False)

    class LocalEntryNotFoundError(Exception):  # huggingface_hub's, matched by name
        pass

    def offline():
        raise LocalEntryNotFoundError("cannot reach huggingface.co")

    md.start(PARAKEET, offline)
    job = _wait_for(md, PARAKEET)

    assert job == {"state": "error", "error": OFFLINE_MESSAGE, "offline": True, "temporary": True}
    assert md.missing(PARAKEET)  # only the next click (Retry) downloads again


def test_retry_after_a_failure_downloads_again(ask_before_download, monkeypatch):
    md = ask_before_download
    _on_disk(monkeypatch, md, False)
    attempts: list[int] = []

    def flaky():
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("disk full")

    md.start(PARAKEET, flaky)
    job = _wait_for(md, PARAKEET)
    assert (job["state"], job["error"], job["offline"]) == ("error", "The download failed: disk full", False)
    md.start(PARAKEET, flaky)  # Retry
    assert _wait_for(md, PARAKEET)["state"] == "ready"
    assert len(attempts) == 2


def test_a_second_click_while_it_downloads_starts_nothing(ask_before_download):
    import threading

    md = ask_before_download
    release = threading.Event()
    assert md.start(PARAKEET, lambda: release.wait(2))
    assert not md.start(PARAKEET, lambda: pytest.fail("a second download"))
    release.set()
    assert _wait_for(md, PARAKEET)["state"] == "ready"


@pytest.mark.parametrize(
    "exc",
    [ConnectionError("refused"), TimeoutError("slow"), OSError("x"), RuntimeError("wrapped")],
)
def test_offline_is_told_from_the_exception_chain(exc):
    from nexusvox.transcription.model_download import is_offline

    if isinstance(exc, RuntimeError):
        try:
            try:
                raise ConnectionError("no route")
            except ConnectionError as inner:
                raise exc from inner
        except RuntimeError as outer:
            exc = outer
        assert is_offline(exc)
    else:
        assert is_offline(exc) == (type(exc) is not OSError)


def _http_error(status: int) -> Exception:
    class HTTPError(OSError):
        response = type("Response", (), {"status_code": status})()

    return HTTPError(f"{status} Client Error, please log in with a token")


@pytest.mark.parametrize("status", [401, 403, 404, 410, 407, 429, 500, 503])
@pytest.mark.parametrize("wrapped", [True, False])
def test_a_server_that_answers_without_the_file_is_not_offline(ask_before_download, status, wrapped):
    """huggingface_hub wraps a refused repository in the error it also raises without a connection."""
    md = ask_before_download

    class LocalEntryNotFoundError(FileNotFoundError):
        pass

    def load():
        if not wrapped:
            raise _http_error(status)
        raise LocalEntryNotFoundError("please check your connection") from _http_error(status)

    md.start(PARAKEET, load)
    job = _wait_for(md, PARAKEET)
    assert (job["state"], job["offline"]) == ("error", False)
    gone = status in (401, 403, 404, 410)
    assert job["temporary"] is not gone
    assert job["error"] == "The download failed: Hugging Face " + (
        f"does not have the model's files available (error {status})."
        if gone
        else f"cannot deliver the model's files right now (error {status}). Try again later."
    )


def test_a_proxys_own_page_is_no_reason_to_call_the_files_gone(ask_before_download):
    md = ask_before_download

    class FileMetadataError(OSError):  # huggingface_hub's, matched by name
        pass

    md.start(PARAKEET, lambda: (_ for _ in ()).throw(FileMetadataError("no ETag")))
    job = _wait_for(md, PARAKEET)
    assert (job["offline"], job["temporary"]) == (False, True)


def test_the_real_huggingface_errors_are_told_apart():
    import httpx
    from huggingface_hub.errors import LocalEntryNotFoundError, RepositoryNotFoundError

    from nexusvox.transcription.model_download import is_offline

    request = httpx.Request("GET", "https://huggingface.co/x/y")
    gone = RepositoryNotFoundError("gone", response=httpx.Response(404, request=request))
    assert not is_offline(gone)
    for cause, offline in ((gone, False), (httpx.ConnectError("no route"), True)):
        error = LocalEntryNotFoundError("not cached")
        error.__cause__ = cause
        assert is_offline(error) is offline


def test_progress_counts_the_bytes_in_the_cache(monkeypatch, tmp_path):
    from nexusvox.transcription import model_download as md

    blobs = tmp_path / "models--istupakov--parakeet-tdt-0.6b-v3-onnx" / "blobs"
    blobs.mkdir(parents=True)
    (blobs / "a.incomplete").write_bytes(b"\0" * 1000)
    monkeypatch.setattr(md, "hf_hub_cache", lambda: tmp_path)
    monkeypatch.setitem(md.MODEL_REGISTRY[PARAKEET], "download_bytes", 4000)

    assert md.downloaded_bytes(PARAKEET) == 1000
    assert md.progress(PARAKEET) == 25
    (blobs / "b").write_bytes(b"\0" * 5000)
    assert md.progress(PARAKEET) == 99  # never 100 before the load is done
    assert md.progress("custom-server") is None


def _repo(monkeypatch, md, tmp_path, expected: int = 4000):
    repo = tmp_path / "models--istupakov--parakeet-tdt-0.6b-v3-onnx"
    (repo / "blobs").mkdir(parents=True)
    monkeypatch.setattr(md, "hf_hub_cache", lambda: tmp_path)
    monkeypatch.setitem(md.MODEL_REGISTRY[PARAKEET], "download_bytes", expected)
    return repo


def test_progress_sees_a_file_that_is_still_being_written(monkeypatch, tmp_path):
    """On Windows the directory listing still says 0 bytes for it, which froze the bar at 0%."""
    from nexusvox.transcription import model_download as md

    repo = _repo(monkeypatch, md, tmp_path)
    with open(repo / "blobs" / "a.incomplete", "wb") as handle:
        handle.write(b"\0" * 1000)
        handle.flush()
        assert md.downloaded_bytes(PARAKEET) == 1000
        handle.write(b"\0" * 1000)
        handle.flush()
        assert md.progress(PARAKEET) == 50


def test_progress_keeps_a_finished_file_that_moved_to_the_snapshot(monkeypatch, tmp_path):
    from nexusvox.transcription import model_download as md

    repo = _repo(monkeypatch, md, tmp_path)
    (repo / "snapshots" / "abc").mkdir(parents=True)
    (repo / "snapshots" / "abc" / "encoder-model.int8.onnx").write_bytes(b"\0" * 3000)
    (repo / "blobs" / "b.incomplete").write_bytes(b"\0" * 200)

    assert md.progress(PARAKEET) == 80


def test_a_file_in_blobs_and_snapshots_is_counted_once(monkeypatch, tmp_path):
    from nexusvox.transcription import model_download as md

    repo = _repo(monkeypatch, md, tmp_path)
    snapshot = repo / "snapshots" / "abc"
    snapshot.mkdir(parents=True)
    (repo / "blobs" / "etag").write_bytes(b"\0" * 3000)
    (snapshot / "encoder-model.int8.onnx").write_bytes(b"\0" * 3000)  # copied
    (repo / "blobs" / "b.incomplete").write_bytes(b"\0" * 200)
    os.link(repo / "blobs" / "b.incomplete", snapshot / "vocab.txt")  # same file seen twice: moved between the walks

    assert md.downloaded_bytes(PARAKEET) == 3200


def test_progress_is_unknown_instead_of_stuck_at_zero(monkeypatch, tmp_path):
    from nexusvox.transcription import model_download as md

    repo = _repo(monkeypatch, md, tmp_path, expected=1_000_000)
    assert md.progress(PARAKEET) is None  # nothing on disk yet
    (repo / "blobs" / "config").write_bytes(b"\0" * 100)
    assert md.progress(PARAKEET) is None  # under one percent


def test_progress_ignores_the_partial_file_of_an_earlier_download(monkeypatch, tmp_path, ask_before_download):
    md = ask_before_download
    repo = _repo(monkeypatch, md, tmp_path)
    stale = repo / "blobs" / "a.old.incomplete"
    stale.write_bytes(b"\0" * 3000)
    os.utime(stale, (time.time() - 3600, time.time() - 3600))
    release = threading.Event()
    md.start(PARAKEET, release.wait)
    try:
        (repo / "blobs" / "a.new.incomplete").write_bytes(b"\0" * 1000)
        assert md.downloaded_bytes(PARAKEET) == 1000
        with open(stale, "ab") as handle:  # a Retry that resumes the file: all of it counts again
            handle.write(b"\0" * 100)
            handle.flush()
            os.utime(stale, (time.time() - 3600, time.time() - 3600))  # whatever its time says
            assert md.downloaded_bytes(PARAKEET) == 4100
    finally:
        release.set()
        _wait_for(md, PARAKEET)


def test_the_running_download_reports_percent_and_megabytes(
    db, session_factory, ask_before_download, monkeypatch, patch_api, tmp_path
):
    md = ask_before_download
    repo = _repo(monkeypatch, md, tmp_path, expected=10_000_000)
    _on_disk(monkeypatch, md, False)
    patch_api("cuda_available", lambda: False)
    release = threading.Event()
    engine = _Engine()
    engine.download_model = release.wait
    api = _api(db, session_factory, engine, model=PARAKEET, device="cpu")
    api.start_model_download()
    try:
        got = api.get_model_download()
        assert (got["state"], got["progress"], got["downloaded_mb"]) == ("downloading", None, 0)
        (repo / "blobs" / "a.incomplete").write_bytes(b"\0" * 3_000_000)
        got = api.get_model_download()
        assert (got["progress"], got["downloaded_mb"]) == (30, 3)
    finally:
        release.set()
        _wait_for(md, PARAKEET)


def test_the_server_probe_is_reused_between_polls(db, session_factory, monkeypatch, patch_api):
    patch_api("cuda_available", lambda: True)
    monkeypatch.setattr("nexusvox.dashboard.api_models.is_frozen", lambda: True)
    probes: list[str] = []
    monkeypatch.setattr("nexusvox.dashboard.api_models.probe_server", lambda url, **kw: bool(probes.append(url)))
    monkeypatch.setattr("nexusvox.transcription.model_download.is_downloaded", lambda model_id: False)
    api = _api(db, session_factory, _Engine(), model=PARAKEET, device="cuda")

    api.get_model_download()
    api.get_model_download()
    assert len(probes) == 1
    api._config.inference.server_url = "http://127.0.0.1:9999/v1/audio/transcriptions"
    api.get_model_download()  # another server is asked at once
    assert len(probes) == 2


# ── Installed app: no Docker text it cannot act on ──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("frozen", "answers", "local", "expected"),
    [
        (True, False, PARAKEET, ("local", False)),  # a fresh install on an NVIDIA PC
        (True, True, PARAKEET, ("docker", True)),  # a GPU server is answering
        (False, False, PARAKEET, ("docker", True)),  # a source checkout starts the container itself
        (True, False, None, ("no_server", False)),  # nothing to run on this PC
        (True, True, None, ("docker", False)),
        (False, False, None, ("docker", False)),
    ],
)
def test_where_the_model_runs_on_a_gpu_pc(
    db, session_factory, monkeypatch, patch_api, frozen, answers, local, expected
):
    patch_api("cuda_available", lambda: True)
    monkeypatch.setattr("nexusvox.dashboard.api_models.is_frozen", lambda: frozen)
    monkeypatch.setattr("nexusvox.dashboard.api_models.probe_server", lambda url, **kw: answers)
    monkeypatch.setattr("nexusvox.transcription.model_download.is_downloaded", lambda model_id: False)

    api = _api(db, session_factory, _Engine(local_model=local), model=PARAKEET, device="cuda")
    got = api.get_model_download()

    assert (got["runs"], got["backup"]) == expected


# ── Engines ─────────────────────────────────────────────────────────────────────────────────────


def test_parakeet_does_not_download_without_consent(ask_before_download, monkeypatch):
    _on_disk(monkeypatch, ask_before_download, False)
    onnx = _OnnxAsr()
    monkeypatch.setitem(__import__("sys").modules, "onnx_asr", onnx)

    with pytest.raises(ModelNotDownloaded):
        LocalParakeetTranscriber._get_model(PARAKEET)
    assert onnx.loads == []
    assert _parakeet().load_status()["state"] == "idle"  # no download shown that never runs


@pytest.mark.asyncio
async def test_a_parakeet_connect_without_the_model_fails_before_recording(ask_before_download, monkeypatch):
    _on_disk(monkeypatch, ask_before_download, False)
    onnx = _OnnxAsr()
    monkeypatch.setitem(__import__("sys").modules, "onnx_asr", onnx)
    t = _parakeet()

    with pytest.raises(ModelNotDownloaded):
        await t.connect()
    await asyncio.sleep(0.05)
    assert not t.connected
    assert onnx.loads == []  # no background load either


def test_parakeet_downloads_after_the_click(ask_before_download, monkeypatch):
    md = ask_before_download
    _on_disk(monkeypatch, md, False)
    onnx = _OnnxAsr()
    monkeypatch.setitem(__import__("sys").modules, "onnx_asr", onnx)
    fetched: list[str] = []
    monkeypatch.setattr("nexusvox.system.hub_files.download_latest", lambda repo, *args: fetched.append(repo))
    t = _parakeet()

    md.start(t.local_model, t.download_model)

    assert _wait_for(md, PARAKEET)["state"] == "ready"
    assert fetched == ["istupakov/parakeet-tdt-0.6b-v3-onnx"]
    assert onnx.loads == ["nemo-parakeet-tdt-0.6b-v3"]
    assert _parakeet().load_status()["state"] == "ready"


@pytest.mark.asyncio
async def test_a_parakeet_model_on_disk_loads_as_before(ask_before_download, monkeypatch):
    _on_disk(monkeypatch, ask_before_download, True)
    onnx = _OnnxAsr()
    monkeypatch.setitem(__import__("sys").modules, "onnx_asr", onnx)

    await _parakeet().connect()
    await asyncio.sleep(0.1)
    assert onnx.loads == ["nemo-parakeet-tdt-0.6b-v3"]


@pytest.mark.asyncio
async def test_whisper_does_not_download_without_consent(ask_before_download, monkeypatch):
    _on_disk(monkeypatch, ask_before_download, False)
    loads: list[tuple] = []
    monkeypatch.setattr(LocalWhisperTranscriber, "_get_model", classmethod(lambda cls, *a: loads.append(a)))
    t = LocalWhisperTranscriber(InferenceConfig(model=WHISPER), device="cpu", compute_type="int8")

    with pytest.raises(ModelNotDownloaded):
        await t.connect()
    await asyncio.sleep(0.05)
    assert loads == [] and not t.connected
    assert t.local_model == WHISPER


def test_whispers_download_fetches_its_files_with_their_progress_then_loads_them(monkeypatch, tmp_path):
    """faster-whisper's own download left the page at "3 MB so far": the files now come through `hub_files`, which
    counts them, and faster-whisper loads them from the cache."""
    import nexusvox.system.hub_files as hub_files
    from nexusvox.transcription import model_download as md

    seen: list = []

    def download_latest(repo, names, cache, transfer):
        transfer.begin()
        transfer.expect(1_620_000_000, 0)
        transfer.enter("downloading")
        transfer.add(810_000_000)
        seen.append((repo, tuple(names), cache, md.figures(WHISPER)))
        return cache

    monkeypatch.setattr(hub_files, "download_latest", download_latest)
    monkeypatch.setattr(md, "hf_hub_cache", lambda: tmp_path)
    loads: list[tuple] = []
    monkeypatch.setattr(LocalWhisperTranscriber, "_get_model", classmethod(lambda cls, *a: loads.append(a)))
    t = LocalWhisperTranscriber(InferenceConfig(model=WHISPER), device="cpu", compute_type="int8")

    assert md.start(WHISPER, t.download_model)
    deadline = time.monotonic() + 2
    while md.job(WHISPER)["state"] == "downloading" and time.monotonic() < deadline:
        time.sleep(0.01)

    assert md.job(WHISPER)["state"] == "ready"
    repo, names, cache, figures = seen[0]
    assert repo == "deepdml/faster-whisper-large-v3-turbo-ct2" and cache == tmp_path
    # Everything faster-whisper's loader asks for (its `download_model` patterns), so it fetches nothing itself.
    assert set(names) == {"config.json", "preprocessor_config.json", "model.bin", "tokenizer.json", "vocabulary.json"}
    assert (figures["progress"], figures["downloaded_mb"], figures["total_mb"]) == (50, 810, 1620)
    assert loads == [("deepdml/faster-whisper-large-v3-turbo-ct2", "cpu", "int8")]  # loaded after the files arrived
    assert md.figures(WHISPER)["phase"] == "loading"


def test_whisper_fetches_nothing_outside_a_download_the_user_started(monkeypatch):
    import nexusvox.system.hub_files as hub_files
    from nexusvox.transcription import model_download as md

    monkeypatch.setattr(hub_files, "download_latest", lambda *a: pytest.fail("downloaded unasked"))
    assert md.fetch_files(WHISPER) is False


def test_the_auto_engine_does_not_preload_a_missing_cpu_copy(ask_before_download, monkeypatch, caplog):
    _on_disk(monkeypatch, ask_before_download, False)
    onnx = _OnnxAsr()
    monkeypatch.setitem(__import__("sys").modules, "onnx_asr", onnx)
    t = auto_parakeet.AutoParakeetTranscriber(InferenceConfig(model=PARAKEET, device="auto"))

    with caplog.at_level("INFO"):
        t._preload_cpu()
        t._preload_thread.join(2)
        time.sleep(0.05)
    assert onnx.loads == []
    assert "not downloaded" in caplog.text
    assert "Preloading the CPU Parakeet model failed" not in caplog.text
    assert t.local_model == PARAKEET


def test_server_engines_have_nothing_to_download():
    from nexusvox.transcription.transcriber import OpenAIHttpTranscriber

    t = OpenAIHttpTranscriber(InferenceConfig(model=PARAKEET))
    assert t.local_model is None
    with pytest.raises(NotImplementedError):
        t.download_model()


# ── App: start and hotkey ───────────────────────────────────────────────────────────────────────


def _app_cls():
    try:
        from nexusvox.app.core import NexusVoxApp
    except Exception:  # Windows-only imports (pynput hook, tray, SendInput) on other platforms
        pytest.skip("nexusvox.app.core needs the Windows runtime")
    return NexusVoxApp


def test_app_start_warm_up_downloads_nothing(ask_before_download, monkeypatch, caplog):
    _on_disk(monkeypatch, ask_before_download, False)
    onnx = _OnnxAsr()
    monkeypatch.setitem(__import__("sys").modules, "onnx_asr", onnx)
    app = _app_cls().__new__(_app_cls())
    app._transcriber = _parakeet()

    with caplog.at_level("INFO"):
        asyncio.run(app._preload_transcriber())
    time.sleep(0.05)

    assert onnx.loads == []
    assert "waits for the user to download it" in caplog.text
    assert "Preloading transcriber failed" not in caplog.text


def test_the_status_says_the_model_waits_for_its_download(ask_before_download, monkeypatch):
    md = ask_before_download
    _on_disk(monkeypatch, md, False)
    app = _app_cls().__new__(_app_cls())
    app._switch_status, app._switch_error, app._switch_note = "idle", None, None
    app._transcriber = _parakeet()

    assert app.get_switch_status() == {"status": "missing", "error": None}
    _on_disk(monkeypatch, md, True)
    assert app.get_switch_status() == {"status": "idle", "error": None}


def _press_app(monkeypatch, *, setup_done: bool):
    app_cls = _app_cls()  # skips first: the app's parts need the Windows runtime
    from app_parts import patch_app

    patch_app(monkeypatch, "running_dashboard_api", lambda: None)
    patch_app(monkeypatch, "_play", lambda beep: None)
    app = app_cls.__new__(app_cls)
    app._transcriber = MagicMock(connect=AsyncMock(side_effect=ModelNotDownloaded(PARAKEET)), disconnect=AsyncMock())
    app._hotkey = MagicMock(command=False, mark=None, active=False, mode="hold")
    app._record_start_event = asyncio.Event()
    app._stop_info = None
    app._config = MagicMock(hotkey=MagicMock(max_recording_s=600), setup_done=setup_done)
    app._press_time = 100.0
    app._audio = MagicMock()
    app._mic_guard = None
    app._tray = MagicMock()
    app._overlay = None
    app._offline_stop = AsyncMock()
    app._model_hint_at = None
    app._loop = MagicMock()
    return app


@pytest.mark.parametrize(("setup_done", "tab"), [(True, "models"), (False, "")])
def test_a_press_without_the_model_hints_at_the_download_and_records_nothing(monkeypatch, caplog, setup_done, tab):
    app = _press_app(monkeypatch, setup_done=setup_done)

    async def press():
        app._record_stop_event = asyncio.Event()
        await app._transcription_cycle()

    with caplog.at_level("WARNING"):
        asyncio.run(press())

    app._audio.start.assert_not_called()  # nothing recorded, nothing downloaded
    app._offline_stop.assert_awaited_once_with(100.0)  # the error cue; paste-last and a polish tap still work
    app._loop.run_in_executor.assert_called_once_with(None, app._open_dashboard_logged, tab)
    assert MISSING_MESSAGE in caplog.text
    # The press says it in the card's own words, with the model's name.
    app._tray.notify.assert_called_once_with(
        "Parakeet v3 is not downloaded yet. Download it under Settings > Models, then dictation works."
    )


def test_repeated_presses_open_the_dashboard_once_a_minute(monkeypatch):
    app = _press_app(monkeypatch, setup_done=True)

    for _ in range(3):
        app._hint_model_download(WHISPER)
    assert app._loop.run_in_executor.call_count == app._tray.notify.call_count == 1
    assert app._tray.notify.call_args.args[0].startswith("Whisper Large V3 Turbo is not downloaded yet.")
    app._model_hint_at -= 61
    app._hint_model_download()
    assert app._loop.run_in_executor.call_count == app._tray.notify.call_count == 2
    assert app._tray.notify.call_args.args[0].startswith("The speech model is not downloaded yet.")


# ── Dashboard ───────────────────────────────────────────────────────────────────────────────────


def _api(db, session_factory, transcriber=None, **inference):
    from nexusvox.dashboard.api import DashboardAPI

    config = Config()
    for key, value in inference.items():
        setattr(config.inference, key, value)
    return DashboardAPI(
        session_factory, config, db=db, get_transcriber=(lambda: transcriber) if transcriber is not None else None
    )


class _Engine:
    """The running engine as the dashboard sees it: its local model and a load that records instead of downloading."""

    needs_docker = False

    def __init__(self, local_model: str | None = PARAKEET, error: Exception | None = None) -> None:
        self.local_model = local_model
        self.loads = 0
        self.error = error

    def download_model(self) -> None:
        self.loads += 1
        if self.error is not None:
            raise self.error


def test_the_box_shows_hardware_model_and_size_before_anything_downloads(
    db, session_factory, ask_before_download, monkeypatch, patch_api
):
    _on_disk(monkeypatch, ask_before_download, False)
    patch_api("cuda_available", lambda: False)
    engine = _Engine()

    got = _api(db, session_factory, engine, model=PARAKEET, device="cpu").get_model_download()

    assert got == {
        "hardware": "cpu",
        "docker_possible": False,
        "model": PARAKEET,
        "name": "Parakeet v3",
        "size": "~670 MB",
        "runs": "local",
        "backup": False,
        "state": "missing",
        "progress": None,
        "error": None,
        "offline": False,
        "way_out": None,
    }
    assert engine.loads == 0


def test_download_starts_on_the_click_and_ends_ready(db, session_factory, ask_before_download, monkeypatch, patch_api):
    md = ask_before_download
    _on_disk(monkeypatch, md, False)
    patch_api("cuda_available", lambda: False)
    engine = _Engine()
    api = _api(db, session_factory, engine, model=PARAKEET, device="cpu")

    assert api.start_model_download()["state"] in ("downloading", "ready")
    _wait_for(md, PARAKEET)
    assert engine.loads == 1
    assert api.get_model_download()["state"] == "ready"


def test_a_failed_download_offers_retry(db, session_factory, ask_before_download, monkeypatch, patch_api):
    md = ask_before_download
    _on_disk(monkeypatch, md, False)
    patch_api("cuda_available", lambda: False)
    engine = _Engine(error=ConnectionError("no network"))
    api = _api(db, session_factory, engine, model=PARAKEET, device="cpu")

    api.start_model_download()
    _wait_for(md, PARAKEET)
    got = api.get_model_download()
    assert (got["state"], got["offline"], got["error"]) == ("error", True, OFFLINE_MESSAGE)

    engine.error = None
    api.start_model_download()  # Retry
    _wait_for(md, PARAKEET)
    assert engine.loads == 2 and api.get_model_download()["state"] == "ready"


def test_a_model_on_disk_shows_ready_and_the_click_downloads_nothing(
    db, session_factory, ask_before_download, monkeypatch, patch_api
):
    _on_disk(monkeypatch, ask_before_download, True)
    patch_api("cuda_available", lambda: False)
    engine = _Engine()
    api = _api(db, session_factory, engine, model=PARAKEET, device="cpu")

    assert api.get_model_download()["state"] == "ready"
    api.start_model_download()
    assert engine.loads == 0


def test_docker_and_custom_server_have_nothing_to_download(db, session_factory, monkeypatch, patch_api):
    patch_api("cuda_available", lambda: True)

    docker = _api(db, session_factory, _Engine(local_model=None), model=WHISPER, device="cuda").get_model_download()
    assert (docker["hardware"], docker["runs"], docker["state"]) == ("gpu", "docker", "none")

    custom_api = _api(db, session_factory, _Engine(local_model=None), model="custom-server")
    custom_api._config.inference.custom.url = "http://127.0.0.1:9000/v1/audio/transcriptions"
    assert custom_api.get_model_download()["runs"] == "custom"
    refused = custom_api.start_model_download()
    assert refused["refused"] and refused["state"] == "none"


def test_the_auto_engine_offers_its_cpu_copy_as_a_backup(
    db, session_factory, ask_before_download, monkeypatch, patch_api
):
    _on_disk(monkeypatch, ask_before_download, False)
    patch_api("cuda_available", lambda: True)

    got = _api(db, session_factory, _Engine(), model=PARAKEET, device="cuda").get_model_download()
    assert (got["runs"], got["backup"], got["state"]) == ("docker", True, "missing")


def test_the_routes(flask_client, monkeypatch):
    state = flask_client.get("/api/models/download")
    assert state.status_code == 200 and "state" in state.get_json()
    refused = flask_client.post("/api/models/download", json={})  # no running app: no engine to download for
    assert refused.status_code == 400 and refused.get_json()["refused"]


# ── Page ────────────────────────────────────────────────────────────────────────────────────────

MODELS_JS = (STATIC / "dashboard-settings-models.js").read_text(encoding="utf-8")
HTML = (STATIC / "index.html").read_text(encoding="utf-8")


def test_settings_models_has_no_box_of_its_own_its_cards_say_the_same():
    card = HTML[HTML.index('id="settings-card-models"') : HTML.index('id="llm-model-title"')]
    assert 'id="model-download"' not in card and 'id="model-cards"' in card
    assert 'mountModelDownload(document.getElementById("model-download")' not in MODELS_JS
    setup = (STATIC / "dashboard-setup.js").read_text(encoding="utf-8")
    assert 'mountModelDownload(document.getElementById("setup-model-download")' in setup  # the setup keeps its box


def _run_box_js(body: str):
    import json

    helpers = "".join(
        re.search(rf"^function {name}\(.*?^}}\n", MODELS_JS, re.S | re.M).group(0)
        for name in (
            "describeSpeed",
            "describeModelFigures",
            "describeModelStall",
            "describeModelProgress",
            "describeModelRuntime",
            "describeModelDownload",
        )
    )
    out = subprocess.run(
        ["node", "-e", f"{helpers}\n{body}"], capture_output=True, text=True, encoding="utf-8", check=True, timeout=30
    )
    return json.loads(out.stdout)


@needs_node
def test_the_box_names_the_size_and_says_nothing_downloads_before_the_click():
    d = '{ name: "Parakeet v3", size: "~670 MB", runs: "local", backup: false, state: "missing" }'
    got = _run_box_js(
        f"const d = {d}; console.log(JSON.stringify([describeModelRuntime(d), describeModelDownload(d)]))"
    )
    assert "~670 MB" in got[0] and "Nothing is downloaded until you click Download" in got[0]
    assert got[1]["state"] == "warn"


@needs_node
def test_the_box_shows_progress_ready_and_the_offline_error():
    got = _run_box_js(
        'const base = { name: "Parakeet", size: "~670 MB", runs: "local", backup: false };'
        "console.log(JSON.stringify(["
        ' describeModelDownload({ ...base, state: "downloading", progress: 42 }),'
        ' describeModelDownload({ ...base, state: "ready" }),'
        ' describeModelDownload({ ...base, state: "error", error: "offline, click Retry" }),'
        ' describeModelDownload({ ...base, state: "none" })]))'
    )
    assert got[0] == {"state": "", "text": "Downloading Parakeet... 42%"}
    assert got[1]["state"] == "ok"
    assert got[2] == {"state": "down", "text": "✕ offline, click Retry"}
    assert got[3] is None


@needs_node
def test_the_box_shows_megabytes_and_never_zero_percent():
    got = _run_box_js(
        'const base = { name: "Parakeet", size: "~670 MB", runs: "local", backup: false, state: "downloading" };'
        "console.log(JSON.stringify(["
        " describeModelDownload({ ...base, progress: null, downloaded_mb: 0 }),"
        " describeModelDownload({ ...base, progress: null, downloaded_mb: 4 }),"
        " describeModelDownload({ ...base, progress: 42, downloaded_mb: 281 })].map((l) => l.text)))"
    )
    assert got == [
        "Downloading Parakeet...",
        "Downloading Parakeet... 4 MB so far",
        "Downloading Parakeet... 42% · 281 MB",
    ]
    assert "if (!progress) bar.removeAttribute" in MODELS_JS
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert ".model-download-progress:indeterminate" in css and "@keyframes progress-slide" in css


@needs_node
@pytest.mark.parametrize("runs", ["local", "no_server"])
def test_the_installed_app_texts_mention_no_docker(runs):
    """The API answers `local` or `no_server` without backup in the installed app with no server."""
    d = f'{{ name: "Parakeet", size: "~670 MB", runs: "{runs}", backup: false, state: "missing" }}'
    got = _run_box_js(
        f"const d = {d}; console.log(JSON.stringify([describeModelRuntime(d), describeModelDownload(d).text]))"
    )
    assert not any(word in text for text in got for word in ("Docker", "container"))
    assert ("processor" in got[0]) and (("one-time download" in got[0]) == (runs == "local"))
    if runs == "no_server":  # the control it names is where it says
        assert "Compute Device to CPU under Settings > Advanced, then restart" in got[0]
        assert 'id="device-select"' in HTML[HTML.index('id="settings-advanced"') :]


@needs_node
def test_a_source_checkout_keeps_the_docker_texts():
    got = _run_box_js(
        'const d = { name: "Parakeet", size: "~670 MB", runs: "docker", backup: true, state: "missing", '
        "docker_possible: true };"
        "console.log(JSON.stringify([describeModelRuntime(d), describeModelDownload(d).text]))"
    )
    assert "runs in its Docker container on the GPU" in got[0]
    assert "dictation needs the Docker container" in got[1]


@needs_node
def test_the_installed_app_with_a_gpu_server_names_no_docker_either():
    got = _run_box_js(
        'const d = { name: "Parakeet", size: "~670 MB", runs: "docker", backup: true, state: "missing", '
        "docker_possible: false };"
        "console.log(JSON.stringify([describeModelRuntime(d), describeModelDownload(d).text]))"
    )
    assert "GPU server" in got[0] and "GPU server" in got[1]
    assert not any(word in text for text in got for word in ("Docker", "container"))


@needs_node
def test_home_says_the_model_waits_for_its_download():
    source = (STATIC / "dashboard-home.js").read_text(encoding="utf-8")
    helpers = re.search(r"^const HOME_BUSY_PHASES = .*?;$", source, re.M).group(0)
    helpers += re.search(r"^function describeHomeStatus\(.*?^}\n", source, re.S | re.M).group(0)
    body = 'console.log(JSON.stringify(describeHomeStatus({ name: "Parakeet" }, "cpu", { status: "missing" })))'
    out = subprocess.run(
        ["node", "-e", f"{helpers}\n{body}"], capture_output=True, text=True, encoding="utf-8", check=True, timeout=30
    )
    got = __import__("json").loads(out.stdout)
    assert got["state"] == "warn" and "not downloaded yet" in got["text"]


def test_readme_no_longer_promises_a_download_on_first_use():
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    assert "It downloads on first use" not in readme


# ── Review follow-ups ───────────────────────────────────────────────────────────────────────────


def test_a_download_that_broke_off_after_the_probe_file_is_still_missing(
    db, session_factory, ask_before_download, monkeypatch, patch_api
):
    md = ask_before_download
    patch_api("cuda_available", lambda: False)
    _on_disk(monkeypatch, md, True)  # the encoder (the probe) arrived, the rest did not
    onnx = _OnnxAsr()
    monkeypatch.setitem(__import__("sys").modules, "onnx_asr", onnx)
    md.start(PARAKEET, lambda: (_ for _ in ()).throw(ConnectionError("dropped")))
    _wait_for(md, PARAKEET)

    got = _api(db, session_factory, _Engine(), model=PARAKEET, device="cpu").get_model_download()
    assert (got["state"], got["error"]) == ("error", OFFLINE_MESSAGE)  # Retry, not a green "on this PC"
    assert md.missing(PARAKEET)
    with pytest.raises(ModelNotDownloaded):
        asyncio.run(_parakeet().connect())  # a press does not fetch the rest unasked
    with pytest.raises(ModelNotDownloaded):
        LocalParakeetTranscriber._get_model(PARAKEET)
    assert onnx.loads == []


def test_the_hub_cache_is_decided_in_paths(monkeypatch, tmp_path):
    from nexusvox.system import paths

    monkeypatch.setattr(paths, "models_dir", lambda: tmp_path / "models")
    assert paths.hf_hub_cache() == tmp_path / "models"  # the installed app: its models folder
    monkeypatch.setattr(paths, "models_dir", lambda: None)
    hub = pytest.importorskip("huggingface_hub.constants")
    assert paths.hf_hub_cache() == Path(hub.HF_HUB_CACHE)  # from source: huggingface_hub's own folder
    source = (Path(__file__).resolve().parents[1] / "src/nexusvox/transcription/model_download.py").read_text("utf-8")
    assert "HF_HUB_CACHE" not in source and "HF_HOME" not in source


def test_the_box_runs_one_poll_chain_and_keeps_polling_through_a_failed_poll():
    body = MODELS_JS[MODELS_JS.index("async function refresh()") : MODELS_JS.index('button.addEventListener("click"')]
    assert "const mine = ++run;" in body
    assert body.count("if (mine !== run) return;") == 2  # after the await, on success and on failure
    assert 'if (lastState === "downloading")' in body and "timer = setTimeout(refresh" in body


def test_home_asks_again_while_the_model_waits_for_its_download():
    home = (STATIC / "dashboard-home.js").read_text(encoding="utf-8")
    assert 'const HOME_REPOLL_PHASES = [...HOME_BUSY_PHASES, "missing"];' in home
    assert "HOME_REPOLL_PHASES.includes(status.status)" in home
