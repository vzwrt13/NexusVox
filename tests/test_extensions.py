"""Tests for the extension interface: entry-point loading, the three hooks and their dashboard wiring."""

from __future__ import annotations

import io
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import Blueprint, jsonify

import nexusvox.extensions as ext
from nexusvox.config import Config
from nexusvox.dashboard import _create_app
from nexusvox.dashboard.api import DashboardAPI
from nexusvox.extensions import (
    API_VERSION,
    DashboardPanel,
    ExportTarget,
    Extension,
    ExtensionRegistry,
    FileTranscript,
    UploadAction,
    file_transcript_from_record,
)
from nexusvox.transcription.transcriber import TranscriptionResult, Word


class V1Extension(Extension):
    """What a well-formed extension looks like: it states the API version it was written for."""

    api_version = API_VERSION


class DummyExtension(V1Extension):
    """Records what it is handed and offers one panel and one export target."""

    name = "dummy"
    version = "1.2.3"

    def __init__(self, static_dir):
        self.seen: list[FileTranscript] = []
        blueprint = Blueprint("dummy_panel", __name__)

        @blueprint.route("/hello")
        def hello():
            return jsonify({"hello": "world"})

        self._panel = DashboardPanel("dummy-tab", "Dummy", static_dir, blueprint=blueprint)

    def on_file_transcribed(self, transcript):
        self.seen.append(transcript)
        return {"words": len(transcript.text.split()), "note": "Dummy saw it."}

    def dashboard_panels(self):
        return [self._panel]

    def export_targets(self):
        return [ExportTarget("dummy-csv", "Dummy CSV", ".csv", "text/csv", lambda t: f"id,text\n{t.id},{t.text}\n")]


@pytest.fixture
def dummy(tmp_path):
    static = tmp_path / "panel-static"
    static.mkdir()
    (static / "panel.js").write_text("NexusVoxExt.registerPanel('dummy-tab', () => {});", encoding="utf-8")
    return DummyExtension(static)


@pytest.fixture
def registry(dummy):
    reg = ExtensionRegistry()
    assert reg.add(dummy)
    return reg


@pytest.fixture
def ext_client(db, session_factory, registry, no_config_save):
    api = DashboardAPI(session_factory, Config(), db=db, extensions=registry)
    app = _create_app(api)
    app.config["TESTING"] = True
    with app.test_client() as client:
        yield client


def fake_entry_point(name, loaded=None, error=None):
    def load():
        if error:
            raise error
        return loaded

    return SimpleNamespace(name=name, load=load)


def stub_transcription(monkeypatch, text="hello from the file"):
    result = TranscriptionResult()
    result.finalize(text=text)
    result.words = [Word("hello", 0.0, 0.4), Word("from", 0.4, 0.6, 1)]

    async def fake_transcribe(wav, cfg, **kwargs):
        return result

    monkeypatch.setattr("nexusvox.dashboard.api_files.transcribe_file", fake_transcribe)


