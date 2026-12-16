"""The app's own playable copy of an uploaded file: kept, played, switched off and deleted, while the user's original
file and everyone else's audio stay as they are."""

import errno
import io
import os
import shutil
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest
from dashboard_js import STATIC, dashboard_source
from sqlalchemy.exc import OperationalError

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
    monkeypatch.setattr("nexusvox.dashboard.api_files._HELD_PAUSE_S", 0)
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


def _only_row(env):
    (row,) = env.db.get_file_transcriptions()
    return row


def test_a_copy_made_before_the_audio_folder_was_changed_is_deleted_with_its_recording(env):
    env.config.database.audio_dir = str(env.tmp_path / "other-drive")
    _upload(env)
    env.config.database.audio_dir = "audio"

    assert env.client.delete(f"/api/file-transcriptions/{_only_row(env).id}").status_code == 200

    assert _files(env.tmp_path / "other-drive" / "uploads") == []
    assert env.db.get_file_transcriptions() == []


@pytest.mark.parametrize("audio_dir_now", ["same", "audio"])
def test_a_recording_stays_while_the_drive_of_its_audio_is_not_connected(env, audio_dir_now):
    drive = env.tmp_path / "usb"
    env.config.database.audio_dir = str(drive / "nv-audio")
    _upload(env)
    if audio_dir_now != "same":
        env.config.database.audio_dir = audio_dir_now
    drive.rename(env.tmp_path / "unplugged")
    url = f"/api/file-transcriptions/{_only_row(env).id}"

    resp = env.client.delete(url)

    assert resp.status_code == 500 and "is its drive connected?" in resp.get_json()["error"]
    (env.tmp_path / "unplugged").rename(drive)
    assert env.client.delete(url).status_code == 200
    assert _files(drive / "nv-audio" / "uploads") == [] and env.db.get_file_transcriptions() == []


def test_a_recording_whose_audio_was_removed_by_hand_can_be_deleted(env):
    _upload(env)
    shutil.rmtree(env.uploads.parent)

    assert env.client.delete(f"/api/file-transcriptions/{_only_row(env).id}").status_code == 200
    assert env.db.get_file_transcriptions() == []


def _hold(monkeypatch, times: int) -> list:
    """The kept copy is open in another program for the next `times` tries to delete it."""
    tries = []
    real_unlink = Path.unlink

    def unlink(self, *args, **kwargs):
        if self.suffix == ".wav" and self.parent.name == "uploads":
            tries.append(self)
            if len(tries) <= times:
                raise PermissionError(errno.EACCES, "in use", str(self))
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    return tries


def test_deleting_waits_for_a_player_that_is_letting_go(env, monkeypatch):
    _upload(env)
    tries = _hold(monkeypatch, 3)

    assert env.client.delete(f"/api/file-transcriptions/{_only_row(env).id}").status_code == 200

    assert len(tries) == 4 and _files(env.uploads) == []


def test_a_copy_that_stays_open_keeps_the_recording(env, monkeypatch):
    _upload(env)
    _hold(monkeypatch, 1000)

    resp = env.client.delete(f"/api/file-transcriptions/{_only_row(env).id}")

    assert resp.status_code == 500 and "Could not delete the audio files" in resp.get_json()["error"]
    assert len(_files(env.uploads)) == 1 and len(env.db.get_file_transcriptions()) == 1


def test_the_page_stops_the_player_before_it_deletes():
    js = dashboard_source()
    delete = js[js.index("function askDeleteRecording") : js.index("// ── Audio player")]
    assert delete.index("releaseRecordingAudio(detail)") < delete.index('method: "DELETE"')
    assert "restorePlayer();" in delete
    release = js[js.index("function releaseRecordingAudio") : js.index("function bindRecordingPlayer")]
    assert release.index("audio.pause()") < release.index('removeAttribute("src")') < release.index("audio.load()")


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


def test_a_copy_that_took_the_last_free_space_does_not_cost_the_transcript(env, monkeypatch, caplog):
    save = env.db.save_file_transcription

    def full_while_the_copy_is_there(*args, **kwargs):
        if _files(env.uploads):
            raise OperationalError("INSERT", {"text": kwargs["text"]}, Exception("database or disk is full"))
        return save(*args, **kwargs)

    monkeypatch.setattr(env.db, "save_file_transcription", full_while_the_copy_is_there)

    job = _upload(env)

    assert job["state"] == "done"
    assert job["result"]["notes"] == [
        "The audio could not be stored, so this upload cannot be played back: database or disk is full"
    ]
    assert _only_row(env).text == "made up words" and _only_row(env).audio_path is None
    assert _files(env.uploads) == [] and "made up words" not in caplog.text


class _Killed(BaseException):
    """The process ends here: nothing after it runs."""


@pytest.mark.parametrize("row_saved", [False, True])
def test_a_quit_while_saving_leaves_no_audio_without_a_recording(env, monkeypatch, row_saved):
    save = env.db.save_file_transcription

    def killed(*args, **kwargs):
        if row_saved:
            save(*args, **kwargs)
        raise _Killed

    monkeypatch.setattr(env.db, "save_file_transcription", killed)
    with pytest.raises(_Killed):
        env.api.upload_and_transcribe(env.original, "interview.wav")
    assert [p.suffix for p in _files(env.uploads)] == [".part"]
    if row_saved:
        env.config.database.audio_dir = "audio-now"  # the sweep also looks where the rows point

    env.api.sweep_upload_leftovers()

    if row_saved:
        assert [p.suffix for p in _files(env.uploads)] == [".wav"]
        assert env.client.get(f"/api/file-transcriptions/{_only_row(env).id}/audio").status_code == 200
    else:
        assert _files(env.uploads) == [] and env.db.get_file_transcriptions() == []


def test_a_copy_a_scanner_holds_is_finished_at_the_next_start_or_deleted_with_its_recording(env, monkeypatch):
    real_replace = os.replace

    def held(source, target):
        raise PermissionError(errno.EACCES, "in use", str(source))

    monkeypatch.setattr("nexusvox.dashboard.api_files.os.replace", held)
    jobs = [_upload(env), _upload(env)]
    monkeypatch.setattr("nexusvox.dashboard.api_files.os.replace", real_replace)
    for job in jobs:
        assert job["state"] == "done"
        assert job["result"]["notes"] == ["The audio can be played back after the next start of NexusVox."]

    assert env.client.delete(f"/api/file-transcriptions/{jobs[0]['result']['id']}").status_code == 200
    assert len(_files(env.uploads)) == 1
    env.api.sweep_upload_leftovers()

    assert env.client.get(f"/api/file-transcriptions/{jobs[1]['result']['id']}/audio").status_code == 200


def test_the_sweep_deletes_no_copy_when_the_rows_cannot_be_read(env, monkeypatch):
    env.uploads.mkdir(parents=True)
    partial = env.uploads / "upload-20261201-100000-deadbeef.part"
    partial.write_bytes(b"x")

    def broken():
        raise RuntimeError("database is locked")

    monkeypatch.setattr(env.db, "upload_audio_paths", broken)
    env.api.sweep_upload_leftovers()

    assert partial.exists()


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
