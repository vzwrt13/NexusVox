"""Meeting recording from the dashboard and the meeting hotkey, and deleting uploads and meetings."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from app_parts import patch_app
from dashboard_js import dashboard_source

from nexusvox.config import (
    Config,
    HotkeyConfig,
    MeetingConfig,
    load_config,
    save_config,
    validate_meeting_hotkey,
)
from nexusvox.dashboard import _create_app
from nexusvox.dashboard.api import DashboardAPI
from nexusvox.meetings.recorder import META_FILENAME
from nexusvox.meetings.session import MeetingSession
from nexusvox.transcription.transcriber import Word

# -- config ---------------------------------------------------------------------------------------


def test_meeting_hotkey_default_does_not_start_dictation():
    cfg = Config()
    assert cfg.meeting.modifiers == ["ctrl", "shift"] and cfg.meeting.key == "F9"
    assert validate_meeting_hotkey(cfg.meeting.modifiers, cfg.meeting.key, cfg.hotkey) is None


@pytest.mark.parametrize(
    ("modifiers", "key", "fragment"),
    [
        (["ctrl", "alt"], "", "needs a key"),
        ([], "M", "at least one modifier"),
        (["ctrl", "shift", "win"], "M", "also start dictation"),  # contains the modifier-only dictation chord
        (["ctrl", "alt"], "enter", "Unknown key"),
    ],
)
def test_meeting_hotkey_is_rejected_when_unusable(modifiers, key, fragment):
    assert fragment in validate_meeting_hotkey(modifiers, key, Config().hotkey)


def test_meeting_chord_containing_a_keyless_dictation_chord_is_refused():
    dictation = HotkeyConfig(modifiers=["ctrl", "alt"], key="")
    assert validate_meeting_hotkey(["ctrl", "alt"], "M", dictation)  # starts dictation as well
    assert validate_meeting_hotkey(["ctrl", "alt", "win"], "M", dictation)
    assert validate_meeting_hotkey(["ctrl", "shift"], "M", dictation) is None


def test_meeting_chord_containing_a_keyed_dictation_chord_is_refused_only_with_that_key():
    dictation = HotkeyConfig(modifiers=["ctrl", "alt"], key="M")
    assert validate_meeting_hotkey(["ctrl", "alt", "win"], "M", dictation)
    assert validate_meeting_hotkey(["ctrl", "alt", "win"], "N", dictation) is None
    assert validate_meeting_hotkey(["ctrl"], "M", dictation) is None  # not a superset: another chord


def test_meeting_hotkey_may_not_equal_a_dictation_hotkey_with_a_key():
    cfg = Config()
    cfg.hotkey.modifiers, cfg.hotkey.key = ["ctrl", "alt"], "M"
    assert "dictation hotkey" in validate_meeting_hotkey(["alt", "ctrl"], "m", cfg.hotkey)


def test_meeting_section_round_trips_and_an_unusable_file_falls_back(tmp_path):
    path = tmp_path / "config.toml"
    cfg = Config()
    cfg.meeting = MeetingConfig(
        modifiers=["ctrl", "alt"],
        key="F8",
        mic_device='Mic "A"',
        output_device="Speakers",
        consent_hint=False,
        leave_dictation_out=False,
    )
    save_config(cfg, path)
    loaded = load_config(path).meeting
    assert loaded == cfg.meeting

    path.write_text('[meeting]\nmodifiers = ["ctrl", "shift", "win"]\nkey = "M"\n', encoding="utf-8")
    assert load_config(path).meeting.modifiers == ["ctrl", "shift"]  # would also start dictation


def test_a_file_whose_dictation_hotkey_clashes_with_the_default_meeting_hotkey_gets_another_one(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        '[hotkey]\nmodifiers = ["ctrl", "shift"]\nkey = ""\n[meeting]\nmodifiers = ["ctrl", "shift"]\n',
        encoding="utf-8",
    )
    cfg = load_config(path)
    assert validate_meeting_hotkey(cfg.meeting.modifiers, cfg.meeting.key, cfg.hotkey) is None


# -- the meeting hotkey ---------------------------------------------------------------------------

LCTRL, LALT, LSHIFT = 0xA2, 0xA4, 0xA0
VK_M = ord("M")
VK_F9, VK_F8 = 0x78, 0x77


def _hotkey():
    pytest.importorskip("pynput.keyboard", reason="pynput needs a display backend", exc_type=ImportError)
    from nexusvox.dictation.hotkey import MeetingHotkey

    toggles: list[int] = []
    config = MeetingConfig()
    holder: list = []
    # The physical state is what the hook has seen unless a test says otherwise.
    hk = MeetingHotkey(config, lambda: toggles.append(1), lambda: set(holder[0]._pressed_modifiers))
    holder.append(hk)
    return hk, toggles, config


def test_meeting_hotkey_toggles_once_per_press_and_swallows_its_key():
    hk, toggles, _ = _hotkey()
    hk._handle(LCTRL, True)
    hk._handle(LSHIFT, True)
    assert hk._handle(VK_F9, True) is True and toggles == [1]
    assert hk._handle(VK_F9, True) is True  # auto-repeat
    assert toggles == [1]
    assert hk._handle(VK_F9, False) is True  # key-up of a swallowed key
    hk._handle(VK_F9, True)
    assert toggles == [1, 1]


def test_meeting_hotkey_ignores_plain_typing_and_a_partial_chord():
    hk, toggles, _ = _hotkey()
    assert hk._handle(VK_F9, True) is False and hk._handle(VK_F9, False) is False
    hk._handle(LCTRL, True)
    assert hk._handle(VK_F9, True) is False  # Shift is not down
    hk._handle(VK_F9, False)
    hk._handle(LCTRL, False)
    assert toggles == []


def test_meeting_hotkey_follows_the_live_config():
    hk, toggles, config = _hotkey()
    config.modifiers, config.key = ["ctrl", "shift"], "F8"
    hk._handle(LCTRL, True)
    hk._handle(LSHIFT, True)
    assert hk._handle(VK_F9, True) is False  # the old key is plain typing now
    assert hk._handle(VK_F8, True) is True
    assert toggles == [1]


def test_meeting_hotkey_needs_exactly_its_modifiers():
    hk, toggles, _ = _hotkey()
    for vk in (LCTRL, LSHIFT, LALT):  # Ctrl+Shift+Alt+F9 is not the meeting hotkey
        hk._handle(vk, True)
    assert hk._handle(VK_F9, True) is False
    assert toggles == []


def test_a_meeting_hotkey_inside_the_dictation_chord_does_not_steal_it():
    # dictation Ctrl+Shift+M, meeting Ctrl+M: pressing the dictation chord must not toggle a meeting or eat the M
    hk, toggles, config = _hotkey()
    config.modifiers, config.key = ["ctrl"], "M"
    hk._handle(LCTRL, True)
    hk._handle(LSHIFT, True)
    assert hk._handle(VK_M, True) is False and toggles == []
    hk._handle(VK_M, False)
    hk._handle(LSHIFT, False)
    assert hk._handle(VK_M, True) is True and toggles == [1]  # Ctrl+M alone is the meeting hotkey


def test_modifiers_whose_key_up_was_lost_do_not_stay_held():
    # Ctrl+Alt+Del: the secure desktop eats the key-ups, the hook still counts both as held
    hk, toggles, _ = _hotkey()
    hk._handle(LCTRL, True)
    hk._handle(LSHIFT, True)
    hk._physical_modifiers = lambda: set()  # but nothing is down any more
    assert hk._handle(VK_F9, True) is False  # a plain F9 is passed on, not swallowed
    assert toggles == [] and hk._pressed_modifiers == set()


def test_the_meeting_chord_sends_the_menu_mask_when_it_holds_alt_or_win():
    # the chord key is swallowed: without a mask key the Alt release opens the app's menu on every toggle
    hk, toggles, config = _hotkey()
    masks: list[str] = []
    hk._mask_sender = lambda: masks.append("mask")
    config.modifiers, config.key = ["ctrl", "alt"], "M"
    hk._handle(LCTRL, True)
    hk._handle(LALT, True)
    assert hk._handle(VK_M, True) is True and toggles == [1]
    assert masks == ["mask"]
    assert hk._handle(VK_M, True) is True  # auto-repeat: no second mask
    assert masks == ["mask"]


def test_the_meeting_chord_without_alt_or_win_sends_no_mask():
    hk, toggles, _ = _hotkey()  # Ctrl+Shift+F9
    masks: list[str] = []
    hk._mask_sender = lambda: masks.append("mask")
    hk._handle(LCTRL, True)
    hk._handle(LSHIFT, True)
    hk._handle(VK_F9, True)
    assert toggles == [1] and masks == []


def test_a_failing_mask_sender_does_not_stop_the_toggle():
    hk, toggles, config = _hotkey()
    config.modifiers, config.key = ["win", "shift"], "M"

    def broken():
        raise OSError("SendInput failed")

    hk._mask_sender = broken
    hk._handle(0x5B, True)  # Left Win
    hk._handle(LSHIFT, True)
    assert hk._handle(VK_M, True) is True and toggles == [1]


# -- session --------------------------------------------------------------------------------------


class FakeRecorder:
    def __init__(self, base: Path) -> None:
        self.folder = base / "meeting-20261026-100000"
        self.running = False

    def start(self) -> Path:
        self.folder.mkdir(parents=True)
        (self.folder / META_FILENAME).write_text("{}", encoding="utf-8")
        self.running = True
        return self.folder

    def stop(self) -> Path:
        self.running = False
        return self.folder


class Clock:
    t = 50.0

    def __call__(self) -> float:
        return self.t


def _session(tmp_path, clock=None):
    return MeetingSession(
        MeetingConfig(), lambda: tmp_path / "meetings", lambda base, cfg: FakeRecorder(base), clock or Clock()
    )


def test_session_reports_elapsed_time_and_frees_itself_on_stop(tmp_path):
    clock = Clock()
    session = _session(tmp_path, clock)
    assert session.status() == {"recording": False, "elapsed_s": 0, "folder": None}
    folder = session.start()
    clock.t += 125.9
    assert session.status() == {"recording": True, "elapsed_s": 125, "folder": folder.name}
    assert session.stop() == folder
    assert not session.recording


def test_session_refuses_a_second_start_and_a_stop_without_a_meeting(tmp_path):
    session = _session(tmp_path)
    with pytest.raises(RuntimeError):
        session.stop()
    session.start()
    with pytest.raises(RuntimeError):
        session.start()


def test_session_builds_the_recorder_from_the_devices_chosen_at_that_moment(tmp_path):
    seen: list[str] = []
    cfg = MeetingConfig()
    session = MeetingSession(cfg, lambda: tmp_path, lambda base, c: seen.append(c.mic_device) or FakeRecorder(base))
    cfg.mic_device = "Headset"
    session.start()
    assert seen == ["Headset"]


# -- dashboard API --------------------------------------------------------------------------------


@pytest.fixture
def env(db, session_factory, tmp_path, monkeypatch, no_config_save):
    config = Config()
    config.database.path = str(tmp_path / "test.db")
    api = DashboardAPI(session_factory, config, db=db, meeting=_session(tmp_path / "audio"))
    started: list[Path] = []
    monkeypatch.setattr(
        api, "start_meeting_transcription", lambda folder: started.append(folder) or {"ok": True, "job_id": "j1"}
    )
    app = _create_app(api)
    app.config["TESTING"] = True
    with app.test_client() as client:
        yield client, api, db, tmp_path, started


def test_start_and_stop_through_the_api_start_the_transcription_job(env):
    client, _, _, tmp_path, started = env
    assert client.get("/api/meetings/status").get_json()["recording"] is False

    resp = client.post("/api/meetings/start")
    assert resp.status_code == 200 and resp.get_json()["recording"] is True
    assert client.get("/api/meetings/status").get_json()["recording"] is True

    resp = client.post("/api/meetings/stop")
    body = resp.get_json()
    assert resp.status_code == 200 and body["ok"] and body["job_id"] == "j1" and body["recording"] is False
    assert started == [tmp_path / "audio" / "meetings" / "meeting-20261026-100000"]


def test_stop_reports_a_busy_transcriber_but_keeps_the_folder_name(env, monkeypatch):
    client, api, _, _, _ = env
    monkeypatch.setattr(
        api, "start_meeting_transcription", lambda f: {"ok": False, "busy": True, "error": "Another file is busy"}
    )
    client.post("/api/meetings/start")
    resp = client.post("/api/meetings/stop")
    assert resp.status_code == 200
    assert resp.get_json()["busy"] is True and resp.get_json()["folder"] == "meeting-20261026-100000"


def test_stop_without_a_meeting_and_a_second_start_are_errors(env):
    client, *_ = env
    assert client.post("/api/meetings/stop").status_code == 500
    client.post("/api/meetings/start")
    assert client.post("/api/meetings/start").status_code == 500


def test_live_endpoint_and_setting(env):
    client, api, *_ = env
    assert client.get("/api/meetings/live?after=x").get_json() == {
        "enabled": False,
        "recording": False,
        "segments": [],
        "status": None,
    }
    assert client.get("/api/settings").get_json()["meeting_store_audio"] is True  # on by default
    resp = client.post("/api/settings/meeting-store-audio", json={"enabled": False})
    assert resp.get_json()["meeting_store_audio"] is False and api._config.meeting.store_audio is False
    resp = client.post("/api/settings/meeting-store-audio", json={"enabled": True})
    assert resp.get_json()["meeting_store_audio"] is True and api._config.meeting.store_audio is True
    bad = client.post("/api/settings/meeting-store-audio", data="enabled=false")  # not JSON: never read as "on"
    assert bad.status_code >= 400 and api._config.meeting.store_audio is True
    assert client.get("/api/settings").get_json()["meeting_live_transcript"] is False  # off until switched on
    resp = client.post("/api/settings/meeting-live-transcript", json={"enabled": True})
    assert resp.get_json()["meeting_live_transcript"] is True and api._config.meeting.live_transcript is True
    resp = client.post("/api/settings/meeting-live-transcript", json={"enabled": False})
    assert resp.get_json()["meeting_live_transcript"] is False and api._config.meeting.live_transcript is False


def test_toggle_is_what_the_hotkey_calls(env):
    _, api, _, _, started = env
    assert api.toggle_meeting()["recording"] is True
    assert api.toggle_meeting()["recording"] is False
    assert len(started) == 1


def test_quitting_closes_a_running_meeting(env):
    _, api, *_ = env
    api.start_meeting()
    api.shutdown_meeting()
    assert api.get_meeting_status()["recording"] is False


def test_meeting_settings_endpoints(env):
    client, *_ = env
    settings = client.get("/api/settings").get_json()
    assert settings["meeting_modifiers"] == ["ctrl", "shift"] and settings["meeting_key"] == "F9"
    assert settings["meeting_consent_hint"] is True
    assert settings["meeting_leave_dictation_out"] is True
    resp = client.post("/api/settings/meeting-leave-dictation-out", json={"enabled": False})
    assert resp.get_json()["meeting_leave_dictation_out"] is False

    resp = client.post("/api/settings/meeting-hotkey", json={"modifiers": ["shift", "ctrl"], "key": "f8"})
    assert resp.status_code == 200
    assert resp.get_json()["meeting_modifiers"] == ["ctrl", "shift"] and resp.get_json()["meeting_key"] == "F8"

    resp = client.post("/api/settings/meeting-hotkey", json={"modifiers": ["ctrl", "win"], "key": "M"})
    assert resp.status_code == 400 and "dictation" in resp.get_json()["error"]
    assert client.post("/api/settings/meeting-hotkey", json={"modifiers": "ctrl"}).status_code == 400

    assert (
        client.post("/api/settings/meeting-consent-hint", json={"enabled": False}).get_json()["meeting_consent_hint"]
        is False
    )
    resp = client.post("/api/settings/meeting-devices", json={"mic": "Headset", "output": "Speakers"})
    assert resp.get_json()["meeting_mic_device"] == "Headset"
    assert resp.get_json()["meeting_output_device"] == "Speakers"


def test_devices_endpoint_lists_devices_and_the_chosen_ones(env, monkeypatch):
    client, *_ = env
    monkeypatch.setattr("nexusvox.dashboard.api_meetings.list_devices", lambda: {"inputs": ["Mic"], "outputs": ["Out"]})
    client.post("/api/settings/meeting-devices", json={"mic": "Mic", "output": ""})
    assert client.get("/api/meetings/devices").get_json() == {
        "inputs": ["Mic"],
        "outputs": ["Out"],
        "mic_device": "Mic",
        "output_device": "",
    }


# -- deleting uploads and meetings ----------------------------------------------------------------


def _meeting_folder(tmp_path, name="meeting-20261026-100000", mix=True):
    folder = tmp_path / "audio" / "meetings" / name
    folder.mkdir(parents=True)
    for f in ("mic.wav", "system.wav", META_FILENAME) + (("meeting.wav",) if mix else ()):
        (folder / f).write_bytes(b"x")
    return folder


def test_list_can_be_narrowed_to_meetings(env):
    client, _, db, *_ = env
    db.save_file_transcription("up", "en", 1000, "a.wav")
    db.save_file_transcription("me", "en", 1000, "meeting-1", kind="meeting")
    assert len(client.get("/api/file-transcriptions").get_json()) == 2
    rows = client.get("/api/file-transcriptions?kind=meeting").get_json()
    assert [r["kind"] for r in rows] == ["meeting"]
    assert len(client.get("/api/file-transcriptions?kind=upload").get_json()) == 1


def test_deleting_a_meeting_removes_the_row_and_the_whole_folder(env):
    client, _, db, tmp_path, _ = env
    folder = _meeting_folder(tmp_path)
    row = db.save_file_transcription(
        "Me: hi", "en", 1000, folder.name, kind="meeting", audio_path="audio/meetings/" + folder.name + "/meeting.wav"
    )

    resp = client.delete(f"/api/file-transcriptions/{row.id}")

    assert resp.status_code == 200 and resp.get_json() == {"ok": True}
    assert not folder.exists()
    assert db.get_file_transcription(row.id) is None
    assert client.get("/api/file-transcriptions").get_json() == []


def test_a_meeting_without_a_mix_is_found_by_its_name(env):
    client, _, db, tmp_path, _ = env
    folder = _meeting_folder(tmp_path, mix=False)
    row = db.save_file_transcription("Me: hi", "en", 1000, folder.name, kind="meeting", audio_path=None)

    assert client.delete(f"/api/file-transcriptions/{row.id}").status_code == 200
    assert not folder.exists()


def test_missing_meeting_files_do_not_block_the_delete(env):
    client, _, db, _, _ = env
    row = db.save_file_transcription(
        "Me: hi", "en", 1000, "meeting-gone", kind="meeting", audio_path="audio/meetings/meeting-gone/meeting.wav"
    )
    assert client.delete(f"/api/file-transcriptions/{row.id}").status_code == 200
    assert db.get_file_transcription(row.id) is None


def test_a_folder_that_is_not_a_meeting_is_never_removed(env):
    client, _, db, tmp_path, _ = env
    other = tmp_path / "audio" / "meetings" / "holiday-photos"
    other.mkdir(parents=True)
    (other / "a.jpg").write_bytes(b"x")
    row = db.save_file_transcription(
        "x", "en", 1000, "holiday-photos", kind="meeting", audio_path="audio/meetings/holiday-photos/meeting.wav"
    )
    assert client.delete(f"/api/file-transcriptions/{row.id}").status_code == 200
    assert (other / "a.jpg").exists()


def test_deleting_an_upload_removes_its_stored_audio(env):
    client, _, db, tmp_path, _ = env
    audio = tmp_path / "audio" / "upload.wav"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(b"x")
    row = db.save_file_transcription("hello", "en", 1000, "upload.wav", audio_path="audio/upload.wav")

    assert client.delete(f"/api/file-transcriptions/{row.id}").status_code == 200
    assert not audio.exists() and db.get_file_transcription(row.id) is None


def test_deleting_an_upload_without_audio_or_with_a_missing_file(env):
    client, _, db, *_ = env
    plain = db.save_file_transcription("hello", "en", 1000, "a.wav")
    gone = db.save_file_transcription("hello", "en", 1000, "b.wav", audio_path="audio/gone.wav")
    assert client.delete(f"/api/file-transcriptions/{plain.id}").status_code == 200
    assert client.delete(f"/api/file-transcriptions/{gone.id}").status_code == 200
    assert client.get("/api/file-transcriptions").get_json() == []


def test_an_upload_never_deletes_a_file_outside_the_database_folder(env, tmp_path_factory):
    client, _, db, *_ = env
    outside = tmp_path_factory.mktemp("elsewhere") / "keep.wav"
    outside.write_bytes(b"x")
    row = db.save_file_transcription("hello", "en", 1000, "a.wav", audio_path=str(outside))
    resp = client.delete(f"/api/file-transcriptions/{row.id}")
    assert resp.status_code == 500 and "outside the app's audio folders" in resp.get_json()["error"]
    assert outside.exists() and db.get_file_transcription(row.id) is not None  # the row still names the file
    outside.unlink()
    assert client.delete(f"/api/file-transcriptions/{row.id}").status_code == 200


def test_deleting_an_unknown_entry_is_a_404(env):
    client, *_ = env
    resp = client.delete("/api/file-transcriptions/999")
    assert resp.status_code == 404 and "error" in resp.get_json()


def test_the_page_has_a_recordings_tab_and_in_page_delete_confirmation():
    static = Path(__file__).resolve().parents[1] / "src" / "nexusvox" / "dashboard" / "static"
    html = (static / "index.html").read_text(encoding="utf-8")
    js = dashboard_source()
    assert 'data-tab="recordings"' in html and 'id="meeting-consent"' in html
    assert 'data-tab="meetings"' not in html and 'data-tab="upload"' not in html
    assert "Inform all participants before you record" in html
    section = js[js.index("function askDeleteRecording") : js.index("// ── Audio player")]
    assert "confirm(" not in section and "alert(" not in section


def test_the_upload_tab_shows_the_selected_file_and_lets_it_be_removed():
    static = Path(__file__).resolve().parents[1] / "src" / "nexusvox" / "dashboard" / "static"
    html = (static / "index.html").read_text(encoding="utf-8")
    js = dashboard_source()
    css = (static / "style.css").read_text(encoding="utf-8")
    for element_id in ("upload-selected-name", "upload-selected-meta", "upload-remove", "upload-zone-ready"):
        assert f'id="{element_id}"' in html
    assert "Ready to transcribe" in html
    section = js[js.index("function selectUploadFile") : js.index("uploadBrowse.addEventListener")]
    assert 'classList.toggle("has-file"' in section and "formatFileSize(file.size)" in section
    handler = js[js.index("uploadRemoveBtn.addEventListener") :]
    handler = handler[: handler.index("});")]
    assert "selectUploadFile(null)" in handler and "uploadBrowse.focus()" in handler
    assert "#upload-transcribe:disabled" in css and ".upload-zone.has-file.drag-over" in css
    assert ".btn:disabled" in css  # the shared button set carries the disabled look
    assert "--green-fill" not in css[css.index(".upload-zone.has-file") :][:400]


# -- the dictation hotkey may not clash with the meeting hotkey -----------------------------------


def test_dictation_hotkey_cannot_be_set_to_something_the_meeting_hotkey_would_start(env):
    client, *_ = env
    resp = client.post("/api/settings/hotkey", json={"modifiers": ["ctrl", "shift"], "key": ""})  # = meeting hotkey
    assert resp.status_code == 400 and "meeting hotkey" in resp.get_json()["error"]
    assert client.get("/api/settings").get_json()["hotkey_modifiers"] == ["ctrl", "win"]
    resp = client.post("/api/settings/hotkey", json={"modifiers": ["ctrl", "alt"], "key": ""})
    assert resp.status_code == 200


# -- one press at a time, and what the hotkey reports ---------------------------------------------


def test_toggle_reports_what_it_did_and_can_ask_for_consent_first(env):
    _, api, _, _, started = env
    assert api.toggle_meeting(ask_consent=True)["action"] == "consent"
    assert not api.get_meeting_status()["recording"]
    api.set_meeting_consent_hint(False)
    assert api.toggle_meeting(ask_consent=True)["action"] == "start"
    assert api.toggle_meeting(ask_consent=True)["action"] == "stop"  # stopping never asks
    assert len(started) == 1


def test_a_stop_that_finds_the_transcriber_busy_says_the_recording_is_saved(env, monkeypatch):
    _, api, *_ = env
    monkeypatch.setattr(api, "start_meeting_transcription", lambda f: {"ok": False, "busy": True, "error": "x"})
    api.start_meeting()
    result = api.toggle_meeting()
    assert result["action"] == "stop" and result["busy"] is True and "saved" in result["error"]


def test_concurrent_toggles_never_start_two_meetings(env, monkeypatch):
    import threading

    _, api, *_ = env
    # Folders are named by the second: give each recorder its own, as a real clock would.
    count = iter(range(100))
    monkeypatch.setattr(
        api._meeting, "_factory", lambda base, cfg: _NamedRecorder(base, f"meeting-20261026-1000{next(count):02d}")
    )
    api.set_meeting_consent_hint(False)
    results: list[dict] = []
    threads = [threading.Thread(target=lambda: results.append(api.toggle_meeting())) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # strictly alternating start/stop: no call fails with "already being recorded"
    assert all(r["ok"] for r in results)
    assert sorted(r["action"] for r in results) == ["start"] * 3 + ["stop"] * 3


class _NamedRecorder(FakeRecorder):
    def __init__(self, base: Path, name: str) -> None:
        super().__init__(base)
        self.folder = base / name


def _app(monkeypatch, result, beeps, opened):
    try:
        import nexusvox.app.core as app_module
    except Exception:  # Windows-only imports (pynput hook, tray, SendInput) on other platforms
        pytest.skip("nexusvox.app.core needs the Windows runtime")
    app = app_module.NexusVoxApp.__new__(app_module.NexusVoxApp)
    app._meeting_toggle_lock = threading.Lock()
    app._db, app._config = None, Config()

    class Api:
        def toggle_meeting(self, *, ask_consent=False):
            if isinstance(result, Exception):
                raise result
            return result

    patch_app(monkeypatch, "ensure_dashboard_api", lambda db, config, a: Api())
    patch_app(monkeypatch, "open_dashboard", lambda db, config, app=None, tab="": opened.append(tab))
    patch_app(monkeypatch, "_play", lambda beep: beeps.append(beep.__name__))
    return app


@pytest.mark.parametrize(
    ("result", "beeps", "opened"),
    [
        ({"ok": True, "action": "start"}, ["beep_start"], []),
        ({"ok": True, "action": "stop"}, ["beep_stop"], []),
        # the recording ended, only the transcription has to wait: not an error
        ({"ok": False, "busy": True, "action": "stop"}, ["beep_stop"], []),
        ({"ok": False, "action": "start", "error": "no device"}, ["beep_error"], []),
        ({"ok": True, "action": "consent"}, [], ["recordings"]),
        (RuntimeError("boom"), ["beep_error"], []),
    ],
)
def test_the_hotkey_beeps_for_what_happened(monkeypatch, result, beeps, opened):
    got_beeps, got_opened = [], []
    _app(monkeypatch, result, got_beeps, got_opened)._toggle_meeting()
    assert (got_beeps, got_opened) == (beeps, opened)


def test_a_press_while_the_previous_one_is_handled_is_ignored(monkeypatch):
    beeps, opened = [], []
    app = _app(monkeypatch, {"ok": True, "action": "start"}, beeps, opened)
    app._meeting_toggle_lock.acquire()
    app._toggle_meeting()
    assert beeps == [] and opened == []


# -- speaker turns for the Recordings tab ---------------------------------------------------------


def test_turns_give_each_speaker_paragraph_its_time(env):
    client, _, db, *_ = env
    words = [Word("Hi.", 1.234, 1.5, speaker=1), Word("Hello", 2.0, 2.4, speaker=2), Word("you.", 2.5, 2.9, speaker=2)]
    text = "Me: Hi.\n\nSpeaker 2: Hello you."
    row = db.save_file_transcription(text, "en", 3000, "m", kind="meeting", words=words)
    plain = db.save_file_transcription("hello", "en", 1000, "call.wav")

    assert client.get(f"/api/file-transcriptions/{row.id}/turns").get_json() == {
        "turns": [{"speaker": 1, "start": 1.23, "end": 1.5}, {"speaker": 2, "start": 2.0, "end": 2.9}]
    }
    assert client.get(f"/api/file-transcriptions/{plain.id}/turns").get_json() == {"turns": []}
    assert client.get("/api/file-transcriptions/999/turns").status_code == 404


# -- renaming -------------------------------------------------------------------------------------


def test_renaming_sets_a_trimmed_title_and_keeps_the_original_name(env):
    client, _, db, *_ = env
    row = db.save_file_transcription("Me: hi", "en", 1000, "meeting-20261026-100000", kind="meeting")

    resp = client.patch(f"/api/file-transcriptions/{row.id}", json={"title": "  Weekly sync  "})

    assert resp.status_code == 200 and resp.get_json()["title"] == "Weekly sync"
    listed = client.get("/api/file-transcriptions").get_json()[0]
    assert listed["title"] == "Weekly sync" and listed["original_filename"] == "meeting-20261026-100000"
    assert db.meeting_folder_names() == {"meeting-20261026-100000"}


def test_an_empty_title_brings_the_original_name_back(env):
    client, _, db, *_ = env
    row = db.save_file_transcription("hello", "en", 1000, "call.wav")
    client.patch(f"/api/file-transcriptions/{row.id}", json={"title": "Call"})

    assert client.patch(f"/api/file-transcriptions/{row.id}", json={"title": "   "}).status_code == 200

    assert client.get("/api/file-transcriptions").get_json()[0]["title"] is None


def test_a_title_is_limited_to_255_characters(env):
    client, _, db, *_ = env
    row = db.save_file_transcription("hello", "en", 1000, "call.wav")

    assert client.patch(f"/api/file-transcriptions/{row.id}", json={"title": "x" * 255}).status_code == 200
    assert client.patch(f"/api/file-transcriptions/{row.id}", json={"title": "x" * 256}).status_code == 400
    assert len(db.get_file_transcription(row.id).title) == 255


def test_a_null_title_clears_it(env):
    client, _, db, *_ = env
    row = db.save_file_transcription("hello", "en", 1000, "call.wav")
    client.patch(f"/api/file-transcriptions/{row.id}", json={"title": "Call"})

    assert client.patch(f"/api/file-transcriptions/{row.id}", json={"title": None}).status_code == 200
    assert db.get_file_transcription(row.id).title is None


def test_a_reserved_windows_name_is_not_used_as_the_export_name(env):
    client, api, db, *_ = env
    api.extensions.add_builtin_exports()
    row = db.save_file_transcription("hello", "en", 1000, "call.wav")
    client.patch(f"/api/file-transcriptions/{row.id}", json={"title": "nul"})

    resp = client.get(f"/api/file-transcriptions/{row.id}/export/txt")

    assert 'filename="_nul.txt"' in resp.headers["Content-Disposition"]


def test_renaming_refuses_unknown_rows_and_bad_bodies(env):
    client, _, db, *_ = env
    row = db.save_file_transcription("hello", "en", 1000, "call.wav")

    assert client.patch("/api/file-transcriptions/999", json={"title": "x"}).status_code == 404
    assert client.patch(f"/api/file-transcriptions/{row.id}", json={"title": 5}).status_code == 400
    assert client.patch(f"/api/file-transcriptions/{row.id}", json={}).status_code == 400
    assert client.patch(f"/api/file-transcriptions/{row.id}", data="nope").status_code == 400


def test_the_export_is_named_after_the_title(env):
    client, api, db, *_ = env
    api.extensions.add_builtin_exports()
    row = db.save_file_transcription("hello", "en", 1000, "meeting-20261026-100000", kind="meeting")
    plain = client.get(f"/api/file-transcriptions/{row.id}/export/txt")
    assert 'filename="meeting-20261026-100000.txt"' in plain.headers["Content-Disposition"]

    client.patch(f"/api/file-transcriptions/{row.id}", json={"title": "Q3: plan/review?"})

    renamed = client.get(f"/api/file-transcriptions/{row.id}/export/txt")
    assert 'filename="Q3_ plan_review_.txt"' in renamed.headers["Content-Disposition"]


def test_a_renamed_meeting_is_still_deleted_with_its_folder(env):
    client, _, db, tmp_path, _ = env
    folder = _meeting_folder(tmp_path)
    row = db.save_file_transcription("Me: hi", "en", 1000, folder.name, kind="meeting")
    client.patch(f"/api/file-transcriptions/{row.id}", json={"title": "Budget talk"})

    assert client.delete(f"/api/file-transcriptions/{row.id}").status_code == 200
    assert not folder.exists()


def test_a_renamed_meeting_does_not_come_back_as_pending(env):
    client, _, db, tmp_path, _ = env
    folder = _meeting_folder(tmp_path)
    row = db.save_file_transcription("Me: hi", "en", 1000, folder.name, kind="meeting")
    client.patch(f"/api/file-transcriptions/{row.id}", json={"title": "Budget talk"})

    assert folder.name not in [p["name"] for p in client.get("/api/meetings/pending").get_json()]


# -- recordings without a transcript --------------------------------------------------------------


def test_a_busy_stop_leaves_a_pending_meeting_that_can_be_transcribed_and_deleted(env, monkeypatch):
    client, api, db, tmp_path, started = env
    monkeypatch.setattr(api, "start_meeting_transcription", lambda f: {"ok": False, "busy": True, "error": "x"})
    client.post("/api/meetings/start")
    assert client.get("/api/meetings/pending").get_json() == []  # still recording
    client.post("/api/meetings/stop")

    pending = client.get("/api/meetings/pending").get_json()
    assert [p["name"] for p in pending] == ["meeting-20261026-100000"]

    monkeypatch.setattr(api, "start_meeting_transcription", lambda f: started.append(f) or {"ok": True, "job_id": "j2"})
    resp = client.post("/api/meetings/pending/meeting-20261026-100000/transcribe")
    assert resp.status_code == 200 and resp.get_json()["job_id"] == "j2"

    assert client.delete("/api/meetings/pending/meeting-20261026-100000").status_code == 200
    assert not (tmp_path / "audio" / "meetings" / "meeting-20261026-100000").exists()
    assert client.get("/api/meetings/pending").get_json() == []


def test_a_meeting_left_by_a_quit_shows_up_and_a_transcribed_one_does_not(env):
    client, api, db, tmp_path, _ = env
    _meeting_folder(tmp_path, "meeting-20261026-090000")
    _meeting_folder(tmp_path, "meeting-20261026-080000")
    db.save_file_transcription("Me: hi", "en", 1000, "meeting-20261026-080000", kind="meeting")
    api.start_meeting()
    api.shutdown_meeting()
    names = [p["name"] for p in client.get("/api/meetings/pending").get_json()]
    assert "meeting-20261026-100000" in names  # the one the quit closed
    assert "meeting-20261026-090000" in names and "meeting-20261026-080000" not in names


def test_pending_endpoints_refuse_names_that_are_not_pending_meetings(env):
    client, _, _, tmp_path, _ = env
    (tmp_path / "audio" / "meetings").mkdir(parents=True)
    (tmp_path / "keep").mkdir()
    for name in ("holiday", "meeting-20260101-000000", "meeting-..-keep"):
        assert client.delete(f"/api/meetings/pending/{name}").status_code == 404
        assert client.post(f"/api/meetings/pending/{name}/transcribe").status_code == 404
    assert (tmp_path / "keep").exists()


# -- a delete that fails halfway can be retried ---------------------------------------------------


def test_a_locked_file_keeps_meeting_json_so_the_delete_can_be_retried(env, monkeypatch):
    client, _, db, tmp_path, _ = env
    folder = _meeting_folder(tmp_path)
    row = db.save_file_transcription("x", "en", 1000, folder.name, kind="meeting", audio_path=None)
    real_unlink = Path.unlink

    def locked(self, *args, **kwargs):
        if self.name == "meeting.wav":
            raise PermissionError("in use")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", locked)
    resp = client.delete(f"/api/file-transcriptions/{row.id}")
    assert resp.status_code == 500
    assert db.get_file_transcription(row.id) is not None  # the row stays: nothing is half deleted
    assert (folder / META_FILENAME).exists() and (folder / "meeting.wav").exists()
    assert not (folder / "mic.wav").exists()

    monkeypatch.setattr(Path, "unlink", real_unlink)  # the player let go
    assert client.delete(f"/api/file-transcriptions/{row.id}").status_code == 200
    assert not folder.exists()


# -- devices ----------------------------------------------------------------------------------------


def test_an_output_named_like_another_one_gets_its_own_loopback():
    from nexusvox.meetings.recorder import LoopbackSource

    outputs = [
        {"name": "Speakers (Realtek)", "maxOutputChannels": 2, "index": 1},
        {"name": "Speakers (Realtek) 2", "maxOutputChannels": 2, "index": 2},
    ]
    loopbacks = [
        {"name": "Speakers (Realtek) 2 [Loopback]", "index": 12},  # listed first, but a different device
        {"name": "Speakers (Realtek) [Loopback]", "index": 11},
    ]

    class FakePa:
        def get_host_api_info_by_type(self, kind):
            return {"defaultOutputDevice": 1, "deviceCount": 2, "index": 0}

        def get_device_info_by_index(self, i):
            return outputs[i - 1]

        def get_device_info_by_host_api_device_index(self, api, i):
            return outputs[i]

        def get_loopback_device_info_generator(self):
            return iter(loopbacks)

    class FakePyAudio:
        paWASAPI = 13

    assert LoopbackSource("Speakers (Realtek)")._find_device(FakePa(), FakePyAudio)["index"] == 11
    assert LoopbackSource("Speakers (Realtek) 2")._find_device(FakePa(), FakePyAudio)["index"] == 12


def test_portaudio_is_only_refreshed_while_no_stream_is_open():
    from nexusvox.audio import devices
    from nexusvox.audio import state as audio_state

    devices._last_refresh = 0.0  # no restart just happened
    calls: list[str] = []

    class FakeSd:
        @staticmethod
        def _terminate():
            calls.append("terminate")

        @staticmethod
        def _initialize():
            calls.append("initialize")

    devices.refresh_devices(FakeSd)
    assert calls == ["terminate", "initialize"]

    calls.clear()
    audio_state.stream_opened()  # a dictation or meeting stream is open
    try:
        devices.refresh_devices(FakeSd)
    finally:
        audio_state.stream_closed()
    assert calls == []
    assert audio_state.streams_open() == 0


def test_reset_to_default_is_refused_while_the_meeting_hotkey_contains_the_default_chord(env):
    client, *_ = env
    assert (
        client.post("/api/settings/hotkey", json={"modifiers": ["ctrl", "shift", "alt"], "key": ""}).status_code == 200
    )
    assert (
        client.post("/api/settings/meeting-hotkey", json={"modifiers": ["ctrl", "win"], "key": "F8"}).status_code == 200
    )
    resp = client.post("/api/settings/hotkey", json={"modifiers": ["ctrl", "win"], "key": ""})
    assert resp.status_code == 400 and "change the meeting hotkey first" in resp.get_json()["error"]


@pytest.mark.parametrize(
    ("filename", "expected"),
    [("aux.wav", "_aux.txt"), ("com1.mp3", "_com1.txt"), ("a|b.wav", "a_b.txt"), ("call.wav", "call.txt")],
)
def test_an_untitled_upload_gets_a_safe_export_name(env, filename, expected):
    client, api, db, *_ = env
    api.extensions.add_builtin_exports()
    row = db.save_file_transcription("hello", "en", 1000, filename)

    resp = client.get(f"/api/file-transcriptions/{row.id}/export/txt")

    assert f'filename="{expected}"' in resp.headers["Content-Disposition"]


@pytest.mark.parametrize("content", ["[]", "null", "5", '"text"'])
def test_a_meeting_json_that_is_no_object_does_not_break_the_pending_list(env, content):
    client, _, _, tmp_path, _ = env
    good = _meeting_folder(tmp_path, "meeting-20261026-100000")
    (good / META_FILENAME).write_text('{"started_at": "2026-10-26T10:00:00Z"}', encoding="utf-8")
    bad = _meeting_folder(tmp_path, "meeting-20261026-110000")
    (bad / META_FILENAME).write_text(content, encoding="utf-8")

    assert client.get("/api/meetings/pending").get_json() == [
        {"name": bad.name, "started_at": None},
        {"name": good.name, "started_at": "2026-10-26T10:00:00Z"},
    ]
    assert client.delete(f"/api/meetings/pending/{bad.name}").status_code == 200
    assert not bad.exists() and good.exists()


def test_a_meeting_json_that_is_no_object_does_not_stop_the_leftover_sweep(env, monkeypatch):
    _, api, db, tmp_path, _ = env
    bad = _meeting_folder(tmp_path, "meeting-20261026-100000")
    (bad / META_FILENAME).write_text("[]", encoding="utf-8")
    later = _meeting_folder(tmp_path, "meeting-20261026-110000")
    (later / META_FILENAME).write_text('{"discard": ["mic.wav"]}', encoding="utf-8")
    monkeypatch.setattr(db, "meeting_folder_names", lambda: [bad.name, later.name])  # the bad one comes first

    api.sweep_meeting_leftovers()

    assert not (later / "mic.wav").exists() and (bad / "mic.wav").exists()


def test_a_job_that_finishes_during_the_pending_read_is_not_listed_as_pending(env, monkeypatch):
    _, api, db, tmp_path, _ = env
    folder = _meeting_folder(tmp_path)

    # The job is running when its name is read and saved to the database right after: it must not be listed.
    def running():
        db.save_file_transcription("Me: hi", "en", 1000, folder.name, kind="meeting")
        return folder.name

    monkeypatch.setattr(api._file_jobs, "running_filename", running)

    assert api.get_pending_meetings() == []


def test_set_model_reports_a_switch_that_cannot_start(session_factory, db, no_config_save):
    def refuse(model_id):
        raise RuntimeError("The app is not running yet")

    api = DashboardAPI(session_factory, Config(), db=db, on_model_switch=refuse)
    from nexusvox.config import MODEL_REGISTRY

    model_id = next(iter(MODEL_REGISTRY))

    result = api.set_model(model_id)

    assert result["ok"] is False and "not running yet" in result["error"]


def test_the_pending_list_waits_for_a_meeting_stop_in_progress(env, monkeypatch):
    _, api, db, tmp_path, _ = env
    folder = _meeting_folder(tmp_path)
    result: list = []
    api._meeting_lock.acquire()  # a stop is between the end of the recording and the start of the job
    thread = threading.Thread(target=lambda: result.append(api.get_pending_meetings()))
    thread.start()
    thread.join(0.3)
    assert thread.is_alive()  # the list does not read the half-way state

    monkeypatch.setattr(api._file_jobs, "running_filename", lambda: folder.name)
    api._meeting_lock.release()
    thread.join(3)

    assert result == [[]]
