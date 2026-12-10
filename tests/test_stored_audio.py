"""Stored dictation audio: the Review tab shows only while there is something to review, and the audio can be
deleted without touching texts, history, meetings, uploads or flagged corrections."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from dashboard_js import STATIC

from nexusvox.config import Config, DatabaseConfig
from nexusvox.dashboard import _create_app
from nexusvox.dashboard.api import DashboardAPI
from nexusvox.storage.models import FileTranscription, Transcription


@pytest.fixture
def make_client(tmp_path, db, session_factory, no_config_save):
    """`make_client(store_audio=...)`: a dashboard client whose data folder is the test's own temp folder."""

    def make(store_audio: bool, audio_dir: str = "audio"):
        database = DatabaseConfig(path=str(tmp_path / "test.db"), store_audio=store_audio, audio_dir=audio_dir)
        config = Config(database=database)
        app = _create_app(DashboardAPI(session_factory, config, db=db))
        app.config["TESTING"] = True
        return app.test_client()

    return make


def _store(db, tmp_path, text: str, size: int = 100) -> tuple[int, Path]:
    """A dictation with a stored audio file of `size` bytes."""
    record = db.save_transcription(text, "en", 500)
    audio = tmp_path / "audio"
    audio.mkdir(exist_ok=True)
    wav = audio / f"{record.id}_1.wav"
    wav.write_bytes(b"x" * size)
    db.update_audio_path(record.id, f"audio/{wav.name}")
    return record.id, wav


def _audio_path(session_factory, tid: int):
    with session_factory() as session:
        return session.get(Transcription, tid).audio_path


def test_the_review_tab_is_hidden_while_storing_is_off_and_nothing_is_stored(make_client):
    assert make_client(False).get("/api/settings").get_json()["review_tab"] is False


def test_switching_storing_on_shows_the_review_tab_at_once(make_client):
    client = make_client(False)
    resp = client.post("/api/settings/store-audio", json={"enabled": True})

    assert resp.get_json()["review_tab"] is True


def test_the_review_tab_stays_while_audio_is_left_with_storing_off(make_client, db, tmp_path):
    _store(db, tmp_path, "kept")

    assert make_client(False).get("/api/settings").get_json()["review_tab"] is True


def test_the_page_starts_with_the_review_tab_hidden_and_says_what_the_setting_is_for():
    html = (STATIC / "index.html").read_text(encoding="utf-8")

    assert re.search(r'<button[^>]*id="review-tab-button"[^>]*\bhidden\b', html)
    # `.tab { display: flex }` would otherwise beat the attribute and leave the tab in the sidebar
    assert re.search(r"^\.tab\[hidden\]\s*\{\s*display:\s*none;", (STATIC / "style.css").read_text("utf-8"), re.M)
    assert "Review tab, which shows only while this is on or stored audio is left" in html


def test_a_link_to_the_hidden_review_tab_waits_for_the_settings_and_then_leads_home():
    init = (STATIC / "dashboard-init.js").read_text(encoding="utf-8")
    core = (STATIC / "dashboard-core.js").read_text(encoding="utf-8")

    # only a `#review` link waits for `/api/settings`, and not for every list the settings load fetches
    assert 'hash.startsWith("#review")' in init and "settingsReady.catch" not in init
    assert "if (!btn || !panel || btn.hidden) return false;" in core  # a hidden tab is not opened ...
    assert 'activateTab("home")' in core  # ... and the hash restore falls back to Home


def test_the_count_is_files_and_size_of_what_exists(make_client, db, tmp_path):
    _store(db, tmp_path, "one", 100)
    _store(db, tmp_path, "two", 250)
    gone, wav = _store(db, tmp_path, "gone", 999)
    wav.unlink()

    # the dictation whose file is gone is counted apart: the deletion clears its name
    assert make_client(False).get("/api/settings/stored-audio").get_json() == {"files": 2, "bytes": 350, "missing": 1}


def test_deleting_removes_only_dictation_audio(make_client, db, session_factory, tmp_path):
    first, first_wav = _store(db, tmp_path, "first")
    flagged, flagged_wav = _store(db, tmp_path, "flagged")
    db.flag_transcription(flagged)
    db.update_correction(flagged, "corrected")
    missing, missing_wav = _store(db, tmp_path, "missing")
    missing_wav.unlink()
    meeting = tmp_path / "meetings" / "m1" / "meeting.wav"
    meeting.parent.mkdir(parents=True)
    meeting.write_bytes(b"meeting")
    upload = db.save_file_transcription("upload text", "en", 900, "talk.mp3", audio_path="uploads/talk.wav")
    (tmp_path / "uploads").mkdir()
    (tmp_path / "uploads" / "talk.wav").write_bytes(b"upload")
    failed = tmp_path / "audio" / "failed" / "1700000000000-deadbeef.wav"
    failed.parent.mkdir()
    failed.write_bytes(b"kept take")

    body = make_client(False).post("/api/settings/stored-audio/delete").get_json()

    assert body["ok"] is True and body["deleted"] == 2 and body["failed"] == 0
    assert (body["files"], body["bytes"]) == (0, 0)
    assert not first_wav.exists() and not flagged_wav.exists()
    # no row keeps pointing to a file that is gone
    assert [_audio_path(session_factory, tid) for tid in (first, flagged, missing)] == [None, None, None]
    # texts, history and the flagged correction stay
    with session_factory() as session:
        row = session.get(Transcription, flagged)
        assert (row.text, row.flagged, row.corrected_text) == ("flagged", 1, "corrected")
        assert session.get(Transcription, first).text == "first"
        assert session.get(FileTranscription, upload.id).audio_path == "uploads/talk.wav"
    # meetings, uploads and the recordings kept by the safety net stay
    assert meeting.read_bytes() == b"meeting"
    assert (tmp_path / "uploads" / "talk.wav").exists()
    assert failed.read_bytes() == b"kept take"