def upload(client, wav_bytes, name="meeting.wav"):
    resp = client.post(
        "/api/file-transcribe",
        data={"file": (io.BytesIO(wav_bytes), name)},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 202, resp.get_json()
    job_id = resp.get_json()["job_id"]
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        job = client.get(f"/api/file-transcribe/{job_id}").get_json()
        if job["state"] != "running":
            return job
        time.sleep(0.01)
    raise AssertionError("file job did not end")


# ---- Loading --------------------------------------------------------------


def test_the_entry_point_group_is_nexusvox_extensions():
    assert ext.ENTRY_POINT_GROUP == "nexusvox.extensions"
    assert isinstance(API_VERSION, int)


def test_load_accepts_a_class_an_instance_and_a_factory(tmp_path):
    class A(V1Extension):
        name = "a"

    class B(V1Extension):
        name = "b"

    class C(V1Extension):
        name = "c"

    reg = ExtensionRegistry()
    reg.load([fake_entry_point("a", A), fake_entry_point("b", B()), fake_entry_point("c", lambda: C())])

    assert [e.name for e in reg.extensions] == ["a", "b", "c"]


@pytest.fixture(autouse=True)
def _extensions_enabled(monkeypatch):
    monkeypatch.delenv(ext.DISABLE_ENV_VAR, raising=False)


def test_the_disable_variable_skips_all_extensions(monkeypatch, caplog):
    class A(V1Extension):
        name = "a"

    monkeypatch.setenv("NEXUSVOX_NO_EXTENSIONS", "1")
    reg = ExtensionRegistry()
    with caplog.at_level("INFO", logger=ext.logger.name):
        reg.load([fake_entry_point("a", A)])

    assert reg.extensions == []
    assert sum("disabled by NEXUSVOX_NO_EXTENSIONS=1" in r.message for r in caplog.records) == 1


@pytest.mark.parametrize("value", [None, "", "0", "true", "yes", "2"])
def test_other_values_of_the_disable_variable_change_nothing(monkeypatch, value):
    class A(V1Extension):
        name = "a"

    if value is not None:
        monkeypatch.setenv("NEXUSVOX_NO_EXTENSIONS", value)
    reg = ExtensionRegistry()
    reg.load([fake_entry_point("a", A)])

    assert [e.name for e in reg.extensions] == ["a"]


def test_load_asks_the_installed_entry_points_of_the_group(monkeypatch):
    class A(V1Extension):
        name = "a"

    asked = []

    def fake_entry_points(**kwargs):
        asked.append(kwargs)
        return [fake_entry_point("a", A)]

    monkeypatch.setattr(ext, "entry_points", fake_entry_points)
    reg = ExtensionRegistry()
    reg.load()

    assert asked == [{"group": "nexusvox.extensions"}]
    assert [e.name for e in reg.extensions] == ["a"]


def test_a_failing_extension_is_logged_and_skipped(caplog):
    class Good(V1Extension):
        name = "good"

    class Exploding(V1Extension):
        name = "exploding"

        def __init__(self):
            raise RuntimeError("boom")

    reg = ExtensionRegistry()
    reg.load(
        [
            fake_entry_point("broken-import", error=ImportError("no module")),
            fake_entry_point("exploding", Exploding),
            fake_entry_point("wrong-type", object),
            fake_entry_point("good", Good),
        ]
    )

    assert [e.name for e in reg.extensions] == ["good"]
    assert "broken-import" in caplog.text and "exploding" in caplog.text and "wrong-type" in caplog.text


def test_a_failed_entry_point_lookup_loads_nothing(monkeypatch, caplog):
    def broken(**kwargs):
        raise OSError("metadata unreadable")

    monkeypatch.setattr(ext, "entry_points", broken)
    reg = ExtensionRegistry()
    reg.load()

    assert reg.extensions == []
    assert "nexusvox.extensions" in caplog.text


def test_an_extension_for_another_api_version_is_skipped(caplog):
    class Future(V1Extension):
        name = "future"
        api_version = API_VERSION + 1

    reg = ExtensionRegistry()

    assert reg.add(Future) is False
    assert reg.extensions == []
    assert "future" in caplog.text


def test_an_extension_without_a_name_or_with_a_taken_name_is_skipped():
    class Nameless(V1Extension):
        pass

    class First(V1Extension):
        name = "same"

    class Second(V1Extension):
        name = "same"

    reg = ExtensionRegistry()

    assert reg.add(Nameless) is False
    assert reg.add(First) is True
    assert reg.add(Second) is False
    assert len(reg.extensions) == 1


def test_a_failing_registration_hook_skips_the_extension():
    class Bad(V1Extension):
        name = "bad"

        def dashboard_panels(self):
            raise RuntimeError("no panels for you")

    reg = ExtensionRegistry()

    assert reg.add(Bad) is False
    assert reg.panels() == [] and reg.extensions == []


def test_malformed_and_duplicate_panel_and_target_ids_are_dropped(tmp_path):
    class Messy(V1Extension):
        name = "messy"

        def dashboard_panels(self):
            return [
                DashboardPanel("ok", "Fine", tmp_path),
                DashboardPanel("Has Spaces", "Bad id", tmp_path),
                DashboardPanel("ok", "Twice", tmp_path),
                "not a panel",
            ]

        def export_targets(self):
            return [ExportTarget("../etc", "Bad", ".x", "text/plain", lambda t: "")]

    reg = ExtensionRegistry()
    reg.add(Messy)

    assert [p.title for p in reg.panels()] == ["Fine"]
    assert reg.export_targets() == []


def test_a_panel_id_taken_by_an_earlier_extension_is_dropped(tmp_path):
    class One(V1Extension):
        name = "one"

        def dashboard_panels(self):
            return [DashboardPanel("shared", "One", tmp_path)]

    class Two(V1Extension):
        name = "two"

        def dashboard_panels(self):
            return [DashboardPanel("shared", "Two", tmp_path)]

    reg = ExtensionRegistry()
    reg.add(One)
    reg.add(Two)

    assert [p.title for p in reg.panels()] == ["One"]


def test_load_extensions_fills_the_shared_registry_once(monkeypatch):
    calls = []
    monkeypatch.setattr(ext, "_default", ExtensionRegistry())
    monkeypatch.setattr(ext, "_default_loaded", False)
    monkeypatch.setattr(ExtensionRegistry, "load", lambda self, points=None: calls.append(1))

    assert ext.load_extensions() is ext.load_extensions()
    assert calls == [1]


# ---- Hook: file transcribed -------------------------------------------------


def test_the_hook_results_and_notes_are_collected_per_extension(registry, dummy):
    transcript = FileTranscript(id=1, text="one two three", language="en", duration_ms=10, original_filename="a.wav")

    results, notes = registry.file_transcribed(transcript)

    assert results == {"dummy": {"words": 3, "note": "Dummy saw it."}}
    assert notes == ["Dummy saw it."]
    assert dummy.seen == [transcript]


def test_a_failing_or_malformed_hook_becomes_a_note_and_the_others_still_run():
    class Raises(V1Extension):
        name = "raises"

        def on_file_transcribed(self, transcript):
            raise RuntimeError("kaput")

    class WrongType(V1Extension):
        name = "wrongtype"

        def on_file_transcribed(self, transcript):
            return ["not", "a", "dict"]

    class NotJson(V1Extension):
        name = "notjson"

        def on_file_transcribed(self, transcript):
            return {"x": object()}

    class Fine(V1Extension):
        name = "fine"

        def on_file_transcribed(self, transcript):
            return {"ok": True}

    class Silent(V1Extension):
        name = "silent"

    reg = ExtensionRegistry()
    for cls in (Raises, WrongType, NotJson, Fine, Silent):
        reg.add(cls)

    results, notes = reg.file_transcribed(FileTranscript(1, "t", "en", 1, "a.wav"))

    assert results == {"fine": {"ok": True}}
    assert len(notes) == 3
    assert all(n.startswith("Extension ") for n in notes)
    assert "kaput" in notes[0]


def test_an_upload_runs_the_hook_on_the_stored_transcription(ext_client, db, dummy, sample_wav_bytes, monkeypatch):
    stub_transcription(monkeypatch)

    job = upload(ext_client, sample_wav_bytes)

    assert job["state"] == "done", job["error"]
    result = job["result"]
    assert result["extensions"] == {"dummy": {"words": 4, "note": "Dummy saw it."}}
    assert "Dummy saw it." in result["notes"]
    (seen,) = dummy.seen
    assert seen.id == result["id"]
    assert seen.text == "hello from the file"
    assert seen.original_filename == "meeting.wav"
    assert seen.words == (Word("hello", 0.0, 0.4), Word("from", 0.4, 0.6, 1))
    assert db.get_file_transcription(seen.id).text == seen.text


def _registry_with(extension_class, db, session_factory):
    reg = ExtensionRegistry()
    reg.add(extension_class)
    return _create_app(DashboardAPI(session_factory, Config(), db=db, extensions=reg))


def test_an_upload_hook_can_read_the_audio_and_the_file_is_gone_afterwards(
    db, session_factory, sample_wav_bytes, monkeypatch
):
    stub_transcription(monkeypatch)
    seen: list[dict] = []

    class Reader(V1Extension):
        name = "reader"

        def on_file_transcribed(self, transcript):
            path = transcript.audio_path
            seen.append(
                {"path": path, "exists": path.is_file(), "wav": path.read_bytes()[:4], "size": path.stat().st_size}
            )
            return None

    app = _registry_with(Reader, db, session_factory)
    with app.test_client() as client:
        job = upload(client, sample_wav_bytes)

    assert job["state"] == "done", job["error"]
    (info,) = seen
    assert isinstance(info["path"], Path)
    assert info["exists"] is True
    assert info["wav"] == b"RIFF"
    assert info["size"] > 0
    assert not info["path"].exists()  # cleaned up as before, once the hooks returned
    stored = db.get_file_transcription(job["result"]["id"]).audio_path
    assert "uploads" in Path(stored).parts and Path(stored).name != info["path"].name  # the kept copy is another file


def test_the_audio_outlives_every_hook_of_the_upload(db, session_factory, sample_wav_bytes, monkeypatch):
    stub_transcription(monkeypatch)
    exists_in_second: list[bool] = []
    first_path: list[Path] = []

    class First(V1Extension):
        name = "first"

        def on_file_transcribed(self, transcript):
            first_path.append(transcript.audio_path)

    class Second(V1Extension):
        name = "second"

        def on_file_transcribed(self, transcript):
            exists_in_second.append(transcript.audio_path.is_file() and transcript.audio_path == first_path[0])

    reg = ExtensionRegistry()
    reg.add(First)
    reg.add(Second)
    app = _create_app(DashboardAPI(session_factory, Config(), db=db, extensions=reg))
    with app.test_client() as client:
        job = upload(client, sample_wav_bytes)

    assert job["state"] == "done", job["error"]
    assert exists_in_second == [True]
    assert not first_path[0].exists()


def test_the_audio_is_cleaned_up_when_a_hook_raises(db, session_factory, sample_wav_bytes, monkeypatch):
    stub_transcription(monkeypatch)
    paths: list[Path] = []

    class Exploding(V1Extension):
        name = "exploding"

        def on_file_transcribed(self, transcript):
            paths.append(transcript.audio_path)
            raise RuntimeError("kaput")

    app = _registry_with(Exploding, db, session_factory)
    with app.test_client() as client:
        job = upload(client, sample_wav_bytes)

    assert job["state"] == "done", job["error"]
    assert len(paths) == 1
    assert not paths[0].exists()


def test_a_hook_that_ignores_the_audio_is_unaffected(ext_client, dummy, sample_wav_bytes, monkeypatch):
    stub_transcription(monkeypatch)

    job = upload(ext_client, sample_wav_bytes)

    assert job["result"]["extensions"] == {"dummy": {"words": 4, "note": "Dummy saw it."}}
    (seen,) = dummy.seen
    assert seen.text == "hello from the file"


@pytest.mark.parametrize("ran", [True, False])
def test_an_upload_hook_learns_whether_speaker_detection_ran(ext_client, db, dummy, sample_wav_bytes, monkeypatch, ran):
    result = TranscriptionResult()
    result.finalize(text="hello")
    result.speaker_detection_ran = ran

    async def fake_transcribe(wav, cfg, **kwargs):
        return result

    monkeypatch.setattr("nexusvox.dashboard.api_files.transcribe_file", fake_transcribe)

    job = upload(ext_client, sample_wav_bytes)

    assert job["state"] == "done", job["error"]
    (seen,) = dummy.seen
    assert seen.speaker_detection_ran is ran
    # Not stored: a later view of the row cannot tell.
    assert file_transcript_from_record(db.get_file_transcription(seen.id)).speaker_detection_ran is False


def test_the_audio_path_defaults_to_none():
    transcript = FileTranscript(id=1, text="t", language="en", duration_ms=1, original_filename="a.wav")

    assert transcript.audio_path is None


def test_a_hook_that_raises_never_fails_the_upload(db, session_factory, sample_wav_bytes, monkeypatch):
    class Exploding(V1Extension):
        name = "exploding"

        def on_file_transcribed(self, transcript):
            raise RuntimeError("kaput")

    reg = ExtensionRegistry()
    reg.add(Exploding)
    api = DashboardAPI(session_factory, Config(), db=db, extensions=reg)
    app = _create_app(api)
    stub_transcription(monkeypatch)

    with app.test_client() as client:
        job = upload(client, sample_wav_bytes)

    assert job["state"] == "done", job["error"]
    assert job["result"]["extensions"] == {}
    assert any("kaput" in n for n in job["result"]["notes"])
    assert len(db.get_file_transcriptions()) == 1


def test_without_extensions_an_upload_adds_nothing_but_an_empty_extensions_dict(
    flask_client, sample_wav_bytes, monkeypatch
):
    stub_transcription(monkeypatch)

    job = upload(flask_client, sample_wav_bytes)

    assert job["result"]["extensions"] == {}
    assert job["result"]["notes"] == []
    assert flask_client.get("/api/extensions").get_json() == {
        "api_version": API_VERSION,
        "extensions": [],
        "panels": [],
        "settings_pages": [],
        "exports": [],
        "upload_actions": [],
    }


# ---- Hook: dashboard panels --------------------------------------------------


def test_the_dashboard_lists_the_panels_and_exports(ext_client):
    info = ext_client.get("/api/extensions").get_json()

    assert info["extensions"] == [{"name": "dummy", "version": "1.2.3"}]
    assert info["panels"] == [{"id": "dummy-tab", "title": "Dummy", "script": "/ext/dummy-tab/panel.js"}]
    assert info["exports"] == [{"id": "dummy-csv", "label": "Dummy CSV", "extension": ".csv", "mimetype": "text/csv"}]


def test_a_panel_serves_its_static_files_and_its_blueprint(ext_client):
    script = ext_client.get("/ext/dummy-tab/panel.js")

    assert script.status_code == 200 and b"registerPanel" in script.data
    assert ext_client.get("/api/ext/dummy-tab/hello").get_json() == {"hello": "world"}


def test_panel_static_files_stay_inside_the_panel_folder(ext_client, tmp_path):
    (tmp_path / "secret.txt").write_text("secret", encoding="utf-8")

    assert ext_client.get("/ext/dummy-tab/../secret.txt").status_code == 404
    assert ext_client.get("/ext/dummy-tab/missing.js").status_code == 404
    assert ext_client.get("/ext/no-such-panel/panel.js").status_code == 404


def test_a_clashing_blueprint_does_not_take_the_dashboard_down(db, session_factory, tmp_path, caplog):
    def blueprint():
        bp = Blueprint("same_name", __name__)
        bp.add_url_rule("/x", "x", lambda: "x")
        return bp

    class Clash(V1Extension):
        name = "clash"

        def dashboard_panels(self):
            return [
                DashboardPanel("first", "First", tmp_path, blueprint=blueprint()),
                DashboardPanel("second", "Second", tmp_path, blueprint=blueprint()),
            ]

    reg = ExtensionRegistry()
    reg.add(Clash)
    app = _create_app(DashboardAPI(session_factory, Config(), db=db, extensions=reg))

    with app.test_client() as client:
        assert client.get("/api/extensions").status_code == 200
        assert client.get("/api/ext/first/x").data == b"x"
    # The line keeps the logger name it had before the routes left `nexusvox.dashboard`.
    assert [r.name for r in caplog.records if "Could not mount" in r.getMessage()] == ["nexusvox.dashboard"]


# ---- Hook: export targets ----------------------------------------------------


def test_an_export_target_downloads_a_stored_transcription(ext_client, db):
    record = db.save_file_transcription("hello world", "en", 1000, "Team Call.wav")

    resp = ext_client.get(f"/api/file-transcriptions/{record.id}/export/dummy-csv")

    assert resp.status_code == 200
    assert resp.mimetype == "text/csv"
    assert resp.data == f"id,text\n{record.id},hello world\n".encode()
    assert 'filename="Team Call.csv"' in resp.headers["Content-Disposition"]


def test_an_export_download_name_survives_non_ascii(ext_client, db):
    record = db.save_file_transcription("hallo", "de", 1000, "Büro-Besprechung.wav")

    resp = ext_client.get(f"/api/file-transcriptions/{record.id}/export/dummy-csv")

    disposition = resp.headers["Content-Disposition"]
    assert "filename*=UTF-8''B%C3%BCro-Besprechung.csv" in disposition
    disposition.encode("latin-1")  # a header must be latin-1 clean


def test_export_errors_are_json_not_crashes(db, session_factory, ext_client):
    record = db.save_file_transcription("x", "en", 1, "a.wav")

    assert ext_client.get(f"/api/file-transcriptions/{record.id}/export/nope").status_code == 404
    assert ext_client.get("/api/file-transcriptions/9999/export/dummy-csv").status_code == 404


def test_an_export_target_that_raises_gives_a_500_with_a_message(db, session_factory):
    def explode(transcript):
        raise RuntimeError("template missing")

    class Broken(V1Extension):
        name = "broken"

        def export_targets(self):
            return [ExportTarget("broken", "Broken", ".x", "text/plain", explode)]

    reg = ExtensionRegistry()
    reg.add(Broken)
    app = _create_app(DashboardAPI(session_factory, Config(), db=db, extensions=reg))
    record = db.save_file_transcription("x", "en", 1, "a.wav")

    with app.test_client() as client:
        resp = client.get(f"/api/file-transcriptions/{record.id}/export/broken")

    assert resp.status_code == 500
    assert "template missing" in resp.get_json()["error"]


def test_an_installed_distribution_is_discovered_through_importlib_metadata(tmp_path, monkeypatch):
    """The real lookup, with a throw-away distribution on sys.path instead of a fake entry point."""
    (tmp_path / "fake_ext_pkg.py").write_text(
        "from nexusvox.extensions import Extension\n\n\n"
        "class Installed(Extension):\n    api_version = 1\n    name = 'installed'\n",
        encoding="utf-8",
    )
    dist = tmp_path / "fake_ext_pkg-1.0.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: fake-ext-pkg\nVersion: 1.0\n", encoding="utf-8")
    (dist / "entry_points.txt").write_text(
        "[nexusvox.extensions]\ninstalled = fake_ext_pkg:Installed\n", encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(__import__("sys").modules, "fake_ext_pkg", raising=False)

    # The lookup is real, but only this throw-away distribution counts: a dev venv may have the real
    # nexusvox-pro add-on installed, which registers its own entry point in the same group.
    real_entry_points = ext.entry_points
    monkeypatch.setattr(
        ext,
        "entry_points",
        lambda **kwargs: [ep for ep in real_entry_points(**kwargs) if ep.value.startswith("fake_ext_pkg:")],
    )

    reg = ExtensionRegistry()
    reg.load()

    assert [e.name for e in reg.extensions] == ["installed"]


# ---- Review fixes -------------------------------------------------------------


def test_an_extension_that_does_not_declare_its_api_version_is_skipped(caplog):
    class Undeclared(Extension):
        name = "undeclared"

    assert Extension.api_version is None
    assert ExtensionRegistry().add(Undeclared) is False
    assert "undeclared" in caplog.text


def test_an_extension_instance_with_call_is_registered_not_called():
    class Callable_(V1Extension):
        name = "callable"

        def __call__(self):
            return None

    reg = ExtensionRegistry()

    assert reg.add(Callable_()) is True
    assert [e.name for e in reg.extensions] == ["callable"]


def test_a_hook_result_the_json_provider_cannot_sort_becomes_a_note():
    class MixedKeys(V1Extension):
        name = "mixed"

        def on_file_transcribed(self, transcript):
            return {1: "a", "note": "x"}

    reg = ExtensionRegistry()
    reg.add(MixedKeys)

    results, notes = reg.file_transcribed(FileTranscript(1, "t", "en", 1, "a.wav"))

    assert results == {}
    assert len(notes) == 1 and notes[0].startswith("Extension mixed failed")


def test_a_panel_lists_its_recording_script_only_when_it_has_one(tmp_path):
    class Recording(V1Extension):
        name = "recording"

        def dashboard_panels(self):
            return [
                DashboardPanel("with-tabs", "With tabs", tmp_path, recording_script="recording.js"),
                DashboardPanel("plain", "Plain", tmp_path),
                DashboardPanel("broken", "Broken", tmp_path, recording_script=""),
            ]

    reg = ExtensionRegistry()
    reg.add(Recording)

    assert reg.describe()["panels"] == [
        {
            "id": "with-tabs",
            "title": "With tabs",
            "script": "/ext/with-tabs/panel.js",
            "recording_script": "/ext/with-tabs/recording.js",
        },
        {"id": "plain", "title": "Plain", "script": "/ext/plain/panel.js"},
    ]


def test_a_relative_or_missing_static_dir_drops_the_panel(tmp_path):
    class Folders(V1Extension):
        name = "folders"

        def dashboard_panels(self):
            return [
                DashboardPanel("relative", "Relative", Path("static")),
                DashboardPanel("missing", "Missing", tmp_path / "nope"),
                DashboardPanel("fine", "Fine", tmp_path),
            ]

    reg = ExtensionRegistry()
    reg.add(Folders)

    assert [p.id for p in reg.panels()] == ["fine"]


def test_an_export_target_with_an_unusable_suffix_or_type_is_dropped():
    def target(id_, extension=".csv", mimetype="text/csv"):
        return ExportTarget(id_, "Label", extension, mimetype, lambda t: "")

    class Suffixes(V1Extension):
        name = "suffixes"

        def export_targets(self):
            return [
                target("slash", ".tar/gz"),
                target("newline", ".csv\r\nX-Evil: 1"),
                target("nodot", "csv"),
                target("badtype", mimetype="text/csv\r\nX: 1"),
                target("good", ".tar.gz", "application/gzip"),
            ]

    reg = ExtensionRegistry()
    reg.add(Suffixes)

    assert [t.id for t in reg.export_targets()] == ["good"]


def test_an_extension_asking_for_the_registry_while_it_loads_does_not_deadlock(monkeypatch):
    registry = ExtensionRegistry()
    monkeypatch.setattr(ext, "_default", registry)
    monkeypatch.setattr(ext, "_default_loaded", False)
    seen = []

    class Nosy(V1Extension):
        name = "nosy"

        def __init__(self):
            seen.append(ext.load_extensions())  # the same thread: a reentrant lock lets it through

    monkeypatch.setattr(ext, "entry_points", lambda **kw: [fake_entry_point("nosy", Nosy)])
    done = []
    thread = threading.Thread(target=lambda: done.append(ext.load_extensions()), daemon=True)
    thread.start()
    thread.join(5)

    assert done == [registry] and seen == [registry]
    assert [e.name for e in registry.extensions] == ["nosy"]


def test_a_failure_after_the_save_does_not_fail_the_upload(db, session_factory, sample_wav_bytes, monkeypatch):
    class Fine(V1Extension):
        name = "fine"

    reg = ExtensionRegistry()
    reg.add(Fine)
    api = DashboardAPI(session_factory, Config(), db=db, extensions=reg)
    app = _create_app(api)
    stub_transcription(monkeypatch)

    def broken(record):
        raise ValueError("odd row")

    monkeypatch.setattr("nexusvox.dashboard.api_files.file_transcript_from_record", broken)

    with app.test_client() as client:
        job = upload(client, sample_wav_bytes)

    assert job["state"] == "done", job["error"]
    assert job["result"]["extensions"] == {}
    assert any("odd row" in n for n in job["result"]["notes"])
    assert len(db.get_file_transcriptions()) == 1


def test_a_download_name_with_control_characters_and_slashes_stays_a_valid_header(ext_client, db):
    record = db.save_file_transcription("x", "en", 1, "a\r\nb/c.wav")

    resp = ext_client.get(f"/api/file-transcriptions/{record.id}/export/dummy-csv")

    assert resp.status_code == 200
    disposition = resp.headers["Content-Disposition"]
    assert "\r" not in disposition and "\n" not in disposition


# ---- API version 2: export availability and upload actions -----------------------


def test_an_extension_that_ignores_the_additions_behaves_as_before():
    class Old(Extension):
        name = "old"
        api_version = 1

        def export_targets(self):
            return [ExportTarget("old-txt", "Old TXT", ".txt", "text/plain", lambda t: t.text)]

    reg = ExtensionRegistry()

    assert reg.add(Old) is True
    assert reg.unavailable_exports(1) == {}
    assert [t.id for t in reg.export_targets()] == ["old-txt"]


def _gated_registry(answer):
    class Gated(V1Extension):
        name = "gated"

        def export_targets(self):
            return [ExportTarget("gated-md", "Summary", ".md", "text/markdown", lambda t: "x", answer)]

    reg = ExtensionRegistry()
    assert reg.add(Gated)
    return reg


def test_unavailable_exports_carry_their_reason():
    assert _gated_registry(lambda tid: "No summary yet").unavailable_exports(1) == {"gated-md": "No summary yet"}
    assert _gated_registry(lambda tid: False).unavailable_exports(1) == {"gated-md": "Not available"}
    assert _gated_registry(lambda tid: True).unavailable_exports(1) == {}
    assert _gated_registry(lambda tid: 0).unavailable_exports(1) == {"gated-md": "Not available"}
    assert _gated_registry(lambda tid: None).unavailable_exports(1) == {}


def test_a_failing_availability_check_still_offers_the_export():
    def boom(tid):
        raise RuntimeError("db gone")

    assert _gated_registry(boom).unavailable_exports(1) == {}


def test_the_upload_list_marks_unavailable_exports(db, session_factory):
    reg = _gated_registry(lambda tid: "No summary yet" if tid == 1 else True)
    first = db.save_file_transcription("one", "en", 1000, "a.wav")
    second = db.save_file_transcription("two", "en", 1000, "b.wav")
    api = DashboardAPI(session_factory, Config(), db=db, extensions=reg)
    app = _create_app(api)

    rows = {r["id"]: r for r in app.test_client().get("/api/file-transcriptions").get_json()}

    assert rows[first.id]["exports_unavailable"] == {"gated-md": "No summary yet"}
    assert rows[second.id]["exports_unavailable"] == {}


class ActionExtension(V1Extension):
    name = "actions"

    def __init__(self, static_dir):
        self._static = static_dir

    def dashboard_panels(self):
        return [DashboardPanel("x", "X", self._static)]

    def upload_actions(self):
        return [
            UploadAction("summarise", "Summarise", endpoint="/api/ext/x/summarise/{id}"),
            UploadAction("scripted", "Scripted", panel="x"),
            UploadAction("typo", "Typo", panel="y"),
            UploadAction("backslash", "Backslash", endpoint=r"/\evil.example/{id}"),
            UploadAction("both", "Both", endpoint="/api/x", panel="x"),
            UploadAction("elsewhere", "Elsewhere", endpoint="https://example.com/{id}"),
        ]


def test_upload_actions_are_listed_and_malformed_ones_dropped(tmp_path):
    reg = ExtensionRegistry()
    assert reg.add(ActionExtension(tmp_path))

    assert [a.id for a in reg.upload_actions()] == ["summarise", "scripted"]
    assert reg.describe()["upload_actions"] == [
        {"id": "summarise", "label": "Summarise", "endpoint": "/api/ext/x/summarise/{id}", "panel": ""},
        {"id": "scripted", "label": "Scripted", "endpoint": "", "panel": "x"},
    ]


def test_the_dashboard_lists_upload_actions(db, session_factory, tmp_path):
    reg = ExtensionRegistry()
    reg.add(ActionExtension(tmp_path))
    app = _create_app(DashboardAPI(session_factory, Config(), db=db, extensions=reg))

    info = app.test_client().get("/api/extensions").get_json()

    assert info["api_version"] == API_VERSION
    assert [a["id"] for a in info["upload_actions"]] == ["summarise", "scripted"]


# -- Hook 5 and 6: dictation and selected-text commands ------------------------------------------


APP = ext.ActiveApp("Code.exe", "main.py - NexusVox")


class Suffix(V1Extension):
    def __init__(self, name, suffix):
        self.name = name
        self.suffix = suffix
        self.seen: list = []

    def on_dictation(self, text, app):
        self.seen.append((text, app))
        return text + self.suffix


def _registry(*extensions) -> ExtensionRegistry:
    registry = ExtensionRegistry()
    for extension in extensions:
        assert registry.add(extension)
    return registry


def test_dictation_without_an_extension_is_the_same_text():
    assert ExtensionRegistry().dictation("hello world", APP) == "hello world"
    assert _registry(DummyExtension(Path("."))).dictation("hi", APP) == "hi"  # a hook-less extension changes nothing


def test_dictation_hooks_run_in_load_order_and_chain():
    first, second = Suffix("a", " [a]"), Suffix("b", " [b]")
    assert _registry(first, second).dictation("hi", APP) == "hi [a] [b]"
    assert first.seen == [("hi", APP)]
    assert second.seen == [("hi [a]", APP)]  # the second one sees the first one's result


def test_dictation_load_order_follows_the_entry_point_names():
    class Point:
        def __init__(self, name, extension):
            self.name, self._extension = name, extension

        def load(self):
            return self._extension

    registry = ExtensionRegistry()
    registry.load([Point("z", Suffix("late", " z")), Point("a", Suffix("early", " a"))])
    assert registry.dictation("x", APP) == "x a z"


def test_a_failing_dictation_hook_falls_back_to_the_text_before_it():
    class Boom(V1Extension):
        name = "boom"

        def on_dictation(self, text, app):
            raise RuntimeError("nope")

    class NotText(V1Extension):
        name = "not-text"

        def on_dictation(self, text, app):
            return 42

    assert _registry(Suffix("a", "!"), Boom(), NotText(), Suffix("b", "?")).dictation("hi", APP) == "hi!?"


class Slow(V1Extension):
    name = "slow"
    calls = 0

    def on_dictation(self, text, app):
        self.calls += 1
        time.sleep(0.5)
        return "too late"


def test_a_slow_dictation_hook_times_out(monkeypatch):
    monkeypatch.setattr(ext, "HOOK_TIMEOUT_S", 0.05)
    started = time.monotonic()
    assert _registry(Slow()).dictation("hi", APP) == "hi"
    assert time.monotonic() - started < 0.4


def test_the_whole_chain_shares_one_deadline_and_a_stuck_hook_is_not_called_again(monkeypatch):
    monkeypatch.setattr(ext, "HOOK_TIMEOUT_S", 0.1)
    other = Slow()
    other.name = "slow2"
    first = Slow()
    registry = _registry(first, other, Suffix("b", "!"))
    started = time.monotonic()
    assert registry.dictation("hi", APP) == "hi"  # the first one used the deadline up
    assert time.monotonic() - started < 0.4
    # The first hook is still busy: it is not called again. (Whether "slow2" or the fast hook ends up
    # answering depends on how much of the budget the coarse Windows timer left, so only the rule is checked.)
    registry.dictation("hi", APP)
    assert (first.calls, other.calls) == (1, 1)
    time.sleep(0.6)  # the slow hooks have ended
    assert registry._stuck["slow", "on_dictation"].is_alive() is False


def test_an_extension_that_exits_is_skipped_like_any_failure():
    class Quitter(V1Extension):
        name = "quitter"

        def on_dictation(self, text, app):
            raise SystemExit(1)

        def on_selection_command(self, selection, command, app):
            raise KeyboardInterrupt

    registry = _registry(Quitter(), Suffix("b", "!"))
    assert registry.dictation("hi", APP) == "hi!"
    assert registry.selection_command("s", "c", APP) is None


def test_loaded_extensions_never_waits_for_the_load(monkeypatch):
    monkeypatch.setattr(ext, "_default_ready", False)
    assert ext.loaded_extensions() is None
    monkeypatch.setattr(ext, "_default_ready", True)
    assert ext.loaded_extensions() is ext._default


class Commands(V1Extension):
    def __init__(self, name, known):
        self.name = name
        self.known = known
        self.seen: list = []

    def on_selection_command(self, selection, command, app):
        self.seen.append((selection, command, app))
        return self.known.get(command)


def test_selection_command_returns_the_first_replacement():
    one = Commands("one", {"shout": "SHOUT"})
    two = Commands("two", {"shout": "never", "whisper": "quiet"})
    registry = _registry(one, two)
    assert registry.selection_command("hello", "shout", APP) == "SHOUT"
    assert two.seen == []  # the first extension handled it
    assert registry.selection_command("hello", "whisper", APP) == "quiet"
    assert one.seen[-1] == ("hello", "whisper", APP)
    assert registry.selection_command("hello", "unknown", APP) is None
    assert ExtensionRegistry().selection_command("hello", "shout", APP) is None


class SlowCommand(V1Extension):
    name = "slow-command"

    def on_selection_command(self, selection, command, app):
        time.sleep(0.3)
        return "late"


def test_a_selection_command_hook_has_its_own_longer_budget(monkeypatch):
    monkeypatch.setattr(ext, "HOOK_TIMEOUT_S", 0.05)
    monkeypatch.setattr(ext, "SELECTION_COMMAND_TIMEOUT_S", 1.0)
    assert _registry(SlowCommand()).selection_command("s", "c", APP) == "late"


def test_a_selection_command_hook_over_its_budget_is_skipped(monkeypatch):
    monkeypatch.setattr(ext, "HOOK_TIMEOUT_S", 0.05)
    monkeypatch.setattr(ext, "SELECTION_COMMAND_TIMEOUT_S", 0.05)
    assert _registry(SlowCommand()).selection_command("s", "c", APP) is None


def test_a_failing_selection_command_hook_is_skipped():
    class Boom(V1Extension):
        name = "boom"

        def on_selection_command(self, selection, command, app):
            raise RuntimeError("nope")

    class NotText(V1Extension):
        name = "not-text"

        def on_selection_command(self, selection, command, app):
            return ["x"]

    assert _registry(Boom(), NotText(), Commands("ok", {"go": "done"})).selection_command("s", "go", APP) == "done"
    assert _registry(Boom(), NotText()).selection_command("s", "go", APP) is None


def test_the_new_hooks_keep_the_api_version_and_old_extensions_loading():
    assert API_VERSION == 1
    assert _registry(DummyExtension(Path("."))).selection_command("s", "c", APP) is None


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ({"pending": "Summarising"}, {"pending": "Summarising"}),
        ({"error": "Model offline", "retry": "nonexistent"}, {"error": "Model offline"}),
        ({"error": "Model offline"}, {"error": "Model offline"}),
        ({"pending": ""}, {"pending": "Working"}),
        ({"pending": "Summarising", "junk": 1}, {"pending": "Summarising"}),
        ({"retry": "x"}, "Not available"),
        ({}, "Not available"),
        ({"pending": 5}, "Not available"),
    ],
)
def test_unavailable_exports_accept_pending_and_failed_states(answer, expected):
    assert _gated_registry(lambda tid: answer).unavailable_exports(1) == {"gated-md": expected}


