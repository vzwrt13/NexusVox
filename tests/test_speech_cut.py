"""The shared meeting audio cutter: speech only on the microphone, pieces of at most 20 s for the Parakeet server.

The detector is the real Silero VAD bundled with faster-whisper; "speech" is the synthetic voice of
`synthetic_voice.py`, noise is white noise, breathing-like bursts and clicks. Real spoken English and German need TTS
models and are measured outside the test suite.
"""

from __future__ import annotations

import numpy as np
import pytest
from synthetic_voice import voice

import nexusvox.transcription.file_transcribe as ft
from nexusvox.config import InferenceConfig
from nexusvox.transcription import speech_cut
from nexusvox.transcription.speech_cut import TrackCutter, cut_ranges
from nexusvox.transcription.transcriber import TranscriptionResult, Word, pcm16_to_wav_bytes

SR = 16_000
PARAKEET = InferenceConfig(model="parakeet-tdt-0.6b")


def quiet(seconds: float) -> np.ndarray:
    return np.zeros(int(seconds * SR), dtype=np.int16)


def noise(kind: str, level_db: float, seconds: float = 60.0) -> np.ndarray:
    rng = np.random.default_rng(1)
    n = int(seconds * SR)
    amplitude = 10 ** (level_db / 20) * 32767
    white = rng.standard_normal(n)
    if kind == "room":
        x = white * amplitude
    elif kind == "breath":
        low = np.convolve(white, np.ones(20) / 20, mode="same")
        x = low / low.std() * amplitude * np.clip(np.sin(2 * np.pi * 0.25 * np.arange(n) / SR), 0, None) ** 2
    else:  # clicks
        x = np.zeros(n)
        for at in rng.integers(0, n - 100, 40):
            x[at : at + 80] = rng.standard_normal(80) * amplitude * 6
    return np.clip(x, -32768, 32767).astype(np.int16)


def talk_in_quiet(*spans: tuple[float, float], total: float = 60.0) -> np.ndarray:
    """A silent track with the synthetic voice at each (start, length)."""
    audio = quiet(total)
    for start, length in spans:
        part = voice(length)
        audio[int(start * SR) : int(start * SR) + len(part)] = part
    return audio


def seconds(ranges):
    return [(a / SR, b / SR) for a, b in ranges]


# ---- cut_ranges -------------------------------------------------------------


@pytest.mark.parametrize("level", [-55, -45, -35])
@pytest.mark.parametrize("kind", ["room", "breath", "clicks"])
def test_noise_on_the_microphone_is_not_speech(kind, level):
    assert cut_ranges(noise(kind, level), speech_only=True) == []


def test_digital_silence_and_empty_audio_give_nothing():
    assert cut_ranges(quiet(60), speech_only=True) == []
    assert cut_ranges(quiet(0), speech_only=True) == []
    assert cut_ranges(quiet(0), speech_only=False) == []


def test_a_lone_short_answer_in_a_quiet_minute_is_kept_with_padding():
    [(start, end)] = seconds(cut_ranges(talk_in_quiet((30.0, 0.7)), speech_only=True))

    assert 29.4 <= start <= 30.0
    assert 30.7 <= end <= 31.4


def test_short_gaps_are_joined_and_long_ones_are_not():
    joined = cut_ranges(talk_in_quiet((10.0, 1.2), (11.7, 1.2)), speech_only=True)
    apart = cut_ranges(talk_in_quiet((10.0, 1.2), (14.0, 1.2)), speech_only=True)

    assert len(joined) == 1
    assert len(apart) == 2


def test_long_speech_is_cut_into_pieces_of_at_most_twenty_seconds():
    pieces = seconds(cut_ranges(talk_in_quiet((5.0, 50.0)), speech_only=True))

    assert len(pieces) >= 3
    assert all(end - start <= 20.0 for start, end in pieces)
    assert pieces[0][0] <= 5.0 and pieces[-1][1] >= 55.0


def test_without_speech_only_every_sample_is_kept_in_pieces_of_at_most_twenty_seconds():
    audio = noise("room", -45)
    pieces = cut_ranges(audio, speech_only=False)

    assert pieces[0][0] == 0 and pieces[-1][1] == len(audio)
    assert all(a[1] == b[0] for a, b in zip(pieces, pieces[1:], strict=False))
    assert all(b - a <= 20 * SR for a, b in pieces)


