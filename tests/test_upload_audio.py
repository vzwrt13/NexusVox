"""The app's own playable copy of an uploaded file: kept, played, switched off and deleted, while the user's original
file and everyone else's audio stay as they are."""

import errno
import io
import time
import wave
from types import SimpleNamespace

import pytest
from dashboard_js import STATIC

from nexusvox.config import Config, DatabaseConfig
from nexusvox.dashboard import _create_app
from nexusvox.dashboard.api import DashboardAPI
from nexusvox.transcription.transcriber import TranscriptionResult


def _stereo_wav() -> bytes:
    """One second of 44.1 kHz stereo, so a kept copy can be told from the file that was sent."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(44_100)
        wf.writeframes(b"\x10\x00\x20\x00" * 44_100)
    return buf.getvalue()


@pytest.fixture
def env(tmp_path, db, session_factory, no_config_save, monkeypatch):
    """A dashboard whose data folder is `tmp_path/data`, an upload's temporary folder and the user's own file."""
    for name in ("data", "temp", "home-files"):
        (tmp_path / name).mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "temp"))
    config = Config(database=DatabaseConfig(path=str(tmp_path / "data" / "test.db")))
    api = DashboardAPI(session_factory, config, db=db)
    app = _create_app(api)
    app.config["TESTING"] = True
    original = tmp_path / "home-files" / "interview.wav"
    original.write_bytes(_stereo_wav())

    async def transcribed(wav, cfg, **kwargs):
        result = TranscriptionResult()
        result.finalize(text="made up words")
        return result

    monkeypatch.setattr("nexusvox.dashboard.api_files.transcribe_file", transcribed)
    return SimpleNamespace(
        client=app.test_client(),
        api=api,
        config=config,
        db=db,
        original=original,
        uploads=tmp_path / "data" / "audio" / "uploads",
        temp=tmp_path / "temp",
        tmp_path=tmp_path,
    )


def _upload(env) -> dict:
    """Send the user's file like the page does and return the job once it ended."""
    with env.original.open("rb") as body:
        resp = env.client.post(
            "/api/file-transcribe",
            data={"file": (body, env.original.name)},
            content_type="multipart/form-data",
        )
    assert resp.status_code == 202, resp.get_json()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        job = env.client.get(f"/api/file-transcribe/{resp.get_json()['job_id']}").get_json()
        if job["state"] != "running":
            return job
        time.sleep(0.01)
    raise AssertionError("file job did not end")


def _files(folder) -> list:
    return sorted(folder.iterdir()) if folder.is_dir() else []


def _original_untouched(env) -> bool:
    return _files(env.original.parent) == [env.original] and env.original.read_bytes() == _stereo_wav()


def test_an_upload_keeps_a_playable_copy_and_the_player_can_seek_in_it(env):
    job = _upload(env)

    assert job["state"] == "done" and job["result"]["notes"] == []
    (kept,) = _files(env.uploads)
    with wave.open(str(kept), "rb") as wf:
        assert (wf.getframerate(), wf.getnchannels(), wf.getsampwidth()) == (16_000, 1, 2)
        assert wf.getnframes() == pytest.approx(16_000, abs=50)
    (row,) = env.client.get("/api/file-transcriptions").get_json()
    assert row["has_audio"] is True and row["kind"] == "upload"
    # relative to the database folder, so the data folder can be moved
    assert env.db.get_file_transcription(row["id"]).audio_path.replace("\\", "/") == f"audio/uploads/{kept.name}"

    url = f"/api/file-transcriptions/{row['id']}/audio"
    whole = env.client.get(url)
    assert whole.status_code == 200 and whole.mimetype == "audio/wav" and whole.data == kept.read_bytes()
    part = env.client.get(url, headers={"Range": "bytes=1000-1999"})
    assert part.status_code == 206 and part.data == kept.read_bytes()[1000:2000]
    assert _files(env.temp) == [] and _original_untouched(env)


def test_two_uploads_of_the_same_file_keep_a_copy_each(env):
    assert [_upload(env)["state"], _upload(env)["state"]] == ["done", "done"]

    assert len(_files(env.uploads)) == 2


def test_switched_off_an_upload_stores_no_audio(env):
    assert env.config.meeting.store_audio is True  # the default is unchanged
    env.client.post("/api/settings/meeting-store-audio", json={"enabled": False})

    job = _upload(env)

    assert job["state"] == "done" and job["result"]["notes"] == []
    assert _files(env.uploads) == []
    (row,) = env.client.get("/api/file-transcriptions").get_json()
    assert row["has_audio"] is False
    assert env.client.get(f"/api/file-transcriptions/{row['id']}/audio").status_code == 404


def test_switching_it_off_leaves_stored_copies_alone(env):
    _upload(env)
    env.client.post("/api/settings/meeting-store-audio", json={"enabled": False})

    assert len(_files(env.uploads)) == 1


