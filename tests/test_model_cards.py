"""Settings > Models: one card per Parakeet model with its state, size and progress; Ultra downloads while v3 stays
active; the page says where Ultra runs (its container, or the CPU) and where speaker jobs run. Nothing here
downloads."""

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
    def __init__(self, local_model: str = V3, *, on_server: bool = False, error: str | None = None) -> None:
        self.local_model = local_model
        self.needs_docker = on_server
        self.container_error = error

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
    monkeypatch.setattr("nexusvox.dashboard.api_models.fallback_available", lambda config, probe=None: True)


@pytest.fixture
def gpu_pc(monkeypatch, patch_api):
    patch_api("cuda_available", lambda: True)
    # "auto" finds the GPU on this PC, whatever the machine the tests run on has.
    monkeypatch.setattr("nexusvox.dashboard.api_models.resolve_device", lambda d: "cpu" if d == "cpu" else "cuda")
    monkeypatch.setattr("nexusvox.dashboard.api_models.fallback_available", lambda config, probe=None: True)


# ── States ──────────────────────────────────────────────────────────────────────────────────────


def test_both_models_are_listed_with_size_and_ultra_is_not_downloaded(db, session_factory, gpu_pc, monkeypatch):
    _on_disk(monkeypatch, {V3: True, ULTRA: False})
    rows = _rows(_api(db, session_factory, _Engine(), model=V3, device="cpu"))

    assert list(rows) == [V3, ULTRA]  # Whisper has no card
    assert (rows[V3]["active"], rows[V3]["state"], rows[V3]["size"]) == (True, "ready", "~670 MB")
    assert (rows[ULTRA]["active"], rows[ULTRA]["state"], rows[ULTRA]["size"]) == (False, "missing", "~670 MB")
    ultra = rows[ULTRA]  # device "cpu": no container either
    assert (ultra["runs"], ultra["optional_container"], ultra["speakers"]) == ("local", False, "fallback")
    assert rows[V3]["optional_container"] is False


def test_without_an_nvidia_gpu_a_source_run_promises_no_speaker_fallback(db, session_factory, cpu_pc, monkeypatch):
    """`fallback_available` says yes from source; the container cannot start without a GPU."""
    _on_disk(monkeypatch, {V3: True, ULTRA: True})
    rows = _rows(_api(db, session_factory, _Engine(), model=V3, device="cpu"))
    assert (rows[ULTRA]["speakers"], rows[V3]["speakers"]) == ("none", "none")
    assert rows[ULTRA]["optional_container"] is False
    assert "needs the Parakeet TDT 0.6B GPU container" in rows[ULTRA]["speakers_note"]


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


@pytest.mark.parametrize("active", [True, False])
def test_on_a_gpu_pc_without_its_container_ultra_runs_on_the_cpu_and_may_get_one(
    db, session_factory, gpu_pc, monkeypatch, active
):
    _on_disk(monkeypatch, {V3: True, ULTRA: True})
    model = ULTRA if active else V3
    ultra = _rows(_api(db, session_factory, _Engine(model), model=model, device="auto"))[ULTRA]
    assert (ultra["runs"], ultra["optional_container"], ultra["speakers"]) == ("local", True, "fallback")


@pytest.mark.parametrize("copy", [True, False])
def test_ultra_on_its_container_says_so_and_detects_speakers_itself(db, session_factory, gpu_pc, monkeypatch, copy):
    _on_disk(monkeypatch, {V3: True, ULTRA: copy})
    engine = _Engine(ULTRA, on_server=True)
    rows = _rows(_api(db, session_factory, engine, model=ULTRA, device="cuda"))
    ultra = rows[ULTRA]
    assert (ultra["runs"], ultra["backup"], ultra["optional_container"]) == ("docker", True, False)
    assert (ultra["speakers"], ultra["state"]) == ("own", "ready" if copy else "missing")


def test_v3_on_its_container_says_nothing_about_ultras(db, session_factory, gpu_pc, monkeypatch):
    _on_disk(monkeypatch, {V3: True, ULTRA: True})
    rows = _rows(_api(db, session_factory, _Engine(V3, on_server=True), model=V3, device="auto"))
    assert (rows[V3]["runs"], rows[ULTRA]["runs"]) == ("docker", "local")


