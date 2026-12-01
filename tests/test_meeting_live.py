"""Live transcript of a running meeting: windows, silence, backlog, recorder tap, session and dashboard."""

from __future__ import annotations

import queue
import threading
import time
import wave
from datetime import UTC, datetime

import numpy as np
import pytest
from synthetic_voice import voice

from nexusvox.config import MeetingConfig
from nexusvox.meetings.live import LiveTranscriber, _block_rms
from nexusvox.meetings.recorder import AudioFormat, MeetingRecorder
from nexusvox.meetings.session import MeetingSession

RATE = 16_000


def _tone(seconds: float, amplitude: int = 3000, rate: int = RATE, channels: int = 1) -> bytes:
    t = np.arange(int(seconds * rate)) / rate
    mono = (np.sin(2 * np.pi * 220 * t) * amplitude).astype("<i2")
    return np.repeat(mono, channels).tobytes()


def _mic(seconds: float) -> bytes:
    """Talking on the microphone: only detected speech is sent from it, and a tone is none."""
    return voice(seconds).tobytes()


def _wait(predicate, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _live(transcribe, window_s=1.0):
    live = LiveTranscriber(transcribe, window_s=window_s)
    live.start()
    return live


def test_each_track_is_sent_in_windows_and_labelled_with_speaker_numbers():
    sent: list[float] = []

    def transcribe(pcm: bytes) -> str:
        sent.append(len(pcm) / 2 / 16_000)  # raw 16 kHz mono PCM16, no WAV header
        return f"window {len(sent)}"

    live = _live(transcribe)
    fmt = AudioFormat(RATE, 1)
    live.feed("mic", fmt, _mic(1.2))
    live.feed("system", AudioFormat(48_000, 2), _tone(1.2, rate=48_000, channels=2))
    assert _wait(lambda: len(live.segments_since()) == 2)
    live.stop()
    by_speaker = {s["speaker"]: s for s in live.segments_since()}
    assert by_speaker["mic"]["label"] == "Speaker 1" and by_speaker["system"]["label"] == "Others"
    assert all(0.66 < s <= 1.0 + 1e-6 for s in sent)  # cut at or before the window length, at a quiet block
    assert [s["n"] for s in live.segments_since()] == [0, 1]
    assert live.segments_since(1)[0]["n"] == 1


def test_a_silent_window_is_not_sent():
    calls: list[bytes] = []
    live = _live(lambda wav: calls.append(wav) or "x")
    live.feed("mic", AudioFormat(RATE, 1), bytes(RATE * 2 * 3))  # 3 s of digital silence: three windows
    assert _wait(lambda: live._queue.empty() and live._pending["mic"].frames < RATE)
    live.feed("mic", AudioFormat(RATE, 1), _mic(1.2))
    assert _wait(lambda: live.segments_since())
    live.stop()
    assert len(calls) == 1 and live.status()["windows"] == 1  # only the window with speech reached the model


def test_the_cut_lands_in_a_pause_not_inside_a_word():
    live = LiveTranscriber(lambda wav: "x", window_s=1.0)
    pcm = np.frombuffer(_tone(1.5, 4000), dtype="<i2").copy()
    pcm[int(0.8 * RATE) : int(0.85 * RATE)] = 0  # a 50 ms pause inside the window's last third
    from nexusvox.meetings.live import _Pending

    pending = _Pending(RATE)
    pending.add(pcm, 1.5)
    cut = live._cut(pending)
    assert 0.8 * RATE <= cut <= 0.85 * RATE + RATE * 0.05


def test_a_failing_window_is_lost_and_the_next_one_works():
    calls = []

    def transcribe(wav: bytes) -> str:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("server down")
        return "back again"

    live = _live(transcribe)
    live.feed("mic", AudioFormat(RATE, 1), _mic(2.5))
    assert _wait(lambda: live.segments_since())
    live.stop()
    assert live.segments_since()[0]["text"] == "back again"
    assert live.status()["windows"] >= 2


def test_a_track_that_falls_behind_drops_its_oldest_audio():
    release = threading.Event()
    live = _live(lambda wav: release.wait(5) and "late")
    live.feed("mic", AudioFormat(RATE, 1), _mic(1.2))
    assert _wait(lambda: live.status()["windows"] == 0 and not live._queue.qsize())
    for _ in range(40):  # 40 s while the first window is stuck in the model
        live.feed("mic", AudioFormat(RATE, 1), _mic(1.0))
    release.set()
    assert _wait(lambda: live.status()["skipped_s"] > 0)
    live.stop()


def test_feeding_never_blocks_and_stop_ends_the_worker():
    live = _live(lambda wav: "x")
    live.stop()
    live.feed("mic", AudioFormat(RATE, 1), _mic(1.0))  # ignored after stop
    assert not live.active


def test_block_rms_of_short_audio_is_empty():
    assert len(_block_rms(np.zeros(10, dtype="<i2"), 800)) == 0


# -- recorder tap, session ------------------------------------------------------------------------


class _Source:
    def __init__(self, fmt):
        self.fmt, self.sink = fmt, None

    def describe(self):
        return self.fmt

    def start(self, sink):
        self.sink = sink

    def stop(self):
        pass


def test_the_recorder_hands_every_block_to_the_tap_and_still_records(tmp_path):
    mic, system = _Source(AudioFormat(16_000, 1)), _Source(AudioFormat(48_000, 2))
    rec = MeetingRecorder(tmp_path, mic, system, now=lambda: datetime(2026, 10, 28, 9, 0, tzinfo=UTC))
    seen = []
    rec.set_tap(lambda name, fmt, data: seen.append((name, fmt.sample_rate, len(data))))
    folder = rec.start()
    mic.sink(b"\x01\x00" * 160)
    system.sink(b"\x01\x00" * 960)
    rec.flush()
    rec.stop()
    assert ("mic", 16_000, 320) in seen and ("system", 48_000, 1920) in seen
    assert (folder / "mic.wav").is_file()


def test_a_raising_tap_never_costs_a_recorded_block(tmp_path):
    mic, system = _Source(AudioFormat(16_000, 1)), _Source(AudioFormat(16_000, 1))
    clock = iter(x * 0.01 for x in range(1000))
    rec = MeetingRecorder(
        tmp_path, mic, system, clock=lambda: next(clock), now=lambda: datetime(2026, 10, 28, 9, 0, tzinfo=UTC)
    )

    def boom(name, fmt, data):
        raise RuntimeError("tap")

    rec.set_tap(boom)
    folder = rec.start()
    mic.sink(b"\x01\x00" * 160)
    rec.flush()
    rec.stop()
    with wave.open(str(folder / "mic.wav")) as w:
        assert w.getnframes() >= 160


class _Recorder:
    def __init__(self):
        self.tap = None
        self.folder = None

    def set_tap(self, tap):
        self.tap = tap

    def start(self):
        from pathlib import Path

        self.folder = Path("meeting-x")
        return self.folder

    def stop(self):
        return self.folder


def _session(live_transcript: bool, recorder: _Recorder):
    live = LiveTranscriber(lambda wav: "hello", window_s=1.0)
    config = MeetingConfig(live_transcript=live_transcript)
    session = MeetingSession(
        config, lambda: None, recorder_factory=lambda base, cfg: recorder, live_factory=lambda: live
    )
    return session, live


def test_session_feeds_the_live_view_and_ends_it_at_stop():
    rec = _Recorder()
    session, live = _session(True, rec)
    session.start()
    rec.tap("mic", AudioFormat(RATE, 1), _mic(1.3))
    assert _wait(lambda: session.live()["segments"])
    out = session.live()
    assert out["recording"] and out["segments"][0]["label"] == "Speaker 1" and out["status"]["active"]
    session.stop()
    after = session.live()
    assert not after["recording"] and after["segments"] and not live.active  # kept until the next meeting


def test_session_with_live_transcript_off_runs_nothing():
    rec = _Recorder()
    session, live = _session(False, rec)
    session.start()
    assert rec.tap is None and not live.active
    assert session.live() == {"enabled": False, "recording": True, "segments": [], "status": None}
    session.stop()


@pytest.mark.parametrize("enabled", [True, False])
def test_config_round_trips_live_transcript(tmp_path, enabled):
    from nexusvox.config import Config, load_config, save_config

    cfg = Config()
    cfg.meeting.live_transcript = enabled
    save_config(cfg, tmp_path / "c.toml")
    assert load_config(tmp_path / "c.toml").meeting.live_transcript is enabled


def test_labels_follow_the_own_voice_setting_and_never_say_me_or_others():
    live = LiveTranscriber(lambda wav: "hi", window_s=1.0, labels=lambda: {"mic": "Vincent", "system": "Others"})
    live.start()
    live.feed("mic", AudioFormat(RATE, 1), _mic(1.2))
    live.feed("system", AudioFormat(RATE, 1), _tone(1.2))
    assert _wait(lambda: len(live.segments_since()) == 2)
    live.stop()
    assert {s["label"] for s in live.segments_since()} == {"Vincent", "Others"}


# -- review fixes ---------------------------------------------------------------------------------


def test_blocks_fed_before_start_are_timed_from_the_meeting_start():
    now = [5000.0]
    live = LiveTranscriber(lambda wav: "hi", clock=lambda: now[0], window_s=1.0)  # created = meeting clock zero
    now[0] += 0.5
    live.feed("mic", AudioFormat(RATE, 1), _mic(1.2))  # the recorder feeds before the worker starts
    live.start()
    assert _wait(lambda: live.segments_since())
    live.stop()
    assert live.segments_since()[0]["at_s"] <= 1  # not ~5000


def test_audio_fed_during_a_slow_window_is_kept_and_the_backlog_limit_applies(monkeypatch):
    monkeypatch.setattr("nexusvox.meetings.live.MAX_BACKLOG_S", 10.0)
    release = threading.Event()
    texts = iter(["first", "second", "third", "fourth"])
    live = _live(lambda wav: release.wait(5) and next(texts))
    live.feed("mic", AudioFormat(RATE, 1), _mic(1.2))
    assert _wait(lambda: live._queue.empty())
    for _ in range(300):  # 30 s of 100 ms blocks, far more than the old 2000-block queue could hold for two tracks
        live.feed("mic", AudioFormat(RATE, 1), _mic(0.1))
        live.feed("system", AudioFormat(RATE, 1), _tone(0.1))
    release.set()
    assert _wait(lambda: live.status()["skipped_s"] > 0)
    live.stop()
    assert live.status()["skipped_s"] > 15  # whole audio was seen by the trim, not dropped block by block at random


def test_the_track_waiting_longest_goes_first():
    order = []
    live = LiveTranscriber(lambda wav: order.append(1) or "x", window_s=1.0)
    live.feed("system", AudioFormat(RATE, 1), _tone(1.2))
    live._drain()
    live.feed("mic", AudioFormat(RATE, 1), _mic(1.2))
    live._drain()
    assert live._ready()[0] == "system"


def test_a_dictation_take_holds_back_new_windows():
    taking = [True]
    live = LiveTranscriber(lambda wav: "x", window_s=1.0)
    live.pause_while(lambda: taking[0])
    live.start()
    live.feed("mic", AudioFormat(RATE, 1), _mic(1.2))
    time.sleep(0.6)
    assert live.segments_since() == []
    taking[0] = False
    assert _wait(lambda: live.segments_since())
    live.stop()


class _Transcriber:
    def __init__(self, done=True, text="hi"):
        self.done, self.text, self.connects, self.disconnects, self.made = done, text, 0, 0, 0
        self.loops = set()

    async def connect(self):
        import asyncio

        self.loops.add(id(asyncio.get_running_loop()))
        self.connects += 1

    async def send_audio_chunk(self, pcm):
        pass

    async def finish(self, timeout=30.0):
        from nexusvox.transcription.transcriber import TranscriptionResult

        result = TranscriptionResult()
        result.finalize(text=self.text)
        result.done = self.done
        return result

    async def disconnect(self):
        self.disconnects += 1


def test_window_transcriber_reuses_one_transcriber_and_loop_and_closes_them():
    from nexusvox.meetings.live import WindowTranscriber

    made = []
    t = _Transcriber()
    wt = WindowTranscriber(lambda: made.append(1) or t)
    wav = bytes(3200)
    assert wt(wav) == "hi" and wt(wav) == "hi"
    assert len(made) == 1 and t.connects == 2 and len(t.loops) == 1
    wt.close()
    assert t.disconnects == 1


def test_a_failed_transcriber_start_is_retried_on_the_next_window():
    from nexusvox.meetings.live import WindowTranscriber

    attempts = []

    def make():
        attempts.append(1)
        if len(attempts) == 1:
            raise ConnectionError("server not ready")
        return _Transcriber()

    now = [0.0]
    wt = WindowTranscriber(make, clock=lambda: now[0])
    with pytest.raises(ConnectionError):
        wt(bytes(3200))
    now[0] += 60.0  # after the wait
    assert wt(bytes(3200)) == "hi"  # no assert on a missing transcriber: the next window starts it again
    wt.close()
    assert len(attempts) == 2


def test_live_times_follow_the_recorders_clock_zero_not_the_creation_time():
    now = [100.0]
    live = LiveTranscriber(lambda pcm: "hi", clock=lambda: now[0], window_s=1.0)
    now[0] = 102.7  # the first 1.2 s block arrives; the recorder took its zero at 101.5 (after resolving devices)
    live.feed("mic", AudioFormat(RATE, 1), _mic(1.2))
    live.start(t0=101.5)
    assert _wait(lambda: live.segments_since())
    live.stop()
    assert live.segments_since()[0]["at_s"] == 0  # from the creation time (100.0) it would be 1 s late


def test_a_worker_that_dies_stops_the_queue_from_growing():
    live = LiveTranscriber(lambda pcm: "x", window_s=1.0)
    live._ready = lambda: (_ for _ in ()).throw(RuntimeError("boom"))  # an error outside the per-window try
    live.start()
    assert _wait(lambda: not live.active)
    assert "boom" in live.status()["error"]
    live.feed("mic", AudioFormat(RATE, 1), _mic(0.5))
    assert live._queue.empty()  # `feed` stopped queueing: memory stays flat for the rest of the meeting


def test_a_window_the_server_did_not_finish_is_an_error_not_a_silent_success():
    from nexusvox.meetings.live import WindowTranscriber

    wt = WindowTranscriber(lambda: _Transcriber(done=False, text=""))
    with pytest.raises(TimeoutError):
        wt(bytes(3200))
    wt.close()

    live = _live(wt_raising := (lambda wav: (_ for _ in ()).throw(TimeoutError("slow"))))
    live.feed("mic", AudioFormat(RATE, 1), _mic(1.2))
    assert _wait(lambda: live.status()["error"])
    live.stop()
    assert "slow" in live.status()["error"] and wt_raising


def test_the_worker_closes_its_transcriber_when_it_ends():
    closed = []

    class Fn:
        def __call__(self, wav):
            return "x"

        def close(self):
            closed.append(1)

    live = _live(Fn())
    live.stop()
    assert closed == [1]


def test_stopping_the_session_does_not_hold_the_session_lock():
    rec = _Recorder()
    session, live = _session(True, rec)
    session.start()
    entered, release = threading.Event(), threading.Event()

    def slow_stop(timeout=5.0):
        entered.set()
        release.wait(5)

    live.stop = slow_stop
    stopper = threading.Thread(target=session.stop)
    stopper.start()
    assert entered.wait(5)
    assert session.status()["recording"] is False  # would block while the lock is held
    assert session.begin_dictation(0.0) is None
    release.set()
    stopper.join(5)


def test_live_transcript_is_off_by_default(tmp_path):
    from nexusvox.config import Config, load_config

    assert MeetingConfig().live_transcript is False and Config().meeting.live_transcript is False
    path = tmp_path / "c.toml"
    path.write_text('[meeting]\nkey = "M"\n', encoding="utf-8")  # a file from before the setting existed
    assert load_config(path).meeting.live_transcript is False


def test_the_shipped_config_template_leaves_it_off():
    import tomllib
    from pathlib import Path

    import nexusvox

    template = Path(nexusvox.__file__).parent / "config.example.toml"
    assert tomllib.loads(template.read_text(encoding="utf-8"))["meeting"]["live_transcript"] is False


def test_the_dashboard_labels_the_live_system_track_others_but_the_stored_one_stays_numbered(tmp_path):
    from nexusvox.config import Config
    from nexusvox.dashboard.api import DashboardAPI
    from nexusvox.meetings.transcribe import SPEAKER_FIRST_SYSTEM

    config = Config()
    config.meeting.own_voice_label = "Vincent"
    api = DashboardAPI(None, config)
    assert api._live_labels() == {"mic": "Vincent", "system": "Others"}
    assert SPEAKER_FIRST_SYSTEM == 2  # the stored transcript still numbers the system track from Speaker 2


def test_a_silence_gap_in_a_track_keeps_later_times_on_the_recordings_timeline():
    from nexusvox.meetings.live import _Pending

    pending = _Pending(RATE)
    pending.add(np.ones(RATE * 2, dtype=np.float32), end_s=2.0)  # 0..2 s
    pending.add(np.ones(RATE, dtype=np.float32), end_s=23.0)  # loopback sent nothing from 2 s to 22 s
    assert pending.frames == 23 * RATE  # the gap is zeros, as `TrackWriter` writes it
    assert pending.take(22 * RATE).shape[0] == 22 * RATE
    assert pending.at_s == pytest.approx(22.0)  # the last block starts at 22 s, as in system.wav


def test_a_gap_longer_than_the_backlog_limit_drops_the_stale_pending_audio():
    from nexusvox.meetings.live import MAX_BACKLOG_S, _Pending

    pending = _Pending(RATE)
    pending.add(np.ones(RATE, dtype=np.float32), end_s=1.0)
    dropped = pending.add(np.ones(RATE, dtype=np.float32), end_s=MAX_BACKLOG_S + 10)
    assert dropped == pytest.approx(1.0) and pending.frames == RATE
    assert pending.at_s == pytest.approx(MAX_BACKLOG_S + 9)


def test_a_server_that_stays_down_is_not_retried_on_every_window():
    from nexusvox.meetings.live import MAKE_RETRY_S, WindowTranscriber

    now = [0.0]
    attempts = []

    def make():
        attempts.append(1)
        raise ConnectionError("down")

    wt = WindowTranscriber(make, clock=lambda: now[0])
    for _ in range(3):  # three windows within the wait: one attempt, the same error each time
        with pytest.raises(ConnectionError):
            wt(bytes(3200))
    assert len(attempts) == 1
    now[0] += MAKE_RETRY_S + 0.1
    with pytest.raises(ConnectionError):
        wt(bytes(3200))
    assert len(attempts) == 2


def test_a_block_fed_just_as_the_worker_dies_does_not_stay_queued():
    live = LiveTranscriber(lambda pcm: "x", window_s=1.0)

    class Racy(threading.Event):
        calls = 0

        def is_set(self):  # the worker ends right after `feed` looked
            Racy.calls += 1
            return super().is_set()

    live._stop = Racy()

    class Queue(queue.SimpleQueue):
        def put(self, item, *args, **kwargs):
            super().put(item, *args, **kwargs)
            live._stop.set()  # the worker ended right after the block was queued

    live._queue = Queue()
    live.feed("mic", AudioFormat(RATE, 1), _mic(0.5))
    assert live._queue.empty()


def test_the_session_knows_the_folder_it_is_recording(tmp_path):
    rec = _Recorder()
    session, _ = _session(False, rec)
    assert not session.is_recording("meeting-x")
    session.start()
    assert session.is_recording("meeting-x") and not session.is_recording("meeting-y")
    session.stop()
    assert not session.is_recording("meeting-x")