def test_deleting_the_last_audio_hides_the_review_tab_while_storing_is_off(make_client, db, tmp_path):
    _store(db, tmp_path, "only")
    client = make_client(False)
    assert client.get("/api/settings").get_json()["review_tab"] is True

    client.post("/api/settings/stored-audio/delete")

    assert client.get("/api/settings").get_json()["review_tab"] is False


def test_deleting_with_storing_on_keeps_the_review_tab(make_client, db, tmp_path):
    _store(db, tmp_path, "only")
    client = make_client(True)

    client.post("/api/settings/stored-audio/delete")

    assert client.get("/api/settings").get_json()["review_tab"] is True


def test_a_file_that_cannot_be_deleted_keeps_its_row(make_client, db, session_factory, tmp_path, monkeypatch):
    stuck, stuck_wav = _store(db, tmp_path, "stuck")
    other, _ = _store(db, tmp_path, "other")
    real_unlink = Path.unlink

    def unlink(self, *args, **kwargs):
        if self == stuck_wav.resolve():
            raise PermissionError("in use")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)

    body = make_client(False).post("/api/settings/stored-audio/delete").get_json()

    assert body["ok"] is False and body["failed"] == 1 and body["deleted"] == 1
    assert _audio_path(session_factory, stuck) is not None and stuck_wav.exists()
    assert _audio_path(session_factory, other) is None
    assert body["files"] == 1  # the page shows what is left


def test_a_path_outside_the_data_folder_is_never_deleted(make_client, db, session_factory, tmp_path):
    outside = tmp_path.parent / f"{tmp_path.name}-outside.wav"
    outside.write_bytes(b"not ours")
    record = db.save_transcription("odd", "en", 500)
    db.update_audio_path(record.id, f"../{outside.name}")

    body = make_client(False).post("/api/settings/stored-audio/delete").get_json()

    assert outside.read_bytes() == b"not ours" and body["failed"] == 1
    assert _audio_path(session_factory, record.id) is not None


def test_dictations_naming_files_that_are_gone_can_be_cleared(make_client, db, session_factory, tmp_path):
    first, first_wav = _store(db, tmp_path, "first")
    second, second_wav = _store(db, tmp_path, "second")
    first_wav.unlink()
    second_wav.unlink()  # a user emptied the audio folder by hand
    client = make_client(False)

    assert client.get("/api/settings").get_json()["review_tab"] is True  # the rows still name audio
    assert client.get("/api/settings/stored-audio").get_json() == {"files": 0, "bytes": 0, "missing": 2}

    body = client.post("/api/settings/stored-audio/delete").get_json()

    assert body["ok"] is True and body["deleted"] == 0 and body["missing"] == 0
    assert [_audio_path(session_factory, tid) for tid in (first, second)] == [None, None]
    assert client.get("/api/settings").get_json()["review_tab"] is False


def test_the_delete_button_is_on_while_a_dictation_names_a_missing_file():
    settings = (STATIC / "dashboard-settings.js").read_text(encoding="utf-8")

    assert "storedAudioDelete.disabled = !files && !gone;" in settings