def _summary_registry(answer, *, other_action_owner: bool = False):
    """An extension `gated` with an export target and the action `summarise`; `other` owns the action `speakers`."""

    class Gated(V1Extension):
        name = "gated"

        def export_targets(self):
            return [ExportTarget("gated-md", "Summary", ".md", "text/markdown", lambda t: "x", answer)]

        def upload_actions(self):
            return [UploadAction("summarise", "Summarise", endpoint="/api/ext/gated/summarise/{id}")]

    class Other(V1Extension):
        name = "other"

        def upload_actions(self):
            return [UploadAction("speakers", "Speakers", endpoint="/api/ext/other/speakers/{id}")]

    reg = ExtensionRegistry()
    assert reg.add(Gated)
    assert reg.add(Other)
    return reg


def test_a_failed_state_keeps_a_retry_that_names_the_extensions_own_action():
    reg = _summary_registry(lambda tid: {"error": "Offline", "retry": "summarise"})
    assert reg.unavailable_exports(1) == {"gated-md": {"error": "Offline", "retry": "summarise"}}


def test_a_retry_naming_another_extensions_action_is_dropped():
    reg = _summary_registry(lambda tid: {"error": "Offline", "retry": "speakers"})
    assert reg.unavailable_exports(1) == {"gated-md": {"error": "Offline"}}


