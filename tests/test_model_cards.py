"""Settings > Models: one "Speech model" list on top, and under it the cards of the model chosen there: both Parakeet
models with their state, size and progress (Ultra downloads while v3 stays active), Whisper's card, or the custom
server's. The page says where a model runs (its container, or the CPU) and where speaker jobs run. Nothing here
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

CPU_LINE = "Speaker detection on the CPU: with NexusVox Pro."
DOCKER_LINE = "Speaker detection on an NVIDIA GPU: up to 4 people, with the Docker container."
GPU_SERVER_LINE = "Speaker detection on an NVIDIA GPU: up to 4 people, on the GPU server."
V3 = "parakeet-tdt-0.6b"
ULTRA = "parakeet-tdt-0.6b-ultra"
WHISPER = "whisper-large-v3-turbo"
CUSTOM = "custom-server"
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

    assert list(rows) == [ULTRA, V3, WHISPER, CUSTOM]  # the recommended one first
    assert [row["kind"] for row in rows.values()] == ["parakeet", "parakeet", "whisper", "custom"]
    assert (rows[V3]["active"], rows[V3]["state"], rows[V3]["size"]) == (True, "ready", "~670 MB")
    assert (rows[ULTRA]["active"], rows[ULTRA]["state"], rows[ULTRA]["size"]) == (False, "missing", "~670 MB")
    ultra = rows[ULTRA]  # device "cpu": no container either
    assert (ultra["runs"], ultra["optional_container"]) == ("local", False)
    assert ultra["speaker_lines"] == rows[V3]["speaker_lines"] == [CPU_LINE, DOCKER_LINE]  # v3's container is started
    assert rows[V3]["optional_container"] is False


def test_without_an_nvidia_gpu_a_source_run_promises_no_speaker_fallback(db, session_factory, cpu_pc, monkeypatch):
    """`fallback_available` says yes from source; the container cannot start without a GPU."""
    _on_disk(monkeypatch, {V3: True, ULTRA: True})
    rows = _rows(_api(db, session_factory, _Engine(), model=V3, device="cpu"))
    assert rows[ULTRA]["speaker_lines"] == rows[V3]["speaker_lines"] == [CPU_LINE]
    assert rows[ULTRA]["optional_container"] is False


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
    assert (ultra["runs"], ultra["optional_container"]) == ("local", True)
    assert ultra["speaker_lines"] == [CPU_LINE, DOCKER_LINE]


@pytest.mark.parametrize("copy", [True, False])
def test_ultra_on_its_container_says_so_and_detects_speakers_itself(db, session_factory, gpu_pc, monkeypatch, copy):
    _on_disk(monkeypatch, {V3: True, ULTRA: copy})
    engine = _Engine(ULTRA, on_server=True)
    rows = _rows(_api(db, session_factory, engine, model=ULTRA, device="cuda"))
    ultra = rows[ULTRA]
    assert (ultra["runs"], ultra["backup"], ultra["optional_container"]) == ("docker", True, False)
    assert (ultra["speaker_lines"], ultra["state"]) == ([CPU_LINE, DOCKER_LINE], "ready" if copy else "missing")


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
    assert (rows[V3]["runs"], rows[V3]["backup"], rows[V3]["state"]) == ("docker", True, "missing")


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
    monkeypatch.setattr("nexusvox.dashboard.api_models.fallback_available", lambda config, probe=None: False)
    api = _api(db, session_factory, _Engine(), model=V3, device="auto")
    _installed(monkeypatch, api, server=False, pro=None)
    rows = _rows(api)
    assert (rows[V3]["runs"], rows[V3]["speaker_lines"]) == ("local", [CPU_LINE])
    assert rows[ULTRA]["optional_container"] is False  # the installed app ships no containers


def test_the_installed_app_names_pro_not_docker(db, session_factory, patch_api, monkeypatch):
    patch_api("cuda_available", lambda: True)  # the real `fallback_available`: no server answers, so no fallback
    _on_disk(monkeypatch, {V3: True, ULTRA: True})
    notes = {}
    for pro in (None, False, True):
        api = _api(db, session_factory, _Engine(), model=V3, device="auto")
        _installed(monkeypatch, api, server=False, pro=pro)
        notes[pro] = _rows(api)[ULTRA]["speaker_lines"]
    assert notes == {
        None: [CPU_LINE],
        False: ["Speaker detection on the CPU: needs a valid NexusVox Pro licence."],
        True: ["Speaker detection on the CPU: included in your NexusVox Pro."],  # no offer to someone who has it
    }


def test_the_cards_use_the_cached_server_probe(db, session_factory, monkeypatch, patch_api):
    patch_api("cuda_available", lambda: True)
    _on_disk(monkeypatch, {V3: True, ULTRA: True})
    seen = []
    monkeypatch.setattr(
        "nexusvox.dashboard.api_models.fallback_available", lambda config, probe=None: seen.append(probe) or True
    )
    monkeypatch.setattr("nexusvox.dashboard.api_models.is_frozen", lambda: True)  # only there a server is asked
    api = _api(db, session_factory, _Engine(), model=V3, device="cpu")
    rows = _rows(api)
    assert seen == [api._server_answers]  # once per list, and never the blocking `probe_server`
    assert rows[V3]["speaker_lines"][-1] == GPU_SERVER_LINE


@pytest.mark.parametrize(
    ("kind", "frozen", "cuda", "server", "expected"),
    [
        ("installed, no GPU server", True, True, False, [CPU_LINE]),
        ("installed, a GPU server answers", True, True, True, [CPU_LINE, GPU_SERVER_LINE]),
        ("source, no NVIDIA GPU", False, False, False, [CPU_LINE]),
        ("source with an NVIDIA GPU", False, True, False, [CPU_LINE, DOCKER_LINE]),
    ],
)
def test_the_info_tells_speaker_detection_on_the_cpu_and_on_the_gpu_apart_on_every_kind_of_pc(
    db, session_factory, monkeypatch, patch_api, kind, frozen, cuda, server, expected
):
    patch_api("cuda_available", lambda: cuda)
    monkeypatch.setattr("nexusvox.dashboard.api_models.is_frozen", lambda: frozen)
    monkeypatch.setattr("nexusvox.transcription.speaker_fallback.is_frozen", lambda: frozen)
    monkeypatch.setattr("nexusvox.transcription.speaker_fallback.cuda_available", lambda: cuda)
    monkeypatch.setattr("nexusvox.dashboard.api_models.resolve_device", lambda d: "cpu")
    _on_disk(monkeypatch, {V3: True, ULTRA: True})
    for active in (V3, ULTRA):
        api = _api(db, session_factory, _Engine(active), model=active, device="cpu")
        monkeypatch.setattr(api, "_server_answers", lambda url, model_id: server)
        for row in api.get_model_downloads():
            wanted = expected if row["kind"] == "parakeet" else []  # Whisper's and the server's cards say nothing
            assert row["speaker_lines"] == wanted, (kind, active, row["id"])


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


def test_only_a_model_with_a_copy_on_this_pc_can_be_downloaded_by_id(db, session_factory, gpu_pc, monkeypatch):
    _on_disk(monkeypatch, {V3: True, WHISPER: False})
    fetched = []
    monkeypatch.setattr(md, "fetch_files", lambda model_id: fetched.append(model_id))
    api = _api(db, session_factory, _Engine(), model=V3, device="cpu")
    assert "refused" in api.start_model_download(CUSTOM)
    assert "refused" in api.start_model_download("no-such-model")
    # Whisper on the processor: its files, not loaded beside the active model.
    assert "refused" not in api.start_model_download(WHISPER)
    assert _wait(WHISPER)["state"] == "ready" and fetched == [WHISPER]
    # On a GPU Whisper runs in its container alone: no copy here to download.
    gpu = _api(db, session_factory, _Engine(), model=V3, device="auto")
    assert "refused" in gpu.start_model_download(WHISPER)


def test_the_routes(flask_client):
    rows = flask_client.get("/api/models/downloads").get_json()
    assert [row["id"] for row in rows] == [ULTRA, V3, WHISPER, CUSTOM]
    refused = flask_client.post("/api/models/download", json={"model": CUSTOM})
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
    "badge": "Recommended",
    "summary": "Fewer mistakes, especially in longer speech.",
    "recommended": True,
    "size": "~670 MB",
    "docker_possible": False,
    "runs": "local",
    "backup": False,
    "active": False,
    "optional_container": False,
    "container_error": None,
    "speaker_lines": ["Speaker detection on the CPU: with NexusVox Pro."],
    "progress": None,
    "error": None,
    "offline": False,
}
V3_ROW = {
    **ULTRA_ROW,
    "id": V3,
    "name": "Parakeet v3",
    "badge": "Previous version",
    "summary": "The earlier model, about 670 MB.",
    "recommended": False,
}
SOURCE_GPU = {"docker_possible": True}  # a source install with an NVIDIA GPU: the only PC that names Docker


@needs_node
def test_a_card_shows_its_name_badge_sentence_and_state_and_nothing_technical_in_the_open():
    got = _card({**ULTRA_ROW, "state": "missing"})
    assert (got["badge"], got["summary"]) == ("Recommended", "Fewer mistakes, especially in longer speech.")
    assert got["state"] == {"state": "", "text": "Not downloaded"} and got["problem"] is None
    assert got["action"] == {"kind": "download", "label": "Download"} and got["use"] is False
    visible = " ".join([got["badge"], got["summary"], got["state"]["text"], got["action"]["label"]])
    assert not any(word in visible for word in ("Docker", "container", "CPU", "speaker"))
    # Where it runs, speakers and the size are behind the (i).
    assert got["details"][0] == "Runs on this PC's processor (CPU)."
    assert got["details"][-1] == "Download size: ~670 MB."


@needs_node
def test_the_card_states_in_use_on_this_pc_not_downloaded_progress_and_failure():
    state = lambda **kw: _card({**V3_ROW, **kw})["state"]  # noqa: E731
    assert state(state="ready", active=True) == {"state": "ok", "text": "In use"}
    assert state(state="ready") == {"state": "ok", "text": "On this PC"}
    assert state(state="missing") == {"state": "", "text": "Not downloaded"}
    assert state(state="downloading", progress=42, downloaded_mb=281)["text"] == "Downloading... 42% · 281 MB"
    assert state(state="downloading")["text"] == "Downloading..."
    assert state(state="error", error="x") == {"state": "down", "text": "Download failed"}
    # A model on its server, or whose copy is only a backup, can be used at once.
    assert state(state="none", runs="docker") == {"state": "", "text": "Ready to use"}
    assert state(state="none", runs="docker", active=True)["text"] == "In use"
    assert state(state="missing", runs="docker", backup=True)["text"] == "Ready to use"


@needs_node
def test_a_downloading_card_shows_progress_and_offers_no_button():
    got = _card({**ULTRA_ROW, "state": "downloading", "progress": 42, "downloaded_mb": 281})
    assert got["state"]["text"] == "Downloading... 42% · 281 MB" and got["problem"] is None
    assert got["action"] is None and got["use"] is False
    figures = {"phase": "downloading", "progress": 64, "downloaded_mb": 418, "total_mb": 652, "speed": 14_900_000}
    got = _card({**ULTRA_ROW, "state": "downloading", **figures})
    assert got["state"]["text"] == "Downloading... 64% · 418 of 652 MB · 14.9 MB/s"
    got = _card({**ULTRA_ROW, "state": "downloading", **figures, "stalled": True})
    assert got["state"]["text"] == "Downloading... 64% · 418 of 652 MB"
    assert got["problem"] == {"state": "", "text": "Still trying, the connection is slow right now."}


@needs_node
def test_a_failed_card_offers_retry_and_keeps_the_reason_in_one_plain_sentence():
    got = _card({**ULTRA_ROW, "state": "error", "error": "The download failed: no route"})
    assert got["problem"] == {"state": "down", "text": "✕ The download failed: no route"}
    assert got["action"] == {"kind": "download", "label": "Retry"} and got["use"] is False


@needs_node
def test_a_model_that_is_not_in_use_does_not_say_dictation_waits_for_it():
    assert _card({**ULTRA_ROW, "state": "missing"})["problem"] is None
    active = _card({**ULTRA_ROW, "active": True, "state": "missing"})
    assert active["problem"] == {"state": "warn", "text": "Download it, then dictation works."}


@needs_node
def test_a_downloaded_card_can_be_switched_to_and_the_active_one_cannot():
    ready = _card({**ULTRA_ROW, "state": "ready"})
    assert ready["state"]["state"] == "ok" and ready["action"] is None and ready["use"] is True
    active = _card({**ULTRA_ROW, "state": "ready", "active": True})
    assert active["state"]["text"] == "In use" and active["action"] is None and active["use"] is False


@needs_node
def test_docker_is_named_only_on_a_source_install_with_a_gpu():
    optional = {**ULTRA_ROW, "state": "ready", "optional_container": True, "container_error": "no memory"}
    on_gpu = _card({**optional, **SOURCE_GPU})
    assert "or on the GPU while its own Docker container runs (optional" in on_gpu["details"][0]
    assert on_gpu["problem"] == {
        "state": "down",
        "text": "✕ Its Docker container could not get ready and was stopped: no memory.",
    }
    backup = _card({**V3_ROW, **SOURCE_GPU, "runs": "docker", "backup": True, "state": "missing"})
    assert backup["details"][0] == "Runs in its Docker container on the GPU."
    assert "While the container is not running" in backup["details"][1] and "(optional, ~670 MB" in backup["details"][1]
    assert backup["action"]["kind"] == "download" and backup["use"] is True  # the copy is not a condition


@needs_node
@pytest.mark.parametrize(
    "row",
    [
        {"runs": "local", "state": "missing"},  # installed or CPU-only PC: in-process
        {"runs": "local", "state": "ready", "speaker_lines": [CPU_LINE]},
        {"runs": "docker", "state": "none", "backup": False, "speaker_lines": [CPU_LINE, GPU_SERVER_LINE]},
        {"runs": "docker", "state": "missing", "backup": True, "speaker_lines": [CPU_LINE, GPU_SERVER_LINE]},
        {"runs": "no_server", "state": "none"},
        {"runs": "local", "state": "ready", "speaker_lines": [CPU_LINE, GPU_SERVER_LINE], "optional_container": True},
        # The installed app on an NVIDIA PC: a server answers and the CPU copy is on disk (Delete says what it costs).
        {"runs": "docker", "state": "ready", "backup": True, "delete_needs_docker": True, "disk_bytes": 670_000_000},
    ],
)
def test_no_docker_words_anywhere_on_a_pc_that_cannot_use_docker(row):
    for base in (V3_ROW, ULTRA_ROW):
        got = _card({**base, "docker_possible": False, "active": True, **row})
        words = [got["badge"], got["summary"], got["state"]["text"], *got["details"]]
        words += [got["problem"]["text"]] if got["problem"] else []
        words += [got["remove"]["ask"], got["remove"]["label"]]
        assert not any(w in text for text in words for w in ("Docker", "container", "built it")), words


@needs_node
def test_no_server_keeps_one_plain_sentence_on_the_card_that_says_how_to_get_dictation_back():
    got = _card({**V3_ROW, "active": True, "runs": "no_server", "state": "none"})
    assert got["state"] == {"state": "down", "text": "In use · Not working"}
    assert got["problem"]["text"] == (
        "✕ No GPU server is answering. Set Compute Device to CPU under Settings > Advanced, then restart NexusVox."
    )


@needs_node
def test_the_speaker_lines_are_the_servers_and_stand_between_where_it_runs_and_the_size():
    got = _card({**ULTRA_ROW, **SOURCE_GPU, "state": "ready", "speaker_lines": [CPU_LINE, DOCKER_LINE]})
    assert got["details"][1:3] == [CPU_LINE, DOCKER_LINE]
    assert not any("run in" in line or "or else" in line for line in got["details"])
    assert len(_card({**V3_ROW, "runs": "docker", "state": "none", "speaker_lines": []})["details"]) == 2


@needs_node
def test_the_size_on_disk_is_behind_the_info_once_the_model_is_on_this_pc():
    got = _card({**V3_ROW, "state": "ready", "disk_bytes": 670_000_000})
    assert got["details"][-1] == "The copy on this PC takes 670 MB."


def test_a_switch_that_ends_in_an_error_redraws_the_cards():
    branch = MODELS_JS[MODELS_JS.index('} else if (data.status === "error") {') :]
    branch = branch[: branch.index('} else if (data.status === "idle"')]
    assert "refreshSpeechModels();" in branch


# ── Names, the recommended model first, where Docker may be named ───────────────────────────────


def test_the_interface_names_are_parakeet_ultra_and_parakeet_v3_and_ids_stay():
    from nexusvox.config import MODEL_REGISTRY

    assert (
        MODEL_REGISTRY[V3]["display_name"] == "Parakeet v3"
        and MODEL_REGISTRY[ULTRA]["display_name"] == "Parakeet Ultra"
    )
    assert MODEL_REGISTRY[V3]["hf_name"] == "nvidia/parakeet-tdt-0.6b-v3"  # stored with every dictation: unchanged
    shown = HTML + MODELS_JS + (STATIC / "dashboard-setup.js").read_text(encoding="utf-8")
    assert "Parakeet TDT 0.6B" not in shown


def test_the_recommended_model_is_the_one_the_config_template_gives_a_new_install(
    db, session_factory, cpu_pc, monkeypatch
):
    import nexusvox.config as config

    _on_disk(monkeypatch, {V3: True, ULTRA: True})
    api = _api(db, session_factory, _Engine(), model=V3, device="cpu")
    parakeet = lambda: [r for r in api.get_model_downloads() if r["kind"] == "parakeet"]  # noqa: E731
    rows = parakeet()
    assert config.recommended_model() == ULTRA and [r["id"] for r in rows] == [ULTRA, V3]
    assert [(r["recommended"], r["badge"]) for r in rows] == [(True, "Recommended"), (False, "Previous version")]
    assert rows[0]["summary"] == "Fewer mistakes, especially in longer speech."
    assert rows[1]["summary"] == "The earlier model, about 670 MB."

    # The template's `model` line alone decides it: the cards follow another one.
    template = config.EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8").replace(
        f'model = "{ULTRA}"\n', f'model = "{V3}"\n'
    )
    monkeypatch.setattr(config, "_read_text", lambda path: template)
    rows = parakeet()
    assert [r["id"] for r in rows] == [V3, ULTRA]
    assert [(r["recommended"], r["badge"]) for r in rows] == [(True, "Recommended"), (False, "Newer version")]
    assert rows[0]["summary"] == "Fast and reliable, 25 European languages. About 670 MB."


def test_a_template_that_cannot_be_read_or_names_no_model_recommends_the_default(monkeypatch):
    import nexusvox.config as config

    monkeypatch.setattr(config, "_read_text", lambda path: '[inference]\nmodel = "gone"\n')
    assert config.recommended_model() == config.DEFAULT_MODEL
    monkeypatch.setattr(config, "_read_text", lambda path: "not [ toml")
    assert config.recommended_model() == config.DEFAULT_MODEL


@pytest.mark.parametrize(
    ("kind", "frozen", "cuda", "docker"),
    [
        ("installed on a CPU PC", True, False, False),
        ("installed with an NVIDIA GPU", True, True, False),
        ("a source run on a CPU PC", False, False, False),
        ("a source run with Docker", False, True, True),
    ],
)
def test_the_rows_say_whether_docker_may_be_named_on_the_three_kinds_of_pc(
    db, session_factory, monkeypatch, patch_api, kind, frozen, cuda, docker
):
    patch_api("cuda_available", lambda: cuda)
    monkeypatch.setattr("nexusvox.dashboard.api_models.is_frozen", lambda: frozen)
    monkeypatch.setattr("nexusvox.dashboard.api_models.fallback_available", lambda config, probe=None: True)
    monkeypatch.setattr("nexusvox.dashboard.api_models.resolve_device", lambda d: "cuda" if cuda else "cpu")
    _on_disk(monkeypatch, {V3: True, ULTRA: False})
    api = _api(db, session_factory, _Engine(), model=V3, device="auto")
    monkeypatch.setattr(api, "_server_answers", lambda url, model_id: cuda)  # a GPU server answers where there is a GPU
    monkeypatch.setattr(api.extensions, "pro_licensed", lambda: None)
    for row in api.get_model_downloads():
        assert row["docker_possible"] is docker, kind
        if not docker:
            text = " ".join([row["badge"], row["summary"], *row["speaker_lines"]])
            assert "Docker" not in text and "container" not in text, (kind, text)


def test_the_list_holds_every_model_the_recommended_one_first_each_with_the_kind_of_its_card(
    db, session_factory, cpu_pc
):
    models = _api(db, session_factory, _Engine(), model=V3, device="cpu").get_available_models()
    assert [m["id"] for m in models] == [ULTRA, V3, WHISPER, CUSTOM]
    assert [m["name"] for m in models] == ["Parakeet Ultra", "Parakeet v3", "Whisper Large V3 Turbo", "Custom server"]
    assert [m["kind"] for m in models] == ["parakeet", "parakeet", "whisper", "custom"]
    assert [m["recommended"] for m in models] == [True, False, False, False]


# ── The page ────────────────────────────────────────────────────────────────────────────────────


def test_the_speech_model_list_sits_above_the_cards_and_the_info_is_a_button_with_a_tooltip():
    card = HTML[HTML.index('id="settings-card-models"') : HTML.index('id="llm-model-title"')]
    assert card.index('id="speech-model-row"') < card.index('id="model-select"') < card.index('id="model-cards"')
    assert 'aria-label="Speech model"' in card
    assert "Other models" not in card and "other-models" not in card and 'id="model-download"' not in card
    assert (
        'id="model-caution"' in HTML and 'id="model-caution" hidden' in HTML
    )  # the Docker note waits for a PC with Docker
    # The (i) takes keyboard focus (a button), names the model, points at its text, and opens on hover and on focus.
    assert 'parts.tip = add(tip, "button", "info-tip-btn")' in MODELS_JS and 'role", "tooltip"' in MODELS_JS
    assert "aria-describedby" in MODELS_JS and "More about ${d.name}" in MODELS_JS
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert (
        ".info-tip:not(.closed):hover .info-tip-text" in css
        and ".info-tip:not(.closed):focus-within .info-tip-text" in css
    )


def test_a_switch_from_a_card_and_from_the_list_end_in_the_same_function():
    assert "switchModel(id);" in MODELS_JS[MODELS_JS.index("const modelCards = mountModelCards") :][:400]
    handler = MODELS_JS[MODELS_JS.index('modelSelect.addEventListener("change"') :][:400]
    assert "switchesOnChoice(" in handler and "switchModel(id);" in handler  # only a model that can run now
    load = MODELS_JS[MODELS_JS.index("async function loadModelSwitcher") :][:900]
    assert "models.map(" in load and "Choose another model" not in MODELS_JS  # every model, no "Choose" line


@needs_node
def test_the_cards_are_drawn_in_the_order_of_the_rows_with_badge_state_sentence_and_info():
    from test_dashboard_fixes_js import FAKE_DOM, run

    core = (STATIC / "dashboard-core.js").read_text(encoding="utf-8")
    pieces = [re.search(r"^function setStatus\(.*?^}\n", core, re.S | re.M).group(0)]
    pieces += [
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
            "mountModelCards",
        )
    ]
    rows = [
        {
            **ULTRA_ROW,
            "state": "ready",
            "active": True,
            "disk_bytes": 670_000_000,
            "delete_blocked": "",
            "delete_needs_docker": False,
        },
        {**V3_ROW, "state": "missing", "disk_bytes": 0},
    ]
    script = (
        FAKE_DOM.replace("const fetch =", "var fetch =")
        + "const MODEL_DOWNLOAD_POLL_MS = 1000, MODEL_DOWNLOAD_RETRY_MAX_MS = 10000, MODEL_DELETE_RECHECK_MS = 3000;\n"
        + 'function postSetting() {}\nlet modelSpecs = {};\nconst STATUS_STATES = ["ok", "warn", "down"];\n'
        + "".join(pieces)
        + f"""
    page([["cards"], ["model-download"], ["model-caution", "p"]]);
    fetch = async () => ({{ json: async () => {json.dumps(rows)} }});
    const cards = mountModelCards(document.getElementById("cards"));
    (async () => {{
      await cards.refresh();
      const all = (el) => el.children.flatMap((c) => [c, ...all(c)]);
      out(document.getElementById("cards").children.map((card) => ({{
        id: card.dataset.model,
        active: card.classList.contains("active"),
        parts: all(card)
          .filter((el) => /model-card-(name|badge|state|summary)|info-tip-text/.test(el.className))
          .map((el) => [el.className.match(/model-card-\\w+|info-tip-text/)[0], el.textContent]),
        buttons: all(card)
          .filter((el) => el.tagName === "BUTTON" && !el.hidden && !el.className.includes("info-tip"))
          .map((b) => b.textContent),
      }})));
    }})();
    """
    )
    cards = run(script)
    assert [c["id"] for c in cards] == [ULTRA, V3] and [c["active"] for c in cards] == [True, False]
    ultra = {p[0]: p[1] for p in cards[0]["parts"]}
    assert ultra["model-card-name"] == "Parakeet Ultra" and ultra["model-card-badge"] == "Recommended"
    assert ultra["model-card-state"] == "In use" and ultra["model-card-summary"].startswith("Fewer mistakes")
    assert "Runs on this PC's processor (CPU)." in ultra["info-tip-text"]
    assert cards[0]["buttons"] == ["Delete"]  # in use: nothing else to click
    v3 = {p[0]: p[1] for p in cards[1]["parts"]}
    assert (v3["model-card-badge"], v3["model-card-state"]) == ("Previous version", "Not downloaded")
    assert cards[1]["buttons"] == ["Download"]  # a switch to a model that is not on this PC would only wait


# ── Review fixes ────────────────────────────────────────────────────────────────────────────────


@needs_node
def test_the_model_in_use_says_so_while_it_downloads_fails_or_has_no_server():
    state = lambda **kw: _card({**V3_ROW, "active": True, **kw})["state"]  # noqa: E731
    assert state(state="downloading", progress=42)["text"] == "In use · Downloading... 42%"
    assert state(state="error", error="x") == {"state": "down", "text": "In use · Download failed"}
    assert state(state="missing")["text"] == "In use · Not downloaded"
    assert state(state="missing", runs="docker", backup=True)["text"] == "In use"
    assert "In use" not in _card({**V3_ROW, "state": "error", "error": "x"})["state"]["text"]  # not the active one


@needs_node
def test_the_delete_question_names_the_gpu_server_where_docker_cannot_be_used():
    row = {**V3_ROW, "active": True, "state": "ready", "disk_bytes": 670_000_000, "delete_needs_docker": True}
    assert _card(row)["remove"]["ask"].endswith("Dictation then needs the GPU server.")
    assert _card({**row, **SOURCE_GPU})["remove"]["ask"].endswith("Dictation then needs the Docker container.")


def test_the_speech_model_choice_is_one_block_the_settings_search_finds_as_a_whole():
    card = HTML[HTML.index('id="settings-card-models"') : HTML.index('id="llm-model-title"')]
    block = card[card.index('id="speech-model-block"') :]
    for part in ('id="speech-model-row"', 'id="model-select"', 'id="model-switch-status"', 'id="model-cards"'):
        assert part in block
    assert "<h3>Speech model</h3>" in block and "Transcription" in block  # both words find it
    # A direct child of the card (the search filters those): it shows or hides as one.
    assert card.index('id="speech-model-block"') < card.index('id="model-cards"')
    assert (
        card[: card.index('id="speech-model-block"')].count("<div")
        == card[: card.index('id="speech-model-block"')].count("</div>") + 1
    )


def test_a_switch_shows_the_model_it_goes_to_in_the_list_and_its_cards_below():
    switch = MODELS_JS[MODELS_JS.index("async function switchModel") :][:500]
    assert "showModelInSelect(id);" in switch
    shown = MODELS_JS[MODELS_JS.index("function showModelInSelect") :][:300]
    assert "modelCards.show(modelId);" in shown
    idle = MODELS_JS[MODELS_JS.index('data.status === "idle"') :][:700]
    assert "showModelInSelect(modelSelect.dataset.prev);" in idle  # done: the list and the cards show the new model


@needs_node
def test_the_info_closes_on_escape_by_hover_or_focus_and_opens_again_only_when_both_are_gone():
    from test_dashboard_fixes_js import FAKE_DOM, run

    core = (STATIC / "dashboard-core.js").read_text(encoding="utf-8")
    pieces = [re.search(r"^function setStatus\(.*?^}\n", core, re.S | re.M).group(0)]
    pieces += [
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
            "mountModelCards",
        )
    ]
    script = (
        FAKE_DOM.replace("const fetch =", "var fetch =")
        + "const MODEL_DOWNLOAD_POLL_MS = 1000, MODEL_DOWNLOAD_RETRY_MAX_MS = 10000, MODEL_DELETE_RECHECK_MS = 3000;\n"
        + 'function postSetting() {}\nlet modelSpecs = {};\nconst STATUS_STATES = ["ok", "warn", "down"];\n'
        + "".join(pieces)
        + f"""
    page([["cards"], ["model-download"], ["model-caution", "p"]]);
    fetch = async () => ({{ json: async () => [{json.dumps({**V3_ROW, "state": "ready"})}] }});
    const cards = mountModelCards(document.getElementById("cards"));
    const all = (el) => el.children.flatMap((c) => [c, ...all(c)]);
    (async () => {{
      await cards.refresh();
      const tip = all(document.getElementById("cards")).find((el) => el.className === "info-tip");
      const button = all(tip).find((el) => el.tagName === "BUTTON");
      const closed = () => tip.classList.contains("closed");
      const fire = (el, type, e = {{}}) => (el.listeners[type] || []).forEach((f) => f(e));
      const steps = [];
      fire(tip, "mouseenter");                                   // hover only
      fire(button, "keydown", {{ key: "Escape" }});
      steps.push(closed());                                      // Escape on the button closes it
      fire(button, "focus"); fire(tip, "mouseleave");            // the pointer leaves, focus stays
      steps.push(closed());                                      // still closed: focus remains
      fire(button, "blur");
      steps.push(closed());                                      // both gone: it may open again
      out(steps);
    }})();
    """
    )
    assert run(script) == [True, True, False]
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert ".info-tip-text::before" in css  # the strip that bridges the gap to the button
    assert 'document.addEventListener("keydown", closeOnEscape)' in MODELS_JS  # Escape while only hovering


# ── The cards follow what happens elsewhere on the page ─────────────────────────────────────────


def _cards_script(body: str) -> str:
    from test_dashboard_fixes_js import FAKE_DOM

    core = (STATIC / "dashboard-core.js").read_text(encoding="utf-8")
    pieces = [re.search(r"^function setStatus\(.*?^}\n", core, re.S | re.M).group(0)]
    pieces += [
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
            "mountModelCards",
        )
    ]
    return (
        FAKE_DOM.replace("const fetch =", "var fetch =")
        + "const MODEL_DOWNLOAD_POLL_MS = 1000, MODEL_DOWNLOAD_RETRY_MAX_MS = 10000, MODEL_DELETE_RECHECK_MS = 3000;\n"
        + 'function postSetting() {}\nlet modelSpecs = {};\nconst STATUS_STATES = ["ok", "warn", "down"];\n'
        + "".join(pieces)
        + body
    )


@needs_node
def test_the_cards_report_a_finished_download_a_deletion_and_another_model_in_use():
    from test_dashboard_fixes_js import run

    ultra = {**ULTRA_ROW, "active": True, "disk_bytes": 0, "delete_blocked": "", "delete_needs_docker": False}
    v3 = {**V3_ROW, "state": "ready", "disk_bytes": 670_000_000, "delete_blocked": "", "delete_needs_docker": False}
    answers = [
        [{**ultra, "state": "missing"}, v3],  # the page loaded before the setup's download
        [{**ultra, "state": "downloading", "progress": 40}, v3],
        [{**ultra, "state": "ready"}, v3],  # done: everything that shows the model follows
        [{**ultra, "state": "ready"}, v3],  # nothing new
        [{**ultra, "state": "ready", "active": False}, {**v3, "active": True}],  # switched elsewhere
        [{**ultra, "state": "missing", "active": False}, {**v3, "active": True}],  # deleted
    ]
    script = _cards_script(
        f"""
    page([["cards"], ["model-download"], ["model-caution", "p"]]);
    const answers = {json.dumps(answers)};
    let next = 0;
    fetch = async () => ({{ json: async () => answers[next++] }});
    const changes = [];
    const cards = mountModelCards(document.getElementById("cards"), {{ onChange: () => changes.push(next) }});
    const state = () => document.getElementById("cards").children[0].children
      .flatMap((c) => [c, ...c.children]).find((el) => el.className.includes("model-card-state")).textContent;
    (async () => {{
      const states = [];
      for (let i = 0; i < answers.length; i++) {{ await cards.refresh(); states.push(state()); }}
      out([changes, states]);
    }})();
    """
    )
    changes, states = run(script)
    assert changes == [3, 5, 6]
    assert states[0] == "In use · Not downloaded" and states[2] == "In use" and states[-1] == "Not downloaded"


@needs_node
def test_refreshing_the_speech_models_redraws_settings_and_the_home_tab_only_while_it_is_shown():
    from test_dashboard_fixes_js import FAKE_DOM, run

    script = (
        FAKE_DOM
        + re.search(r"^function refreshSpeechModels\(.*?^}\n", MODELS_JS, re.S | re.M).group(0)
        + """
    page([["tab-home", "section"]]);
    const calls = [];
    const modelSelect = { disabled: false };
    const loadModelSwitcher = async () => calls.push("list and cards");
    const modelCards = { refresh: () => calls.push("cards") };
    const loadHomeStatus = () => calls.push("home status");
    const refreshModelNote = () => calls.push("note");
    const steps = [];
    refreshSpeechModels(); steps.push(calls.splice(0));
    document.getElementById("tab-home").classList.add("active");
    refreshSpeechModels(); steps.push(calls.splice(0));
    modelSelect.disabled = true;  // a switch runs: its own poll redraws the list at its end
    refreshSpeechModels(); steps.push(calls.splice(0));
    out(steps);
    """
    )
    assert run(script) == [
        ["list and cards"],
        ["list and cards", "home status", "note"],
        ["cards", "home status", "note"],
    ]


def test_every_place_that_downloads_or_switches_refreshes_the_speech_models():
    setup = (STATIC / "dashboard-setup.js").read_text(encoding="utf-8")
    box = setup[setup.index("const setupModelDownload = mountModelDownload(") :][:500]
    assert "refreshSpeechModels();" in box and 'd.state === "downloading"' in box  # once it has ended
    assert "onChange: () => refreshSpeechModels()" in MODELS_JS
    poll = MODELS_JS[MODELS_JS.index("function pollModelStatus") :][:2600]
    assert poll.count("refreshSpeechModels();") == 3  # ready, error, idle
    # Opening Settings > Models, as a page or with the tab, and looking at the page again.
    assert 'if (id === "settings-card-models") refreshSpeechModels();' in MODELS_JS
    core = (STATIC / "dashboard-core.js").read_text(encoding="utf-8")
    assert 'typeof refreshSpeechModels === "function" && modelsPageIsOpen()' in core
    assert 'document.addEventListener("visibilitychange"' in MODELS_JS[MODELS_JS.index("function modelsPageIsOpen") :]
    # One switch poll at a time, also when the page is opened again during a download at start.
    assert "if (modelStatusPoll === null && status &&" in MODELS_JS


@needs_node
def test_a_refresh_from_elsewhere_keeps_the_notes_word_that_the_switch_is_done():
    from test_dashboard_fixes_js import run
    from test_model_note import NOTE, NOTE_JS, page_script

    script = (
        page_script()
        + NOTE_JS
        + f"""
    const loadHomeStatus = () => {{}}, loadModelSwitcher = async () => {{}}, refreshSpeechModels = () => {{}};
    page([["model-note", "section"]]);
    const host = document.getElementById("model-note");
    const note = {json.dumps(NOTE)};
    (async () => {{
      const steps = [];
      replies.set("/api/models/note", {{ ...note, state: "switching" }});
      await loadModelNote();
      replies.set("/api/models/note", {{ ...note, show: false, active: true }});
      await loadModelNote(); steps.push(host.hidden);
      refreshModelNote(); for (let i = 0; i < 20; i++) await null; steps.push(host.hidden);  // the cards' refresh
      await loadModelNote(); steps.push(host.hidden);  // Home opened again
      out(steps);
    }})();
    """
    )
    assert run(script) == [False, False, True]


# ── Whisper and the custom server ───────────────────────────────────────────────────────────────

WHISPER_ROW = {
    "id": WHISPER,
    "kind": "whisper",
    "name": "Whisper Large V3 Turbo",
    "badge": "",
    "summary": "99 languages. Much slower than Parakeet on the processor.",
    "recommended": False,
    "size": "~1.6 GB",
    "docker_possible": False,
    "runs": "local",
    "backup": False,
    "active": True,
    "optional_container": False,
    "container_error": None,
    "speaker_lines": [],
    "progress": None,
    "error": None,
    "offline": False,
    "disk_bytes": 0,
    "delete_blocked": "",
    "delete_needs_docker": False,
    "delete_stops_dictation": False,
}
CUSTOM_ROW = {
    **WHISPER_ROW,
    "id": CUSTOM,
    "kind": "custom",
    "name": "Custom server",
    "summary": "",
    "size": "",
    "runs": "custom",
    "state": "none",
    "server_url": "http://192.168.1.20:9000/v1/audio/transcriptions",
    "answers": True,
}


def test_whispers_row_on_the_processor_has_its_own_words_and_no_badge(db, session_factory, cpu_pc, monkeypatch):
    _on_disk(monkeypatch, {V3: True, WHISPER: False})
    row = _rows(_api(db, session_factory, _Engine(WHISPER), model=WHISPER, device="cpu"))[WHISPER]
    assert (row["kind"], row["active"], row["runs"], row["state"], row["size"]) == (
        "whisper",
        True,
        "local",
        "missing",
        "~1.6 GB",
    )
    assert row["badge"] == "" and row["summary"] == "99 languages. Much slower than Parakeet on the processor."
    assert row["speaker_lines"] == [] and row["delete_needs_docker"] is False


def test_whisper_on_a_gpu_runs_in_its_container_and_has_no_copy_here(db, session_factory, gpu_pc, monkeypatch):
    _on_disk(monkeypatch, {V3: True, WHISPER: True})
    # Not the model in use: what a switch to it would do on this GPU PC.
    row = _rows(_api(db, session_factory, _Engine(), model=V3, device="auto"))[WHISPER]
    assert (row["runs"], row["backup"], row["state"], row["disk_bytes"]) == ("docker", False, "none", 0)
    on_cpu = _rows(_api(db, session_factory, _Engine(), model=V3, device="cpu"))[WHISPER]
    assert (on_cpu["runs"], on_cpu["state"]) == ("local", "ready")


def test_the_custom_servers_row_names_its_address_and_asks_it_only_while_in_use(
    db, session_factory, cpu_pc, monkeypatch
):
    asked = []
    monkeypatch.setattr("nexusvox.dashboard.api_models.server_takes_connections", lambda url: asked.append(url) or True)
    url = "http://192.168.1.20:9000/v1/audio/transcriptions"
    api = _api(db, session_factory, _Engine(V3), model=V3, device="cpu")
    api._config.inference.custom.url = url
    row = _rows(api)[CUSTOM]
    assert (row["kind"], row["server_url"], row["answers"], row["state"], row["disk_bytes"]) == (
        "custom",
        url,
        None,
        "none",
        0,
    )
    assert asked == []  # not chosen: nothing is asked of the server
    api = _api(db, session_factory, _Engine(None), model=CUSTOM, device="cpu")
    api._config.inference.custom.url = url
    assert _rows(api)[CUSTOM]["answers"] is True and _rows(api)[CUSTOM]["answers"] is True
    assert asked == [url]  # once: the cards poll, the answer is kept for a few seconds


def test_a_server_that_takes_a_connection_answers_and_a_closed_port_does_not():
    import socket

    from nexusvox.dashboard.api_models import server_takes_connections

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        assert server_takes_connections(f"http://127.0.0.1:{port}/v1/audio/transcriptions") is True
        assert server_takes_connections(f"ws://127.0.0.1:{port}/v1/realtime") is True
    assert server_takes_connections(f"http://127.0.0.1:{port}/v1/audio/transcriptions", timeout=0.5) is False
    for bad in ("", "not a url", "http://host:notaport/x", "http:///nohost"):
        assert server_takes_connections(bad) is False


@needs_node
def test_whispers_card_has_no_badge_says_where_it_runs_and_offers_download_and_delete():
    got = _card({**WHISPER_ROW, "state": "missing"})
    assert got["badge"] == "" and got["summary"] == "99 languages. Much slower than Parakeet on the processor."
    assert got["state"]["text"] == "In use · Not downloaded"
    assert got["problem"] == {"state": "warn", "text": "Download it, then dictation works."}
    assert got["action"] == {"kind": "download", "label": "Download"} and got["use"] is False
    assert got["details"] == ["Runs on this PC's processor (CPU), inside NexusVox.", "Download size: ~1.6 GB."]
    assert not any("Docker" in line or "container" in line for line in got["details"])

    loading = _card({**WHISPER_ROW, "state": "downloading", "progress": 40, "downloaded_mb": 650, "total_mb": 1620,
                      "speed": 14_900_000})  # fmt: skip
    assert loading["state"]["text"] == "In use · Downloading... 40% · 650 of 1620 MB · 14.9 MB/s"

    ready = _card({**WHISPER_ROW, "state": "ready", "disk_bytes": 1_620_000_000, "delete_stops_dictation": True})
    assert ready["state"]["text"] == "In use" and ready["action"] is None and ready["use"] is False
    assert ready["remove"]["show"] is True and ready["remove"]["blocked"] == ""
    assert ready["remove"]["ask"] == (
        "Delete Whisper Large V3 Turbo from this PC? This frees 1.6 GB. You can download it again later. "
        "Dictation then waits until you download it again."
    )
    assert ready["details"][-1] == "The copy on this PC takes 1.6 GB."
    gpu = _card({**WHISPER_ROW, **SOURCE_GPU, "runs": "docker", "state": "none"})
    assert gpu["details"][0] == "Runs in its Docker container on the GPU." and gpu["state"]["text"] == "In use"


@needs_node
def test_the_custom_servers_card_shows_its_address_and_whether_it_answers_and_nothing_to_click():
    got = _card(CUSTOM_ROW)
    assert got["summary"] == "Your own server at http://192.168.1.20:9000/v1/audio/transcriptions"
    assert got["state"] == {"state": "ok", "text": "In use · Answers"} and got["problem"] is None
    assert (got["action"], got["use"], got["remove"]["show"], got["badge"]) == (None, False, False, "")
    down = _card({**CUSTOM_ROW, "answers": False})
    assert down["state"] == {"state": "down", "text": "In use · Not answering"}
    assert down["problem"]["text"] == "✕ The server does not answer. Check that it is running at this address."
    unset = _card({**CUSTOM_ROW, "server_url": "", "answers": None})
    assert unset["state"]["state"] == "down" and "[inference.custom]" in unset["problem"]["text"]
    assert _card({**CUSTOM_ROW, "active": False, "answers": None})["state"]["text"] == ""


def _shown(rows, chosen):
    helper = re.search(r"^function shownModelCards\(.*?^}\n", MODELS_JS, re.S | re.M).group(0)
    out = subprocess.run(
        ["node", "-e", f"{helper}\nconsole.log(JSON.stringify(shownModelCards({json.dumps(rows)}, "
         f"{json.dumps(chosen)}).map((d) => d.id)))"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )  # fmt: skip
    return json.loads(out.stdout)


@needs_node
def test_the_cards_shown_are_those_of_the_kind_chosen_in_the_list():
    rows = [
        {"id": ULTRA, "kind": "parakeet", "active": False},
        {"id": V3, "kind": "parakeet", "active": True},
        {"id": WHISPER, "kind": "whisper", "active": False},
        {"id": CUSTOM, "kind": "custom", "active": False},
    ]
    assert _shown(rows, V3) == _shown(rows, ULTRA) == [ULTRA, V3]  # both Parakeet cards, to compare and switch
    assert _shown(rows, WHISPER) == [WHISPER]
    assert _shown(rows, CUSTOM) == [CUSTOM]
    assert _shown(rows, None) == [ULTRA, V3]  # nothing chosen yet: the model in use
    assert _shown([{**r, "active": r["id"] == WHISPER} for r in rows], None) == [WHISPER]


@needs_node
def test_choosing_another_kind_in_the_list_swaps_the_cards_below_it():
    from test_dashboard_fixes_js import run

    rows = [
        {**ULTRA_ROW, "kind": "parakeet", "state": "ready", "active": True, "disk_bytes": 670_000_000},
        {**V3_ROW, "kind": "parakeet", "state": "missing", "disk_bytes": 0},
        {**WHISPER_ROW, "active": False, "state": "missing"},
        {**CUSTOM_ROW, "active": False, "answers": None},
    ]
    script = _cards_script(
        f"""
    page([["cards"], ["model-caution", "p"]]);
    fetch = async () => ({{ json: async () => {json.dumps(rows)} }});
    const cards = mountModelCards(document.getElementById("cards"));
    const all = (el) => el.children.flatMap((c) => [c, ...all(c)]);
    const drawn = () => document.getElementById("cards").children.map((card) => [
      card.dataset.model,
      all(card).filter((el) => el.tagName === "BUTTON" && !el.hidden && !el.className.includes("info-tip"))
        .map((b) => b.textContent),
    ]);
    (async () => {{
      const steps = [];
      await cards.refresh(); steps.push(drawn());
      cards.show({json.dumps(WHISPER)}); steps.push(drawn());
      cards.show({json.dumps(CUSTOM)}); steps.push(drawn());
      cards.show({json.dumps(V3)}); steps.push(drawn());
      out(steps);
    }})();
    """
    )
    steps = run(script)
    assert steps[0] == [[ULTRA, ["Delete"]], [V3, ["Download"]]]
    assert steps[1] == [[WHISPER, ["Download"]]]  # no "Use this model": the list is the switch
    assert steps[2] == [[CUSTOM, []]]  # nothing to download or delete
    assert steps[3] == steps[0]


def test_the_rows_name_pros_tab_only_when_the_pro_extension_has_one(db, session_factory, cpu_pc, monkeypatch):
    _on_disk(monkeypatch, {V3: True, ULTRA: True})
    api = _api(db, session_factory, _Engine(), model=V3, device="cpu")
    assert {row["pro_tab"] for row in api.get_model_downloads()} == {None}
    monkeypatch.setattr(api.extensions, "pro_panel", lambda: "pro")
    rows = _rows(api)
    assert (rows[V3]["pro_tab"], rows[ULTRA]["pro_tab"], rows[WHISPER]["pro_tab"]) == ("pro", "pro", None)


@needs_node
@pytest.mark.parametrize("pro_tab", ["pro", None])
def test_nexusvox_pro_in_the_speaker_line_links_to_its_tab_only_when_the_tab_exists(pro_tab):
    from test_dashboard_fixes_js import run

    rows = [{**ULTRA_ROW, "kind": "parakeet", "state": "ready", "disk_bytes": 0, "pro_tab": pro_tab}]
    script = _cards_script(
        f"""
    page([["cards"], ["model-caution", "p"]]);
    fetch = async () => ({{ json: async () => {json.dumps(rows)} }});
    const opened = [];
    const goToTab = (name) => opened.push(name);
    const cards = mountModelCards(document.getElementById("cards"));
    (async () => {{
      await cards.refresh();
      const all = (el) => el.children.flatMap((c) => [c, ...all(c)]);
      const line = all(document.getElementById("cards")).find((el) => el.className === "info-tip-line"
        && el.textContent.includes("on the CPU"));
      const links = all(line).filter((el) => el.tagName === "A");
      links.forEach((a) => a.click());
      out([line.textContent, links.map((a) => [a.textContent, a.href]), opened]);
    }})();
    """
    )
    text, links, opened = run(script)
    assert "Speaker detection on the CPU:" in text and "NexusVox Pro" in text
    if pro_tab:
        assert links == [["NexusVox Pro", "#ext-pro"]] and opened == ["ext-pro"]
    else:
        assert links == [] and opened == []  # plain words, never a link to the web


@needs_node
def test_a_new_download_clears_what_the_last_delete_said():
    from test_dashboard_fixes_js import run

    row = {**V3_ROW, "kind": "parakeet", "state": "ready", "disk_bytes": 670_000_000, "delete_blocked": ""}
    gone = {**row, "state": "missing", "disk_bytes": 0}
    script = _cards_script(
        f"""
    page([["cards"], ["model-caution", "p"]]);
    let answer = {json.dumps([row])};
    fetch = async () => ({{ json: async () => answer }});
    postSetting = async (url) => {{
      if (url === "/api/models/delete") answer = {json.dumps([gone])};
      return {{ json: async () => (url === "/api/models/delete" ? {{ ok: true, freed: 670000000 }} : {{}}) }};
    }};
    const loadModelSwitcher = () => {{}};
    setTimeout = () => 0;  // the download's next poll: one look is enough here
    const cards = mountModelCards(document.getElementById("cards"));
    const all = (el) => el.children.flatMap((c) => [c, ...all(c)]);
    const button = (text) => all(document.getElementById("cards"))
      .find((el) => el.tagName === "BUTTON" && !el.hidden && el.textContent === text);
    const result = () => all(document.getElementById("cards"))
      .filter((el) => el.className.includes("status-line") && !el.hidden).map((el) => el.textContent);
    const settle = async () => {{ for (let i = 0; i < 30; i++) await null; }};
    (async () => {{
      await cards.refresh();
      button("Delete").click(); await settle();
      button("Delete").click(); await settle();  // the confirmation in the card
      const afterDelete = result();
      answer = {json.dumps([{**gone, "state": "downloading", "progress": 12}])};
      button("Download").click(); await settle();
      out([afterDelete, result()]);
    }})();
    """
    )
    after_delete, after_download = run(script)
    assert any("Deleted. 670 MB freed." in text for text in after_delete)
    assert not any("Deleted" in text for text in after_download)


# ── Choosing a model that is not downloaded ─────────────────────────────────────────────────────


def _switcher_script(body: str) -> str:
    from test_dashboard_fixes_js import FAKE_DOM

    core = (STATIC / "dashboard-core.js").read_text(encoding="utf-8")
    pieces = [re.search(r"^function setStatus\(.*?^}\n", core, re.S | re.M).group(0)]
    pieces += [
        re.search(rf"^function {name}\(.*?^}}\n", MODELS_JS, re.S | re.M).group(0)
        for name in ("switchesOnChoice", "modelOptionLabel", "describeModelChoice", "showModelInSelect")
    ]
    handler = re.search(r'^modelSelect\.addEventListener\("change".*?^}\);\n', MODELS_JS, re.S | re.M).group(0)
    return (
        FAKE_DOM
        + 'const STATUS_STATES = ["ok", "warn", "down"];\n'
        + "".join(pieces)
        + """
    page([["model-select", "select"], ["model-choice-note", "p"]]);
    const modelSelect = document.getElementById("model-select");
    const modelChoiceNote = document.getElementById("model-choice-note");
    let modelChosen = "";
    const switched = [];
    const switchModel = (id) => switched.push(id);
    const renderModelOverview = () => {};
    let rows = {};
    const shown = [];
    const modelCards = { row: (id) => rows[id] || null, show: (id) => shown.push(id) };
