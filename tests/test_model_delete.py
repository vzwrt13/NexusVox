"""Settings > Models: delete a downloaded speech model. Every deletion happens in a temp folder standing in for the
Hugging Face cache; nothing here touches the real cache or downloads anything."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from dashboard_js import STATIC

from nexusvox.config import MODEL_REGISTRY, Config, InferenceConfig
from nexusvox.transcribers.local_parakeet import LocalParakeetTranscriber
from nexusvox.transcribers.local_whisper import LocalWhisperTranscriber
from nexusvox.transcription import model_download as md
from nexusvox.transcription.model_download import DeleteRefused, ModelFilesLocked, ModelNotDownloaded

V3 = "parakeet-tdt-0.6b"
ULTRA = "parakeet-tdt-0.6b-ultra"
WHISPER = "whisper-large-v3-turbo"
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")


@pytest.fixture(autouse=True)
def _clean_engine():
    LocalParakeetTranscriber._models.clear()
    LocalWhisperTranscriber._model_cache.clear()
    yield
    LocalParakeetTranscriber._models.clear()
    LocalWhisperTranscriber._model_cache.clear()
    LocalWhisperTranscriber._loading.clear()


@pytest.fixture
def cache(tmp_path, monkeypatch) -> Path:
    """A temp folder as the Hugging Face cache, for every place that looks for it."""
    folder = tmp_path / "hub"
    folder.mkdir()
    monkeypatch.setattr(md, "hf_hub_cache", lambda: folder)
    monkeypatch.setattr(md, "models_dir", lambda: folder)
    monkeypatch.setattr("nexusvox.system.pinned_files.hf_hub_cache", lambda: folder)
    monkeypatch.setattr("nexusvox.dashboard.api_models.models_dir", lambda: folder)
    monkeypatch.setattr("nexusvox.transcribers.local_parakeet.model_download_state", _real_state(folder))
    return folder


def _real_state(folder: Path):
    from nexusvox.config import model_download_state

    return lambda model_id: model_download_state(model_id, folder)


def _repo(cache: Path, model_id: str) -> Path:
    info = MODEL_REGISTRY[model_id]
    return cache / ("models--" + str(info.get("download_repo") or info["hf_name"]).replace("/", "--"))


def make_whisper(cache: Path) -> Path:
    """A finished copy of Whisper the way `hub_files` leaves it: refs and the files in their snapshot."""
    repo = _repo(cache, WHISPER)
    (repo / "refs").mkdir(parents=True)
    (repo / "refs" / "main").write_text("wrev", encoding="utf-8")
    (repo / "snapshots" / "wrev").mkdir(parents=True)
    for name, size in (("model.bin", 9000), ("config.json", 20), ("tokenizer.json", 300), ("vocabulary.json", 200)):
        (repo / "snapshots" / "wrev" / name).write_bytes(b"w" * size)
    return repo


def _whisper(**kw) -> LocalWhisperTranscriber:
    return LocalWhisperTranscriber(InferenceConfig(model=WHISPER), device="cpu", compute_type="int8", **kw)


def make_v3(cache: Path) -> Path:
    """A finished copy of v3 the way the cache keeps it: refs, a snapshot and its blobs (hard links, like a copy)."""
    repo = _repo(cache, V3)
    (repo / "refs").mkdir(parents=True)
    (repo / "refs" / "main").write_text("rev1", encoding="utf-8")
    (repo / "snapshots" / "rev1").mkdir(parents=True)
    (repo / "blobs").mkdir()
    for name, size in (("encoder-model.int8.onnx", 4000), ("decoder_joint-model.int8.onnx", 1000), ("vocab.txt", 10)):
        blob = repo / "blobs" / hashlib.sha256(name.encode()).hexdigest()
        blob.write_bytes(b"x" * size)
        os.link(blob, repo / "snapshots" / "rev1" / name)
    return repo


def make_ultra(cache: Path) -> Path:
    """A finished, checked copy of the pinned Ultra."""
    info = MODEL_REGISTRY[ULTRA]
    repo = _repo(cache, ULTRA)
    snapshot = repo / "snapshots" / str(info["download_revision"])
    snapshot.mkdir(parents=True)
    record = {}
    for name, digest in dict(info["download_files"]).items():  # type: ignore[arg-type]
        (snapshot / name).write_bytes(b"u" * 2000)
        stat = (snapshot / name).stat()
        record[name] = {"sha256": digest, "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
    (repo / f"nexusvox-checked-{info['download_revision']}.json").write_text(json.dumps(record), encoding="utf-8")
    return repo


def _api(db, session_factory, engine=None, **inference):
    from nexusvox.dashboard.api import DashboardAPI

    config = Config()
    for key, value in inference.items():
        setattr(config.inference, key, value)
    return DashboardAPI(
        session_factory, config, db=db, get_transcriber=(lambda: engine) if engine is not None else None
    )


class _Engine:
    """The running engine; `on_server` is an engine that sends its takes to the GPU container right now."""

    def __init__(self, local_model: str = V3, *, on_server: bool = False) -> None:
        self.local_model = local_model
        self.needs_docker = on_server


@pytest.fixture
def cpu_pc(monkeypatch, patch_api):
    patch_api("cuda_available", lambda: False)
    monkeypatch.setattr("nexusvox.dashboard.api_models.fallback_available", lambda config, probe=None: True)


@pytest.fixture
def gpu_pc(monkeypatch, patch_api):
    patch_api("cuda_available", lambda: True)
    monkeypatch.setattr("nexusvox.dashboard.api_models.resolve_device", lambda d: "cpu" if d == "cpu" else "cuda")
    monkeypatch.setattr("nexusvox.dashboard.api_models.fallback_available", lambda config, probe=None: True)


def _rows(api) -> dict[str, dict]:
    return {row["id"]: row for row in api.get_model_downloads()}


# ── The files ───────────────────────────────────────────────────────────────────────────────────


def test_only_the_models_own_repository_folder_goes(cache):
    ultra, v3 = make_ultra(cache), make_v3(cache)
    other = cache / "models--someone--else"
    other.mkdir()
    (other / "weights.bin").write_bytes(b"keep")
    (cache / "stray.txt").write_text("keep", encoding="utf-8")

    before = md.size_on_disk(ULTRA)
    freed = md.delete_files(ULTRA)

    assert not ultra.exists() and v3.exists()
    assert (other / "weights.bin").read_bytes() == b"keep" and (cache / "stray.txt").exists() and cache.is_dir()
    assert freed == before >= 4 * 2000  # the files and the checksum record


def test_the_size_counts_a_file_that_is_in_blobs_and_snapshots_once(cache):
    make_v3(cache)
    assert md.size_on_disk(V3) == 4000 + 1000 + 10 + len("rev1")  # the refs file too
    assert md.size_on_disk(ULTRA) == 0  # not there


@pytest.mark.parametrize("bad", ["../escape", "nonsense", "", "custom-server", "models--x", "C:/Windows"])
def test_an_id_that_is_not_an_in_process_model_of_the_registry_deletes_nothing(cache, bad):
    make_v3(cache)
    assert md.repo_dir(bad) is None
    with pytest.raises(DeleteRefused):
        md.delete_files(bad)
    assert md.size_on_disk(V3) > 0 and md.size_on_disk(bad) == 0


def _junction(link: Path, target: Path) -> None:
    if sys.platform == "win32":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    else:
        os.symlink(target, link, target_is_directory=True)


def test_a_link_inside_the_folder_is_removed_without_following_it(cache, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "precious.txt").write_text("mine", encoding="utf-8")
    repo = make_v3(cache)
    _junction(repo / "snapshots" / "linked", outside)

    md.delete_files(V3)

    assert not repo.exists()
    assert (outside / "precious.txt").read_text(encoding="utf-8") == "mine"


def test_a_file_symlink_inside_the_folder_is_removed_without_following_it(cache, tmp_path):
    target = tmp_path / "precious.bin"
    target.write_bytes(b"mine")
    repo = make_v3(cache)
    try:
        os.symlink(target, repo / "snapshots" / "rev1" / "link.bin")
    except OSError:
        pytest.skip("this account may not create symbolic links")
    md.delete_files(V3)
    assert not repo.exists() and target.read_bytes() == b"mine"


def test_the_repository_folder_may_itself_be_a_link(cache, tmp_path):
    real = tmp_path / "real-copy"
    (real / "snapshots").mkdir(parents=True)
    (real / "snapshots" / "model.bin").write_bytes(b"data")
    _junction(_repo(cache, V3), real)

    md.delete_files(V3)

    assert not os.path.lexists(_repo(cache, V3))
    assert (real / "snapshots" / "model.bin").exists()  # what it pointed at is not ours to delete


def test_a_cache_folder_that_is_a_junction_to_another_drive_still_works(tmp_path, monkeypatch):
    real = tmp_path / "other-drive" / "hub"
    real.mkdir(parents=True)
    link = tmp_path / "hub-link"
    _junction(link, real)
    monkeypatch.setattr(md, "hf_hub_cache", lambda: link)
    monkeypatch.setattr(md, "models_dir", lambda: link)
    repo = make_v3(real)

    assert md.size_on_disk(V3) > 0
    md.delete_files(V3)

    assert not repo.exists() and link.is_dir() and real.is_dir()  # the cache folder and its link stay


def test_a_read_only_file_is_deleted_too(cache):
    repo = make_v3(cache)
    for path in (repo / "blobs").iterdir():
        path.chmod(0o444)
    md.delete_files(V3)
    assert not repo.exists()


def _lock_file(monkeypatch, name: str) -> None:
    """Windows refuses to delete a file another program has open: the same error for the files called `name`."""
    real = os.unlink

    def unlink(path, *args, **kwargs):
        if os.path.basename(str(path)) == name:
            raise PermissionError(13, "The process cannot access the file because it is being used", str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)
    monkeypatch.setattr(os, "chmod", lambda *a, **k: None)


def test_a_locked_file_gives_a_clear_message_and_the_rest_is_gone(cache, monkeypatch):
    repo = make_v3(cache)
    _lock_file(monkeypatch, "encoder-model.int8.onnx")

    with pytest.raises(ModelFilesLocked) as raised:
        md.delete_files(V3)

    assert "Parakeet v3" in str(raised.value) and "another program" in str(raised.value)
    left = [p.name for p in repo.rglob("*") if p.is_file()]
    assert left == ["encoder-model.int8.onnx"]  # only the locked one; the other files went


def test_a_half_deleted_model_counts_as_not_downloaded_and_can_be_fetched_again(
    cache, monkeypatch, ask_before_download
):
    from nexusvox.config import model_download_state

    make_v3(cache)
    make_ultra(cache)
    assert model_download_state(V3, cache)["downloaded"] is True
    assert model_download_state(ULTRA, cache)["downloaded"] is True
    _lock_file(monkeypatch, "encoder-model.int8.onnx")

    for model_id in (V3, ULTRA):
        with pytest.raises(ModelFilesLocked):
            md.delete_files(model_id)
        assert model_download_state(model_id, cache)["downloaded"] is False  # a leftover file proves nothing
        assert md.missing(model_id)
        with pytest.raises(ModelNotDownloaded):
            md.require(model_id)  # nothing loads, so nothing is fetched unasked

    release = threading.Event()
    assert md.start(V3, lambda: release.wait(2)) is True  # Download again
    release.set()


# ── In memory ───────────────────────────────────────────────────────────────────────────────────


def test_a_model_in_memory_is_released_before_its_files_go(cache):
    make_v3(cache)
    transcriber = LocalParakeetTranscriber(InferenceConfig(model=V3))
    entry = LocalParakeetTranscriber._entry(V3)
    entry.model = transcriber._model = object()
    entry.holders.add(transcriber)
    entry.status = {"state": "ready", "error": None}

    LocalParakeetTranscriber.delete_downloaded(V3)

    assert entry.model is None and transcriber._model is None
    assert LocalParakeetTranscriber._entry(V3).status["state"] == "idle"
    assert md.size_on_disk(V3) == 0


def test_a_model_that_is_loading_or_in_use_is_not_deleted(cache):
    make_v3(cache)
    entry = LocalParakeetTranscriber._entry(V3)
    with entry.lock:  # a download or load holds it
        with pytest.raises(DeleteRefused):
            LocalParakeetTranscriber.delete_downloaded(V3)
        assert LocalParakeetTranscriber.is_loading(V3)
    transcriber = LocalParakeetTranscriber(InferenceConfig(model=V3))
    transcriber._claim()
    assert LocalParakeetTranscriber.in_use(V3)
    with pytest.raises(DeleteRefused):
        LocalParakeetTranscriber.delete_downloaded(V3)
    transcriber._unclaim()
    transcriber._unclaim()  # twice is harmless
    assert not LocalParakeetTranscriber.in_use(V3)
    assert md.size_on_disk(V3) > 0


def test_a_connected_transcriber_uses_its_model_until_it_disconnects(cache, monkeypatch):
    make_v3(cache)
    monkeypatch.setattr(LocalParakeetTranscriber, "_load", classmethod(lambda cls, model_id: object()))
    transcriber = LocalParakeetTranscriber(InferenceConfig(model=V3))

    async def run() -> tuple[bool, bool]:
        await transcriber.connect()
        during = LocalParakeetTranscriber.in_use(V3)
        await transcriber.disconnect()
        return during, LocalParakeetTranscriber.in_use(V3)

    assert asyncio.run(run()) == (True, False)


def test_a_press_while_the_model_is_being_deleted_is_refused_and_leaves_no_claim(cache, monkeypatch):
    make_v3(cache)
    transcriber = LocalParakeetTranscriber(InferenceConfig(model=V3))
    assert md.begin_delete(V3)
    try:
        with pytest.raises(ModelNotDownloaded):
            asyncio.run(transcriber.connect())
    finally:
        md.end_delete(V3)
    assert not md.in_use(V3) and transcriber._connected is False


def test_a_connect_that_fails_the_consent_leaves_no_claim(ask_before_download, monkeypatch):
    monkeypatch.setattr(md, "model_download_state", lambda model_id, cache_dir=None: {"downloaded": False, "size": ""})
    transcriber = LocalParakeetTranscriber(InferenceConfig(model=V3))
    with pytest.raises(ModelNotDownloaded):
        asyncio.run(transcriber.connect())
    assert not md.in_use(V3)


def test_a_connect_that_comes_first_holds_off_a_delete(cache, monkeypatch):
    repo = make_v3(cache)
    monkeypatch.setattr(LocalParakeetTranscriber, "_load", classmethod(lambda cls, model_id: object()))
    transcriber = LocalParakeetTranscriber(InferenceConfig(model=V3))
    asyncio.run(transcriber.connect())  # the take began

    with pytest.raises(DeleteRefused):
        LocalParakeetTranscriber.delete_downloaded(V3)
    assert repo.exists()


class _JobEngine:
    """An engine of an upload or a meeting: it connects and finishes once per piece, like the real ones."""

    needs_docker = False
    supports_word_timestamps = False
    word_timestamps = False
    local_model = V3

    def __init__(self) -> None:
        self.in_use_between_pieces: list[bool] = []
        self.disconnects = 0

    async def prepare(self):
        pass

    async def connect(self):
        self.in_use_between_pieces.append(md.in_use(V3))

    async def send_audio_chunk(self, pcm):
        pass

    async def finish(self, timeout=None):
        from nexusvox.transcription.transcriber import TranscriptionResult

        result = TranscriptionResult()
        result.finalize(text="ok")
        return result

    async def disconnect(self):
        self.disconnects += 1


def test_an_upload_keeps_its_model_between_two_pieces_and_lets_go_when_it_ends(monkeypatch):
    import nexusvox.transcription.file_transcribe as ft
    from nexusvox.transcription.transcriber import pcm16_to_wav_bytes

    engine = _JobEngine()
    monkeypatch.setattr(ft, "create_transcriber", lambda *a, **kw: engine)
    wav = pcm16_to_wav_bytes(bytes(2) * 16_000, sample_rate=16_000)

    asyncio.run(ft.transcribe_file([wav, wav, wav], InferenceConfig(model=V3)))

    assert engine.in_use_between_pieces == [True, True, True]  # from the first piece to the last, not per piece
    assert not md.in_use(V3) and engine.disconnects == 1


def test_an_upload_that_fails_still_lets_go_of_its_model(monkeypatch):
    import nexusvox.transcription.file_transcribe as ft
    from nexusvox.transcription.transcriber import pcm16_to_wav_bytes

    engine = _JobEngine()

    async def broken(timeout=None):
        raise RuntimeError("boom")

    engine.finish = broken
    monkeypatch.setattr(ft, "create_transcriber", lambda *a, **kw: engine)
    wav = pcm16_to_wav_bytes(bytes(2) * 16_000, sample_rate=16_000)

    with pytest.raises(RuntimeError):
        asyncio.run(ft.transcribe_file([wav], InferenceConfig(model=V3)))
    assert not md.in_use(V3)


def test_a_meeting_keeps_its_model_between_windows_until_it_closes():
    from nexusvox.meetings.live import WindowTranscriber

    engine = _JobEngine()
    windows = WindowTranscriber(lambda: engine)
    windows(bytes(3200))
    assert md.in_use(V3)  # between two windows: nothing connected, still in use
    windows(bytes(3200))
    windows.close()
    assert not md.in_use(V3)
    windows.close()  # twice is harmless
    assert not md.in_use(V3)


def test_a_model_held_by_a_job_cannot_be_deleted_and_hold_ends_once():
    end = md.hold(V3)
    assert md.in_use(V3)
    with pytest.raises(DeleteRefused):
        LocalParakeetTranscriber.delete_downloaded(V3)
    end()
    end()
    assert not md.in_use(V3)
    md.hold(None)()  # an engine without a local model counts nothing


# ── The dashboard ───────────────────────────────────────────────────────────────────────────────


def test_a_downloaded_model_that_is_not_active_offers_delete_and_says_what_it_frees(db, session_factory, cpu_pc, cache):
    make_v3(cache)
    make_ultra(cache)
    rows = _rows(_api(db, session_factory, _Engine(), model=V3, device="cpu"))

    assert rows[ULTRA]["disk_bytes"] == md.size_on_disk(ULTRA) >= 8000 and rows[ULTRA]["delete_blocked"] == ""
    assert rows[ULTRA]["delete_needs_docker"] is False


def test_delete_removes_the_files_and_the_card_offers_download_again(
    db, session_factory, cpu_pc, cache, ask_before_download
):
    make_v3(cache)
    ultra = make_ultra(cache)
    api = _api(db, session_factory, _Engine(), model=V3, device="cpu")
    before = md.size_on_disk(ULTRA)

    got = api.delete_model(ULTRA)

    assert got == {"ok": True, "freed": before} and before >= 8000
    assert not ultra.exists() and _repo(cache, V3).exists()
    row = _rows(api)[ULTRA]
    assert (row["state"], row["disk_bytes"], row["delete_blocked"]) == ("missing", 0, "")
    with pytest.raises(ModelNotDownloaded):
        md.require(ULTRA)  # nothing is fetched unasked
    assert md.job(ULTRA)["state"] == "idle"
    assert api.delete_model(ULTRA)["refused"]  # nothing left to delete


def test_the_active_model_cannot_be_deleted_and_the_server_says_so(db, session_factory, cpu_pc, cache):
    repo = make_v3(cache)
    api = _api(db, session_factory, _Engine(), model=V3, device="cpu")

    assert "model in use" in _rows(api)[V3]["delete_blocked"]
    assert "model in use" in api.delete_model(V3)["refused"]
    assert repo.exists()


def test_a_model_that_is_downloading_cannot_be_deleted(db, session_factory, cpu_pc, cache):
    repo = make_ultra(cache)
    release = threading.Event()
    md.start(ULTRA, lambda: release.wait(3))
    api = _api(db, session_factory, _Engine(), model=V3, device="cpu")
    try:
        assert "downloading" in api.delete_model(ULTRA)["refused"]
        assert md.begin_delete(ULTRA) is False
    finally:
        release.set()
    assert repo.exists()


def test_a_model_that_is_loading_cannot_be_deleted(db, session_factory, cpu_pc, cache):
    repo = make_ultra(cache)
    api = _api(db, session_factory, _Engine(), model=V3, device="cpu")
    with LocalParakeetTranscriber._entry(ULTRA).lock:
        assert "downloading or loading" in api.delete_model(ULTRA)["refused"]
    assert repo.exists()


def test_a_model_a_dictation_upload_or_meeting_uses_cannot_be_deleted(db, session_factory, cpu_pc, cache):
    repo = make_ultra(cache)
    user = LocalParakeetTranscriber(InferenceConfig(model=ULTRA))
    user._claim()
    api = _api(db, session_factory, _Engine(), model=V3, device="cpu")

    assert "dictation, upload or meeting" in _rows(api)[ULTRA]["delete_blocked"]
    assert "dictation, upload or meeting" in api.delete_model(ULTRA)["refused"]
    assert repo.exists()
    user._unclaim()
    assert api.delete_model(ULTRA)["ok"]


def test_nothing_is_deleted_while_a_model_switch_runs(db, session_factory, cpu_pc, cache):
    repo = make_ultra(cache)
    api = _api(db, session_factory, _Engine(), model=V3, device="cpu")
    api._get_switch_status = lambda: {"status": "starting"}

    assert "switch" in api.delete_model(ULTRA)["refused"]
    assert repo.exists()


def test_v3_active_on_the_gpu_keeps_a_cpu_copy_that_may_be_deleted_with_a_warning(
    db, session_factory, gpu_pc, cache, monkeypatch
):
    repo = make_v3(cache)
    monkeypatch.setattr("nexusvox.dashboard.api_models.is_frozen", lambda: False)
    api = _api(db, session_factory, _Engine(on_server=True), model=V3, device="cuda")

    row = _rows(api)[V3]
    assert (row["runs"], row["backup"], row["active"]) == ("docker", True, True)
    assert row["delete_blocked"] == "" and row["delete_needs_docker"] is True

    assert api.delete_model(V3)["ok"] is True
    assert not repo.exists()


def test_a_copy_that_dictates_because_the_container_is_down_is_not_a_backup(
    db, session_factory, gpu_pc, cache, monkeypatch
):
    """On a GPU PC `backup` only says that the model needs Docker; with Docker down the engine is on the CPU."""
    repo = make_v3(cache)
    monkeypatch.setattr("nexusvox.dashboard.api_models.is_frozen", lambda: False)
    api = _api(db, session_factory, _Engine(on_server=False), model=V3, device="cuda")

    row = _rows(api)[V3]
    assert row["backup"] is True and "model in use" in row["delete_blocked"] and row["delete_busy"] is False
    assert "model in use" in api.delete_model(V3)["refused"]
    assert repo.exists()
    # Without a running engine nothing can be said for the copy either.
    assert "model in use" in _api(db, session_factory, None, model=V3, device="cuda").delete_model(V3)["refused"]


def test_unknown_and_other_models_and_odd_ids_are_refused(db, session_factory, cpu_pc, cache):
    repo = make_v3(cache)
    api = _api(db, session_factory, _Engine(), model=V3, device="cpu")
    for bad in ("no-such-model", "custom-server", "../hub", "", None, 7, ["x"]):
        assert api.delete_model(bad)["refused"]
    assert repo.exists()


def test_a_locked_file_says_so_and_the_card_shows_the_true_state(
    db, session_factory, cpu_pc, cache, monkeypatch, ask_before_download
):
    make_ultra(cache)
    api = _api(db, session_factory, _Engine(), model=V3, device="cpu")
    _lock_file(monkeypatch, "encoder-model.int8.onnx")

    got = api.delete_model(ULTRA)

    assert got["locked"] is True and "another program" in got["error"]
    row = _rows(api)[ULTRA]
    assert row["state"] == "missing"  # half deleted: not downloaded, and Download is offered again
    assert md.begin_delete(ULTRA) is True
    md.end_delete(ULTRA)


def test_a_delete_blocks_a_download_of_the_same_model_meanwhile(cache):
    assert md.begin_delete(ULTRA) is True
    try:
        assert md.begin_delete(ULTRA) is False
        assert md.start(ULTRA, lambda: None) is False
    finally:
        md.end_delete(ULTRA)
    release = threading.Event()
    assert md.start(ULTRA, lambda: release.wait(2)) is True
    release.set()


def test_a_half_deleted_copy_still_offers_delete_and_can_be_removed_once_the_file_is_free(
    db, session_factory, cpu_pc, cache, monkeypatch, ask_before_download
):
    make_ultra(cache)
    api = _api(db, session_factory, _Engine(), model=V3, device="cpu")
    with monkeypatch.context() as patch:
        _lock_file(patch, "encoder-model.int8.onnx")
        assert api.delete_model(ULTRA)["locked"] is True

    row = _rows(api)[ULTRA]
    assert row["state"] == "missing" and row["disk_bytes"] > 0 and row["delete_blocked"] == ""  # Delete stays
    assert api.delete_model(ULTRA)["ok"] is True  # the program let go: now it is all gone
    row = _rows(api)[ULTRA]
    assert row["disk_bytes"] == 0 and not _repo(cache, ULTRA).exists()


def test_a_broken_download_leaves_bytes_that_can_be_deleted(db, session_factory, cpu_pc, cache, ask_before_download):
    repo = _repo(cache, ULTRA)
    (repo / "blobs").mkdir(parents=True)
    (repo / "blobs" / "abc.incomplete").write_bytes(b"x" * 600)
    api = _api(db, session_factory, _Engine(), model=V3, device="cpu")

    row = _rows(api)[ULTRA]
    assert row["state"] == "missing" and row["disk_bytes"] == 600
    assert api.delete_model(ULTRA) == {"ok": True, "freed": 600}


def test_a_reason_that_passes_is_marked_so_the_cards_look_again(db, session_factory, cpu_pc, cache):
    make_ultra(cache)
    api = _api(db, session_factory, _Engine(), model=V3, device="cpu")
    make_v3(cache)

    rows = _rows(api)
    assert rows[V3]["delete_blocked"] and rows[V3]["delete_busy"] is False  # the active model: until the user acts
    assert rows[ULTRA]["delete_busy"] is False

    end = md.hold(ULTRA)  # an upload starts
    assert _rows(api)[ULTRA]["delete_busy"] is True and _rows(api)[ULTRA]["delete_blocked"]
    end()  # and ends: the next look finds it free
    assert _rows(api)[ULTRA]["delete_busy"] is False and _rows(api)[ULTRA]["delete_blocked"] == ""

    api._get_switch_status = lambda: {"status": "waiting"}
    assert _rows(api)[ULTRA]["delete_busy"] is True


def test_the_route(flask_client, cache):
    assert flask_client.post("/api/models/delete", json={"model": "no-such-model"}).status_code == 400
    assert flask_client.post("/api/models/delete", json={"model": WHISPER}).status_code == 400
    assert flask_client.post("/api/models/delete", json={}).status_code == 400


def test_the_route_maps_a_locked_file_to_a_conflict(flask_client, monkeypatch):
    from nexusvox.dashboard.api import DashboardAPI

    monkeypatch.setattr(DashboardAPI, "delete_model", lambda self, model_id: {"error": "locked", "locked": True})
    got = flask_client.post("/api/models/delete", json={"model": ULTRA})
    assert got.status_code == 409 and got.get_json()["locked"] is True


# ── Page ────────────────────────────────────────────────────────────────────────────────────────

MODELS_JS = (STATIC / "dashboard-settings-models.js").read_text(encoding="utf-8")


def _describe(row: dict) -> dict:
    helpers = "".join(
        re.search(rf"^function {name}\(.*?^}}\n", MODELS_JS, re.S | re.M).group(0)
        for name in (
            "describeModelDownload",
            "describeSpeed",
            "describeModelFigures",
            "describeModelStall",
            "describeModelProgress",
            "describeModelMove",
            "describeModelWayOut",
            "describeModelDiskSize",
            "describeCustomServerCard",
            "fillInfoLine",
            "shownModelCards",
            "describeModelCard",
        )
    )
    out = subprocess.run(
        ["node", "-e", f"{helpers}\nconsole.log(JSON.stringify(describeModelCard({json.dumps(row)})))"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    return json.loads(out.stdout)


ROW = {
    "id": ULTRA,
    "name": "Parakeet Ultra",
    "size": "~670 MB",
    "runs": "local",
    "backup": False,
    "active": False,
    "state": "ready",
    "disk_bytes": 670_000_000,
    "delete_blocked": "",
    "delete_needs_docker": False,
}


@needs_node
def test_a_card_offers_delete_with_what_it_frees_and_a_confirmation_that_names_the_model():
    remove = _describe(ROW)["remove"]
    assert remove["show"] is True and remove["blocked"] == "" and remove["label"] == "Delete"
    assert "Parakeet Ultra" in remove["ask"] and "frees 670 MB" in remove["ask"] and "Docker" not in remove["ask"]


@needs_node
def test_the_confirmation_of_a_backup_copy_says_dictation_then_needs_the_container():
    remove = _describe(
        {**ROW, "active": True, "backup": True, "runs": "docker", "delete_needs_docker": True, "docker_possible": True}
    )["remove"]
    assert "Dictation then needs the Docker container." in remove["ask"]


@needs_node
def test_a_card_that_cannot_delete_says_why_and_one_without_a_copy_offers_nothing():
    reason = "Parakeet Ultra is the model in use. Switch to another model first."
    assert _describe({**ROW, "delete_blocked": reason})["remove"]["blocked"] == reason
    assert _describe({**ROW, "state": "missing", "disk_bytes": 0})["remove"]["show"] is False
    # What a locked or broken copy leaves behind can be deleted, though the card says "not downloaded".
    assert _describe({**ROW, "state": "missing", "disk_bytes": 300_000_000})["remove"]["show"] is True
    assert _describe({**ROW, "state": "error", "disk_bytes": 300_000_000})["remove"]["show"] is True
    assert _describe({**ROW, "state": "downloading"})["remove"]["show"] is False


def test_the_cards_look_again_while_a_delete_is_off_for_a_passing_reason():
    assert "MODEL_DELETE_RECHECK_MS" in MODELS_JS
    block = MODELS_JS[MODELS_JS.index("async function refresh() {", MODELS_JS.index("function mountModelCards")) :]
    block = block[: block.index("return { refresh, show, row };")]
    assert "d.delete_busy" in block and "MODEL_DELETE_RECHECK_MS" in block


def test_the_page_posts_the_id_and_asks_in_the_card_never_in_a_browser_dialog():
    assert '"/api/models/delete", { model: id }' in MODELS_JS
    block = MODELS_JS[MODELS_JS.index("function askRemove") : MODELS_JS.index("async function act(")]
    assert "confirm(" not in block and "alert(" not in block and "upload-delete-ask" in block


# ── Whisper ─────────────────────────────────────────────────────────────────────────────────────


def test_whispers_folder_is_its_own_repository_in_the_cache_and_only_it_goes(cache):
    v3 = make_v3(cache)
    repo = make_whisper(cache)
    assert md.repo_dir(WHISPER) == repo == cache / "models--deepdml--faster-whisper-large-v3-turbo-ct2"
    assert md.size_on_disk(WHISPER) == 9000 + 20 + 300 + 200 + len("wrev")

    assert md.delete_files(WHISPER) == 9520 + len("wrev")
    assert not repo.exists() and v3.exists() and md.size_on_disk(V3) > 0


def test_whisper_in_use_may_be_deleted_from_its_card_and_dictation_then_waits_for_a_download(
    db, session_factory, cpu_pc, cache, ask_before_download
):
    repo = make_whisper(cache)
    transcriber = _whisper()
    LocalWhisperTranscriber._model_cache[transcriber._key()] = object()  # loaded, as after a dictation
    api = _api(db, session_factory, _Engine(WHISPER), model=WHISPER, device="cpu")
    row = _rows(api)[WHISPER]
    assert (row["kind"], row["state"], row["disk_bytes"], row["delete_blocked"]) == ("whisper", "ready", 9524, "")
    assert row["delete_stops_dictation"] is True and row["delete_needs_docker"] is False

    assert api.delete_model(WHISPER) == {"ok": True, "freed": 9524}

    assert not repo.exists() and LocalWhisperTranscriber._model_cache == {}  # its memory goes too
    row = _rows(api)[WHISPER]
    assert (row["state"], row["disk_bytes"], row["delete_stops_dictation"]) == ("missing", 0, False)
    with pytest.raises(ModelNotDownloaded):  # the next press says to download it; nothing is fetched unasked
        asyncio.run(transcriber.connect())
    assert md.job(WHISPER)["state"] == "idle" and not md.in_use(WHISPER)
    assert api.delete_model(WHISPER)["refused"]  # nothing left to delete


def test_whisper_is_not_deleted_while_a_dictation_upload_or_meeting_uses_it(db, session_factory, cpu_pc, cache):
    repo = make_whisper(cache)
    api = _api(db, session_factory, _Engine(WHISPER), model=WHISPER, device="cpu")
    end = md.hold(WHISPER)  # an upload or a meeting
    try:
        row = _rows(api)[WHISPER]
        assert "using Whisper Large V3 Turbo right now" in row["delete_blocked"] and row["delete_busy"] is True
        assert "using" in api.delete_model(WHISPER)["refused"]
        with pytest.raises(DeleteRefused):  # the engine's own second look
            LocalWhisperTranscriber.delete_downloaded(WHISPER)
    finally:
        end()
    assert repo.exists() and _rows(api)[WHISPER]["delete_blocked"] == ""


def test_whisper_is_not_deleted_while_it_loads_downloads_or_a_switch_runs(db, session_factory, cpu_pc, cache):
    repo = make_whisper(cache)
    api = _api(db, session_factory, _Engine(WHISPER), model=WHISPER, device="cpu")
    LocalWhisperTranscriber._loading.add(str(MODEL_REGISTRY[WHISPER]["hf_name"]))
    try:
        assert LocalWhisperTranscriber.is_loading(WHISPER)
        assert "downloading or loading" in api.delete_model(WHISPER)["refused"]
    finally:
        LocalWhisperTranscriber._loading.clear()
    with LocalWhisperTranscriber._cache_lock:  # a load holds it from start to end
        with pytest.raises(DeleteRefused):
            LocalWhisperTranscriber.delete_downloaded(WHISPER)
    release = threading.Event()
    md.start(WHISPER, lambda: release.wait(3))
    try:
        assert "downloading" in api.delete_model(WHISPER)["refused"]
    finally:
        release.set()
    api._get_switch_status = lambda: {"status": "starting"}
    assert "switch" in api.delete_model(WHISPER)["refused"]
    assert repo.exists()


def test_a_whisper_take_uses_its_model_until_it_ends(cache):
    make_whisper(cache)
    transcriber = _whisper()
    LocalWhisperTranscriber._model_cache[transcriber._key()] = object()

    async def run() -> list[bool]:
        seen = []
        await transcriber.connect()
        seen.append(md.in_use(WHISPER))
        await transcriber.disconnect()
        seen.append(md.in_use(WHISPER))
        await transcriber.disconnect()  # twice is harmless
        seen.append(md.in_use(WHISPER))
        return seen

    assert asyncio.run(run()) == [True, False, False]


def test_a_whisper_press_while_it_is_being_deleted_is_refused_and_leaves_no_claim(cache):
    make_whisper(cache)
    transcriber = _whisper()
    assert md.begin_delete(WHISPER)
    try:
        with pytest.raises(ModelNotDownloaded):
            asyncio.run(transcriber.connect())
    finally:
        md.end_delete(WHISPER)
    assert not md.in_use(WHISPER) and transcriber.connected is False


def test_whisper_on_a_gpu_has_no_copy_here_and_offers_no_delete(db, session_factory, gpu_pc, cache):
    make_whisper(cache)
    row = _rows(_api(db, session_factory, _Engine(None), model=WHISPER, device="auto"))[WHISPER]
    assert (row["runs"], row["state"], row["disk_bytes"]) == ("docker", "none", 0)