def test_a_pending_state_survives_a_check_that_is_too_slow(monkeypatch):
    monkeypatch.setattr(ext, "HOOK_TIMEOUT_S", 0.05)
    answers = iter([{"pending": "Summarising"}, "slow", {"pending": "Summarising"}, True])

    def check(tid):
        answer = next(answers)
        if answer == "slow":
            time.sleep(0.3)
        return answer

    reg = _summary_registry(check)
    assert reg.unavailable_exports(1) == {"gated-md": {"pending": "Summarising"}}
    assert reg.unavailable_exports(1) == {"gated-md": {"pending": "Summarising"}}  # the check timed out: unchanged
    time.sleep(0.4)  # the slow call ends, the check answers again
    assert reg.unavailable_exports(1) == {"gated-md": {"pending": "Summarising"}}
    assert reg.unavailable_exports(1) == {}  # it answered: finished


def test_a_pending_state_does_not_leak_to_another_upload():
    reg = _summary_registry(lambda tid: {"pending": "x"} if tid == 1 else True)
    assert reg.unavailable_exports(1) == {"gated-md": {"pending": "x"}}
    assert reg.unavailable_exports(2) == {}


# -- Hook: on_command (consume a dictation as a command) -------------------------------------------


class Opens(V1Extension):
    def __init__(self, name, answers):
        self.name = name
        self.answers = answers
        self.seen: list = []

    def on_command(self, text, app):
        self.seen.append((text, app))
        return self.answers.get(text)


