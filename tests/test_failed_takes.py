"""A dictation is never lost: timeouts that grow with the take, and recordings kept when there is no text."""

from __future__ import annotations

import asyncio
import io
import shutil
import time
import wave
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from app_parts import patch_app
from dashboard_js import STATIC
from test_dashboard_fixes_js import FAKE_DOM, _source, run

from nexusvox.config import Config, DatabaseConfig, InferenceConfig
from nexusvox.storage.failed_takes import FailedTakes
from nexusvox.transcribers.auto_parakeet import GPU, AutoParakeetTranscriber
from nexusvox.transcribers.local_parakeet import LocalParakeetTranscriber
from nexusvox.transcribers.local_whisper import LocalWhisperTranscriber
from nexusvox.transcription.transcriber import (
    OpenAIHttpTranscriber,
    TranscriptionResult,
    TranscriptionTimedOut,
    VoxtralRealtimeTranscriber,
)

try:
    from nexusvox.app.core import NexusVoxApp
    from nexusvox.app.cycle import ABANDON_AFTER_S, _limit_text
    from nexusvox.app.failed_takes import chunks_at_pauses
    from nexusvox.dictation.hotkey import COMMAND, POLISH
except Exception:  # Windows-only imports (pynput hook, tray, SendInput) on other platforms
    NexusVoxApp = None

needs_app = pytest.mark.skipif(NexusVoxApp is None, reason="nexusvox.app.core needs the Windows runtime")

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")

PCM = b"\x01\x00" * 16_000  # one second
TEN_MINUTES = 600 * 32_000  # bytes


def _result(text: str | None) -> TranscriptionResult:
    """What an engine returns: *text*, or a timeout (None)."""
    result = TranscriptionResult()
    if text is not None:
        result.finalize(text=text)
    return result


# -- A long take: the timeout grows with it -----------------------------------------------------------


def _parakeet():
    return LocalParakeetTranscriber(InferenceConfig(model="parakeet-tdt-0.6b"))


def _whisper():
    return LocalWhisperTranscriber(InferenceConfig(model="whisper-large-v3-turbo"), device="cpu", compute_type="int8")


def _http():
    return OpenAIHttpTranscriber(InferenceConfig(model="parakeet-tdt-0.6b"))


def _realtime():
    return VoxtralRealtimeTranscriber(InferenceConfig())


ENGINES = [_parakeet, _whisper, _http, _realtime]


@pytest.mark.parametrize("make", ENGINES)
def test_the_timeout_grows_with_the_length_of_the_take(make):
    transcriber = make()
    assert transcriber.take_timeout(0) == 30.0  # a short take waits as long as it always did
    assert transcriber.take_timeout(TEN_MINUTES) > transcriber.take_timeout(TEN_MINUTES // 2) > 100


def test_ten_minutes_fit_a_cpu_several_times_slower_than_the_measured_one():
    measured_s = 0.035 * 600  # Parakeet on a Ryzen 7 5800X
    assert _parakeet().take_timeout(TEN_MINUTES) > 10 * measured_s


@pytest.mark.parametrize("make", [_parakeet, _whisper])
async def test_the_engines_in_the_app_wait_as_long_as_the_take_allows(monkeypatch, make):
    class Slow:
        def recognize(self, samples, *, sample_rate):
            time.sleep(0.3)
            return "late"

        def transcribe(self, audio, beam_size=1):
            time.sleep(0.3)
            return [MagicMock(text="late")], None

    transcriber = make()
    monkeypatch.setattr(type(transcriber), "_get_model", classmethod(lambda cls, *a: Slow()))
    asked = []
    for allowed, done in ((0.05, False), (5.0, True)):
        transcriber.take_timeout = lambda n, allowed=allowed: asked.append(n) or allowed
        await transcriber.connect()
        await transcriber.send_audio_chunk(PCM)
        assert (await transcriber.finish()).done is done
    assert asked == [len(PCM)] * 2


async def test_the_server_client_waits_for_the_take_but_not_longer_for_the_connection(monkeypatch):
    import httpx

    real, seen = httpx.AsyncClient, []

    def client(*, timeout):
        seen.append(timeout)
        return real(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"text": "hi"})))

    monkeypatch.setattr(httpx, "AsyncClient", client)
    transcriber = _http()
    await transcriber.connect()
    await transcriber.send_audio_chunk(bytes(TEN_MINUTES))
    assert (await transcriber.finish()).text == "hi"
    assert seen[0].read == 630.0
    assert seen[0].connect == 30.0


async def test_the_realtime_client_counts_the_audio_of_this_take_only(monkeypatch):
    transcriber = _realtime()
    sockets = []

    async def connect(_url):
        sockets.append(MagicMock(send=AsyncMock(), close=AsyncMock()))
        sockets[-1].recv = AsyncMock(return_value='{"type": "transcription.done", "text": "hi"}')
        return sockets[-1]

    monkeypatch.setattr("nexusvox.transcription.transcriber.websockets.connect", connect)
    transcriber._start_session = AsyncMock()
    asked = []
    transcriber.take_timeout = lambda n: asked.append(n) or 5.0
    for _ in range(2):
        await transcriber.connect()
        await transcriber.send_audio_chunk(PCM)
        assert (await transcriber.finish()).text == "hi"
    assert asked == [len(PCM), len(PCM)]


