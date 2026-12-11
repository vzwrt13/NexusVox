"""Settings > Models: one card per Parakeet model with its state, size and progress; Ultra downloads while v3 stays
active; the page says where Ultra runs and that speaker jobs use v3's container. Nothing here downloads."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
import time

import pytest
from dashboard_js import STATIC

from nexusvox.config import Config
from nexusvox.transcribers.local_parakeet import LocalParakeetTranscriber
from nexusvox.transcription import model_download as md

V3 = "parakeet-tdt-0.6b"
ULTRA = "parakeet-tdt-0.6b-ultra"
WHISPER = "whisper-large-v3-turbo"
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")


@pytest.fixture(autouse=True)
def _clean_engine():
    LocalParakeetTranscriber._models.clear()
    yield
    LocalParakeetTranscriber._models.clear()


def _on_disk(monkeypatch, present: dict[str, bool]) -> None:
    """Which models are on disk, for the dashboard's and the download job's checks."""

    def state(model_id, cache_dir=None):
        return {"downloaded": present.get(model_id), "size": "~670 MB"}

    monkeypatch.setattr(md, "model_download_state", state)
    monkeypatch.setattr("nexusvox.transcribers.local_parakeet.model_download_state", lambda model_id: state(model_id))


class _Engine:
    needs_docker = False

    def __init__(self, local_model: str = V3) -> None:
        self.local_model = local_model

    def download_model(self) -> None:
        pass


def _api(db, session_factory, engine=None, **inference):
    from nexusvox.dashboard.api import DashboardAPI

    config = Config()
    for key, value in inference.items():
        setattr(config.inference, key, value)
    return DashboardAPI(
        session_factory, config, db=db, get_transcriber=(lambda: engine) if engine is not None else None
    )


def _rows(api) -> dict[str, dict]:
    return {row["id"]: row for row in api.get_model_downloads()}


def _wait(model_id: str) -> dict:
    deadline = time.monotonic() + 2
    while md.job(model_id)["state"] == "downloading" and time.monotonic() < deadline:
        time.sleep(0.01)
    return md.job(model_id)


@pytest.fixture
def cpu_pc(monkeypatch, patch_api):
    patch_api("cuda_available", lambda: False)
    monkeypatch.setattr("nexusvox.dashboard.api_models.fallback_available", lambda config: True)


# ── States ──────────────────────────────────────────────────────────────────────────────────────


def test_both_models_are_listed_with_size_and_ultra_is_not_downloaded(db, session_factory, cpu_pc, monkeypatch):
    _on_disk(monkeypatch, {V3: True, ULTRA: False})
    rows = _rows(_api(db, session_factory, _Engine(), model=V3, device="cpu"))

    assert list(rows) == [V3, ULTRA]  # Whisper has no card
    assert (rows[V3]["active"], rows[V3]["state"], rows[V3]["size"]) == (True, "ready", "~670 MB")
    assert (rows[ULTRA]["active"], rows[ULTRA]["state"], rows[ULTRA]["size"]) == (False, "missing", "~670 MB")
    assert (rows[ULTRA]["runs"], rows[ULTRA]["inprocess_only"], rows[ULTRA]["speakers"]) == ("local", True, "fallback")


def test_a_downloading_model_reports_progress_and_a_failed_one_its_error(db, session_factory, cpu_pc, monkeypatch):
    _on_disk(monkeypatch, {V3: True, ULTRA: False})
    release = threading.Event()
    md.start(ULTRA, lambda: release.wait(2))
    rows = _rows(_api(db, session_factory, _Engine(), model=V3, device="cpu"))
    assert rows[ULTRA]["state"] == "downloading" and "downloaded_mb" in rows[ULTRA]
    release.set()
    _wait(ULTRA)

    def fail():
        raise ConnectionError("no route")

    md.start(ULTRA, fail)
    _wait(ULTRA)
    got = _rows(_api(db, session_factory, _Engine(), model=V3, device="cpu"))[ULTRA]
    assert (got["state"], got["offline"]) == ("error", True) and got["error"]


def test_a_downloaded_ultra_is_ready_and_the_active_model_can_be_ultra(db, session_factory, cpu_pc, monkeypatch):
    _on_disk(monkeypatch, {V3: True, ULTRA: True})
    rows = _rows(_api(db, session_factory, _Engine(ULTRA), model=ULTRA, device="cpu"))
    assert (rows[ULTRA]["active"], rows[ULTRA]["state"]) == (True, "ready")
    assert (rows[V3]["active"], rows[V3]["state"]) == (False, "ready")


def test_ultra_runs_on_the_cpu_on_a_gpu_pc_and_v3_there_has_no_copy_to_download(
    db, session_factory, monkeypatch, patch_api
):
    patch_api("cuda_available", lambda: True)
    monkeypatch.setattr("nexusvox.dashboard.api_models.fallback_available", lambda config: True)
    _on_disk(monkeypatch, {ULTRA: False})
    rows = _rows(_api(db, session_factory, _Engine(ULTRA), model=ULTRA, device="cuda"))
    assert (rows[ULTRA]["runs"], rows[ULTRA]["state"], rows[ULTRA]["hardware"]) == ("local", "missing", "gpu")
    assert (rows[V3]["runs"], rows[V3]["state"], rows[V3]["speakers"]) == ("docker", "none", "own")


def test_without_the_gpu_container_ultras_speaker_jobs_have_no_fallback(db, session_factory, monkeypatch, patch_api):
    patch_api("cuda_available", lambda: False)
    monkeypatch.setattr("nexusvox.dashboard.api_models.fallback_available", lambda config: False)
    _on_disk(monkeypatch, {V3: True, ULTRA: True})
    rows = _rows(_api(db, session_factory, _Engine(), model=V3, device="cpu"))
    assert (rows[ULTRA]["speakers"], rows[V3]["speakers"]) == ("none", "none")


# ── Downloading Ultra while v3 stays active ─────────────────────────────────────────────────────


def test_ultra_downloads_while_v3_stays_active_and_is_not_kept_in_memory(db, session_factory, cpu_pc, monkeypatch):
    _on_disk(monkeypatch, {V3: True, ULTRA: False})
    loaded: list[str] = []
    monkeypatch.setattr(LocalParakeetTranscriber, "_load", classmethod(lambda cls, model_id: loaded.append(model_id)))
    api = _api(db, session_factory, _Engine(), model=V3, device="cpu")

    box = api.start_model_download(ULTRA)
    assert box["model"] == ULTRA and box["name"] == "Parakeet Ultra"
    assert _wait(ULTRA)["state"] == "ready"

    assert loaded == [ULTRA]
    assert api._config.inference.model == V3  # still the active model
    entry = LocalParakeetTranscriber._entry(ULTRA)
    assert entry.model is None and entry.kept is False  # on disk, not in memory
    assert LocalParakeetTranscriber._entry(V3).model is None  # the active one was not touched


def test_a_switch_during_the_download_keeps_the_model(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        LocalParakeetTranscriber,
        "_load",
        classmethod(lambda cls, model_id: seen.setdefault("kept_while_loading", cls._entry(model_id).kept)),
    )
    LocalParakeetTranscriber.download_unloaded(ULTRA)
    assert seen["kept_while_loading"] is False
    LocalParakeetTranscriber.set_kept(ULTRA, True)  # what the switch does (`keep_model`)
    assert LocalParakeetTranscriber._entry(ULTRA).kept is True


def test_only_a_model_with_a_copy_on_this_pc_can_be_downloaded_by_id(db, session_factory, cpu_pc, monkeypatch):
    _on_disk(monkeypatch, {V3: True})
    api = _api(db, session_factory, _Engine(), model=V3, device="cpu")
    assert "refused" in api.start_model_download(WHISPER)
    assert "refused" in api.start_model_download("custom-server")
    assert "refused" in api.start_model_download("no-such-model")
    gpu = _api(db, session_factory, _Engine(ULTRA), model=ULTRA, device="cuda")
    assert "refused" in gpu.start_model_download(V3)  # its container fetches it


def test_the_routes(flask_client):
    rows = flask_client.get("/api/models/downloads").get_json()
    assert [row["id"] for row in rows] == [V3, ULTRA]
    refused = flask_client.post("/api/models/download", json={"model": WHISPER})
    assert refused.status_code == 400 and refused.get_json()["refused"]


# ── Page ────────────────────────────────────────────────────────────────────────────────────────

MODELS_JS = (STATIC / "dashboard-settings-models.js").read_text(encoding="utf-8")
HTML = (STATIC / "index.html").read_text(encoding="utf-8")


def test_the_cards_have_their_place_and_poll_their_endpoint():
    card = HTML[HTML.index('id="settings-card-models"') : HTML.index('id="llm-model-title"')]
    assert 'id="model-cards"' in card and 'id="model-select"' in card  # the select keeps its id
    assert 'mountModelCards(document.getElementById("model-cards")' in MODELS_JS
    assert '"/api/models/downloads"' in MODELS_JS and "{ model: id }" in MODELS_JS


def _card(d: dict) -> dict:
    helpers = "".join(
        re.search(rf"^function {name}\(.*?^}}\n", MODELS_JS, re.S | re.M).group(0)
        for name in ("describeModelDownload", "describeModelCard")
    )
    out = subprocess.run(
        ["node", "-e", f"{helpers}\nconsole.log(JSON.stringify(describeModelCard({json.dumps(d)})))"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    return json.loads(out.stdout)


ULTRA_ROW = {
    "id": ULTRA,
    "name": "Parakeet Ultra",
    "size": "~670 MB",
    "runs": "local",
    "backup": False,
    "active": False,
    "inprocess_only": True,
    "speakers": "fallback",
    "fallback_name": "Parakeet TDT 0.6B",
    "progress": None,
    "error": None,
    "offline": False,
}


@needs_node
def test_a_card_before_the_download_says_where_ultra_runs_and_what_it_costs():
    got = _card({**ULTRA_ROW, "state": "missing"})
    text = " ".join(got["lines"])
    assert "Always runs on the CPU, also on a PC whose Parakeet TDT 0.6B uses the GPU server" in text
    assert "Uploads and meetings with speaker detection run in Parakeet TDT 0.6B's container" in text
    assert got["status"]["state"] == "warn" and got["action"] == {"kind": "download", "label": "Download (~670 MB)"}


@needs_node
def test_a_downloading_card_shows_progress_and_offers_no_button():
    got = _card({**ULTRA_ROW, "state": "downloading", "progress": 42, "downloaded_mb": 281})
    assert got["status"]["text"] == "Downloading Parakeet Ultra... 42% (281 MB)"
    assert got["action"] is None


@needs_node
def test_a_failed_card_offers_retry_and_says_why():
    got = _card({**ULTRA_ROW, "state": "error", "error": "The download failed: no route"})
    assert got["status"] == {"state": "down", "text": "✕ The download failed: no route"}
    assert got["action"] == {"kind": "download", "label": "Retry"}


@needs_node
def test_a_downloaded_card_can_be_switched_to_and_the_active_one_cannot():
    ready = _card({**ULTRA_ROW, "state": "ready"})
    assert ready["status"]["state"] == "ok" and ready["action"] == {"kind": "use", "label": "Use this model"}
    active = _card({**ULTRA_ROW, "state": "ready", "active": True})
    assert active["status"]["text"].startswith("● In use") and active["action"] is None


@needs_node
def test_the_speaker_line_goes_when_ultra_has_its_own_or_the_fallback_is_gone():
    v3 = {**ULTRA_ROW, "id": V3, "name": "Parakeet TDT 0.6B", "inprocess_only": False, "speakers": "own"}
    on_gpu = _card({**v3, "runs": "docker", "state": "none", "backup": False})
    assert on_gpu["lines"] == ["Runs in its Docker container on the GPU."] and on_gpu["status"] is None
    assert on_gpu["action"] == {"kind": "use", "label": "Use this model"}
    no_fallback = _card({**ULTRA_ROW, "state": "ready", "speakers": "none"})
    assert not any("container instead" in line or "run in" in line for line in no_fallback["lines"])
    assert any("No speaker detection" in line for line in no_fallback["lines"])