def test_a_container_that_gave_up_is_named_on_its_own_card(db, session_factory, gpu_pc, monkeypatch):
    _on_disk(monkeypatch, {V3: True, ULTRA: True})
    engine = _Engine(ULTRA, error="out of memory")
    rows = _rows(_api(db, session_factory, engine, model=ULTRA, device="auto"))
    assert (rows[ULTRA]["container_error"], rows[V3]["container_error"]) == ("out of memory", None)


def test_ultra_runs_on_the_cpu_on_a_gpu_pc_and_v3_there_has_a_backup_copy_to_download(
    db, session_factory, gpu_pc, monkeypatch
):
    _on_disk(monkeypatch, {V3: False, ULTRA: False})
    rows = _rows(_api(db, session_factory, _Engine(ULTRA), model=ULTRA, device="auto"))
    assert (rows[ULTRA]["runs"], rows[ULTRA]["state"], rows[ULTRA]["hardware"]) == ("local", "missing", "gpu")
    # Its container fetches v3, but a switch to it with engine "auto" also wants the CPU copy for when it is down.
    assert (rows[V3]["runs"], rows[V3]["backup"], rows[V3]["state"], rows[V3]["speakers"]) == (
        "docker",
        True,
        "missing",
        "own",
    )


def _installed(monkeypatch, api, *, server: bool, pro: bool | None):
    monkeypatch.setattr("nexusvox.dashboard.api_models.is_frozen", lambda: True)
    monkeypatch.setattr("nexusvox.transcription.speaker_fallback.is_frozen", lambda: True)
    monkeypatch.setattr("nexusvox.transcription.speaker_fallback.cuda_available", lambda: True)
    monkeypatch.setattr(api, "_server_answers", lambda url, model_id: server)
    monkeypatch.setattr(api.extensions, "pro_licensed", lambda: pro)


def test_the_installed_app_without_a_server_shows_v3_on_the_cpu_with_a_copy_to_download(
    db, session_factory, gpu_pc, monkeypatch
):
    _on_disk(monkeypatch, {V3: False, ULTRA: True})
    api = _api(db, session_factory, _Engine(ULTRA), model=ULTRA, device="auto")
    _installed(monkeypatch, api, server=False, pro=None)
    row = _rows(api)[V3]
    assert (row["runs"], row["backup"], row["state"]) == ("local", False, "missing")
    # ... and the click is accepted: a switch to it would need this copy.
    started = []
    monkeypatch.setattr(md, "start", lambda model_id, load: started.append(model_id))
    assert "refused" not in api.start_model_download(V3) and started == [V3]


def test_a_v3_that_runs_on_the_cpu_for_lack_of_a_server_promises_no_speakers(db, session_factory, gpu_pc, monkeypatch):
    _on_disk(monkeypatch, {V3: True, ULTRA: True})
    api = _api(db, session_factory, _Engine(), model=V3, device="auto")
    _installed(monkeypatch, api, server=False, pro=None)
    rows = _rows(api)
    assert (rows[V3]["runs"], rows[V3]["speakers"]) == ("local", "none")
    assert rows[ULTRA]["optional_container"] is False  # the installed app ships no containers


def test_the_installed_app_names_pro_not_docker(db, session_factory, patch_api, monkeypatch):
    patch_api("cuda_available", lambda: True)  # the real `fallback_available`: no server answers, so no fallback
    from nexusvox.transcription.speaker_fallback import INSTALLED_APP_NOTICE, UNLICENSED_PRO_NOTICE

    _on_disk(monkeypatch, {V3: True, ULTRA: True})
    notes = {}
    for pro in (None, False, True):
        api = _api(db, session_factory, _Engine(), model=V3, device="auto")
        _installed(monkeypatch, api, server=False, pro=pro)
        notes[pro] = _rows(api)[ULTRA]["speakers_note"]
    assert notes == {None: INSTALLED_APP_NOTICE, False: UNLICENSED_PRO_NOTICE, True: ""}