def test_command_without_an_extension_takes_nothing():
    assert ExtensionRegistry().command("nexus open my site", APP) is None


def test_command_returns_the_label_and_whether_it_opened():
    one = Opens(
        "one", {"nexus open my site": ("[nexus] open https://a", True), "nexus öffne kaputt": ("[nexus] x", False)}
    )
    registry = _registry(one)
    assert registry.command("nexus open my site", APP) == ("[nexus] open https://a", True)
    assert one.seen == [("nexus open my site", APP)]
    assert registry.command("nexus öffne kaputt", APP) == ("[nexus] x", False)  # recognised, but it failed
    assert registry.command("hello there", APP) is None


def test_the_first_extension_that_takes_a_command_wins():
    one = Opens("one", {"open a": ("[one] a", True)})
    two = Opens("two", {"open a": ("[two] a", True), "open b": ("[two] b", True)})
    registry = _registry(one, two)
    assert registry.command("open a", APP) == ("[one] a", True)
    assert two.seen == []  # the first one handled it
    assert registry.command("open b", APP) == ("[two] b", True)


@pytest.mark.parametrize(
    "answer",
    ["a string", ("label",), ("label", "yes"), ("", True), ("  ", False), (1, True), ["label", True]],
    ids=["str", "short", "not-bool", "empty-label", "blank-label", "label-not-str", "list"],
)
def test_a_malformed_command_answer_is_ignored_and_the_next_extension_is_asked(answer, caplog):
    bad = Opens("bad", {"open a": answer})
    good = Opens("good", {"open a": ("[good] a", True)})
    assert _registry(bad, good).command("open a", APP) == ("[good] a", True)
    assert "not a (label, opened) pair" in caplog.text


