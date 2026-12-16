"""Words an engine returned without a time: they get one, none is lost, and speakers and interleaving survive them."""

from __future__ import annotations

import itertools
import json
import logging
import math
import random
import time
import wave
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from nexusvox.config import Config, InferenceConfig
from nexusvox.dashboard.api import DashboardAPI
from nexusvox.extensions import ExtensionRegistry
from nexusvox.transcription import file_transcribe as ft
from nexusvox.transcription.transcriber import SpeakerTurn, TranscriptionResult, Word
from nexusvox.transcription.word_timing import describe_kinds, is_complete, spread, time_words, token_kind

RATE = 16_000
UNKNOWN = "⁇"


def timed(*words: str, start: float = 1.0, step: float = 0.5) -> list[Word]:
    return [Word(w, start + i * step, start + i * step + 0.4) for i, w in enumerate(words)]


def check(text: str, words: list[Word], duration: float = 20.0) -> None:
    """What must hold for any repaired piece: the text's words, in order, at valid times that never run backwards."""
    assert [w.word for w in words] == text.split()
    assert all(math.isfinite(w.start) and math.isfinite(w.end) for w in words)
    assert all(0 <= w.start <= w.end <= duration + 1 for w in words)
    assert all(a.start <= b.start for a, b in itertools.pairwise(words))


# ---- One piece ---------------------------------------------------------------


@pytest.mark.parametrize("text", ["wir haben 25 Punkte offen", "we have 25 points open"])
def test_a_missing_word_gets_the_time_between_its_neighbours(text):
    tokens = text.split()
    words = [w for w in timed(*tokens) if w.word != "25"]

    repaired, estimated = time_words(text, words, (0.5, 10.0), 20.0)

    check(text, repaired)
    assert estimated == ["25"]
    assert words[1].end <= repaired[2].start <= repaired[2].end <= words[2].start
    assert [w for w in repaired if w.word != "25"] == words  # the engine's own times are kept


def test_an_unknown_character_glued_to_the_next_word_is_taken_apart():
    # What the Parakeet container returns for a character the model has no token for (NeMo 2.7).
    text = f"Firma R {UNKNOWN} D ist da"
    words = [*timed("Firma", "R"), Word(f" {UNKNOWN} D", 2.0, 2.4), *timed("ist", "da", start=2.5)]

    repaired, estimated = time_words(text, words, (0.5, 4.0), 20.0)

    check(text, repaired)
    assert estimated == [UNKNOWN, "D"]
    assert (repaired[2].start, repaired[3].end) == (2.0, 2.4)


def test_words_split_differently_are_joined_without_an_estimate():
    words = [*timed("100"), Word("%", 1.4, 1.5), *timed("mehr", start=1.6)]
    repaired, estimated = time_words("100% mehr bitte", words, (0.5, 4.0), 20.0)
    check("100% mehr bitte", repaired)
    assert estimated == ["bitte"]
    assert (repaired[0].start, repaired[0].end) == (1.0, 1.5)


@pytest.mark.parametrize(("text", "near"), [("gut. ja klar", "klar"), ("good yes sure", "good")])
def test_a_word_in_a_long_pause_goes_to_its_own_sentence(text, near):
    first, _, last = text.split()
    repaired, _ = time_words(text, [Word(first, 1.0, 1.4), Word(last, 9.0, 9.4)], (0.5, 10.0), 20.0)
    check(text, repaired)
    assert (repaired[1].start > 8.0) == (near == last)
    assert (repaired[1].end < 3.0) == (near == first)


def test_a_word_is_never_given_the_time_of_another_one():
    """As many words as entries between two matches, but split differently: no pairing by position."""
    text = f"{UNKNOWN} D 100% mehr x"
    words = [Word(f"{UNKNOWN} D", 1.0, 1.4), Word("100", 9.0, 9.4), Word("%", 9.4, 9.5), Word("mehr", 9.6, 9.9)]
    repaired, estimated = time_words(text, words, (0.5, 11.0), 20.0)
    check(text, repaired)
    assert (repaired[1].start, repaired[1].end) == pytest.approx((1.2, 1.4))
    assert (repaired[2].start, repaired[2].end) == pytest.approx((9.0, 9.5))
    assert estimated == [UNKNOWN, "D", "x"]