@pytest.mark.parametrize(("cpu_missing", "expected"), [(False, 30.0 + 0.25 * 600), (True, None)])
async def test_a_hung_gpu_server_does_not_hold_up_the_replay_on_the_cpu(monkeypatch, cpu_missing, expected):
    transcriber = AutoParakeetTranscriber(InferenceConfig(model="parakeet-tdt-0.6b"), cpu=MagicMock())
    monkeypatch.setattr(transcriber, "_cpu_missing", lambda: cpu_missing)
    transcriber._cycle = GPU
    transcriber._pcm = bytearray(TEN_MINUTES)
    transcriber._gpu.finish = AsyncMock(return_value=_result("hi"))
    await transcriber.finish()
    transcriber._gpu.finish.assert_awaited_once_with(timeout=expected)  # None: the client's own, for the long take


# -- The store ----------------------------------------------------------------------------------------


def _store(tmp_path, store_audio=True) -> FailedTakes:
    return FailedTakes(DatabaseConfig(path=str(tmp_path / "db.sqlite"), store_audio=store_audio))


def test_a_stored_recording_survives_a_restart(tmp_path):
    take = _store(tmp_path).keep(PCM, 16_000)
    again = _store(tmp_path)
    assert again.takes() == [take]
    assert (take.duration_ms, take.stored) == (1000, True)
    assert again.pcm(take.id) == PCM
    assert again.remove(take.id) is True
    assert again.takes() == [] and not list((tmp_path / "audio" / "failed").iterdir())


def test_with_store_audio_off_the_recording_is_still_kept_on_disk_until_removed(tmp_path):
    store = _store(tmp_path, store_audio=False)
    take = store.keep(bytearray(PCM), 16_000)
    assert take.stored is True and [p.name for p in (tmp_path / "audio" / "failed").iterdir()] == [f"{take.id}.wav"]
    assert store.pcm(take.id) == PCM
    assert _store(tmp_path, store_audio=False).takes() == [take]  # survives a restart
    assert store.remove(take.id) is True and store.takes() == []
    assert list((tmp_path / "audio" / "failed").iterdir()) == []


def test_a_disk_that_refuses_the_file_leaves_the_recording_in_memory(tmp_path):
    (tmp_path / "audio").write_text("a file where the folder should be")
    store = _store(tmp_path)
    take = store.keep(PCM, 16_000)
    assert take.stored is False
    assert store.pcm(take.id) == PCM


def test_an_id_from_outside_never_leaves_the_folder(tmp_path):
    store = _store(tmp_path)
    store.keep(PCM, 16_000)
    secret = tmp_path / "audio" / "secret.wav"
    secret.write_bytes(b"x")
    for bad in ("../secret", "secret", "", "..\\secret"):
        assert store.pcm(bad) is None
        assert store.remove(bad) is False
    assert secret.exists()


def test_only_the_newest_are_kept(tmp_path, monkeypatch):
    monkeypatch.setattr("nexusvox.storage.failed_takes.MAX_TAKES", 2)
    store = _store(tmp_path)
    ids = []
    for _ in range(4):
        ids.append(store.keep(PCM, 16_000).id)
        time.sleep(0.005)
    assert [take.id for take in store.takes()] == ids[:1:-1]
    assert len(list(store.folder.iterdir())) == 2


def test_the_newest_comes_first_and_a_broken_file_is_skipped(tmp_path):
    store = _store(tmp_path)
    first = store.keep(PCM, 16_000)
    time.sleep(0.005)
    second = store.keep(PCM, 16_000)
    (store.folder / "1700000000000-00000000.wav").write_bytes(b"not a wav")
    assert [take.id for take in store.takes()] == [second.id, first.id]


# -- The cycle ----------------------------------------------------------------------------------------


def _app(monkeypatch, tmp_path, *, store_audio=True):
    patch_app(monkeypatch, "running_dashboard_api", lambda: None)
    cues = []
    patch_app(monkeypatch, "_play", lambda beep: cues.append(beep.__name__))
    app = NexusVoxApp.__new__(NexusVoxApp)
    app._config = Config()
    app._config.database = DatabaseConfig(path=str(tmp_path / "db.sqlite"), store_audio=store_audio)
    app._failed_takes = FailedTakes(app._config.database)
    app._transcriber = MagicMock(
        connect=AsyncMock(), disconnect=AsyncMock(), finish=AsyncMock(), send_audio_chunk=AsyncMock(), model="m"
    )
    app._hotkey = MagicMock(command=False, mark=None, active=False, mode="hold")
    app._record_start_event = asyncio.Event()
    app._stop_info = (None, False, None)
    app._overlay = None
    app._press_time = time.monotonic()
    app._tray = MagicMock()
    app._mic_guard = None
    app._audio = MagicMock()
    app._audio.start.side_effect = lambda: app._record_stop_event.set()
    app._audio.chunks = lambda: _chunks(PCM)
    app._paste = MagicMock(return_value=(time.monotonic(), None))
    app._db = MagicMock()
    app._db.get_dictionary_entries.return_value = []
    app._db.save_transcription.return_value = MagicMock(id=7)
    app._stats_pool = MagicMock()
    app._edit_watcher = MagicMock()
    app._run_command = AsyncMock(return_value=None)
    app._send_os_command = MagicMock(return_value="ok")
    return app, cues


