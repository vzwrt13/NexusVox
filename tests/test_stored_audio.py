"""Stored dictation audio: the Review tab shows only while there is something to review, and the audio can be
deleted without touching texts, history, meetings, uploads or flagged corrections."""

import re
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

    def make(store_audio: bool):
        config = Config(database=DatabaseConfig(path=str(tmp_path / "test.db"), store_audio=store_audio))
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
    assert "Review tab, which shows only while this is on or stored audio is left" in html


def test_a_link_to_the_hidden_review_tab_waits_for_the_settings_and_then_leads_home():
    init = (STATIC / "dashboard-init.js").read_text(encoding="utf-8")
    core = (STATIC / "dashboard-core.js").read_text(encoding="utf-8")

    assert "settingsReady.catch" in init  # the tab hash is read after the settings decided on the tab
    assert "if (!btn || !panel || btn.hidden) return false;" in core  # a hidden tab is not opened ...
    assert 'activateTab("home")' in core  # ... and the hash restore falls back to Home


def test_the_count_is_files_and_size_of_what_exists(make_client, db, tmp_path):
    _store(db, tmp_path, "one", 100)
    _store(db, tmp_path, "two", 250)
    gone, wav = _store(db, tmp_path, "gone", 999)
    wav.unlink()

    assert make_client(False).get("/api/settings/stored-audio").get_json() == {"files": 2, "bytes": 350}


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
