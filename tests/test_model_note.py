"""Parakeet Ultra for existing users and new installs: who sees Home's note, closing it, the download that ends in a
switch, the model a new install starts with, and Parakeet v3 as the way out when Ultra cannot be fetched. Nothing here
downloads."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import threading
import time
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from dashboard_js import STATIC

from nexusvox.config import EXAMPLE_CONFIG_PATH, Config, load_config, save_config
from nexusvox.storage.models import Transcription, utc_now
from nexusvox.transcribers.local_parakeet import LocalParakeetTranscriber
from nexusvox.transcription import model_download as md

V3 = "parakeet-tdt-0.6b"
ULTRA = "parakeet-tdt-0.6b-ultra"
WHISPER = "whisper-large-v3-turbo"
API = "nexusvox.dashboard.api_model_move"
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")


@pytest.fixture(autouse=True)
def _clean_engine(monkeypatch):
    LocalParakeetTranscriber._models.clear()
    monkeypatch.setattr(f"{API}.MOVE_POLL_S", 0.01)
    yield
    LocalParakeetTranscriber._models.clear()


@pytest.fixture
def saved(monkeypatch):
    """What every save wrote into the config's `ultra_note_closed`."""
    closed: list[bool] = []
    for module in (API, "nexusvox.dashboard.api_models"):
        monkeypatch.setattr(f"{module}.save_config", lambda cfg: closed.append(cfg.ultra_note_closed))
    return closed


class _Engine:
    """The running transcriber: in this process, or on a server (`local_model` None: a plain server client)."""

    def __init__(self, local_model: str | None = V3, *, on_server: bool = False) -> None:
        self.local_model = local_model
        self.needs_docker = on_server
        self.container_error = None

    def download_model(self) -> None:
        pass


def make_api(db, session_factory, engine=None, *, on_model_switch=None, status=None, **inference):
    from nexusvox.dashboard.api import DashboardAPI

    config = Config()
    for key, value in inference.items():
        setattr(config.inference, key, value)
    return DashboardAPI(
        session_factory,
        config,
        db=db,
        get_transcriber=lambda: engine or _Engine(config.inference.model),
        on_model_switch=on_model_switch,
        get_switch_status=lambda: status or {"status": "idle", "error": None},
    )


@pytest.fixture
def pc(monkeypatch, patch_api):
    """Sets the PC up: an NVIDIA GPU or not, the installed app or a source run, and what is on disk."""

    def setup(*, gpu=False, frozen=False, server=False, v3=True, ultra=False):
        def state(model_id, cache_dir=None):
            return {"downloaded": {V3: v3, ULTRA: ultra}.get(model_id), "size": "~670 MB"}

        patch_api("cuda_available", lambda: gpu)
        for module in (API, "nexusvox.dashboard.api_models"):
            monkeypatch.setattr(f"{module}.resolve_device", lambda d: ("cuda" if gpu else "cpu") if d == "auto" else d)
            monkeypatch.setattr(f"{module}.is_frozen", lambda: frozen)
        monkeypatch.setattr("nexusvox.dashboard.api_models.probe_server", lambda url, model_id: server)
        monkeypatch.setattr(md, "model_download_state", state)
        monkeypatch.setattr("nexusvox.transcribers.local_parakeet.model_download_state", state)

    setup()
    return setup