def test_a_missing_word_leaves_the_times_around_it_alone():
    text = f"{UNKNOWN} D 25 100%"
    words = [Word(f"{UNKNOWN} D", 1.0, 1.4), Word("100", 9.0, 9.4), Word("%", 9.4, 9.5)]
    repaired, estimated = time_words(text, words, (0.5, 11.0), 20.0)
    check(text, repaired)
    assert repaired[1].end == pytest.approx(1.4)
    assert 1.4 <= repaired[2].start <= repaired[2].end <= 9.0
    assert (repaired[3].start, repaired[3].end) == pytest.approx((9.0, 9.5))
    assert estimated == [UNKNOWN, "D", "25"]


@pytest.mark.parametrize(
    ("text", "heard", "expected"),
    [("ja zwanzig Punkte", "20", ["zwanzig"]), ("yes twenty points", "20", ["twenty"]), ("ja gut, so", "Gut", [])],
)
def test_a_word_spelled_differently_takes_the_time_of_its_entry(text, heard, expected):
    first, second, third = text.split()
    words = [Word(first, 1.0, 1.4), Word(heard, 5.0, 5.4), Word(third, 9.0, 9.4)]
    repaired, estimated = time_words(text, words, (0.5, 10.0), 20.0)
    check(text, repaired)
    assert (repaired[1].start, repaired[1].end) == (5.0, 5.4)
    assert estimated == expected  # only the case and a comma differ: the entry is this word


def test_an_untimed_first_and_last_word_stay_next_to_their_neighbour():
    words = timed("sind", "wir", start=8.0)
    repaired, estimated = time_words("da sind wir ja", words, (2.0, 15.0), 20.0)
    check("da sind wir ja", repaired)
    assert estimated == ["da", "ja"]
    assert 7.0 < repaired[0].start and repaired[0].end == 8.0
    assert repaired[-1].start == words[-1].end and repaired[-1].end < 10.0


@pytest.mark.parametrize("bad", [(math.nan, 1.0), (-3.0, 1.0), (2.0, 1.0), (900.0, 901.0), (1.0, math.inf)])
def test_a_time_that_is_none_is_estimated_like_a_missing_one(bad):
    words = [*timed("eins", "zwei"), Word("drei", *bad), *timed("vier", start=3.0)]
    assert not is_complete("eins zwei drei vier", words, 20.0)
    repaired, estimated = time_words("eins zwei drei vier", words, (0.0, 5.0), 20.0)
    check("eins zwei drei vier", repaired)
    assert estimated == ["drei"]


def test_complete_words_are_left_as_they_are():
    assert is_complete("Das kostet 100%", timed("Das", "kostet", "100", "%"), 20.0)
    # As many entries as words, but one word of the text is in none of them.
    assert not is_complete("100% mehr bitte", timed("100", "%", "mehr"), 20.0)


def test_any_damage_keeps_every_word_once_and_in_order():
    rng = random.Random(493)
    for _ in range(500):
        tokens = [rng.choice(["ja", "yes", "25", "%", "-", UNKNOWN, "Punkt.", "ok"]) for _ in range(rng.randint(1, 14))]
        words = timed(*tokens)
        while len(words) > 1 and rng.random() < 0.8:
            at = rng.randrange(len(words) - 1)
            if rng.random() < 0.5:
                glued = Word(f"{words[at].word} {words[at + 1].word}", words[at].start, words[at + 1].end)
                words[at : at + 2] = [glued]
            else:
                del words[at + rng.randint(0, 1)]
        text = " ".join(tokens)
        repaired, estimated = time_words(text, words, (0.0, 12.0), 20.0)
        check(text, repaired)
        assert len(tokens) - len(estimated) <= sum(len(w.word.split()) == 1 for w in words)


def test_a_long_piece_is_aligned_quickly():
    tokens = [f"wort{n % 17}" for n in range(300)]  # more than anyone says in a minute
    words = [w for n, w in enumerate(timed(*tokens, step=0.2)) if n % 10]
    started = time.perf_counter()
    repaired, estimated = time_words(" ".join(tokens), words, (0.0, 60.0), 61.0)
    assert time.perf_counter() - started < 5
    check(" ".join(tokens), repaired, 61.0)
    assert len(estimated) == 30


def test_a_spread_word_does_not_fill_a_long_pause():
    (word,) = spread(["ja"], 2.0, 18.0)
    assert word.start == 2.0 and word.end < 4.0