async def _chunks(pcm: bytes):
    yield pcm


def _cycle(app, *, remote=False, stop_after=None):
    async def scenario():
        app._record_stop_event = asyncio.Event()
        if stop_after is not None:
            asyncio.get_running_loop().call_later(stop_after, app._record_stop_event.set)
        await asyncio.wait_for(app._transcription_cycle(remote=remote), 10)

    asyncio.run(scenario())


def _message(app) -> str:
    app._tray.notify.assert_called_once()
    return app._tray.notify.call_args.args[0]


@needs_app
def test_a_timeout_keeps_the_recording_and_says_so(monkeypatch, tmp_path, caplog):
    app, cues = _app(monkeypatch, tmp_path)
    app._transcriber.finish.return_value = _result(None)
    with caplog.at_level("INFO", logger="nexusvox.app"):
        _cycle(app)
    (take,) = app.get_failed_takes()
    assert app._failed_takes.pcm(take["id"]) == PCM
    assert cues[-1] == "beep_error"
    assert "took too long" in _message(app) and "kept" in _message(app)
    assert "Empty transcription" not in caplog.text
    app._paste.assert_not_called()
    app._db.save_transcription.assert_not_called()


@needs_app
def test_a_failure_keeps_the_recording_and_says_so(monkeypatch, tmp_path):
    app, cues = _app(monkeypatch, tmp_path, store_audio=False)
    app._transcriber.finish.side_effect = RuntimeError("connection refused")
    _cycle(app)
    (take,) = app.get_failed_takes()
    assert take["stored"] is True and take["retrying"] is False  # on disk although storing is off
    assert cues[-1] == "beep_error"
    assert "failed" in _message(app) and "kept" in _message(app)
    assert len(list((tmp_path / "audio" / "failed").glob("*.wav"))) == 1
    assert not list((tmp_path / "audio").glob("*.wav"))  # it is not a stored dictation


@needs_app
def test_a_real_silence_is_neither_an_error_nor_kept(monkeypatch, tmp_path, caplog):
    app, cues = _app(monkeypatch, tmp_path)
    app._transcriber.finish.return_value = _result("")
    with caplog.at_level("INFO", logger="nexusvox.app"):
        _cycle(app)
    assert "Empty transcription, nothing to inject" in caplog.text
    assert app.get_failed_takes() == []
    assert "beep_error" not in cues
    app._tray.notify.assert_not_called()


@needs_app
def test_a_connection_that_drops_while_streaming_keeps_the_whole_recording(monkeypatch, tmp_path):
    app, _ = _app(monkeypatch, tmp_path)

    async def two_chunks():
        yield PCM
        yield PCM

    app._audio.chunks = two_chunks
    app._transcriber.send_audio_chunk.side_effect = RuntimeError("socket closed")
    _cycle(app)
    (take,) = app.get_failed_takes()
    assert app._failed_takes.pcm(take["id"]) == PCM * 2
    app._transcriber.finish.assert_not_awaited()


@needs_app
@pytest.mark.parametrize(
    "stop", [(None, True, None)] + ([(COMMAND, False, None), (POLISH, False, None)] if NexusVoxApp else [])
)
def test_a_dropped_recording_a_command_or_a_polish_instruction_is_not_kept(monkeypatch, tmp_path, stop):
    app, _ = _app(monkeypatch, tmp_path)
    app._audio.start.side_effect = None
    app._stop_info = stop
    app._transcriber.finish.side_effect = RuntimeError("connection refused")
    _cycle(app, stop_after=0.05)
    assert app.get_failed_takes() == []


@needs_app
def test_quitting_during_the_transcription_keeps_the_recording(monkeypatch, tmp_path):
    app, _ = _app(monkeypatch, tmp_path)

    async def forever():
        await asyncio.sleep(60)

    app._transcriber.finish.side_effect = forever

    async def scenario():
        app._record_stop_event = asyncio.Event()
        task = asyncio.create_task(app._transcription_cycle())
        while not app._transcriber.finish.await_count:
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert len(FailedTakes(app._config.database).takes()) == 1  # there after the restart


@needs_app
def test_quitting_does_not_keep_a_polish_instruction(monkeypatch, tmp_path):
    app, _ = _app(monkeypatch, tmp_path)
    app._audio.start.side_effect = None
    app._stop_info = (POLISH, False, None)
    app._transcriber.finish.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        _cycle(app, stop_after=0.05)
    assert app.get_failed_takes() == []


@needs_app
def test_an_accidental_tap_leaves_nothing_behind_while_the_server_is_down(monkeypatch, tmp_path):
    app, _ = _app(monkeypatch, tmp_path)
    app._audio.chunks = lambda: _chunks(PCM[:8192])  # one block of the microphone, a quarter of a second
    app._transcriber.finish.side_effect = ConnectionRefusedError("down")
    _cycle(app)
    assert app.get_failed_takes() == []
    app._tray.notify.assert_not_called()