def test_a_failing_or_slow_command_hook_is_skipped(monkeypatch):
    class Boom(V1Extension):
        name = "boom"

        def on_command(self, text, app):
            raise RuntimeError("nope")

    class Slow(V1Extension):
        name = "slow"

        def on_command(self, text, app):
            time.sleep(0.3)
            return ("late", True)

    monkeypatch.setattr(ext, "HOOK_TIMEOUT_S", 0.05)
    assert _registry(Boom()).command("open a", APP) is None
    assert _registry(Slow()).command("open a", APP) is None


def test_an_extension_without_the_command_hook_loads_and_takes_nothing():
    class Plain(V1Extension):
        name = "plain"

    assert _registry(Plain()).command("open a", APP) is None


def test_has_command_hook_is_true_only_for_an_extension_that_overrides_it():
    class Plain(V1Extension):
        name = "plain"

    assert _registry(Plain()).has_command_hook() is False
    assert ExtensionRegistry().has_command_hook() is False
    assert _registry(Plain(), Opens("opens", {})).has_command_hook() is True


def test_command_skips_extensions_that_do_not_override_it(monkeypatch):
    class Plain(V1Extension):
        name = "plain"

    real = ext._start_call
    started = []
    monkeypatch.setattr(ext, "_start_call", lambda fn, *args: started.append(fn) or real(fn, *args))
    one = Opens("opens", {"open a": ("[opens] a", True)})
    assert _registry(Plain(), one).command("open a", APP) == ("[opens] a", True)
    assert len(started) == 1  # no helper thread for the extension without the hook


def test_a_malformed_command_answer_never_logs_the_dictated_text(caplog):
    secret = "my private address Hauptstrasse 1"
    bad = Opens("bad", {"open a": (secret, "yes")})
    assert _registry(bad).command("open a", APP) is None
    assert secret not in caplog.text and "tuple" in caplog.text


def test_command_and_dictation_share_the_budget_the_caller_passes(monkeypatch):
    suffix = Suffix("b", "!")
    registry = _registry(suffix)
    assert registry.dictation("hi", APP, budget_s=0) == "hi" and suffix.seen == []  # nothing left after on_command
    assert registry.dictation("hi", APP, budget_s=1.0) == "hi!"