"""
        + handler
        + body
    )


@needs_node
def test_switches_on_choice_only_for_a_model_that_can_run_now():
    from test_dashboard_fixes_js import run

    script = _switcher_script(
        """
    out([
      switchesOnChoice({ state: "ready" }), switchesOnChoice({ state: "none" }),  // on disk; a server or container
      switchesOnChoice({ state: "missing", backup: true }),  // runs in its container, the copy is a backup
      switchesOnChoice({ state: "missing" }), switchesOnChoice({ state: "error" }),
      switchesOnChoice({ state: "downloading" }),
      switchesOnChoice(null, { downloaded: false }), switchesOnChoice(null, { downloaded: null }),
      switchesOnChoice(null, undefined),
    ]);
    """
    )
    assert run(script) == [True, True, True, False, False, False, False, True, True]


@needs_node
def test_the_list_marks_a_model_that_is_not_downloaded_with_its_size():
    from test_dashboard_fixes_js import run

    script = _switcher_script(
        """
    out([
      modelOptionLabel({ name: "Parakeet v3", downloaded: false, size: "~670 MB" }),
      modelOptionLabel({ name: "Whisper Large V3 Turbo", downloaded: false, size: "" }),
      modelOptionLabel({ name: "Parakeet Ultra", downloaded: true, size: "~670 MB" }),
      modelOptionLabel({ name: "Custom server", downloaded: null, size: "" }),
    ]);
    """
    )
    assert run(script) == [
        "Parakeet v3 · not downloaded (~670 MB)",
        "Whisper Large V3 Turbo · not downloaded",
        "Parakeet Ultra",
        "Custom server",
    ]


@needs_node
def test_choosing_a_model_that_is_not_downloaded_keeps_the_model_in_use_and_shows_its_card():
    """A CPU user on Ultra picks v3 or Whisper, never downloaded: before, the list switched at once and dictation was
    dead until the download was done. Now the card offers the download and Ultra keeps dictating."""
    from test_dashboard_fixes_js import run

    script = _switcher_script(
        f"""
    modelSpecs = {{
      {json.dumps(ULTRA)}: {{ id: {json.dumps(ULTRA)}, name: "Parakeet Ultra" }},
      {json.dumps(V3)}: {{ id: {json.dumps(V3)}, name: "Parakeet v3" }},
      {json.dumps(WHISPER)}: {{ id: {json.dumps(WHISPER)}, name: "Whisper Large V3 Turbo" }},
    }};
    rows = {{
      {json.dumps(ULTRA)}: {{ state: "ready", active: true }},
      {json.dumps(V3)}: {{ state: "missing" }},
      {json.dumps(WHISPER)}: {{ state: "missing" }},
    }};
    modelSelect.dataset.prev = {json.dumps(ULTRA)};
    const pick = (id) => {{
      modelSelect.value = id;
      modelSelect.dispatch("change");
      return [switched.slice(), shown.at(-1), modelChosen, modelChoiceNote.hidden ? "" : modelChoiceNote.textContent];
    }};
    const steps = [pick({json.dumps(WHISPER)}), pick({json.dumps(ULTRA)})];
    rows[{json.dumps(V3)}] = {{ state: "ready" }};  // downloaded meanwhile
    steps.push(pick({json.dumps(V3)}));
    out(steps);
    """
    )
    whisper, back, v3 = run(script)
    assert whisper == [
        [],  # nothing switched: Ultra keeps dictating
        WHISPER,  # the cards show Whisper's, with its Download button
        WHISPER,
        "Whisper Large V3 Turbo is not in use yet; Parakeet Ultra keeps dictating. Download Whisper Large V3 Turbo "
        'below, then click "Use this model".',
    ]
    assert back == [[], ULTRA, "", ""]  # the model in use again: nothing to switch, no note
    assert v3 == [[V3], ULTRA, "", ""]  # on this PC: the choice switches (the fake switch shows nothing itself)


@needs_node
def test_a_downloaded_whisper_that_is_not_in_use_offers_use_this_model():
    got = _card({**WHISPER_ROW, "active": False, "state": "ready", "disk_bytes": 1_620_000_000})
    assert got["use"] is True and got["action"] is None
    assert _card({**WHISPER_ROW, "active": False, "state": "missing"})["use"] is False
    assert _card({**CUSTOM_ROW, "active": False})["use"] is False


def test_the_list_keeps_a_model_chosen_to_be_downloaded_first_across_a_refresh():
    load = MODELS_JS[MODELS_JS.index("async function loadModelSwitcher") :][:1200]
    assert "showModelInSelect(modelChosen || current.model);" in load
    assert 'modelChosen = "";' in MODELS_JS[MODELS_JS.index("async function switchModel") :][:200]