# -- Giving up on a text that does not come -----------------------------------------------------------


def _waiting(monkeypatch, tmp_path, act, *, remote=False, waited_s=None):
    """A cycle whose engine hangs; `act(app)` runs once it waits, as if it had for `waited_s`."""
    app, cues = _app(monkeypatch, tmp_path)
    _phone(app)
    app._remote_recording = remote
    app._transcriber_lock = asyncio.Lock()

    async def forever():
        await asyncio.sleep(60)

    app._transcriber.finish.side_effect = forever

    async def scenario():
        app._loop = asyncio.get_running_loop()
        app._record_stop_event = asyncio.Event()
        asyncio.get_running_loop().call_later(0.05, app._record_stop_event.set)
        task = asyncio.create_task(app._run_cycle(remote=remote))
        while not app._transcriber.finish.await_count:
            await asyncio.sleep(0.01)
        cues.clear()
        app._waiting_since -= ABANDON_AFTER_S if waited_s is None else waited_s
        result = act(app)
        if asyncio.iscoroutine(result):
            await result
        done, _ = await asyncio.wait({task}, timeout=0.3)
        ended = bool(done)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert app._waiting_since is None
        return ended

    return app, cues, scenario


def _press(app, confirmed=True):
    app._hotkey.active = True
    app._hotkey.press_confirmed = confirmed
    app._on_hotkey_activate()


@needs_app
def test_a_press_after_a_long_wait_gives_up_keeps_the_recording_and_starts_the_next(monkeypatch, tmp_path):
    app, cues, scenario = _waiting(monkeypatch, tmp_path, _press)
    assert asyncio.run(scenario()) is True
    (take,) = app.get_failed_takes()
    assert app._failed_takes.pcm(take["id"]) == PCM
    assert "stopped" in _message(app) and "kept" in _message(app)
    assert cues == []  # no error chime into the recording that starts now
    assert app._record_start_event.is_set()
    assert not app._transcriber_lock.locked()


@needs_app
def test_a_press_soon_after_the_recording_queues_as_always(monkeypatch, tmp_path):
    app, _, scenario = _waiting(monkeypatch, tmp_path, _press, waited_s=ABANDON_AFTER_S - 5)
    assert asyncio.run(scenario()) is False
    assert app._record_start_event.is_set()


@needs_app
def test_a_press_gives_up_on_a_phone_take_too_and_the_phone_learns_why(monkeypatch, tmp_path):
    app, _, scenario = _waiting(monkeypatch, tmp_path, _press, remote=True)
    assert asyncio.run(scenario()) is True
    assert len(app.get_failed_takes()) == 1
    assert "stopped" in app._remote_error
    assert not app._record_start_event.is_set()  # the press itself records nothing, as during any phone take


@needs_app
def test_another_shortcut_that_starts_with_the_chord_does_not_give_up(monkeypatch, tmp_path):
    async def shortcut(app):
        _press(app, confirmed=False)  # Ctrl+Win ...
        await asyncio.sleep(0.15)
        app._hotkey.active = False  # ... +Right: the hotkey drops the press
        app._on_hotkey_cancel()

    app, _, scenario = _waiting(monkeypatch, tmp_path, shortcut)
    assert asyncio.run(scenario()) is False
    app._tray.notify.assert_not_called()


@needs_app
def test_a_held_press_gives_up_once_it_is_confirmed(monkeypatch, tmp_path):
    async def hold(app):
        _press(app, confirmed=False)
        await asyncio.sleep(0.15)
        assert app._waiting_since is not None
        app._hotkey.press_confirmed = True

    _, _, scenario = _waiting(monkeypatch, tmp_path, hold)
    assert asyncio.run(scenario()) is True


@needs_app
@pytest.mark.parametrize("remote", [False, True])
def test_a_tap_gives_up_too(monkeypatch, tmp_path, remote):
    def tap(app):
        _press(app, confirmed=False)
        app._hotkey.active = False
        app._on_hotkey_deactivate()

    _, _, scenario = _waiting(monkeypatch, tmp_path, tap, remote=remote)
    assert asyncio.run(scenario()) is True


@needs_app
def test_a_press_is_confirmed_when_no_other_key_can_drop_it_any_more():
    from nexusvox.config import HotkeyConfig
    from nexusvox.dictation import hotkey

    listener = hotkey.HotkeyListener(config=HotkeyConfig(), on_activate=MagicMock(), on_deactivate=MagicMock())
    assert listener.press_confirmed is False  # nothing is pressed
    listener._active, listener._active_since, listener._start_hold = True, time.monotonic(), True
    assert listener.press_confirmed is False
    listener._active_since -= hotkey.FOREIGN_KEY_WINDOW_S + 0.1
    assert listener.press_confirmed is True
    listener._config.mode = "toggle"
    assert listener.press_confirmed is False  # the start chord is still down
    listener._start_hold = False
    assert listener.press_confirmed is True