# -- Hook: protect (shield parts of a dictation from the pipeline, restore them at its end) -------------------


class Protects(V1Extension):
    """Swaps `trigger` for `token`; its restore puts `expansion` back."""

    def __init__(self, name, trigger="my address", token="⟦1⟧", expansion="Hauptstrasse 1"):
        self.name = name
        self.trigger, self.token, self.expansion = trigger, token, expansion
        self.seen: list = []
        self.restored: list = []

    def protect(self, text, app):
        self.seen.append((text, app))
        if self.trigger not in text:
            return None
        return text.replace(self.trigger, self.token), self.restore

    def restore(self, text):
        self.restored.append(text)
        return text.replace(self.token, self.expansion)


def test_protect_without_an_extension_changes_nothing():
    assert ExtensionRegistry().protect("my address", APP) is None
    assert ExtensionRegistry().has_protect_hook() is False


def test_protect_swaps_the_text_and_restore_puts_it_back():
    one = Protects("one")
    protected, restore = _registry(one).protect("send it to my address now", APP)
    assert protected == "send it to ⟦1⟧ now"
    assert one.seen == [("send it to my address now", APP)]
    assert restore("Send it to ⟦1⟧ now.") == "Send it to Hauptstrasse 1 now."


def test_protect_answers_none_when_no_extension_shields_anything():
    assert _registry(Protects("one")).protect("hello there", APP) is None


def test_protect_chains_in_order_and_restores_in_reverse():
    one = Protects("one", "my address", "⟦1⟧", "Hauptstrasse 1")
    two = Protects("two", "my mail", "⟦2⟧", "me@example.com")
    protected, restore = _registry(one, two).protect("my address and my mail", APP)
    assert protected == "⟦1⟧ and ⟦2⟧"
    assert two.seen[0][0] == "⟦1⟧ and my mail"  # sees the previous extension's protected text
    assert restore("⟦1⟧ and ⟦2⟧") == "Hauptstrasse 1 and me@example.com"
    assert (two.restored, one.restored) == (["⟦1⟧ and ⟦2⟧"], ["⟦1⟧ and me@example.com"])  # two first, then one


@pytest.mark.parametrize(
    "answer",
    ["text", ("text",), ("text", "not callable"), (1, print), ("", print), ["text", print]],
    ids=["str", "short", "not-callable", "text-not-str", "emptied", "list"],
)
def test_a_malformed_protect_answer_is_ignored_and_the_next_extension_goes_on(answer, caplog):
    class Bad(V1Extension):
        name = "bad"

        def protect(self, text, app):
            return answer

    protected, restore = _registry(Bad(), Protects("good")).protect("my address", APP)
    assert protected == "⟦1⟧" and "not a (text, restore) pair" in caplog.text


def test_a_failing_or_slow_protect_hook_is_skipped(monkeypatch):
    class Boom(V1Extension):
        name = "boom"

        def protect(self, text, app):
            raise RuntimeError("nope")

    class Slow(V1Extension):
        name = "slow"

        def protect(self, text, app):
            time.sleep(0.3)
            return "late", print

    monkeypatch.setattr(ext, "HOOK_TIMEOUT_S", 0.05)
    assert _registry(Boom()).protect("my address", APP) is None
    assert _registry(Slow()).protect("my address", APP) is None


def test_protect_skips_extensions_that_do_not_override_it(monkeypatch):
    class Plain(V1Extension):
        name = "plain"

    assert _registry(Plain()).has_protect_hook() is False
    assert _registry(Plain(), Protects("p")).has_protect_hook() is True
    real = ext._start_call
    started = []
    monkeypatch.setattr(ext, "_start_call", lambda fn, *args: started.append(fn) or real(fn, *args))
    assert _registry(Plain(), Protects("p")).protect("my address", APP) is not None
    assert len(started) == 1  # no helper thread for the extension without the hook


@pytest.mark.parametrize("answer", [None, 5, ""], ids=["none", "not-text", "emptied"])
def test_a_restore_that_cannot_restore_answers_none_so_nothing_half_restored_is_typed(answer):
    class Fussy(V1Extension):
        name = "fussy"

        def protect(self, text, app):
            return "⟦1⟧", lambda out: answer

    _, restore = _registry(Fussy()).protect("my address", APP)
    assert restore("⟦1⟧") is None


def test_a_raising_or_slow_restore_answers_none():
    class Boom(V1Extension):
        name = "boom"

        def protect(self, text, app):
            return "⟦1⟧", self.restore

        def restore(self, text):
            raise RuntimeError("nope")

    class Slow(Boom):
        name = "slow"

        def restore(self, text):
            time.sleep(0.3)
            return "late"

    _, restore = _registry(Boom()).protect("my address", APP)
    assert restore("⟦1⟧") is None
    _, restore = _registry(Slow()).protect("my address", APP)
    assert restore("⟦1⟧", budget_s=0.05) is None
    assert restore("⟦1⟧", budget_s=0.05) is None  # still stuck: skipped at once


def test_protect_and_restore_each_take_the_budget_the_caller_passes():
    one = Protects("one")
    registry = _registry(one)
    assert registry.protect("my address", APP, budget_s=0) is None and one.seen == []
    _, restore = registry.protect("my address", APP, budget_s=1.0)
    assert restore("⟦1⟧", budget_s=0) is None and one.restored == []
    assert restore("⟦1⟧", budget_s=1.0) == "Hauptstrasse 1"


class Expander(V1Extension):
    def __init__(self, name, old, new):
        self.name = name
        self.old, self.new = old, new

    def expand_instruction(self, instruction, app):
        return instruction.replace(self.old, self.new)


def test_expand_instruction_is_unchanged_without_an_extension():
    assert ExtensionRegistry().expand_instruction("make it shorter", APP) == "make it shorter"
    assert _registry(Suffix("a", "!")).expand_instruction("make it shorter", APP) == "make it shorter"


def test_expand_instruction_chains_extensions_in_order():
    registry = _registry(Expander("one", "sig", "signature"), Expander("two", "signature", "full signature"))
    assert registry.expand_instruction("add sig", APP) == "add full signature"


def test_a_failing_expand_instruction_hook_is_skipped():
    class Boom(V1Extension):
        name = "boom"

        def expand_instruction(self, instruction, app):
            raise RuntimeError("nope")

    class NotText(V1Extension):
        name = "not-text"

        def expand_instruction(self, instruction, app):
            return ["x"]

    registry = _registry(Boom(), NotText(), Expander("ok", "a", "b"))
    assert registry.expand_instruction("a", APP) == "b"


def test_has_expand_instruction_hook_only_for_an_override():
    assert not ExtensionRegistry().has_expand_instruction_hook()
    assert not _registry(Suffix("a", "!")).has_expand_instruction_hook()
    assert _registry(Suffix("a", "!"), Expander("e", "a", "b")).has_expand_instruction_hook()


def test_expand_instruction_ignores_an_empty_answer():
    assert _registry(Expander("e", "sig", "")).expand_instruction("sig", APP) == "sig"


class ResultChanger(V1Extension):
    def __init__(self, name, old, new):
        self.name = name
        self.old, self.new = old, new
        self.seen = []

    def polish_result(self, result, app, model):
        self.seen.append((result, app, model))
        return result.replace(self.old, self.new)


def test_polish_result_is_unchanged_without_an_extension():
    assert ExtensionRegistry().polish_result("Hello", APP, "gemma") == "Hello"
    assert _registry(Suffix("a", "!")).polish_result("Hello", APP, "gemma") == "Hello"