def test_deleting_the_recording_deletes_the_copy_and_never_the_original(env):
    _upload(env)
    _upload(env)
    first, second = (r["id"] for r in env.client.get("/api/file-transcriptions").get_json())

    assert env.client.delete(f"/api/file-transcriptions/{first}").status_code == 200

    assert [p.name for p in _files(env.uploads)] == [
        env.db.get_file_transcription(second).audio_path.replace("\\", "/").rsplit("/", 1)[1]
    ]
    assert _original_untouched(env)


def test_the_copy_is_kept_and_deleted_in_an_audio_folder_outside_the_data_folder(env):
    env.config.database.audio_dir = str(env.tmp_path / "other-drive")
    uploads = env.tmp_path / "other-drive" / "uploads"
    _upload(env)
    (row,) = env.client.get("/api/file-transcriptions").get_json()

    assert len(_files(uploads)) == 1
    assert env.client.get(f"/api/file-transcriptions/{row['id']}/audio").status_code == 200
    assert env.client.delete(f"/api/file-transcriptions/{row['id']}").status_code == 200
    assert _files(uploads) == []


def test_deleting_the_audio_of_every_dictation_leaves_uploads_alone(env):
    _upload(env)
    dictation = env.db.save_transcription("made up", "en", 500)
    wav = env.uploads.parent / "1_1.wav"
    wav.write_bytes(b"x")
    env.db.update_audio_path(dictation.id, "audio/1_1.wav")

    assert env.client.get("/api/settings/stored-audio").get_json() == {"files": 1, "bytes": 1, "missing": 0}
    assert env.client.post("/api/settings/stored-audio/delete").get_json()["deleted"] == 1

    assert not wav.exists() and len(_files(env.uploads)) == 1


def _disk_full(source, target):
    with open(target, "wb") as out:
        out.write(b"half")
    raise OSError(errno.ENOSPC, "No space left on device", str(target))


def test_a_copy_that_fails_costs_the_audio_not_the_transcript(env, monkeypatch):
    monkeypatch.setattr("nexusvox.dashboard.api_files.shutil.copyfile", _disk_full)

    job = _upload(env)

    assert job["state"] == "done"
    assert job["result"]["notes"] == [
        "The audio could not be stored, so this upload cannot be played back: No space left on device"
    ]
    (row,) = env.client.get("/api/file-transcriptions").get_json()
    assert row["text"] == "made up words" and row["has_audio"] is False
    assert _files(env.uploads) == [] and _files(env.temp) == [] and _original_untouched(env)


def test_an_audio_folder_that_cannot_be_made_does_not_lose_the_transcript(env):
    env.uploads.parent.write_bytes(b"a file where the folder should be")

    job = _upload(env)

    assert job["state"] == "done" and len(job["result"]["notes"]) == 1
    assert env.client.get("/api/file-transcriptions").get_json()[0]["has_audio"] is False


def test_a_failed_transcription_leaves_no_copy(env, monkeypatch):
    async def broken(wav, cfg, **kwargs):
        raise RuntimeError("server went away")

    monkeypatch.setattr("nexusvox.dashboard.api_files.transcribe_file", broken)

    assert _upload(env)["state"] == "error"
    assert _files(env.uploads) == [] and _files(env.temp) == [] and _original_untouched(env)


def test_a_transcript_that_cannot_be_saved_leaves_no_copy(env, monkeypatch):
    copies = []

    def refuse(*args, **kwargs):
        copies.extend(_files(env.uploads))
        raise RuntimeError("database is locked")

    monkeypatch.setattr(env.db, "save_file_transcription", refuse)

    assert _upload(env)["state"] == "error"
    assert len(copies) == 1  # the copy was there before the row
    assert _files(env.uploads) == [] and _files(env.temp) == [] and _original_untouched(env)


def test_the_start_sweep_deletes_half_written_copies_and_never_kept_audio(env):
    _upload(env)
    (kept,) = _files(env.uploads)
    unnamed = env.uploads / "upload-20261201-100000-0badcafe.wav"  # no row names it, e.g. after a restored database
    unnamed.write_bytes(b"x")
    (env.uploads / "upload-20261201-100000-deadbeef.part").write_bytes(b"half")

    env.api.sweep_upload_leftovers()

    assert _files(env.uploads) == sorted([kept, unnamed])


def test_an_upload_from_before_the_copies_opens_without_a_player(env):
    row = env.db.save_file_transcription("old words", "en", 900, "old.mp3")

    (listed,) = env.client.get("/api/file-transcriptions").get_json()
    assert listed["text"] == "old words" and listed["has_audio"] is False
    assert env.client.get(f"/api/file-transcriptions/{row.id}/audio").status_code == 404
    assert env.client.delete(f"/api/file-transcriptions/{row.id}").status_code == 200


def test_the_switch_names_meetings_and_uploads():
    html = (STATIC / "index.html").read_text(encoding="utf-8")

    row = html[: html.index('id="meeting-store-audio-toggle"')].rsplit('<div class="setting-row"', 1)[1]
    assert "<h3>Store audio of meetings and uploads</h3>" in row
    assert "meetings and uploaded files" in row