@needs_app
@pytest.mark.parametrize(
    ("model", "frozen", "says"),
    [
        ("whisper-large-v3-turbo", True, "Docker"),
        ("whisper-large-v3-turbo", False, "not running"),
        ("custom-server", False, "URL"),
    ],
)
def test_a_switch_that_is_refused_anyway_leaves_the_waiting_dictation_alone(monkeypatch, tmp_path, model, frozen, says):
    patch_app(monkeypatch, "is_frozen", lambda: frozen)
    patch_app(monkeypatch, "docker_ctl", MagicMock(unavailable_reason=lambda: "Docker is not running"))
    patch_app(monkeypatch, "model_needs_docker", lambda model_id, device: model_id != "custom-server")

    async def switch(app):
        app._switch_status, app._device = "idle", "cuda"
        app._config.inference.model, app._config.inference.device = "parakeet-tdt-0.6b", "cuda"
        with pytest.raises(RuntimeError, match=says):
            await app.switch_model(model)

    app, _, scenario = _waiting(monkeypatch, tmp_path, switch)
    assert asyncio.run(scenario()) is False
    assert app._config.inference.model == "parakeet-tdt-0.6b"


@needs_app
def test_the_engine_learns_that_it_was_given_up_but_not_from_quit(monkeypatch, tmp_path):
    app, _, scenario = _waiting(monkeypatch, tmp_path, _press)
    asyncio.run(scenario())
    app._transcriber.abandoned.assert_called_once()
    app, _, scenario = _waiting(monkeypatch, tmp_path, lambda app: None)  # ends by a cancel, as Quit does
    asyncio.run(scenario())
    app._transcriber.abandoned.assert_not_called()


async def test_a_gpu_server_that_was_given_up_is_not_used_until_it_has_answered(monkeypatch):
    from nexusvox.transcribers import auto_parakeet

    config = InferenceConfig(model="parakeet-tdt-0.6b")
    health = auto_parakeet.health_url_for(config)
    monkeypatch.setattr(auto_parakeet, "_servers", {})
    monkeypatch.setattr(auto_parakeet, "probe_server", lambda url, timeout=0.5: True)  # hung, but /health answers
    monkeypatch.setattr(AutoParakeetTranscriber, "_preload_cpu", lambda self: None)
    monkeypatch.setattr(AutoParakeetTranscriber, "_cpu_missing", lambda self: False)
    warm_ups = []
    monkeypatch.setattr(AutoParakeetTranscriber, "_run_warm_up", lambda self, generation: warm_ups.append(generation))
    auto_parakeet._set_warm(health, True)
    transcriber = AutoParakeetTranscriber(config, cpu=MagicMock(connect=AsyncMock(), model="cpu"))
    await transcriber.connect()
    assert transcriber._cycle == GPU
    transcriber.abandoned()
    transcriber._apply(auto_parakeet.probe_server(health))  # the monitor, 3 s later
    await transcriber.connect()
    assert transcriber._cycle == "cpu"
    assert len(warm_ups) == 1  # what brings the GPU back once the server works


@needs_app
def test_a_model_switch_takes_the_transcriber_from_a_hung_engine(monkeypatch, tmp_path):
    seen = []

    async def switch(app):
        app._switch_status = "idle"
        app._switch_note = app._switch_error = app._switch_reset = None
        app._device = "cpu"
        app._warms_up = lambda: False
        app._build_transcriber = lambda: MagicMock(needs_docker=False)
        app._transcriber.needs_docker = False
        patch_app(monkeypatch, "save_config", lambda cfg: None)
        app._config.inference.model, app._config.inference.device = "parakeet-tdt-0.6b", "cpu"
        await app.switch_model("whisper-large-v3-turbo")
        seen.append(app._config.inference.model)

    app, _, scenario = _waiting(monkeypatch, tmp_path, switch)
    assert asyncio.run(scenario()) is True
    assert seen == ["whisper-large-v3-turbo"]
    assert len(app.get_failed_takes()) == 1


@needs_app
def test_the_user_is_told_how_to_stop_a_long_wait(monkeypatch, tmp_path):
    monkeypatch.setattr("nexusvox.app.cycle.ABANDON_AFTER_S", 0.02)

    async def wait(app):
        await asyncio.sleep(0.1)

    app, _, scenario = _waiting(monkeypatch, tmp_path, wait)
    assert asyncio.run(scenario()) is False
    assert "Press the hotkey" in _message(app)


async def test_a_refused_phone_start_is_passed_on_also_while_its_own_text_is_awaited():
    from nexusvox.audio.remote_mic import RemoteAudioSource, RemoteMicServer
    from nexusvox.config import RemoteMicConfig

    busy = MagicMock()
    start = MagicMock(return_value=True)
    server = RemoteMicServer(RemoteMicConfig(), RemoteAudioSource(), start, MagicMock(), MagicMock(), on_busy=busy)
    phone = MagicMock(send=AsyncMock())
    await server._start(phone)
    busy.assert_not_called()
    await server._start(phone)
    busy.assert_called_once()
    start.assert_called_once()
    assert "busy" in phone.send.await_args.args[0]


@needs_app
def test_at_the_limit_the_text_is_typed_and_the_user_is_told(monkeypatch, tmp_path):
    app, _ = _app(monkeypatch, tmp_path)
    app._audio.start.side_effect = None
    app._config.hotkey.max_recording_s = 0.05
    app._transcriber.finish.return_value = _result("Hallo Welt")
    patch_app(monkeypatch, "stored_language", lambda _text: "de")
    _cycle(app)
    assert app._paste.call_args.args[0] == "Hallo Welt"
    assert "limit" in _message(app)
    assert app.get_failed_takes() == []