def until(condition, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def ended(api, model_id: str) -> dict:
    until(lambda: api._model_move.state(model_id)["state"] not in ("downloading", "switching"))
    return api._model_move.state(model_id)


def fake_download(monkeypatch, outcome=None):
    """Replaces the download: `outcome` is an exception it fails with, or an event it waits for."""

    def fetch(model_id):
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is not None:
            outcome.wait(3)

    monkeypatch.setattr(LocalParakeetTranscriber, "download_unloaded", fetch)


def _no_switch(*args, **kwargs):
    pytest.fail("a switch")


# ── Who sees the note ───────────────────────────────────────────────────────────────────────────


def test_v3_on_the_cpu_shows_it_with_the_download_size(db, session_factory, pc):
    note = make_api(db, session_factory, model=V3, device="auto").get_model_note()
    assert note["show"] and note["state"] == "idle" and not note["downloaded"]
    assert (note["model"], note["name"], note["size"]) == (ULTRA, "Parakeet Ultra", "~670 MB")


@pytest.mark.parametrize("model", [ULTRA, WHISPER, "custom-server"])
def test_another_model_or_a_custom_server_does_not(db, session_factory, pc, model):
    assert not make_api(db, session_factory, _Engine(V3), model=model).get_model_note()["show"]


def test_v3_that_only_stands_in_for_a_custom_server_does_not(db, session_factory, pc):
    from nexusvox.config import InferenceConfig

    try:
        from nexusvox.app.core import apply_startup_fallback
    except Exception:
        pytest.skip("nexusvox.app.core needs the Windows runtime")
    inference = InferenceConfig(model="custom-server")
    apply_startup_fallback(inference, "cpu")
    assert inference.model == V3
    assert not make_api(db, session_factory, model=V3, stands_in=inference.stands_in).get_model_note()["show"]


def test_v3_that_is_not_downloaded_does_not(db, session_factory, pc):
    pc(v3=False)
    assert not make_api(db, session_factory, model=V3).get_model_note()["show"]


@pytest.mark.parametrize("on_server", [True, False])
def test_a_source_run_with_a_gpu_does_not_also_while_its_server_is_down(db, session_factory, pc, on_server):
    pc(gpu=True)
    api = make_api(db, session_factory, _Engine(V3, on_server=on_server), model=V3, device="auto")
    assert not api.get_model_note()["show"]


def test_a_gpu_pc_set_to_the_cpu_shows_it(db, session_factory, pc):
    pc(gpu=True)
    assert make_api(db, session_factory, model=V3, device="cpu").get_model_note()["show"]


def test_a_device_changed_before_the_restart_still_counts_as_the_engine_that_runs(db, session_factory, pc):
    pc(gpu=True)
    api = make_api(db, session_factory, _Engine(V3, on_server=True), model=V3, device="cpu")
    assert not api.get_model_note()["show"]


@pytest.mark.parametrize(
    ("server", "device", "days_ago", "shown"),
    [
        (False, None, 0, True),  # an NVIDIA GPU, but never a server: the CPU
        (False, "cpu", 1, True),
        (True, None, 0, False),  # a server answers
        (False, "local", 1, False),  # down for the moment: it was used yesterday
        (False, "remote", 1, False),
        (False, "local", 90, True),  # long gone
    ],
)
def test_the_installed_app_with_a_gpu_counts_as_cpu_unless_it_has_a_server(
    db, session_factory, pc, server, device, days_ago, shown
):
    pc(gpu=True, frozen=True, server=server)
    if device:
        with session_factory() as session:
            row = Transcription(
                text="x", language="en", duration_ms=1000, model="nvidia/parakeet-tdt-0.6b-v3", transcribe_device=device
            )
            row.created_at = utc_now() - timedelta(days=days_ago)
            session.add(row)
            session.commit()
    api = make_api(db, session_factory, _Engine(V3), model=V3, device="auto")
    assert api.get_model_note()["show"] is shown


def test_the_installed_app_bound_to_a_server_does_not(db, session_factory, pc):
    pc(gpu=True, frozen=True)
    api = make_api(db, session_factory, _Engine(None, on_server=True), model=V3, device="cuda")
    assert not api.get_model_note()["show"]


# ── Closing it ──────────────────────────────────────────────────────────────────────────────────


def test_closed_it_never_comes_back_because_the_config_says_so(db, session_factory, pc, saved):
    api = make_api(db, session_factory, model=V3)
    assert not api.close_model_note()["show"]
    assert saved == [True] and not api.get_model_note()["show"]


def test_the_config_file_keeps_it(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[inference]\nmodel = "parakeet-tdt-0.6b"\n', encoding="utf-8")
    config = load_config(path)
    assert config.ultra_note_closed is False  # an install from before the note
    config.ultra_note_closed = True
    save_config(config)
    assert load_config(path).ultra_note_closed is True


def test_the_routes(flask_client, saved):
    assert flask_client.get("/api/models/note").get_json()["show"] is False  # no model on this PC
    assert flask_client.post("/api/models/note/close", json={}).get_json()["show"] is False
    assert saved == [True]
    for model in (WHISPER, "nonsense", None, 5):
        refused = flask_client.post("/api/models/move", json={"model": model})
        assert refused.status_code == 400 and refused.get_json()["refused"]


# ── Switch: download, then switch ───────────────────────────────────────────────────────────────


def test_nothing_is_downloaded_or_switched_without_the_click(db, session_factory, pc, monkeypatch):
    fake_download(monkeypatch, AssertionError("a download"))
    api = make_api(db, session_factory, model=V3, on_model_switch=_no_switch)
    api.get_model_note()
    api.get_model_downloads()
    assert md.job(ULTRA)["state"] == "idle" and api._config.inference.model == V3


def test_v3_keeps_working_while_ultra_downloads_and_then_the_app_switches(db, session_factory, pc, monkeypatch, saved):
    release = threading.Event()
    fake_download(monkeypatch, release)
    switched = []

    def switch(model_id, **how):
        switched.append((model_id, how))
        api._config.inference.model = model_id
        api._config.ultra_note_closed = True
        return MagicMock(result=lambda: None)

    api = make_api(db, session_factory, model=V3, on_model_switch=switch)
    assert api.move_to_model(ULTRA)["state"] == "downloading"
    api.move_to_model(ULTRA)  # a second click starts nothing
    note = api.get_model_note()
    assert note["show"] and note["state"] == "downloading" and "progress" in note
    assert api._config.inference.model == V3 and switched == []

    release.set()
    assert ended(api, ULTRA)["state"] == "idle"
    # once; it waits for a running dictation instead of being refused, and starts no container
    assert switched == [(ULTRA, {"wait": True, "cpu_only": True})]
    assert not api.get_model_note()["show"] and api.get_model_note()["active"]


def test_a_model_that_is_on_this_pc_already_is_switched_to_at_once(db, session_factory, pc, monkeypatch, saved):
    pc(ultra=True)
    fake_download(monkeypatch, AssertionError("a download"))
    api = make_api(db, session_factory, model=V3)  # no app behind it: the switch is the config's
    assert api.get_model_note()["downloaded"]
    api.move_to_model(ULTRA)
    assert ended(api, ULTRA)["state"] == "idle"
    assert api._config.inference.model == ULTRA and saved == [True]


@pytest.mark.parametrize(
    ("error", "said"),
    [(ConnectionError("no route"), md.OFFLINE_MESSAGE), (OSError("disk full"), "The download failed: disk full")],
)
def test_a_failed_download_keeps_v3_and_the_note_offers_it_again(
    db, session_factory, pc, monkeypatch, saved, error, said
):
    fake_download(monkeypatch, error)
    api = make_api(db, session_factory, model=V3, on_model_switch=_no_switch)
    api.move_to_model(ULTRA)
    ended(api, ULTRA)
    note = api.get_model_note()
    assert (note["show"], note["state"], note["error"]) == (True, "error", said)
    assert api._config.inference.model == V3 and not api._config.ultra_note_closed and saved == []

    fake_download(monkeypatch)  # the next click works
    api._on_model_switch = None
    api.move_to_model(ULTRA)
    assert ended(api, ULTRA)["state"] == "idle" and api._config.inference.model == ULTRA


def test_an_app_that_was_closed_meanwhile_offers_it_again(db, session_factory, pc, monkeypatch):
    release = threading.Event()
    fake_download(monkeypatch, release)
    api = make_api(db, session_factory, model=V3)
    api.move_to_model(ULTRA)
    note = make_api(db, session_factory, model=V3).get_model_note()  # after the restart: the move lived in the app
    assert note["show"] and note["state"] == "idle"
    api._config.inference.model = WHISPER  # so the released move ends without a switch
    release.set()
    ended(api, ULTRA)


def test_a_switch_that_fails_keeps_v3_and_says_why(db, session_factory, pc):
    pc(ultra=True)
    api = make_api(
        db,
        session_factory,
        model=V3,
        on_model_switch=lambda model_id, **how: MagicMock(result=lambda: None),  # it ran, and the model stayed
        status={"status": "error", "error": "out of memory"},
    )
    api.move_to_model(ULTRA)
    ended(api, ULTRA)
    note = api.get_model_note()
    assert (note["show"], note["state"], note["error"]) == (True, "error", "out of memory")


def test_a_model_chosen_while_it_downloads_stays(db, session_factory, pc, monkeypatch):
    release = threading.Event()
    fake_download(monkeypatch, release)
    api = make_api(db, session_factory, _Engine(V3), model=V3, on_model_switch=_no_switch)
    api.move_to_model(ULTRA)
    api._config.inference.model = WHISPER
    release.set()
    assert ended(api, ULTRA)["state"] == "idle" and api._config.inference.model == WHISPER


# ── The app's switch ────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def app(monkeypatch):
    try:
        from nexusvox.app.core import NexusVoxApp
    except Exception:
        pytest.skip("nexusvox.app.core needs the Windows runtime")
    from app_parts import patch_app

    app = NexusVoxApp.__new__(NexusVoxApp)
    app.saved = []
    patch_app(monkeypatch, "save_config", lambda cfg: app.saved.append((cfg.inference.model, cfg.ultra_note_closed)))
    patch_app(monkeypatch, "create_transcriber", lambda *a, **k: MagicMock(needs_docker=False, disconnect=AsyncMock()))
    monkeypatch.setattr("nexusvox.app.models.SWITCH_WAIT_POLL_S", 0.01)
    monkeypatch.setattr(md, "is_downloaded", lambda model_id: True)
    app._config = Config()
    app._device = "cpu"
    app._switch_status, app._switch_error, app._switch_reset, app._switch_note = "idle", None, None, None
    app._transcriber = MagicMock(needs_docker=False, disconnect=AsyncMock())
    app._warms_up = lambda: False
    return app


@pytest.mark.parametrize(
    ("old", "new", "closed"), [(V3, ULTRA, True), (ULTRA, V3, True), (V3, WHISPER, False), (WHISPER, V3, False)]
)
def test_a_switch_to_or_from_ultra_closes_the_note_for_good(app, old, new, closed):
    app._config.inference.model = old

    async def scenario():
        app._transcriber_lock = asyncio.Lock()
        await app.switch_model(new)

    asyncio.run(scenario())
    assert app.saved == [(new, closed)]


@pytest.mark.parametrize("chosen", [None, WHISPER])
def test_a_switch_after_a_download_waits_for_the_dictation_and_gives_way_to_a_model_chosen_meanwhile(app, chosen):
    async def scenario():
        app._transcriber_lock = asyncio.Lock()
        await app._transcriber_lock.acquire()  # a dictation runs
        switch = asyncio.create_task(app.switch_model(ULTRA, wait=True))
        await asyncio.sleep(0.05)
        during = app._config.inference.model
        if chosen:
            app._config.inference.model = chosen
        app._transcriber_lock.release()
        await switch
        return during

    assert asyncio.run(scenario()) == V3
    assert app._config.inference.model == (chosen or ULTRA)
    assert app.saved == ([] if chosen else [(ULTRA, True)])


def test_a_switch_whose_config_cannot_be_saved_leaves_the_note_and_the_stand_in_as_they_were(app, monkeypatch):
    from app_parts import patch_app

    def locked(cfg):
        raise PermissionError("config.toml is open in another program")

    patch_app(monkeypatch, "save_config", locked)
    app._config.inference.stands_in = True

    async def scenario():
        app._transcriber_lock = asyncio.Lock()
        await app.switch_model(ULTRA)

    asyncio.run(scenario())
    assert app._switch_status == "error" and app._config.inference.model == V3
    assert app._config.ultra_note_closed is False and app._config.inference.stands_in is True


@pytest.mark.parametrize("gone", ["deleted", "being deleted"])
def test_a_waiting_switch_does_not_go_to_a_model_that_was_deleted_meanwhile(app, monkeypatch, gone):
    async def scenario():
        app._transcriber_lock = asyncio.Lock()
        await app._transcriber_lock.acquire()
        switch = asyncio.create_task(app.switch_model(ULTRA, wait=True))
        await asyncio.sleep(0.05)
        if gone == "deleted":
            monkeypatch.setattr(md, "is_downloaded", lambda model_id: False)
        else:
            md.begin_delete(ULTRA)
        app._transcriber_lock.release()
        with pytest.raises(RuntimeError, match="deleted"):
            await switch

    asyncio.run(scenario())
    assert app._config.inference.model == V3 and app.saved == []


def test_a_waiting_switch_abandons_a_stuck_dictation_like_any_other(app):
    async def scenario():
        app._transcriber_lock = asyncio.Lock()
        await app._transcriber_lock.acquire()  # a take that hangs
        app._waiting_since = time.monotonic() - 3600
        app._abandon = asyncio.Event()

        async def take():
            await app._abandon.wait()
            app._waiting_since = None
            app._transcriber_lock.release()

        running = asyncio.create_task(take())
        await asyncio.wait_for(app.switch_model(ULTRA, wait=True), 3)
        await running

    asyncio.run(scenario())
    assert app._config.inference.model == ULTRA


def _gpu_app(app, monkeypatch):
    """A source run with an NVIDIA GPU and Docker, dictating with Ultra on the CPU; the profiles Docker starts."""
    from app_parts import patch_app

    started, built = [], []

    def create(config, **how):
        built.append(how)
        return MagicMock(needs_docker=False, disconnect=AsyncMock())

    patch_app(monkeypatch, "create_transcriber", create)
    patch_app(monkeypatch, "is_frozen", lambda: False)
    patch_app(monkeypatch, "container_in_use", lambda profile: False)
    docker = MagicMock()
    docker.unavailable_reason.return_value = None
    docker.is_running.return_value = False
    docker.start_profile.side_effect = lambda profile, **how: started.append(profile)
    patch_app(monkeypatch, "docker_ctl", docker)
    app._device = "cuda"
    app._config.inference.model = ULTRA
    return started, built


@pytest.mark.parametrize("cpu_only", [True, False])
def test_the_way_out_to_v3_starts_no_container_and_a_normal_switch_still_does(app, monkeypatch, cpu_only):
    started, built = _gpu_app(app, monkeypatch)

    async def scenario():
        app._transcriber_lock = asyncio.Lock()
        await app.switch_model(V3, wait=cpu_only, cpu_only=cpu_only)

    asyncio.run(scenario())
    assert app._config.inference.model == V3 and app._switch_status == "ready"
    assert started == ([] if cpu_only else ["parakeet"])
    assert built == [{"device": "cuda", "auto_fallback": True}]  # a server that answers later is still used
    assert app._switch_note is None


# ── New installs ────────────────────────────────────────────────────────────────────────────────


def test_a_new_install_starts_with_ultra_and_without_the_note(tmp_path):
    path = tmp_path / "config.toml"  # does not exist: load_config copies the template
    config = load_config(path)
    assert config.inference.model == ULTRA and config.ultra_note_closed is True
    section = (
        EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8").split("\n[inference]\n")[1].split("\n[inference.custom]\n")[0]
    )
    assert len(re.findall(r"^model = ", section, re.M)) == 1  # one line decides


@pytest.mark.parametrize(
    ("text", "model"),
    [
        ('[inference]\nmodel = "parakeet-tdt-0.6b"\n', V3),
        ('[inference]\nmodel = "whisper-large-v3-turbo"\n', WHISPER),
        ("[general]\nsetup_done = true\n", V3),  # no model named
        ('[inference]\nmodel = "no-such-model"\n', V3),  # one that is gone
    ],
)
def test_an_existing_config_keeps_its_model(tmp_path, text, model):
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    save_config(load_config(path))
    config = load_config(path)
    assert config.inference.model == model and config.ultra_note_closed is False


def test_the_first_run_setup_names_the_chosen_model_and_its_size(db, session_factory, pc):
    box = make_api(db, session_factory, model=ULTRA, device="auto").get_model_download()
    assert (box["name"], box["size"], box["state"], box["way_out"]) == ("Parakeet Ultra", "~670 MB", "missing", None)


# ── Page ────────────────────────────────────────────────────────────────────────────────────────

NOTE_JS = (STATIC / "dashboard-model-note.js").read_text(encoding="utf-8")
MODELS_JS = (STATIC / "dashboard-settings-models.js").read_text(encoding="utf-8")
HTML = (STATIC / "index.html").read_text(encoding="utf-8")


def js_function(source: str, name: str) -> str:
    return re.search(rf"^(?:async )?function {name}\(.*?^}}\n", source, re.S | re.M).group(0)


def page_script(*model_functions: str) -> str:
    """The stand-in page with what the note and the download box need; timers never fire."""
    from test_dashboard_fixes_js import FAKE_DOM

    core = (STATIC / "dashboard-core.js").read_text(encoding="utf-8")
    return (
        FAKE_DOM
        + 'const STATUS_STATES = ["ok", "warn", "down"];\n'
        + "globalThis.setTimeout = () => 0; globalThis.clearTimeout = () => {};\n"
        + js_function(core, "setStatus")
        + js_function(core, "postSetting")
        + "".join(js_function(MODELS_JS, name) for name in (*PROGRESS_JS, "describeModelMove", "moveToModel"))
        + "".join(js_function(MODELS_JS, name) for name in model_functions)
    )


PROGRESS_JS = ("describeSpeed", "describeModelFigures", "describeModelStall", "describeModelProgress")

NOTE = {
    "show": True,
    "active": False,
    "model": ULTRA,
    "name": "Parakeet Ultra",
    "size": "~670 MB",
    "progress": None,
    "downloaded_mb": 0,
    "downloaded": False,
    "state": "idle",
    "error": None,
}


def test_the_note_has_its_place_on_home_and_starts_hidden():
    home = HTML[HTML.index('id="tab-home"') : HTML.index('id="tab-settings"')]
    assert re.search(r'id="model-note"[^>]* hidden>', home)
    assert "loadModelNote();" in (STATIC / "dashboard-home.js").read_text(encoding="utf-8")


@needs_node
def test_the_note_says_the_size_and_what_goes_on():
    from test_dashboard_fixes_js import run

    variants = [
        NOTE,
        {**NOTE, "downloaded": True},
        {**NOTE, "state": "downloading", "progress": 40, "downloaded_mb": 268},
        {**NOTE, "state": "switching"},
        {**NOTE, "state": "error", "error": "No connection."},
        {**NOTE, "show": False},
    ]
    script = page_script() + js_function(NOTE_JS, "describeModelNote")
    got = run(script + f"out({json.dumps(variants)}.map((d) => describeModelNote(d)));")
    assert "about 670 MB" in got[0]["text"] and "longer speech" in got[0]["text"]
    assert (got[0]["action"], got[0]["close"], got[0]["status"]) == ("Switch", True, None)
    assert "on this PC already" in got[1]["text"]
    assert got[2]["status"]["text"] == (
        "Downloading Parakeet Ultra... 40% · 268 MB. Your current model keeps working meanwhile."
    )
    assert got[2]["busy"] and got[2]["action"] is None
    assert got[3]["status"]["text"] == "Switching to Parakeet Ultra..."
    assert got[4]["status"] == {"state": "down", "text": "✕ No connection."} and got[4]["action"] == "Retry"
    assert got[5] is None


@needs_node
def test_the_note_is_drawn_switches_and_closes_through_the_app():
    from test_dashboard_fixes_js import run

    script = (
        page_script()
        + NOTE_JS
        + f"""
    const loadHomeStatus = () => {{}}, loadModelSwitcher = async () => {{}};
    page([["model-note", "section"]]);
    const host = document.getElementById("model-note");
    const shown = () => host.children.filter((e) => !e.hidden).map((e) => [e.tagName, e.textContent]);
    const say = () => (host.hidden ? null : shown());
    const click = async (label) => {{
      host.children.find((e) => e.textContent === label).click();
      for (let i = 0; i < 20; i++) await null;
    }};
    const note = {json.dumps(NOTE)};
    (async () => {{
      const steps = [];
      replies.set("/api/models/note", note);
      await loadModelNote(); steps.push(say());
      replies.set("/api/models/move", {{}});
      replies.set("/api/models/note", {{ ...note, state: "downloading", progress: 7 }});
      await click("Switch"); steps.push(say());
      replies.set("/api/models/note", {{ ...note, state: "error", error: "No connection." }});
      await loadModelNote(); steps.push(say());
      replies.set("/api/models/note", {{ ...note, state: "switching" }});
      await loadModelNote();
      replies.set("/api/models/note", {{ ...note, show: false, active: true }});
      await loadModelNote(); steps.push(say());   // switched: said once
      await loadModelNote(); steps.push(say());   // and gone
      replies.set("/api/models/note", note);
      await loadModelNote();
      replies.set("/api/models/note/close", {{ status: 500, body: {{}} }});
      await click("✕"); steps.push(host.hidden);  // could not be kept: it stays
      replies.set("/api/models/note/close", {{}});
      await click("✕"); steps.push(host.hidden);
      out([steps, fetched.filter((f) => f[1] === "POST").map((f) => f[0])]);
    }})();
    """
    )
    steps, posted = run(script)
    assert [tag for tag, _ in steps[0]] == ["P", "BUTTON", "BUTTON"] and ["BUTTON", "Switch"] in steps[0]
    assert [tag for tag, _ in steps[1]] == ["P", "P", "PROGRESS"]  # nothing to click while it downloads
    assert ["BUTTON", "Retry"] in steps[2] and ["P", "✕ No connection."] in steps[2]
    assert steps[3] == [["P", "✓ NexusVox now uses Parakeet Ultra."]]
    assert steps[4] is None
    assert steps[5:] == [False, True]
    assert posted == ["/api/models/move", "/api/models/note/close", "/api/models/note/close"]


@needs_node
def test_pip_introduces_ultra_in_the_release_that_brings_it():
    from test_dashboard_fixes_js import run

    data = (STATIC / "dashboard-pip-whats-new.js").read_text(encoding="utf-8")
    entries = run("const out = (v) => console.log(JSON.stringify(v));\n" + data + "out(PIP_WHATS_NEW['1.0.5']);")
    entry = entries[0]  # Ultra comes first; the other entries name the release's other changes
    assert len(entries) > 1
    assert "Parakeet Ultra" in entry["title"] and entry["target"] == "settings/models"


@needs_node
def test_pip_names_the_release_changes_of_1_0_6_without_a_paid_plan():
    from test_dashboard_fixes_js import run

    data = (STATIC / "dashboard-pip-whats-new.js").read_text(encoding="utf-8")
    entries = run("const out = (v) => console.log(JSON.stringify(v));\n" + data + "out(PIP_WHATS_NEW['1.0.6']);")
    assert entries and all(e["title"] and e["text"] for e in entries)
    assert not any("Pro" in e["title"].split() for e in entries)  # the popup is never about a paid plan


# ── The way out: v3 when Ultra cannot be fetched (its CPU copy belongs to a third party) ──────────


class _Gone(OSError):
    response = type("Response", (), {"status_code": 404})()


def _failed_ultra(error: Exception) -> None:
    def fail():
        raise error

    md.start(ULTRA, fail)
    until(lambda: md.job(ULTRA)["state"] == "error")


@pytest.mark.parametrize("error", [_Gone("404"), RuntimeError("its checksum differs")])
def test_v3_is_offered_in_the_setup_and_on_the_card_and_nothing_is_fetched_yet(
    db,
    session_factory,
    pc,
    monkeypatch,
    error,
):
    pc(v3=False)
    _failed_ultra(error)
    fake_download(monkeypatch, AssertionError("a download"))
    api = make_api(db, session_factory, model=ULTRA, device="auto")
    rows = {row["id"]: row for row in api.get_model_downloads()}
    for box in (api.get_model_download(), rows[ULTRA]):
        assert box["state"] == "error" and not box["offline"]
        assert (box["way_out"]["model"], box["way_out"]["name"]) == (V3, "Parakeet v3")
        assert box["way_out"]["state"] == "idle" and box["way_out"]["downloaded"] is False
    assert rows[V3]["way_out"] is None
    assert md.job(V3)["state"] == "idle"


def test_a_pc_that_is_only_offline_gets_retry_unless_v3_is_there_already(db, session_factory, pc):
    pc(v3=False)
    _failed_ultra(ConnectionError("no route"))
    api = make_api(db, session_factory, model=ULTRA, device="auto")
    assert api.get_model_download()["way_out"] is None
    pc(v3=True)
    assert api.get_model_download()["way_out"]["downloaded"] is True


@pytest.mark.parametrize("status", [407, 429, 500, 503])
def test_a_passing_trouble_of_the_server_gets_retry_not_v3_from_the_same_server(db, session_factory, pc, status):
    pc(v3=False)
    error = OSError("busy")
    error.response = MagicMock(status_code=status)
    _failed_ultra(error)
    box = make_api(db, session_factory, model=ULTRA, device="auto").get_model_download()
    assert box["way_out"] is None and "Try again later" in box["error"]


def test_the_model_a_move_goes_to_cannot_be_deleted(db, session_factory, pc, monkeypatch):
    """The download is done and the switch waits for a dictation to end."""
    pc(ultra=True)
    monkeypatch.setattr(md, "size_on_disk", lambda model_id: 670_000_000)
    release = threading.Event()
    api = make_api(db, session_factory, model=V3, on_model_switch=lambda m, **how: MagicMock(result=release.wait))
    api.move_to_model(ULTRA)
    until(lambda: api._model_move.state(ULTRA)["state"] == "switching")
    row = next(r for r in api.get_model_downloads() if r["id"] == ULTRA)
    assert row["delete_blocked"] and row["delete_busy"]
    assert "about to switch" in api.delete_model(ULTRA)["refused"]
    release.set()
    ended(api, ULTRA)


def test_it_is_not_offered_when_dictation_works_without_the_copy(db, session_factory, pc):
    _failed_ultra(_Gone("404"))
    rows = {r["id"]: r for r in make_api(db, session_factory, model=V3).get_model_downloads()}
    assert rows[ULTRA]["state"] == "error" and rows[ULTRA]["way_out"] is None  # v3 is in use
    pc(gpu=True)
    on_server = make_api(db, session_factory, _Engine(ULTRA, on_server=True), model=ULTRA, device="auto")
    assert on_server.get_model_download()["way_out"] is None  # its container does the work


def test_a_pc_bound_to_the_gpu_is_not_offered_a_copy_it_would_not_use(db, session_factory, pc):
    pc(gpu=True)
    _failed_ultra(_Gone("404"))
    assert make_api(db, session_factory, model=ULTRA, device="cuda").get_model_download()["way_out"] is None
    assert make_api(db, session_factory, model=ULTRA, device="auto").get_model_download()["way_out"] is not None


def test_one_click_downloads_v3_and_switches_to_it(db, session_factory, pc, monkeypatch, saved):
    pc(v3=False)
    _failed_ultra(_Gone("404"))
    release = threading.Event()
    fake_download(monkeypatch, release)
    api = make_api(db, session_factory, model=ULTRA, device="auto")
    api.move_to_model(V3)
    until(lambda: md.job(V3)["state"] == "downloading")
    assert api.get_model_download()["way_out"]["state"] == "downloading"
    release.set()
    assert ended(api, V3)["state"] == "idle"
    assert api._config.inference.model == V3
    box = api.get_model_download()
    assert (box["model"], box["state"], box["way_out"]) == (V3, "ready", None)


def test_a_v3_that_fails_too_says_so_and_can_be_tried_again(db, session_factory, pc, monkeypatch):
    pc(v3=False)
    _failed_ultra(_Gone("404"))
    fake_download(monkeypatch, OSError("disk full"))
    api = make_api(db, session_factory, model=ULTRA, device="auto")
    api.move_to_model(V3)
    ended(api, V3)
    way_out = api.get_model_download()["way_out"]
    assert (way_out["state"], way_out["error"]) == ("error", "The download failed: disk full")


@needs_node
def test_the_setup_box_offers_v3_in_one_click_and_shows_its_progress():
    from test_dashboard_fixes_js import run

    box = {
        "hardware": "cpu",
        "docker_possible": False,
        "model": ULTRA,
        "name": "Parakeet Ultra",
        "size": "~670 MB",
        "runs": "local",
        "backup": False,
        "state": "error",
        "progress": None,
        "error": "The download failed: gone.",
        "offline": False,
        "way_out": {**NOTE, "model": V3, "name": "Parakeet v3"},
    }
    script = (
        page_script("describeModelWayOut", "describeModelRuntime", "describeModelDownload", "mountModelDownload")
        + f"""
    const MODEL_DOWNLOAD_POLL_MS = 1000, MODEL_DOWNLOAD_RETRY_MAX_MS = 10000;
    const MODEL_HARDWARE_NAMES = {{ cpu: "CPU" }};
    page([["box"]]);
    const host = document.getElementById("box"), box = {json.dumps(box)};
    const shown = (tag) => host.children.filter((e) => e.tagName === tag && !e.hidden).map((e) => e.textContent);
    (async () => {{
      const steps = [], url = "/api/models/download";
      replies.set(url, {{ ...box, way_out: null }});
      const m = mountModelDownload(host);
      await m.refresh(); steps.push(shown("BUTTON"));
      replies.set(url, box);
      await m.refresh(); steps.push(shown("BUTTON"));
      replies.set("/api/models/move", {{}});
      replies.set(url, {{ ...box, way_out: {{ ...box.way_out, state: "downloading", progress: 12 }} }});
      host.children.find((e) => e.textContent.startsWith("Use Parakeet v3")).click();
      for (let i = 0; i < 20; i++) await null;
      steps.push([shown("BUTTON"), shown("PROGRESS").length, shown("P").pop()]);
      replies.set(url, {{ ...box, way_out: {{ ...box.way_out, state: "error", error: "Disk full." }} }});
      await m.refresh(); steps.push([shown("BUTTON"), shown("P").pop()]);
      replies.set(url, {{ ...box, model: "x", name: "Parakeet v3", state: "ready", error: null, way_out: null }});
      await m.refresh(); steps.push([shown("BUTTON"), shown("P").pop()]);
      out([steps, fetched.filter((f) => f[1] === "POST").map((f) => f[0])]);
    }})();
    """
    )
    steps, posted = run(script)
    assert steps[0] == ["Retry"]
    assert steps[1] == ["Retry", "Use Parakeet v3 instead (~670 MB download)"]
    assert steps[2] == [[], 1, "Downloading Parakeet v3... 12%"]
    assert steps[3] == [["Retry", "Use Parakeet v3 instead (~670 MB download)"], "✕ Parakeet v3: Disk full."]
    assert steps[4] == [[], "● Parakeet v3 is on this PC."]
    assert posted == ["/api/models/move"]


@needs_node
def test_the_card_offers_it_too_and_has_nothing_to_click_while_it_runs():
    from test_dashboard_fixes_js import run

    row = {
        "id": ULTRA,
        "name": "Parakeet Ultra",
        "size": "~670 MB",
        "runs": "local",
        "state": "error",
        "error": "gone",
        "active": True,
        "way_out": {**NOTE, "model": V3, "name": "Parakeet v3", "downloaded": True},
    }
    script = page_script("describeModelWayOut", "describeModelDiskSize", "describeModelCard")
    moving = {**row, "way_out": {**row["way_out"], "state": "switching"}}
    got = run(script + f"out([{json.dumps(row)}, {json.dumps(moving)}].map(describeModelCard));")
    assert got[0]["action"]["label"] == "Retry" and got[0]["wayOut"]["button"] == "Use Parakeet v3 instead"
    assert got[1]["action"] is None and got[1]["wayOut"]["button"] is None
    assert got[1]["wayOut"]["status"]["text"] == "Switching to Parakeet v3..."
    assert "onChange: () => refreshSpeechModels()" in MODELS_JS