def test_the_detector_runs_with_its_settings(monkeypatch):
    asked = []
    monkeypatch.setattr(
        "faster_whisper.vad.get_speech_timestamps", lambda samples, options: asked.append(options) or []
    )

    assert speech_cut.detect_speech(np.zeros(SR, dtype=np.float32)) == []
    [options] = asked
    assert (options.threshold, options.speech_pad_ms, options.min_silence_duration_ms) == (0.6, 500, 1000)
    assert options.min_speech_duration_ms == 0  # a lone "ja" counts


def test_the_detector_starts_afresh_on_overlapping_blocks_and_joins_what_two_blocks_heard(monkeypatch):
    answers = iter(
        [
            [{"start": 2 * SR, "end": 9 * SR}],  # block 1 (0 to 10 s): runs into the overlap ...
            [{"start": 0, "end": 3 * SR}, {"start": 11 * SR, "end": 12 * SR}],  # block 2 (8 to 18 s): ... and goes on
            [],  # block 3 (16 to 26 s)
        ]
    )
    lengths = []

    def fake(samples, options):
        lengths.append(len(samples))
        return next(answers)

    monkeypatch.setattr("faster_whisper.vad.get_speech_timestamps", fake)

    ranges = speech_cut.detect_speech(np.zeros(26 * SR, dtype=np.float32))

    assert lengths == [10 * SR] * 3  # each block starts 2 s before the end of the one before
    assert ranges == [(2 * SR, 11 * SR), (19 * SR, 20 * SR)]


def test_the_silero_model_the_licence_file_names_is_the_one_that_ships():
    from pathlib import Path

    import faster_whisper

    assert (Path(faster_whisper.__file__).parent / "assets" / "silero_vad_v6.onnx").is_file()


def test_a_failing_detector_costs_no_audio(monkeypatch):
    monkeypatch.setattr(speech_cut, "detect_speech", lambda samples: (_ for _ in ()).throw(RuntimeError("no model")))
    errors = []

    pieces = cut_ranges(quiet(30), speech_only=True, on_error=errors.append)

    assert pieces[0][0] == 0 and pieces[-1][1] == 30 * SR
    assert [str(e) for e in errors] == ["no model"]


# ---- TrackCutter: a track that arrives in 60 s windows ----------------------


def run_cutter(audio: np.ndarray, *, speech_only: bool, window_s: float = 60.0):
    cutter = TrackCutter(speech_only=speech_only)
    step = int(window_s * SR)
    windows = [audio[i : i + step] for i in range(0, len(audio), step)]
    pieces = []
    for i, window in enumerate(windows):
        pieces += cutter.feed(window.tobytes(), final=i == len(windows) - 1)
    return [(start, np.frombuffer(pcm, dtype=np.int16)) for start, pcm in pieces]


@pytest.mark.parametrize("start", [59.6, 58.2, 60.0, 61.0])
def test_speech_at_a_window_boundary_stays_one_piece_at_its_own_time(start):
    audio = talk_in_quiet((start, 1.0), total=150.0)

    [(at, piece)] = run_cutter(audio, speech_only=True)

    assert start - 0.6 <= at <= start
    assert at + len(piece) / SR >= start + 1.0
    first = int(round(at * SR))
    assert np.array_equal(piece, audio[first : first + len(piece)])


def test_speech_over_several_windows_comes_out_in_order_without_overlap():
    audio = talk_in_quiet((3.0, 2.0), (50.0, 30.0), (170.0, 1.0), total=200.0)

    pieces = run_cutter(audio, speech_only=True)

    ends = [at + len(p) / SR for at, p in pieces]
    assert all(end <= at + 1e-6 for end, (at, _) in zip(ends, pieces[1:], strict=False))
    assert all(len(p) <= 20 * SR for _, p in pieces)
    for at, piece in pieces:
        first = int(round(at * SR))
        assert np.array_equal(piece, audio[first : first + len(piece)])
    covered = [(at, at + len(p) / SR) for at, p in pieces]
    for t in (3.5, 55.0, 59.99, 60.01, 75.0, 170.5):
        assert any(a <= t <= b for a, b in covered), t


def test_cutting_at_pauses_keeps_all_audio_and_ignores_window_boundaries():
    audio = noise("room", -30, seconds=150)

    pieces = run_cutter(audio, speech_only=False)

    assert np.array_equal(np.concatenate([p for _, p in pieces]), audio)
    assert [round(at * SR) for at, _ in pieces] == list(np.cumsum([0] + [len(p) for _, p in pieces])[:-1])
    assert all(len(p) <= 20 * SR for _, p in pieces)


# ---- transcribe_file --------------------------------------------------------