def test_the_cards_use_the_cached_server_probe(db, session_factory, monkeypatch, patch_api):
    patch_api("cuda_available", lambda: True)
    _on_disk(monkeypatch, {V3: True, ULTRA: True})
    seen = []
    monkeypatch.setattr(
        "nexusvox.dashboard.api_models.fallback_available", lambda config, probe=None: seen.append(probe) or True
    )
    api = _api(db, session_factory, _Engine(), model=V3, device="cpu")
    _rows(api)
    assert seen == [api._server_answers]  # once per list, and never the blocking `probe_server`


# ── Downloading Ultra while v3 stays active ─────────────────────────────────────────────────────


def test_ultra_downloads_while_v3_stays_active_and_is_only_fetched_not_loaded(db, session_factory, gpu_pc, monkeypatch):
    _on_disk(monkeypatch, {V3: True, ULTRA: False})
    fetched, loaded = [], []
    monkeypatch.setattr(md, "fetch_pinned", lambda model_id: fetched.append(model_id) or object())
    monkeypatch.setattr(LocalParakeetTranscriber, "_load", classmethod(lambda cls, model_id: loaded.append(model_id)))
    api = _api(db, session_factory, _Engine(), model=V3, device="cpu")

    box = api.start_model_download(ULTRA)
    assert box["model"] == ULTRA and box["name"] == "Parakeet Ultra"
    assert _wait(ULTRA)["state"] == "ready"

    # Loading it beside v3 could fail for lack of memory after every file had arrived: it is only fetched and checked.
    assert (fetched, loaded) == ([ULTRA], [])
    assert api._config.inference.model == V3  # still the active model
    assert LocalParakeetTranscriber._entry(ULTRA).model is None


def test_a_model_onnx_asr_fetches_by_itself_is_loaded_to_be_fetched_and_not_kept(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        LocalParakeetTranscriber,
        "_load",
        classmethod(lambda cls, model_id: seen.setdefault("kept_while_loading", cls._entry(model_id).kept)),
    )
    LocalParakeetTranscriber.download_unloaded(V3)
    assert seen["kept_while_loading"] is False and LocalParakeetTranscriber._entry(V3).model is None
    LocalParakeetTranscriber.set_kept(V3, True)  # what a switch does (`keep_model`)
    assert LocalParakeetTranscriber._entry(V3).kept is True


def test_only_a_parakeet_model_can_be_downloaded_by_id(db, session_factory, gpu_pc, monkeypatch):
    _on_disk(monkeypatch, {V3: True})
    api = _api(db, session_factory, _Engine(), model=V3, device="cpu")
    assert "refused" in api.start_model_download(WHISPER)
    assert "refused" in api.start_model_download("custom-server")
    assert "refused" in api.start_model_download("no-such-model")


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
        for name in ("describeModelDownload", "describeModelDiskSize", "describeModelCard")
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
    "optional_container": False,
    "container_error": None,
    "speakers": "fallback",
    "fallback_name": "Parakeet TDT 0.6B",
    "progress": None,
    "error": None,
    "offline": False,
}


@needs_node
def test_a_card_before_the_download_says_where_ultra_runs_and_what_it_costs():
    got = _card({**ULTRA_ROW, "state": "missing"})
    assert got["lines"] == [
        "Runs on this PC's processor (CPU).",
        "Uploads and meetings with speaker detection run in Parakeet TDT 0.6B's container instead.",
    ]
    assert got["action"] == {"kind": "download", "label": "Download (~670 MB)"} and got["use"] is False


@needs_node
def test_a_card_whose_container_is_optional_says_that_it_can_have_one():
    got = _card({**ULTRA_ROW, "state": "ready", "optional_container": True})
    assert "or on the GPU while its own Docker container runs (optional" in got["lines"][0]
    assert got["lines"][1].endswith("run in that container, or else in Parakeet TDT 0.6B's.")
    failed = _card({**ULTRA_ROW, "state": "ready", "optional_container": True, "container_error": "no memory"})
    assert failed["lines"][1] == "Its Docker container could not get ready and was stopped: no memory."