def test_audio_in_a_folder_outside_the_database_folder_is_deleted(make_client, db, session_factory, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    record = db.save_transcription("far away", "en", 500)
    wav = outside / f"{record.id}_1.wav"
    wav.write_bytes(b"x" * 40)
    db.update_audio_path(record.id, str(wav))  # an absolute `audio_dir` stores absolute paths
    client = make_client(False, audio_dir=str(outside))

    assert client.get("/api/settings/stored-audio").get_json()["files"] == 1
    body = client.post("/api/settings/stored-audio/delete").get_json()

    assert body["ok"] is True and body["deleted"] == 1 and not wav.exists()
    assert _audio_path(session_factory, record.id) is None


def test_a_kept_failed_take_is_never_dictation_audio(make_client, db, session_factory, tmp_path):
    record = db.save_transcription("odd", "en", 500)
    take = tmp_path / "audio" / "failed" / "1700000000000-deadbeef.wav"
    take.parent.mkdir(parents=True)
    take.write_bytes(b"kept take")
    db.update_audio_path(record.id, "audio/failed/" + take.name)

    body = make_client(False).post("/api/settings/stored-audio/delete").get_json()

    assert take.read_bytes() == b"kept take" and body["failed"] == 1


def test_a_failed_save_leaves_the_live_setting_as_it_was(make_client, db, patch_api):
    def refuse(config, path=None):
        raise PermissionError("config.toml is locked")

    patch_api("save_config", refuse)
    client = make_client(False)

    with pytest.raises(PermissionError):
        client.post("/api/settings/store-audio", json={"enabled": True})

    # dictations read the live value, so a switch that shows off must mean off
    assert client.get("/api/settings").get_json()["store_audio"] is False


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node")
def test_next_tip_always_moves_to_another_tip_while_the_review_tab_is_hidden():
    source = (STATIC / "dashboard-home.js").read_text(encoding="utf-8")
    tips = re.search(r"^const HOME_TIPS = \[.*?\n\];", source, re.S | re.M).group(0)
    functions = "".join(
        re.search(rf"^function {name}\(.*?^}}\n", source, re.S | re.M).group(0)
        for name in ("homeTips", "showHomeTip", "nextHomeTip")
    )
    script = f"""
      const el = {{ hidden: true, textContent: "" }};
      const document = {{ getElementById: () => el }};
      {tips}
      {functions}
      let homeTipIndex = HOME_TIPS.length - 1;
      const shown = [];
      for (let i = 0; i < 20; i++) {{ nextHomeTip(); shown.push(el.textContent); }}
      console.log(JSON.stringify(shown));
    """
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, encoding="utf-8", check=True)
    shown = json.loads(out.stdout)

    assert all(a != b for a, b in zip(shown, shown[1:], strict=False))
    assert not any(tip.startswith("Review ") for tip in shown)


def test_an_unreachable_audio_folder_refuses_the_deletion_and_changes_nothing(
    make_client, db, session_factory, tmp_path
):
    record = db.save_transcription("on a drive that is not connected", "en", 500)
    gone = tmp_path / "not-connected" / "audio"  # neither the folder nor the one it sits in exists
    db.update_audio_path(record.id, str(gone / "1_1.wav"))
    client = make_client(False, audio_dir=str(gone))

    assert client.get("/api/settings/stored-audio").get_json() == {
        "files": 0,
        "bytes": 0,
        "missing": 0,
        "unreachable": True,
    }
    resp = client.post("/api/settings/stored-audio/delete")

    assert resp.status_code == 500 and "cannot be reached" in resp.get_json()["error"]
    assert _audio_path(session_factory, record.id) == str(gone / "1_1.wav")


def test_a_deleted_audio_folder_on_a_reachable_drive_is_not_unreachable(make_client, db, session_factory, tmp_path):
    record = db.save_transcription("folder removed by hand", "en", 500)
    db.update_audio_path(record.id, "audio/1_1.wav")  # tmp_path exists, `audio` inside it does not
    client = make_client(False)

    assert client.get("/api/settings/stored-audio").get_json()["missing"] == 1
    assert client.post("/api/settings/stored-audio/delete").get_json()["ok"] is True
    assert _audio_path(session_factory, record.id) is None


def test_the_page_says_why_a_deletion_was_refused():
    settings = (STATIC / "dashboard-settings.js").read_text(encoding="utf-8")

    assert "stored.unreachable" in settings and "text = body.error;" in settings


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node")
def test_the_page_start_restores_the_tab_without_the_settings_script_and_without_waiting_for_the_settings():
    init = (STATIC / "dashboard-init.js").read_text(encoding="utf-8")
    start = re.search(r'document\.addEventListener\("DOMContentLoaded", \(\) => \{.*?^\}\);', init, re.S | re.M).group(
        0
    )

    def run(hash_: str, *, settings_script: bool) -> list[str]:
        settings = (
            """
            function loadSettings() { calls.push("loadSettings"); return new Promise(() => {}); }
            const settingsRead = new Promise(() => {}); // the database never answers
            """
            if settings_script
            else ""
        )
        script = f"""
          const calls = [];
          let FEATURES = {{}}, featuresReady, settingsReady;
          const window = {{ location: {{ hash: {json.dumps(hash_)} }} }};
          const document = {{ addEventListener: (name, fn) => {{ document.start = fn; }} }};
          {settings}
          function loadFeatures() {{ return Promise.resolve(); }}
          function loadExtensions() {{ calls.push("loadExtensions"); return Promise.resolve(); }}
          function restoreTabFromHash() {{ calls.push("restoreTabFromHash"); }}
          function markHistoryReady() {{}}
          function loadMeetingSettings() {{}}
          function openSetupOnFreshInstall() {{}}
          {start}
          document.start();
          setTimeout(() => {{ console.log(JSON.stringify(calls)); process.exit(0); }}, 300);
        """
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, encoding="utf-8", check=True)
        return json.loads(out.stdout)

    # the settings script failed to load: the extensions and the tab still start
    assert run("#analytics", settings_script=False) == ["loadExtensions", "restoreTabFromHash"]
    # a locked database: every tab but a link to Review starts at once
    assert run("#analytics", settings_script=True) == ["loadSettings", "loadExtensions", "restoreTabFromHash"]
    # a link to Review waits for the settings, but not for ever (2 s at most), so it is still pending at 0.3 s
    assert "restoreTabFromHash" not in run("#review", settings_script=True)