class Engine:
    """Answers every request with one word, "um", half a second into what it was given."""

    needs_docker = False
    supports_word_timestamps = True
    supports_diarization = False

    def __init__(self, **attributes):
        self.word_timestamps = False
        self.requests: list[float] = []  # seconds of audio per request
        self._buffer = bytearray()
        self.__dict__.update(attributes)

    async def prepare(self):
        pass

    async def connect(self):
        self._buffer = bytearray()

    async def send_audio_chunk(self, pcm):
        self._buffer.extend(pcm)

    async def finish(self, timeout=120.0):
        self.requests.append(len(self._buffer) / 2 / SR)
        result = TranscriptionResult()
        result.words = [Word("um", 0.5, 0.7)]
        result.finalize(text="um")
        return result

    async def disconnect(self):
        pass


def chunks(audio: np.ndarray) -> list[bytes]:
    return [pcm16_to_wav_bytes(audio[i : i + 60 * SR].tobytes()) for i in range(0, len(audio), 60 * SR)]


async def transcribe(monkeypatch, audio, engine, cut, config=PARAKEET):
    monkeypatch.setattr(ft, "create_transcriber", lambda *a, **kw: engine)
    return await ft.transcribe_file(chunks(audio), config, word_timestamps=True, cut=cut)


async def test_a_noisy_microphone_track_is_never_sent_to_the_model(monkeypatch):
    engine = Engine()

    result = await transcribe(monkeypatch, noise("breath", -35, seconds=150), engine, "speech")

    assert engine.requests == []
    assert (result.text, result.words, result.notes) == ("", [], [])


async def test_word_times_are_shifted_by_each_pieces_start(monkeypatch):
    engine = Engine()
    audio = talk_in_quiet((30.0, 1.0), (100.0, 1.0), total=150.0)

    result = await transcribe(monkeypatch, audio, engine, "speech")

    assert len(engine.requests) == 2 and all(s < 2.5 for s in engine.requests)
    piece_starts = [a / SR for a, _ in cut_ranges(audio, speech_only=True)]
    assert piece_starts == pytest.approx([29.5, 99.5], abs=0.3)
    # The engine times its word 0.5 s into what it was given: the transcript has it that far into the piece.
    # (The job cuts window by window, so the frames of the detector can sit up to 0.1 s off those of one pass.)
    assert [w.start for w in result.words] == pytest.approx([s + 0.5 for s in piece_starts], abs=0.1)
    assert result.text == "um um"


async def test_the_parakeet_server_gets_pieces_of_at_most_twenty_seconds(monkeypatch):
    engine = Engine()

    result = await transcribe(monkeypatch, noise("room", -30, seconds=150), engine, "pauses")

    assert sum(engine.requests) == pytest.approx(150.0)
    assert len(engine.requests) >= 8 and max(engine.requests) <= 20.0
    starts = np.cumsum([0.0] + engine.requests[:-1])
    assert [w.start for w in result.words] == pytest.approx(list(starts + 0.5))


@pytest.mark.parametrize(
    ("config", "attributes"),
    [
        (InferenceConfig(model="whisper-large-v3-turbo"), {}),
        (InferenceConfig(model="custom-server"), {}),
        (PARAKEET, {"cuts_long_audio": True}),  # the in-process CPU Parakeet cuts for itself
    ],
)
async def test_other_engines_keep_their_sixty_second_chunks(monkeypatch, config, attributes):
    engine = Engine(**attributes)

    await transcribe(monkeypatch, noise("room", -30, seconds=90), engine, "pauses", config=config)

    assert engine.requests == [60.0, 30.0]


async def test_uploads_are_not_cut(monkeypatch):
    engine = Engine()

    await transcribe(monkeypatch, noise("room", -30, seconds=90), engine, None)

    assert engine.requests == [60.0, 30.0]


async def test_a_failing_detector_is_a_note_and_the_track_is_still_transcribed(monkeypatch):
    monkeypatch.setattr(speech_cut, "detect_speech", lambda samples: (_ for _ in ()).throw(RuntimeError("no model")))
    engine = Engine()

    result = await transcribe(monkeypatch, quiet(90), engine, "speech")

    assert sum(engine.requests) == pytest.approx(90.0)
    assert result.notes == ["Speech detection failed (no model); the audio was transcribed with its silence."]


def test_only_the_in_process_parakeet_says_it_cuts_long_audio():
    from nexusvox.transcribers.local_parakeet import LocalParakeetTranscriber
    from nexusvox.transcription.transcriber import OpenAIHttpTranscriber

    assert LocalParakeetTranscriber.cuts_long_audio is True
    assert OpenAIHttpTranscriber.cuts_long_audio is False