@needs_app
@pytest.mark.parametrize(
    ("seconds", "text"), [(600, "10-minute"), (60, "1-minute"), (90, "90-second"), (45, "45-second")]
)
def test_the_limit_reads_as_the_user_set_it(seconds, text):
    assert _limit_text(seconds) == text


# -- Phone takes --------------------------------------------------------------------------------------


def _phone(app):
    app._remote_audio = MagicMock()
    app._remote_audio.chunks = lambda: _chunks(PCM)
    app._remote_cancelled = False
    app._remote_text = ""


@needs_app
def test_a_phone_take_that_fails_is_kept_and_the_phone_learns_why(monkeypatch, tmp_path):
    app, _ = _app(monkeypatch, tmp_path)
    _phone(app)
    app._transcriber.finish.return_value = _result(None)
    _cycle(app, remote=True, stop_after=0.05)
    assert len(app.get_failed_takes()) == 1
    assert app._remote_text == "" and "took too long" in app._remote_error


@needs_app
def test_a_phone_take_is_kept_when_the_server_cannot_be_reached_at_all(monkeypatch, tmp_path):
    app, _ = _app(monkeypatch, tmp_path)
    _phone(app)
    app._transcriber.connect.side_effect = ConnectionRefusedError("down")
    _cycle(app, remote=True, stop_after=0.05)
    (take,) = app.get_failed_takes()
    assert app._failed_takes.pcm(take["id"]) == PCM
    app._transcriber.send_audio_chunk.assert_not_awaited()
    app._transcriber.disconnect.assert_awaited()


# -- Transcribing again -------------------------------------------------------------------------------


def _retry(monkeypatch, tmp_path, result, *, store_audio=True):
    app, _ = _app(monkeypatch, tmp_path, store_audio=store_audio)
    app._last_typed = ""
    patch_app(monkeypatch, "stored_language", lambda _text: "en")

    async def transcribe(chunks, inference, **kwargs):
        if isinstance(result, Exception):
            raise result
        return result

    patch_app(monkeypatch, "transcribe_file", transcribe)
    take = app._failed_takes.keep(PCM, 16_000)
    return app, app.retry_failed_take(take.id)


@needs_app
def test_transcribed_again_it_is_saved_like_a_dictation_and_no_longer_kept(monkeypatch, tmp_path):
    app, answer = _retry(monkeypatch, tmp_path, _result("hello world"))
    assert answer == {"ok": True, "text": "hello world"}
    saved = app._db.save_transcription.call_args.kwargs
    assert (saved["text"], saved["duration_ms"], saved["model"]) == ("hello world", 1000, "m")
    assert app._last_typed == "hello world"  # the paste key pastes it
    app._paste.assert_not_called()  # the dashboard is in front
    assert app.get_failed_takes() == []
    (stored,) = (tmp_path / "audio").glob("7_*.wav")
    with wave.open(str(stored)) as wf:
        assert wf.getnframes() == 16_000


@needs_app
def test_a_model_switch_meanwhile_does_not_change_what_transcribes_it_or_the_model_stored(monkeypatch, tmp_path):
    app, _ = _app(monkeypatch, tmp_path, store_audio=False)
    app._last_typed = ""
    patch_app(monkeypatch, "stored_language", lambda _text: "en")
    app._config.inference.model = "parakeet-tdt-0.6b-ultra"
    used = []

    async def transcribe(chunks, inference, **kwargs):
        app._config.inference.model = "parakeet-tdt-0.6b"
        app._transcriber = MagicMock(model="other")
        used.append(inference.model)
        return _result("hello world")

    patch_app(monkeypatch, "transcribe_file", transcribe)
    assert app.retry_failed_take(app._failed_takes.keep(PCM, 16_000).id)["ok"] is True
    assert used == ["parakeet-tdt-0.6b-ultra"]
    assert app._db.save_transcription.call_args.kwargs["model"] == "m"


@needs_app
def test_without_store_audio_the_recording_is_gone_once_it_was_transcribed(monkeypatch, tmp_path):
    app, answer = _retry(monkeypatch, tmp_path, _result("hello world"), store_audio=False)
    assert answer["ok"] is True
    assert app.get_failed_takes() == []
    assert not list((tmp_path / "audio").rglob("*.wav"))  # neither kept nor stored as a dictation's audio


@needs_app
@pytest.mark.parametrize(
    "make", [lambda: TranscriptionTimedOut("late"), lambda: _result(""), lambda: RuntimeError("still down")]
)
def test_a_try_without_the_whole_text_keeps_the_recording(monkeypatch, tmp_path, make):
    app, answer = _retry(monkeypatch, tmp_path, make())
    assert answer["ok"] is False and answer["error"]
    (take,) = app.get_failed_takes()
    assert take["retrying"] is False
    app._db.save_transcription.assert_not_called()