def test_polish_result_passes_the_app_and_model_and_chains_in_order():
    one, two = ResultChanger("one", "[sig]", "Best"), ResultChanger("two", "Best", "Best regards")
    assert _registry(one, two).polish_result("Thanks [sig]", APP, "gemma") == "Thanks Best regards"
    assert one.seen == [("Thanks [sig]", APP, "gemma")] and two.seen == [("Thanks Best", APP, "gemma")]


def test_a_failing_polish_result_hook_is_skipped():
    class Boom(V1Extension):
        name = "boom"

        def polish_result(self, result, app, model):
            raise RuntimeError("nope")

    class NotText(V1Extension):
        name = "not-text"

        def polish_result(self, result, app, model):
            return ["x"]

    assert _registry(Boom(), NotText(), ResultChanger("ok", "a", "b")).polish_result("a", APP, "m") == "b"


def test_polish_result_ignores_an_empty_answer():
    assert _registry(ResultChanger("e", "sig", "")).polish_result("sig", APP, "m") == "sig"
    assert _registry(ResultChanger("e", "sig", "  ")).polish_result("sig", APP, "m") == "sig"


def test_has_polish_result_hook_only_for_an_override():
    assert not ExtensionRegistry().has_polish_result_hook()
    assert not _registry(Suffix("a", "!")).has_polish_result_hook()
    assert _registry(Suffix("a", "!"), ResultChanger("e", "a", "b")).has_polish_result_hook()


# -- Misbehaving extensions never stop the app or a job ----------------------------------------------


def test_an_extension_that_exits_at_import_or_in_its_factory_is_skipped():
    def at_import():
        raise SystemExit(1)

    class Fine(V1Extension):
        name = "fine"

    def in_factory():
        raise SystemExit(2)

    registry = ExtensionRegistry()
    registry.load(
        [
            SimpleNamespace(name="a", load=at_import),
            SimpleNamespace(name="b", load=lambda: in_factory),
            SimpleNamespace(name="c", load=lambda: Fine),
        ]
    )

    assert [e.name for e in registry.extensions] == ["fine"]
    assert registry.add(in_factory) is False


def test_a_file_hook_that_exits_does_not_end_the_upload_worker():
    class Quitter(V1Extension):
        name = "quitter"

        def on_file_transcribed(self, transcript):
            raise SystemExit(1)

    class After(V1Extension):
        name = "after"

        def on_file_transcribed(self, transcript):
            return {"ok": True}

    results, notes = _registry(Quitter(), After()).file_transcribed(SimpleNamespace(id=1, text="hi"))

    assert results == {"after": {"ok": True}}
    assert any("quitter" in n for n in notes)


def test_pending_states_are_dropped_with_their_upload():
    reg = _summary_registry(lambda tid: {"pending": "x"})
    reg.unavailable_exports(1)
    reg.unavailable_exports(2)
    assert {memo[2] for memo in reg._last_pending} == {1, 2}

    reg.forget_upload(1)

    assert {memo[2] for memo in reg._last_pending} == {2}


def test_pending_states_survive_concurrent_checks():
    reg = _summary_registry(lambda tid: {"pending": "x"} if tid % 2 else True)
    errors: list[BaseException] = []

    def poll(start: int) -> None:
        try:
            for tid in range(start, start + 200):
                reg.unavailable_exports(tid)
                reg.unavailable_exports(tid + 1)
                reg.forget_upload(tid)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=poll, args=(i * 10,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []


def test_deleting_an_upload_forgets_its_pending_state(db, session_factory):
    reg = _summary_registry(lambda tid: {"pending": "x"})
    record = db.save_file_transcription("one", "en", 1000, "a.wav")
    api = DashboardAPI(session_factory, Config(), db=db, extensions=reg)
    reg.unavailable_exports(record.id)
    assert reg._last_pending

    assert api.delete_file_transcription(record.id) == {"ok": True}

    assert reg._last_pending == {}


def test_extensions_without_an_override_get_no_thread(monkeypatch):
    class Plain(V1Extension):
        name = "plain"

    started: list[object] = []
    real = ext._start_call

    def counting(fn, *args):
        started.append(fn)
        return real(fn, *args)

    registry = _registry(Plain())
    transcript = SimpleNamespace(id=1, text="hi")
    monkeypatch.setattr(ext, "_start_call", counting)

    assert registry.dictation("hi", APP) == "hi"
    assert registry.selection_command("s", "c", APP) is None
    assert registry.display_texts(transcript, ["a", "b"]) == ["a", "b"]
    assert started == []


def test_a_job_note_names_the_exception_even_when_it_has_no_message():
    class Quitter(V1Extension):
        name = "quitter"

        def on_file_transcribed(self, transcript):
            sys.exit()

    _, notes = _registry(Quitter()).file_transcribed(SimpleNamespace(id=1, text="hi"))

    assert notes == ["Extension quitter failed: SystemExit: "]


def test_an_upload_deleted_while_its_check_runs_leaves_no_pending_state():
    holder = {}

    def check(tid):
        holder["registry"].forget_upload(tid)  # the user deletes the upload while the poll is inside its check
        return {"pending": "Summarising"}

    reg = holder["registry"] = _summary_registry(check)

    assert reg.unavailable_exports(42) == {"gated-md": {"pending": "Summarising"}}  # this poll still answers

    assert reg._last_pending == {}
    assert reg._checking == {} and reg._forgotten == set()  # nothing is kept for the next upload with this id
    assert reg.unavailable_exports(43) == {"gated-md": {"pending": "Summarising"}}


def test_an_export_target_lists_its_row_fields_only_when_it_sets_them():
    class Grouped(V1Extension):
        name = "grouped"

        def export_targets(self):
            def target(id_, **row):
                return ExportTarget(id_, "Label", ".md", "text/markdown", lambda t: "x", **row)

            return [
                target("plain"),
                target("summary", group="summary-a", group_label="Meeting summary", hint="Made today"),
                target("half", group="speakers"),
            ]

    reg = ExtensionRegistry()
    assert reg.add(Grouped)
    exports = {e["id"]: e for e in reg.describe()["exports"]}
    assert set(exports["plain"]) == {"id", "label", "extension", "mimetype"}
    assert exports["summary"]["group"] == "summary-a"
    assert exports["summary"]["group_label"] == "Meeting summary"
    assert exports["summary"]["hint"] == "Made today"
    assert exports["half"]["group"] == "speakers"
    assert "hint" not in exports["half"]


def test_an_export_target_with_a_row_field_that_is_not_a_string_is_dropped():
    class Odd(V1Extension):
        name = "odd"

        def export_targets(self):
            return [ExportTarget("odd-md", "Odd", ".md", "text/markdown", lambda t: "x", group=3)]

    reg = ExtensionRegistry()
    assert reg.add(Odd)
    assert reg.export_target("odd-md") is None


def test_the_built_in_targets_sit_on_the_transcript_and_subtitle_rows():
    from nexusvox.transcription.exports import builtin_export_targets

    assert {t.id: t.group for t in builtin_export_targets()} == {
        "txt": "transcript",
        "srt": "subtitles",
        "vtt": "subtitles",
    }


def test_pro_panel_names_the_tab_of_nexusvox_pro_and_nothing_without_it(tmp_path):
    class Pro(V1Extension):
        name = "nexusvox-pro"

        def dashboard_panels(self):
            return [DashboardPanel("pro", "Pro", tmp_path)]

    assert _registry(DummyExtension(tmp_path)).pro_panel() is None  # another extension's tab is not Pro's
    assert ExtensionRegistry().pro_panel() is None
    assert _registry(DummyExtension(tmp_path), Pro()).pro_panel() == "pro"