# ---- Live view --------------------------------------------------------------


def live_sends(name: str, window: np.ndarray) -> list[float]:
    from nexusvox.meetings.live import LiveTranscriber

    sent: list[float] = []
    live = LiveTranscriber(lambda pcm: sent.append(len(pcm) / 2 / SR) or "x")
    live._transcribe_window(name, window.astype(np.float32), SR, 0.0)
    return sent


@pytest.mark.parametrize("kind", ["room", "breath", "clicks"])
def test_live_noise_on_the_microphone_is_not_sent(kind):
    assert live_sends("mic", noise(kind, -35, seconds=6)) == []


def test_live_microphone_sends_speech_only_also_when_it_is_quiet():
    audio = quiet(6)
    audio[2 * SR : 2 * SR + SR] = voice(1.0, rms=60.0)  # under the loudness gate of the system track

    [length] = live_sends("mic", audio)

    assert 1.0 <= length <= 2.2


def broken_detector(monkeypatch):
    calls = []

    def fail(samples):
        calls.append(1)
        raise RuntimeError("no model")

    monkeypatch.setattr(speech_cut, "detect_speech", fail)
    return calls


def test_live_microphone_falls_back_to_the_loudness_gate_when_detection_fails_and_asks_only_once(monkeypatch):
    from nexusvox.meetings.live import LiveTranscriber

    calls = broken_detector(monkeypatch)
    sent = []
    live = LiveTranscriber(lambda pcm: sent.append(len(pcm)) or "x")

    for window in (quiet(6), noise("room", -35, seconds=6), quiet(6)):
        live._transcribe_window("mic", window.astype(np.float32), SR, 0.0)

    assert calls == [1]  # no later window asks the detector again
    assert len(sent) == 1  # only the window that is not silent
    assert live.status()["error"] == "Speech detection failed (no model); the microphone is sent by loudness instead."


def test_live_text_that_came_back_stays_when_a_later_piece_of_the_window_fails():
    from nexusvox.meetings.live import LiveTranscriber

    answers = iter(["yes, let's do that"])

    def transcribe(pcm):
        try:
            return next(answers)
        except StopIteration:
            raise TimeoutError("the server did not answer") from None

    live = LiveTranscriber(transcribe)
    audio = quiet(8)
    said = voice(0.9)
    audio[SR : SR + len(said)] = said
    audio[5 * SR : 5 * SR + len(said)] = said  # two speech ranges in one window

    live._transcribe_window("mic", audio.astype(np.float32), SR, 3.0)

    assert [s["text"] for s in live.segments_since()] == ["yes, let's do that"]
    assert live.status()["error"] == "the server did not answer"


def test_live_load_counts_the_time_speech_detection_takes(monkeypatch):
    from nexusvox.meetings.live import LiveTranscriber

    now = [100.0]

    def slow_detection(pcm, **kwargs):
        now[0] += 0.4
        return []

    monkeypatch.setattr("nexusvox.meetings.live.cut_ranges", slow_detection)
    live = LiveTranscriber(lambda pcm: "x", clock=lambda: now[0])

    live._transcribe_window("mic", quiet(6).astype(np.float32), SR, 0.0)
    now[0] = 104.0

    assert live.status()["load"] == pytest.approx(0.1)  # 0.4 s of the 4 s since the start


async def test_progress_follows_the_audio_being_sent_when_the_track_is_cut(monkeypatch):
    engine = Engine()
    seen = []
    monkeypatch.setattr(ft, "create_transcriber", lambda *a, **kw: engine)
    audio = noise("room", -30, seconds=180)  # three chunks

    await ft.transcribe_file(
        chunks(audio), PARAKEET, word_timestamps=True, cut="pauses", on_progress=lambda *a: seen.append(a)
    )

    stages = [a for a in seen if a[0] == "transcribing"]
    currents = [a[1] for a in stages]
    assert currents == sorted(currents) and currents[0] == 1 and currents[-1] == 3
    assert all(a[2] == 3 for a in stages)
    # What the cutter holds back is not counted as the last chunk: most pieces are sent while an earlier one is the
    # one in progress.
    assert currents.count(3) < len(currents) / 2


def test_live_system_track_sends_the_whole_window():
    assert live_sends("system", noise("room", -35, seconds=6)) == [6.0]
    assert live_sends("system", quiet(6)) == []