@needs_app
def test_a_retry_wants_the_whole_text_in_short_pieces(monkeypatch, tmp_path):
    app, _ = _app(monkeypatch, tmp_path)
    asked = {}

    async def transcribe(chunks, inference, **kwargs):
        asked.update(kwargs)
        return _result("")

    patch_app(monkeypatch, "transcribe_file", transcribe)
    app.retry_failed_take(app._failed_takes.keep(PCM, 16_000).id)
    assert asked == {"cut": "short", "whole": True}


class _Chunked:
    """A transcriber for `transcribe_file` that notes each request's timeout and answers `done` as told."""

    supports_word_timestamps = False

    def __init__(self, cuts_long_audio: bool, done: bool) -> None:
        self.cuts_long_audio, self.done, self.timeouts = cuts_long_audio, done, []
        self.connect = self.prepare = self.disconnect = self.send_audio_chunk = AsyncMock()

    async def finish(self, timeout=30.0):
        self.timeouts.append(timeout)
        return _result("text" if self.done else None)


async def _transcribe(monkeypatch, transcriber, **kwargs):
    from nexusvox.transcription import file_transcribe
    from nexusvox.transcription.transcriber import pcm16_to_wav_bytes

    monkeypatch.setattr(file_transcribe, "create_transcriber", lambda *a, **k: transcriber)
    chunks = [pcm16_to_wav_bytes(PCM)] * 3
    return await file_transcribe.transcribe_file(chunks, InferenceConfig(model="whisper-large-v3-turbo"), **kwargs)


async def test_a_chunk_of_a_retry_gets_the_engines_own_timeout(monkeypatch):
    transcriber = _Chunked(False, done=True)
    assert (await _transcribe(monkeypatch, transcriber, whole=True)).text == "text text text"
    assert transcriber.timeouts == [None] * 3  # `take_timeout`
    uploads = _Chunked(False, done=True)
    await _transcribe(monkeypatch, uploads)
    assert uploads.timeouts == [120.0] * 3


async def test_a_retry_stops_at_the_first_chunk_that_times_out(monkeypatch):
    transcriber = _Chunked(False, done=False)
    with pytest.raises(TranscriptionTimedOut):
        await _transcribe(monkeypatch, transcriber, whole=True)
    assert len(transcriber.timeouts) == 1


@pytest.mark.parametrize("in_process", [True, False])
async def test_a_retry_on_either_parakeet_goes_out_whole_in_short_pieces(monkeypatch, in_process):
    from nexusvox.transcription import file_transcribe, speech_cut

    made = []

    class Cutter(speech_cut.TrackCutter):
        def __init__(self, *, speech_only):
            made.append(speech_only)
            super().__init__(speech_only=speech_only)

    monkeypatch.setattr(speech_cut, "TrackCutter", Cutter)
    transcriber = _Chunked(in_process, done=True)
    monkeypatch.setattr(file_transcribe, "create_transcriber", lambda *a, **k: transcriber)
    chunk = file_transcribe.pcm16_to_wav_bytes(PCM * 50)
    await file_transcribe.transcribe_file([chunk], InferenceConfig(model="parakeet-tdt-0.6b"), cut="short", whole=True)
    assert made == [False]  # no speech detection: it can drop whispered words, and the recording is deleted after
    assert len(transcriber.timeouts) >= 3  # 50 s in pieces of at most 20 s
    assert sum(len(call.args[0]) for call in transcriber.send_audio_chunk.await_args_list if call.args) == len(PCM) * 50


async def test_a_dictation_behind_another_job_gets_its_whole_timeout(monkeypatch):
    class Model:
        def recognize(self, samples, *, sample_rate):
            return "text"

    monkeypatch.setattr(LocalParakeetTranscriber, "_get_model", classmethod(lambda cls, *a: Model()))
    transcriber = _parakeet()
    transcriber.take_timeout = lambda n: 0.2
    LocalParakeetTranscriber._executor.submit(time.sleep, 0.5)  # a retry's chunk
    await transcriber.connect()
    await transcriber.send_audio_chunk(PCM)
    assert (await transcriber.finish()).text == "text"


@needs_app
def test_discarding_removes_the_file_that_was_kept_with_storing_off(monkeypatch, tmp_path):
    app, _ = _app(monkeypatch, tmp_path, store_audio=False)
    take = app._failed_takes.keep(PCM, 16_000)
    assert len(list((tmp_path / "audio" / "failed").glob("*.wav"))) == 1

    assert app.discard_failed_take(take.id) == {"ok": True}
    assert list((tmp_path / "audio" / "failed").glob("*.wav")) == []


@needs_app
def test_one_try_at_a_time_and_no_discard_meanwhile(monkeypatch, tmp_path):
    app, _ = _app(monkeypatch, tmp_path)
    take = app._failed_takes.keep(PCM, 16_000)
    app._retrying = frozenset({take.id})
    assert app.get_failed_takes()[0]["retrying"] is True
    assert app.retry_failed_take(take.id)["ok"] is False
    assert app.discard_failed_take(take.id)["ok"] is False
    app._retrying = frozenset()
    assert app.discard_failed_take(take.id) == {"ok": True}
    assert app.retry_failed_take(take.id)["ok"] is False  # gone