def test_kinds_name_no_word():
    assert [token_kind(t) for t in ["25%", "-", UNKNOWN, "ja,"]] == [
        "number",
        "punctuation",
        "unknown character",
        "other",
    ]
    assert describe_kinds(["25", "3.", "ja"]) == "number 2, other 1"


# ---- A whole meeting ---------------------------------------------------------

MEETING_S = 600
ROUND_S = 20


def _script() -> tuple[list[Word], list[Word], list[SpeakerTurn]]:
    """Every 20 s: the microphone, then two people on the system audio, four words each."""
    mic, system, turns = [], [], []
    for k, at in enumerate(range(0, MEETING_S, ROUND_S)):
        mic += timed(f"mic{k}", "hat", "25", "Punkte.", start=at + 1.0)
        system += timed(f"anna{k}", "sagt", "drei", "Dinge.", start=at + 7.0)
        system += timed(f"ben{k}", "meint", "%", "nein.", start=at + 14.0)
        turns += [SpeakerTurn(3, at + 6.5, at + 10.0), SpeakerTurn(0, at + 13.5, at + 17.0)]
    return mic, system, turns


def _expected() -> str:
    return "\n\n".join(
        f"Speaker 1: mic{k} hat 25 Punkte.\n\nSpeaker 2: anna{k} sagt drei Dinge.\n\nSpeaker 3: ben{k} meint % nein."
        for k in range(MEETING_S // ROUND_S)
    )


class _Server:
    """Stands in for the Parakeet client: it knows a piece's track and place from the samples (see `_track`)."""

    device = "local"
    supports_word_timestamps = True
    supports_diarization = True
    word_timestamps = False

    def __init__(self, damage):
        self.damage = damage  # (track, piece number, start, words) -> the words the server returns
        self.mic, self.system, self.turns = _script()
        self.pieces = {"mic": 0, "system": 0}
        self.diarized = 0
        self.pcm = b""

    async def prepare(self): ...
    async def disconnect(self): ...

    async def connect(self):
        self.pcm = b""

    async def send_audio_chunk(self, pcm):
        self.pcm += pcm

    async def finish(self, timeout=None):
        samples = np.frombuffer(self.pcm, dtype="<i2")
        track = "mic" if samples[0] > 0 else "system"
        second = abs(int(samples[0])) - 1000
        start = second + 1 - np.count_nonzero(samples == samples[0]) / RATE  # the first second may be cut
        end = start + len(samples) / RATE
        own = [w for w in getattr(self, track) if start <= w.start < end]
        self.pieces[track] += 1
        result = TranscriptionResult()
        result.finalize(text=" ".join(w.word for w in own))
        words = [replace(w, start=w.start - start, end=w.end - start) for w in own]
        result.words = self.damage(track, self.pieces[track], words)
        return result

    async def diarize(self, wav, timeout):
        self.diarized += 1
        return self.turns


def _track(path: Path, sign: int) -> None:
    samples = sign * (1000 + np.arange(MEETING_S * RATE) // RATE)
    with wave.open(str(path), "wb") as wf:
        wf.setparams((1, 2, RATE, 0, "NONE", ""))
        wf.writeframes(samples.astype("<i2").tobytes())


@pytest.fixture
def transcribe(db, session_factory, tmp_path, monkeypatch):
    """Runs a 10 minute two-track meeting through the real job; returns (result, stored row, server, API)."""
    folder = tmp_path / "meeting-1"
    folder.mkdir()
    _track(folder / "mic.wav", 1)
    _track(folder / "system.wav", -1)
    tracks = {name: {"file": f"{name}.wav"} for name in ("mic", "system")}
    (folder / "meeting.json").write_text(
        json.dumps({"started_at": "2026-12-01T10:00:00", "ended_at": "2026-12-01T10:10:00", "tracks": tracks})
    )
    monkeypatch.setattr("nexusvox.transcription.speech_cut.detect_speech", lambda samples: [(0, len(samples))])
    monkeypatch.setattr("nexusvox.dashboard.api_meeting_transcript.track_offset", lambda *a: (0.0, "none"))
    monkeypatch.setattr("nexusvox.transcription.speaker_fallback.runs_with_speaker_detection", lambda config: True)
    config = Config()
    config.database.path = str(db._engine.url.database)
    config.inference = InferenceConfig(model="parakeet-tdt-0.6b")
    config.meeting.store_audio = False
    api = DashboardAPI(session_factory, config, db=db, extensions=ExtensionRegistry())

    def run(damage):
        server = _Server(damage)
        monkeypatch.setattr(ft, "create_transcriber", lambda *a, **kw: server)
        result = api.transcribe_meeting(folder)
        assert result["ok"], result
        return result, db.get_file_transcription(result["id"]), server, api

    return run


def _intact(track, number, words):
    return words


def _without(*lost: str, on=("mic", "system")):
    return lambda track, number, words: [w for w in words if track not in on or w.word not in lost]


def _glue(track, number, words):
    """The second word of every piece comes back in one entry with the first."""
    if len(words) < 2:
        return words
    return [Word(f"{words[0].word} {words[1].word}", words[0].start, words[1].end), *words[2:]]


def _edges(track, number, words):
    """No time for the first and last word of a piece (one that then has none left is another test's matter)."""
    return words[1:-1] if len(words) > 2 else words


@pytest.mark.parametrize(
    "damage",
    [
        _intact,
        _without("25", on=("mic",)),
        _without("%", on=("system",)),
        _without("25", "%", "drei"),
        _without("mic3", "anna7", "nein."),
        _glue,
        _edges,
    ],
    ids=["intact", "mic", "system", "both", "turn edges", "glued", "first and last"],
)
def test_single_untimed_words_cost_a_long_meeting_nothing(transcribe, damage):
    result, row, server, _ = transcribe(damage)

    assert server.pieces["mic"] >= 30 and server.pieces["system"] >= 30  # cut as the app cuts it
    assert server.diarized == 1
    assert result["text"] == _expected()
    assert row.speaker_note is None
    stored = json.loads(row.words)
    assert len(stored) == 12 * MEETING_S // ROUND_S
    assert {w["speaker"] for w in stored} == {1, 2, 3}
    assert all(0 <= w["start"] <= w["end"] <= MEETING_S for w in stored)


def _piece_without_timing(track):
    said = {"mic": "mic5", "system": "anna5"}[track]
    return lambda t, number, words: [] if any(w.word == said for w in words) else words


@pytest.mark.parametrize("track", ["mic", "system"])
def test_a_piece_without_any_timing_affects_only_itself(transcribe, track, caplog):
    with caplog.at_level(logging.WARNING, logger=ft.logger.name):
        result, row, server, _ = transcribe(_piece_without_timing(track))

    assert server.diarized == 1
    assert row.speaker_note is None
    assert sorted(w["word"] for w in json.loads(row.words)) == sorted(w.word for w in [*server.mic, *server.system])
    expected = _expected().split("\n\n")
    kept = [p for p in expected if p in result["text"].split("\n\n")]
    assert len(kept) >= len(expected) - 6  # the rounds the piece touches
    assert any("came back without word timing" in r.getMessage() for r in caplog.records)
    # The speakers and the order of that piece are a guess, and the recording says so for good.
    assert f"1 of {server.pieces[track]} piece(s)" in row.timing_note
    assert row.timing_note.startswith("Microphone:" if track == "mic" else "System audio:")


def test_a_microphone_whose_only_piece_has_no_timing_keeps_the_meeting_interleaved(transcribe, monkeypatch):
    script = _script()
    monkeypatch.setitem(globals(), "_script", lambda: ([Word("ja", 301.0, 301.3)], *script[1:]))
    result, row, server, _ = transcribe(lambda track, number, words: [] if track == "mic" else words)

    assert row.speaker_note is None
    assert "Speaker 2: anna0 sagt" in result["text"] and "Speaker 3: ben29" in result["text"]
    (own,) = [w for w in json.loads(row.words) if w["speaker"] == 1]
    assert own["word"] == "ja" and 280 <= own["start"] <= 302  # inside its piece of at most 20 s
    assert "1 of 1 piece(s)" not in row.timing_note and "by a guess" in row.timing_note


def test_a_long_track_without_timing_is_not_interleaved_by_guesses(transcribe):
    result, row, server, _ = transcribe(lambda track, number, words: [] if track == "mic" else words)

    assert result["text"].count("Speaker 1:") == 1  # one track after the other
    assert "not interleaved" in row.speaker_note
    assert row.timing_note is None  # no word is placed by a guess


@pytest.mark.parametrize(
    ("dictated", "dropped", "noted"),
    [((99.0, 101.2), [], True), ((500.0, 503.0), ["mic25", "hat", "25", "Punkte."], False)],
    ids=["over the untimed piece", "elsewhere"],
)
def test_guessed_words_are_never_dropped_as_dictation(transcribe, monkeypatch, dictated, dropped, noted):
    """What was dictated cannot be told from what was said to the meeting there: everything stays, with a note."""
    from nexusvox.dashboard import api_meeting_transcript as job

    load = job.load_meeting
    monkeypatch.setattr(job, "load_meeting", lambda folder: replace(load(folder), dictations=[dictated]))
    result, row, server, _ = transcribe(_piece_without_timing("mic"))

    kept = [w["word"] for w in json.loads(row.words) if w["speaker"] == 1]
    assert sorted([*kept, *dropped]) == sorted(w.word for w in server.mic)
    assert any("Dictation could not be left out of a part" in n for n in result["notes"]) is noted


def test_without_any_timing_the_recording_says_so_for_good(transcribe):
    result, row, server, api = transcribe(lambda track, number, words: [])

    assert server.diarized == 0
    assert result["text"].count("Speaker ") == 2 and result["text"].startswith("Speaker 1: mic0")
    assert row.words is None
    (listed,) = api.get_file_transcriptions()  # what the Recordings tab reads each time it opens
    assert "not interleaved" in listed["speaker_note"]
    assert "Speaker detection skipped" in listed["speaker_note"]
    assert "Speaker 2" in listed["speaker_note"]


def test_failed_speaker_detection_is_stored_with_an_interleaved_meeting(transcribe, monkeypatch):
    async def fail(self, wav, timeout):
        raise RuntimeError("boom")

    monkeypatch.setattr(_Server, "diarize", fail)
    result, row, _, _ = transcribe(_intact)
    assert result["text"].startswith("Speaker 1: mic0 hat 25 Punkte.\n\nSpeaker 2: anna0")
    assert "Speaker detection failed (boom)" in row.speaker_note
    assert "interleaved" not in row.speaker_note


# ---- An upload ---------------------------------------------------------------


@pytest.fixture
def upload(db, session_factory, tmp_path, monkeypatch):
    """Transcribes the meeting's system audio as an uploaded file with speaker detection."""
    source = tmp_path / "call.wav"
    _track(source, -1)
    monkeypatch.setattr("nexusvox.transcription.speaker_fallback.runs_with_speaker_detection", lambda config: True)
    config = Config()
    config.database.path = str(db._engine.url.database)
    config.inference = InferenceConfig(model="parakeet-tdt-0.6b")
    api = DashboardAPI(session_factory, config, db=db, extensions=ExtensionRegistry())

    def run(damage, diarize=True):
        server = _Server(damage)
        monkeypatch.setattr(ft, "create_transcriber", lambda *a, **kw: server)
        result = api.upload_and_transcribe(source, "call.wav", diarize=diarize)
        assert result["ok"], result
        return result, db.get_file_transcription(result["id"])

    return run


def test_an_upload_with_untimed_words_keeps_its_speakers(upload, caplog):
    with caplog.at_level(logging.WARNING, logger=ft.logger.name):
        result, row = upload(_without("%", "anna4"))

    assert result["text"] == "\n\n".join(
        f"Speaker 1: anna{k} sagt drei Dinge.\n\nSpeaker 2: ben{k} meint % nein." for k in range(MEETING_S // ROUND_S)
    )
    assert row.speaker_note is None
    logged = [r.getMessage() for r in caplog.records]
    assert "Piece 2 at 60.0 s: 4 of 24 word(s)" in logged[1] and "(number 1, punctuation 3)" in logged[1]
    assert not any(word in line for line in logged for word in ("anna", "sagt", "%"))


def test_an_upload_labelled_from_guessed_times_says_so_for_good(upload):
    """One timed piece is enough for speakers, but the other nine are guesses."""
    result, row = upload(lambda track, number, words: words if number == 1 else [])
    assert "Speaker 2:" in result["text"]
    assert row.speaker_note is None
    assert "9 of 10 piece(s) of audio (9 min)" in row.timing_note


def test_an_upload_without_any_timing_keeps_the_reason(upload):
    result, row = upload(lambda track, number, words: [])
    assert "Speaker 1:" not in result["text"]
    assert row.words is None and row.timing_note is None
    assert "Speaker detection skipped" in row.speaker_note


def test_an_upload_that_asked_for_no_speakers_says_nothing_about_them(upload):
    _, row = upload(_intact, diarize=False)
    assert row.speaker_note is None