@needs_node
def test_a_card_on_its_container_promises_nothing_about_v3s():
    row = {**ULTRA_ROW, "state": "ready", "active": True, "runs": "docker", "backup": True, "speakers": "own"}
    lines = _card(row)["lines"]
    assert len(lines) == 1 and lines[0].startswith("Runs in its Docker container on the GPU.")


@needs_node
def test_a_model_that_is_not_in_use_does_not_say_dictation_waits_for_it():
    got = _card({**ULTRA_ROW, "state": "missing"})
    assert got["status"] == {"state": "", "text": "○ Not downloaded yet."}
    active = _card({**ULTRA_ROW, "active": True, "state": "missing"})
    assert active["status"]["state"] == "warn" and "Dictation works once it is downloaded" in active["status"]["text"]


@needs_node
def test_a_downloading_card_shows_progress_and_offers_no_button():
    got = _card({**ULTRA_ROW, "state": "downloading", "progress": 42, "downloaded_mb": 281})
    assert got["status"]["text"] == "Downloading Parakeet Ultra... 42% (281 MB)"
    assert got["action"] is None and got["use"] is False


@needs_node
def test_a_failed_card_offers_retry_and_says_why():
    got = _card({**ULTRA_ROW, "state": "error", "error": "The download failed: no route"})
    assert got["status"] == {"state": "down", "text": "✕ The download failed: no route"}
    assert got["action"] == {"kind": "download", "label": "Retry"} and got["use"] is False


@needs_node
def test_a_downloaded_card_can_be_switched_to_and_the_active_one_cannot():
    ready = _card({**ULTRA_ROW, "state": "ready"})
    assert ready["status"]["state"] == "ok" and ready["action"] is None and ready["use"] is True
    active = _card({**ULTRA_ROW, "state": "ready", "active": True})
    assert active["status"]["text"].startswith("● In use") and active["action"] is None and active["use"] is False


V3_ROW = {
    **ULTRA_ROW,
    "id": V3,
    "name": "Parakeet TDT 0.6B",
    "speakers": "own",
    "speakers_note": "",
}


@needs_node
def test_a_card_in_a_container_names_the_optional_copy_and_can_still_be_used_without_it():
    got = _card({**V3_ROW, "runs": "docker", "state": "none"})
    assert got["lines"] == ["Runs in its Docker container on the GPU."] and got["status"] is None and got["use"]
    backup = _card({**V3_ROW, "runs": "docker", "backup": True, "state": "missing"})
    assert "While the container is not running" in backup["lines"][0] and "optional, ~670 MB" in backup["lines"][0]
    assert backup["action"]["kind"] == "download" and backup["use"] is True  # the copy is not a condition
    active = _card({**V3_ROW, "active": True, "runs": "docker", "backup": True, "state": "ready"})
    assert "for when the container is down" in active["status"]["text"]


@needs_node
def test_no_server_says_how_to_get_dictation_back():
    got = _card({**V3_ROW, "active": True, "runs": "no_server", "state": "none"})
    assert "Compute Device to CPU under Settings > Advanced, then restart NexusVox" in got["lines"][0]


@needs_node
def test_the_speaker_line_is_the_servers_note_and_goes_when_there_is_none():
    note = "Speaker separation comes with NexusVox Pro; no labels."
    got = _card({**ULTRA_ROW, "state": "ready", "speakers": "none", "speakers_note": note})
    assert got["lines"][-1] == note
    licensed = _card({**ULTRA_ROW, "state": "ready", "speakers": "none", "speakers_note": ""})
    assert len(licensed["lines"]) == 1  # nothing to say: Pro asks for the speaker count itself
    assert len(_card({**V3_ROW, "runs": "docker", "state": "none"})["lines"]) == 1


def test_a_switch_that_ends_in_an_error_redraws_the_cards():
    branch = MODELS_JS[MODELS_JS.index('} else if (data.status === "error") {') :]
    branch = branch[: branch.index('} else if (data.status === "idle"')]
    assert "loadModelSwitcher();" in branch