@needs_app
def test_a_long_recording_is_cut_at_pauses_and_complete():
    tone = (np.sin(np.arange(16_000 * 9) / 8) * 8000).astype(np.int16)
    part = np.concatenate([tone, np.zeros(16_000, dtype=np.int16)])  # nine seconds of sound, one of silence
    pcm = np.tile(part, 13).tobytes()  # 130 s
    frames = []
    for chunk in chunks_at_pauses(pcm):
        with wave.open(io.BytesIO(chunk)) as wf:
            frames.append(wf.readframes(wf.getnframes()))
    assert b"".join(frames) == pcm
    assert len(frames) >= 3 and all(len(f) <= 60 * 32_000 for f in frames)
    assert chunks_at_pauses(b"") == []


@needs_app
def test_a_timeout_is_an_error_of_its_own():
    assert issubclass(TranscriptionTimedOut, Exception)
    assert not issubclass(TranscriptionTimedOut, TimeoutError)  # not read as an unreachable server


# -- Dashboard ----------------------------------------------------------------------------------------


def test_the_dashboard_lists_retries_and_discards(session_factory):
    from nexusvox.dashboard import _create_app
    from nexusvox.dashboard.api import DashboardAPI

    app = MagicMock()
    app.get_failed_takes.return_value = [{"id": "x"}]
    app.retry_failed_take.return_value = {"ok": True, "text": "hi"}
    app.discard_failed_take.return_value = {"ok": True}
    client = _create_app(DashboardAPI(session_factory, Config(), failed_dictations=app)).test_client()
    assert client.get("/api/failed-takes").get_json() == [{"id": "x"}]
    assert client.post("/api/failed-takes/x/retry").get_json() == {"ok": True, "text": "hi"}
    assert client.delete("/api/failed-takes/x").get_json() == {"ok": True}
    app.retry_failed_take.assert_called_once_with("x")


def test_without_an_app_the_dashboard_has_none(session_factory):
    from nexusvox.dashboard.api import DashboardAPI

    api = DashboardAPI(session_factory, Config())
    assert api.get_failed_takes() == []
    assert api.retry_failed_take("x")["ok"] is False
    assert api.discard_failed_take("x")["ok"] is False


def _js(takes: str, retry: str, tail: str):
    core = _source("dashboard-core.js")
    stubs = """
    page([['tab-home'], ['failed-takes'], ['failed-takes-list', 'ul']]);
    const window = { addEventListener() {} };
    const formatRecordingLength = (ms) => ms / 1000 + " s";
    """
    status = core[core.index("const STATUS_STATES") : core.index("// The same look on a link")]
    js = FAKE_DOM.replace("const fetch =", "var fetch =") + stubs + status
    script = (
        js
        + _source("dashboard-failed-takes.js")
        + f"let takes = {takes}; const calls = [];"
        + "fetch = async (url, opts = {}) => { calls.push((opts.method || 'GET') + ' ' + url);"
        + f" if (url.endsWith('/retry')) {{ const r = {retry}; if (r.ok) takes = [];"
        + " return { json: async () => r }; }"
        + " if (opts.method === 'DELETE') { takes = []; return { json: async () => ({ ok: true }) }; }"
        + " return { json: async () => takes }; };"
        + "const card = document.getElementById('failed-takes'), list = document.getElementById('failed-takes-list');"
        + "const button = (label) => list.querySelectorAll('button').find((b) => b.textContent === label);"
        + "const settle = () => new Promise((r) => setTimeout(r, 20));"
        + f"(async () => {{ card.hidden = true; await loadFailedTakes(); {tail} }})();"
    )
    return run(script)


TAKE = '[{ id: "a", created_at_ms: 1760000000000, duration_ms: 5000, stored: true, retrying: false }]'


@needs_node
def test_the_card_shows_only_while_there_is_something():
    assert _js("[]", "{}", "out([card.hidden, list.children.length]);") == [True, 0]
    assert _js(TAKE, "{}", "out([card.hidden, list.children.length]);") == [False, 1]


@needs_node
def test_transcribe_again_shows_the_text():
    got = _js(
        TAKE,
        '{ ok: true, text: "hello <b>" }',
        "button('Transcribe again').onclick(); await settle();"
        "out([card.hidden, list.textContent.includes('hello <b>'), !!button('Copy'), calls]);",
    )
    assert got == [
        False,
        True,
        True,
        ["GET /api/failed-takes", "POST /api/failed-takes/a/retry", "GET /api/failed-takes"],
    ]


@needs_node
def test_a_failed_try_shows_why_and_can_be_repeated():
    got = _js(
        TAKE,
        '{ ok: false, error: "still down" }',
        "button('Transcribe again').onclick(); await settle();"
        "out([list.textContent.includes('still down'), !!button('Transcribe again')]);",
    )
    assert got == [True, True]


@needs_node
def test_discard_asks_first():
    got = _js(
        TAKE,
        "{}",
        "button('Discard').click(); const before = calls.length; button('Discard').click(); await settle();"
        "out([before, calls[1], card.hidden]);",
    )
    assert got == [1, "DELETE /api/failed-takes/a", True]


def test_home_has_the_card_hidden_and_loads_it():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert 'id="failed-takes" aria-labelledby="failed-takes-title" hidden' in html
    assert "loadFailedTakes();" in _source("dashboard-home.js")
