"""Tests for dashboard analytics query functions."""

from __future__ import annotations

import json
import time
from datetime import UTC, date, datetime, timedelta

import pytest

from nexusvox.dashboard.analytics import (
    _command_kind,
    get_accuracy_over_time,
    get_activity_heatmap,
    get_app_breakdown,
    get_dictionary_usage,
    get_flagged_transcriptions,
    get_language_distribution,
    get_latency_over_time,
    get_learn_outcomes,
    get_model_breakdown,
    get_model_speed,
    get_most_corrected,
    get_overview,
    get_peak_usage_hours,
    get_top_words,
    get_transcriptions_over_time,
    get_unreviewed_transcriptions,
    get_upload_overview,
)
from nexusvox.storage.models import COMMAND_APP, DictionaryUsageRow, FileTranscription, Transcription, utc_now
from nexusvox.storage.vocabulary import DictionaryEntry


def _seed(session_factory, records):
    """Insert transcription records directly for precise control over created_at."""
    with session_factory() as session:
        for r in records:
            session.add(Transcription(**r))
        session.commit()


# ---- get_overview ----------------------------------------------------------


def test_overview_empty_db(session_factory):
    result = get_overview(session_factory)

    assert result["total_transcriptions"] == 0
    assert result["avg_duration_ms"] == 0
    assert result["avg_wpm"] == 0
    assert result["time_saved_minutes"] == 0


def test_overview_with_data(session_factory, sample_transcriptions):
    result = get_overview(session_factory)

    assert result["total_transcriptions"] == 8
    assert result["avg_duration_ms"] > 0
    assert result["avg_wpm"] > 0


def test_overview_translate_stats(session_factory):
    now = datetime.now()
    _seed(
        session_factory,
        [
            {"text": "a", "language": "de", "duration_ms": 1000, "created_at": now},
            {
                "text": "b",
                "language": "de",
                "duration_ms": 1000,
                "created_at": now,
                "translated": 1,
                "translate_source": "de",
                "translate_ms": 400,
            },
            {
                "text": "c",
                "language": "de",
                "duration_ms": 1000,
                "created_at": now,
                "translated": 1,
                "translate_source": "mixed",
                "translate_ms": 600,
            },
            {
                "text": "d",
                "language": "de",
                "duration_ms": 1000,
                "created_at": now,
                "translate_error": "URLError: nothing listening",
            },
        ],
    )

    result = get_overview(session_factory)

    assert result["translated_count"] == 2
    assert result["avg_translate_ms"] == 500
    assert result["translate_failures"] == 1


def test_overview_translate_stats_empty(session_factory):
    result = get_overview(session_factory)

    assert result["translated_count"] == 0
    assert result["avg_translate_ms"] is None
    assert result["translate_failures"] == 0


def test_overview_time_saved_not_negative(session_factory):
    """Even with very slow dictation, time_saved should be >= 0."""
    _seed(
        session_factory,
        [
            {"text": "hi", "language": "en", "duration_ms": 600_000, "created_at": datetime(2026, 3, 15)},
        ],
    )

    result = get_overview(session_factory)
    assert result["time_saved_minutes"] >= 0


def test_overview_word_and_longest_stats(session_factory):
    _seed(
        session_factory,
        [
            {"text": "one two three", "language": "en", "duration_ms": 3000, "created_at": datetime(2026, 3, 15)},
            {"text": "four five", "language": "en", "duration_ms": 9000, "created_at": datetime(2026, 3, 15)},
            {"text": "a b c d e f", "language": "en", "duration_ms": 4000, "created_at": datetime(2026, 3, 15)},
        ],
    )

    result = get_overview(session_factory)

    assert result["total_words"] == 11
    assert result["longest_duration_ms"] == 9000
    assert result["longest_words"] == 6


def test_overview_timing_stats(session_factory):
    """Latency averages skip rows recorded before the timing columns existed."""
    _seed(
        session_factory,
        [
            {
                "text": "a",
                "language": "en",
                "duration_ms": 2000,
                "created_at": datetime(2026, 3, 15),
                "transcribe_ms": 400,
                "latency_ms": 700,
            },
            {
                "text": "b",
                "language": "en",
                "duration_ms": 4000,
                "created_at": datetime(2026, 3, 15),
                "transcribe_ms": 800,
                "latency_ms": 900,
            },
            {"text": "c", "language": "en", "duration_ms": 100_000, "created_at": datetime(2026, 3, 15)},
        ],
    )

    result = get_overview(session_factory)

    assert result["avg_transcribe_ms"] == 600
    assert result["avg_latency_ms"] == 800
    # (400 + 800) / (2000 + 4000); the untimed 100 s row must not dilute it.
    assert result["avg_rtf"] == 0.2


def test_overview_timing_stats_empty(session_factory):
    result = get_overview(session_factory)

    assert result["avg_transcribe_ms"] is None
    assert result["avg_latency_ms"] is None
    assert result["avg_rtf"] is None


def test_overview_timing_stats_untimed_rows_only(session_factory):
    _seed(
        session_factory,
        [{"text": "a", "language": "en", "duration_ms": 2000, "created_at": datetime(2026, 3, 15)}],
    )

    result = get_overview(session_factory)

    assert result["avg_transcribe_ms"] is None
    assert result["avg_rtf"] is None


# ---- get_latency_over_time ------------------------------------------------


def test_latency_over_time_by_day(session_factory):
    _seed(
        session_factory,
        [
            {
                "text": "a",
                "language": "en",
                "duration_ms": 1000,
                "created_at": datetime(2026, 3, 15),
                "transcribe_ms": 100,
                "latency_ms": 300,
            },
            {
                "text": "b",
                "language": "en",
                "duration_ms": 1000,
                "created_at": datetime(2026, 3, 15),
                "transcribe_ms": 300,
                "latency_ms": None,
            },
            {
                "text": "c",
                "language": "en",
                "duration_ms": 1000,
                "created_at": datetime(2026, 3, 16),
                "transcribe_ms": 500,
                "latency_ms": 600,
            },
            {"text": "d", "language": "en", "duration_ms": 1000, "created_at": datetime(2026, 3, 17)},
        ],
    )

    result = get_latency_over_time(session_factory, "day")

    assert result["labels"] == ["2026-03-15", "2026-03-16"]
    assert result["transcribe_ms"] == [200, 500]
    assert result["latency_ms"] == [300, 600]


def test_latency_over_time_empty(session_factory):
    result = get_latency_over_time(session_factory, "day")

    assert result == {"labels": [], "transcribe_ms": [], "latency_ms": []}


# ---- get_model_breakdown --------------------------------------------------


def test_model_breakdown(session_factory):
    _seed(
        session_factory,
        [
            {
                "text": "one two",
                "language": "en",
                "duration_ms": 1000,
                "created_at": datetime(2026, 3, 15),
                "model": "parakeet-tdt-0.6b",
                "transcribe_ms": 200,
            },
            {
                "text": "three four five six",
                "language": "en",
                "duration_ms": 3000,
                "created_at": datetime(2026, 3, 15),
                "model": "parakeet-tdt-0.6b",
                "transcribe_ms": 400,
            },
            {
                "text": "seven",
                "language": "en",
                "duration_ms": 1000,
                "created_at": datetime(2026, 3, 15),
                "model": "whisper-small",
            },
        ],
    )

    result = get_model_breakdown(session_factory)

    assert [m["model"] for m in result] == ["parakeet-tdt-0.6b", "whisper-small"]
    parakeet, whisper = result
    assert parakeet["count"] == 2
    assert parakeet["words"] == 6
    assert parakeet["avg_wpm"] == 90.0
    assert parakeet["avg_duration_ms"] == 2000
    assert parakeet["avg_transcribe_ms"] == 300
    assert whisper["count"] == 1
    assert whisper["avg_transcribe_ms"] is None


def test_model_breakdown_unknown_model(session_factory):
    _seed(
        session_factory,
        [{"text": "a", "language": "en", "duration_ms": 1000, "created_at": datetime(2026, 3, 15)}],
    )

    result = get_model_breakdown(session_factory)

    assert result[0]["model"] == "unknown"


def test_model_breakdown_empty(session_factory):
    assert get_model_breakdown(session_factory) == []


# ---- get_transcriptions_over_time -----------------------------------------


def test_transcriptions_over_time_day(session_factory):
    _seed(
        session_factory,
        [
            {"text": "day one a", "language": "en", "duration_ms": 1000, "created_at": datetime(2026, 3, 10, 9, 0)},
            {"text": "day one b", "language": "en", "duration_ms": 1000, "created_at": datetime(2026, 3, 10, 14, 0)},
            {"text": "day two", "language": "en", "duration_ms": 1000, "created_at": datetime(2026, 3, 12, 10, 0)},
        ],
    )

    result = get_transcriptions_over_time(session_factory, period="day")

    assert "2026-03-10" in result["labels"]
    assert "2026-03-12" in result["labels"]
    idx_10 = result["labels"].index("2026-03-10")
    assert result["values"][idx_10] == 2


# ---- get_language_distribution ---------------------------------------------


def test_language_distribution(session_factory):
    _seed(
        session_factory,
        [
            {"text": "hello", "language": "en", "duration_ms": 1000, "created_at": datetime(2026, 3, 15)},
            {"text": "world", "language": "en", "duration_ms": 1000, "created_at": datetime(2026, 3, 15)},
            {"text": "hallo", "language": "de", "duration_ms": 1000, "created_at": datetime(2026, 3, 15)},
        ],
    )

    result = get_language_distribution(session_factory)

    assert "EN" in result["labels"]
    assert "DE" in result["labels"]
    total = sum(result["values"])
    assert total == 3


# ---- get_top_words ---------------------------------------------------------


def test_top_words(session_factory):
    _seed(
        session_factory,
        [
            {
                "text": "test test test hello hello world",
                "language": "en",
                "duration_ms": 1000,
                "created_at": datetime(2026, 3, 15),
            },
        ],
    )

    result = get_top_words(session_factory, n=3)

    assert result["labels"][0] == "test"
    assert result["values"][0] == 3


def test_top_words_leaves_out_the_labels_of_command_rows(session_factory):
    def row(text, **fields):
        return {"text": text, "language": "en", "duration_ms": 1, "created_at": datetime(2026, 3, 15), **fields}

    _seed(
        session_factory,
        [
            row("hello hello world"),
            row("guten tag", app="notepad.exe"),
            row("[nexus] open github", app=COMMAND_APP),
            row("[os-control] volume up", app=COMMAND_APP),
        ],
    )

    assert get_top_words(session_factory)["labels"] == ["hello", "world", "guten", "tag"]


def test_top_words_skips_single_char(session_factory):
    """Single-character words (after punctuation stripping) should be excluded."""
    _seed(
        session_factory,
        [
            {"text": "I a the test", "language": "en", "duration_ms": 1000, "created_at": datetime(2026, 3, 15)},
        ],
    )

    result = get_top_words(session_factory, n=10)

    # "I" and "a" are single chars after lowering — should be excluded
    assert "i" not in result["labels"]
    assert "a" not in result["labels"]
    assert "the" in result["labels"]


# ---- get_peak_usage_hours --------------------------------------------------


def test_peak_usage_hours_24_entries(session_factory):
    _seed(
        session_factory,
        [{"text": "test", "language": "en", "duration_ms": 1000, "created_at": datetime(2026, 3, 15, 14, 30)}],
    )

    result = get_peak_usage_hours(session_factory)

    assert len(result["labels"]) == 24
    assert len(result["values"]) == 24
    assert result["labels"][0] == "00"
    assert result["labels"][23] == "23"


@pytest.fixture
def berlin(monkeypatch):
    """The process in Europe/Berlin, which SQLite's `localtime` follows; Windows has no `tzset`."""
    if not hasattr(time, "tzset"):
        pytest.skip("needs time.tzset")
    monkeypatch.setenv("TZ", "Europe/Berlin")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def _at(created_at):
    return {"text": "test", "language": "en", "duration_ms": 1000, "created_at": created_at}


def test_peak_usage_hours_are_local_in_winter_and_in_summer(session_factory, berlin):
    _seed(session_factory, [_at(datetime(2026, 1, 15, 8, 0)), _at(datetime(2026, 7, 15, 7, 0))])

    assert get_peak_usage_hours(session_factory)["values"][9] == 2  # 09:00 on the clock both times


def test_peak_usage_hours_follow_the_clock_of_this_machine(session_factory):
    utc = datetime(2026, 1, 15, 8, 0)
    _seed(session_factory, [_at(utc)])

    local = utc.replace(tzinfo=UTC).astimezone()
    assert get_peak_usage_hours(session_factory)["values"][local.hour] == 1


# ---- get_activity_heatmap --------------------------------------------------


def test_activity_heatmap_7x24(session_factory):
    _seed(
        session_factory,
        [{"text": "test", "language": "en", "duration_ms": 1000, "created_at": datetime(2026, 3, 15, 10, 0)}],
    )

    result = get_activity_heatmap(session_factory)

    assert len(result["days"]) == 7
    assert len(result["hours"]) == 24
    assert len(result["grid"]) == 7
    assert all(len(row) == 24 for row in result["grid"])


def test_activity_heatmap_moves_a_dictation_after_local_midnight_to_the_next_day(session_factory, berlin):
    _seed(session_factory, [_at(datetime(2026, 1, 4, 23, 30))])  # Sunday in UTC, Monday 00:30 in Berlin

    grid = get_activity_heatmap(session_factory)["grid"]

    assert grid[1][0] == 1 and grid[0][23] == 0


def test_activity_heatmap_follows_the_clock_of_this_machine(session_factory):
    utc = datetime(2026, 1, 4, 23, 30)
    _seed(session_factory, [_at(utc)])

    local = utc.replace(tzinfo=UTC).astimezone()
    assert get_activity_heatmap(session_factory)["grid"][local.isoweekday() % 7][local.hour] == 1


# ---- get_flagged_transcriptions -------------------------------------------


def test_flagged_transcriptions_dict_shape(session_factory):
    _seed(
        session_factory,
        [
            {
                "text": "flagged text",
                "language": "en",
                "duration_ms": 1000,
                "flagged": 1,
                "corrected_text": "correct text",
                "confidence": 0.85,
                "created_at": datetime(2026, 3, 15),
            }
        ],
    )

    result = get_flagged_transcriptions(session_factory)

    assert len(result) == 1
    entry = result[0]
    assert set(entry.keys()) == {"id", "text", "corrected_text", "confidence", "created_at", "language", "audio_path"}
    assert entry["text"] == "flagged text"
    assert entry["corrected_text"] == "correct text"


# ---- date filtering -------------------------------------------------------


def test_date_filter_narrows_results(session_factory):
    _seed(
        session_factory,
        [
            {"text": "january", "language": "en", "duration_ms": 1000, "created_at": datetime(2026, 1, 15)},
            {"text": "march a", "language": "en", "duration_ms": 1000, "created_at": datetime(2026, 3, 10)},
            {"text": "march b", "language": "en", "duration_ms": 1000, "created_at": datetime(2026, 3, 20)},
        ],
    )

    result = get_overview(session_factory, start="2026-03-01", end="2026-03-31")

    assert result["total_transcriptions"] == 2


_NEAR_MIDNIGHT = datetime(2026, 1, 4, 23, 30)  # Sunday 23:30 in UTC, Monday 00:30 in Berlin


def _local_day(utc: datetime) -> str:
    return utc.replace(tzinfo=UTC).astimezone().strftime("%Y-%m-%d")


def test_charts_put_a_dictation_after_local_midnight_on_the_next_day(session_factory, berlin):
    _seed(
        session_factory,
        [{**_at(_NEAR_MIDNIGHT), "transcribe_ms": 100, "latency_ms": 200, "corrected_text": "tesx"}],
    )

    assert get_transcriptions_over_time(session_factory)["labels"] == ["2026-01-05"]
    assert get_latency_over_time(session_factory)["labels"] == ["2026-01-05"]
    assert get_accuracy_over_time(session_factory)["labels"] == ["2026-01-05"]


def test_date_filter_selects_by_local_day(session_factory, berlin):
    _seed(session_factory, [_at(_NEAR_MIDNIGHT)])

    assert get_overview(session_factory, start="2026-01-05", end="2026-01-05")["total_transcriptions"] == 1
    assert get_overview(session_factory, start="2026-01-04", end="2026-01-04")["total_transcriptions"] == 0


def test_charts_follow_the_clock_of_this_machine(session_factory):
    _seed(session_factory, [{**_at(_NEAR_MIDNIGHT), "transcribe_ms": 100, "latency_ms": 200}])
    day = _local_day(_NEAR_MIDNIGHT)

    assert get_transcriptions_over_time(session_factory)["labels"] == [day]
    assert get_latency_over_time(session_factory)["labels"] == [day]
    assert get_accuracy_over_time(session_factory)["labels"] == [day]


def test_date_filter_follows_the_clock_of_this_machine(session_factory):
    _seed(session_factory, [_at(_NEAR_MIDNIGHT)])
    day = _local_day(_NEAR_MIDNIGHT)

    assert get_overview(session_factory, start=day, end=day)["total_transcriptions"] == 1


# ---- get_unreviewed_transcriptions ----------------------------------------


def test_unreviewed_transcriptions_dict_shape(session_factory):
    _seed(
        session_factory,
        [
            {
                "text": "unreviewed text",
                "language": "en",
                "duration_ms": 1000,
                "audio_path": "audio/1.wav",
                "flagged": 1,
                "created_at": datetime(2026, 3, 15),
            }
        ],
    )

    result = get_unreviewed_transcriptions(session_factory)["items"]

    assert len(result) == 1
    entry = result[0]
    assert set(entry.keys()) == {
        "id",
        "text",
        "corrected_text",
        "confidence",
        "created_at",
        "language",
        "audio_path",
        "flagged",
        "duration_ms",
    }
    assert entry["flagged"] == 1


def test_unreviewed_excludes_no_audio(session_factory):
    _seed(
        session_factory,
        [
            {
                "text": "has audio",
                "language": "en",
                "duration_ms": 1000,
                "audio_path": "audio/1.wav",
                "created_at": datetime(2026, 3, 15),
            },
            {"text": "no audio", "language": "en", "duration_ms": 1000, "created_at": datetime(2026, 3, 15)},
        ],
    )

    result = get_unreviewed_transcriptions(session_factory)["items"]
    assert len(result) == 1
    assert result[0]["text"] == "has audio"


def test_unreviewed_excludes_reviewed(session_factory):
    _seed(
        session_factory,
        [
            {
                "text": "reviewed",
                "language": "en",
                "duration_ms": 1000,
                "audio_path": "audio/1.wav",
                "reviewed": 1,
                "created_at": datetime(2026, 3, 15),
            },
            {
                "text": "unreviewed",
                "language": "en",
                "duration_ms": 1000,
                "audio_path": "audio/2.wav",
                "created_at": datetime(2026, 3, 15),
            },
        ],
    )

    result = get_unreviewed_transcriptions(session_factory)["items"]
    assert len(result) == 1
    assert result[0]["text"] == "unreviewed"


def _seed_unreviewed(session_factory, count: int) -> None:
    _seed(
        session_factory,
        [
            {
                "text": f"rec {i}",
                "language": "en",
                "duration_ms": 1000,
                "audio_path": f"audio/{i}.wav",
                "created_at": datetime(2026, 3, 1) + timedelta(minutes=i),
            }
            for i in range(count)
        ],
    )


def test_unreviewed_newest_first(session_factory):
    _seed_unreviewed(session_factory, 3)

    result = get_unreviewed_transcriptions(session_factory)
    assert [r["text"] for r in result["items"]] == ["rec 2", "rec 1", "rec 0"]
    assert result["remaining"] == 0


def test_unreviewed_pages_with_before_id(session_factory):
    _seed_unreviewed(session_factory, 5)

    page1 = get_unreviewed_transcriptions(session_factory, limit=2)
    assert [r["text"] for r in page1["items"]] == ["rec 4", "rec 3"]
    assert page1["remaining"] == 3

    page2 = get_unreviewed_transcriptions(session_factory, limit=2, before_id=page1["items"][-1]["id"])
    assert [r["text"] for r in page2["items"]] == ["rec 2", "rec 1"]
    assert page2["remaining"] == 1

    page3 = get_unreviewed_transcriptions(session_factory, limit=2, before_id=page2["items"][-1]["id"])
    assert [r["text"] for r in page3["items"]] == ["rec 0"]
    assert page3["remaining"] == 0


def test_unreviewed_pages_list_every_row_when_the_clock_went_back(session_factory):
    # Row 4 was stamped before row 3, so created_at order differs from id order.
    minutes = [0, 1, 3, 2, 4]
    _seed(
        session_factory,
        [
            {
                "text": f"rec {i + 1}",
                "language": "en",
                "duration_ms": 1000,
                "audio_path": f"audio/{i}.wav",
                "created_at": datetime(2026, 3, 1) + timedelta(minutes=minute),
            }
            for i, minute in enumerate(minutes)
        ],
    )

    page = get_unreviewed_transcriptions(session_factory, limit=2)
    assert page["remaining"] == 3
    seen = [r["text"] for r in page["items"]]
    while page["remaining"]:
        page = get_unreviewed_transcriptions(session_factory, limit=2, before_id=page["items"][-1]["id"])
        seen += [r["text"] for r in page["items"]]

    assert seen == ["rec 5", "rec 4", "rec 3", "rec 2", "rec 1"]


def test_unreviewed_empty_page(session_factory):
    result = get_unreviewed_transcriptions(session_factory)
    assert result == {"items": [], "remaining": 0}


def test_overview_cleanup_stats(session_factory):
    now = datetime.now()
    rows = [
        ("applied", 200),
        ("applied", 400),
        ("unchanged", 300),
        ("rejected", 500),
        ("timeout", 3000),
        ("failed", None),
    ]
    _seed(
        session_factory,
        [{"text": "a", "language": "en", "duration_ms": 1000, "created_at": now}]  # cleanup never asked
        + [
            {
                "text": "a",
                "language": "en",
                "duration_ms": 1000,
                "created_at": now,
                "cleanup_status": s,
                "cleanup_ms": ms,
            }
            for s, ms in rows
        ],
    )

    result = get_overview(session_factory)

    assert result["cleanup_applied"] == 2
    assert result["cleanup_unchanged"] == 1
    assert result["cleanup_rejected"] == 1
    assert result["cleanup_timeouts"] == 1
    assert result["cleanup_failed"] == 1
    assert result["avg_cleanup_ms"] == 880  # (200 + 400 + 300 + 500 + 3000) / 5


def test_overview_cleanup_stats_empty(session_factory):
    result = get_overview(session_factory)

    assert result["cleanup_applied"] == 0
    assert result["avg_cleanup_ms"] is None


def test_overview_polish_stats(session_factory):
    now = datetime.now()

    def row(text, **fields):
        return {"text": text, "language": "en", "duration_ms": 1, "created_at": now, "app": COMMAND_APP, **fields}

    _seed(
        session_factory,
        [
            {"text": "[polish] looks like one", "language": "en", "duration_ms": 1000, "created_at": now},  # dictation
            row("[polish] formal", polish_status="applied", polish_ms=300),
            row("[polish] shorter", polish_status="applied", polish_ms=500),
            row("[polish] default", polish_status="timeout", polish_ms=3002),
            row("[polish] default", polish_status="failed", polish_ms=10),
            row("[extension] sort", polish_status="extension"),
            row("[polish] formal"),  # saved before the status existed: a polish that went through
            row("[extension] sort"),  # likewise
            # The oldest polish rows were saved as plain dictations (no command app): they still count as such.
            {"text": "[polish] old", "language": "en", "duration_ms": 1, "created_at": now, "app": None},
        ],
    )

    result = get_overview(session_factory)

    assert result["polish_applied"] == 3
    assert result["polish_extension"] == 2
    assert result["polish_timeouts"] == 1
    assert result["polish_failed"] == 1
    assert result["avg_polish_ms"] == 400  # (300 + 500) / 2: a timeout or failure is no model speed
    # Polish attempts and command rows are no dictations. Legacy polish rows without `polish_status` count as
    # dictations only when they carry no command app (the oldest ones); the ones marked COMMAND_APP do not.
    assert result["total_transcriptions"] == 2


def test_overview_counts_rows_labelled_command(session_factory):
    """What the app saves now: `[command ...]` labels, counted by their `polish_status`."""
    now = datetime.now()

    def row(text, status, ms):
        return {
            "text": text,
            "language": "en",
            "duration_ms": 1,
            "created_at": now,
            "app": COMMAND_APP,
            "polish_status": status,
            "polish_ms": ms,
            "llm_model": "m",
            "llm_url": "http://127.0.0.1:11434",
        }

    _seed(
        session_factory,
        [
            row("[command] formal", "applied", 300),
            row("[command] shorter", "applied", 500),
            row("[command] default", "timeout", 3002),
            row("[command failed] default", "failed", 10),
        ],
    )

    result = get_overview(session_factory)

    assert result["polish_applied"] == 2
    assert result["polish_timeouts"] == 1
    assert result["polish_failed"] == 1
    assert result["avg_polish_ms"] == 400
    assert result["command_count"] == 0 and result["top_commands"] == []  # not voice commands
    assert result["total_transcriptions"] == 0
    [speed] = get_model_speed(session_factory)
    assert speed["level"] == "polish" and speed["count"] == 4


def test_overview_ignores_command_rows(session_factory):
    now = datetime.now()
    dictation = {"text": "one two three", "language": "en", "duration_ms": 1000, "created_at": now}
    command = {"text": "[nexus] open github", "language": "en", "duration_ms": 500, "created_at": now}
    _seed(session_factory, [dictation])
    before = get_overview(session_factory)

    _seed(
        session_factory,
        [{**command, "app": COMMAND_APP, "translated": 1, "transcribe_ms": 50, "cleanup_status": "applied"}],
    )
    after = get_overview(session_factory)

    for key in ("total_transcriptions", "total_words", "avg_duration_ms", "translated_count", "cleanup_applied"):
        assert after[key] == before[key]
    assert after["total_transcriptions"] == 1
    assert after["command_count"] == 1


def test_overview_polish_stats_empty(session_factory):
    assert get_overview(session_factory)["polish_applied"] == 0
    _seed(session_factory, [{"text": "a", "language": "en", "duration_ms": 1, "created_at": datetime.now()}])
    result = get_overview(session_factory)
    assert result["polish_applied"] == 0 and result["avg_polish_ms"] is None


def test_overview_command_stats(session_factory):
    now = datetime.now()

    def row(text, **fields):
        return {"text": text, "language": "en", "duration_ms": 1, "created_at": now, "app": COMMAND_APP, **fields}

    _seed(
        session_factory,
        [
            {"text": "typed", "language": "en", "duration_ms": 1000, "created_at": now},
            row("[nexus] open github"),
            row("[nexus] open docs"),
            row("[nexus] open mail"),
            row("[nexus] close notepad"),
            row("[nexus] close word"),
            row("[nexus] snap left notepad"),
            row("[nexus] snap right word"),
            row("[assistant] what time is it"),
            row("[os-control] volume up"),
            row("[polish] formal", polish_status="applied"),
            row("[polish] legacy"),
            row("[polish failed] legacy failure"),
            row("[extension] sort"),
        ],
    )

    result = get_overview(session_factory)

    assert result["command_count"] == 9  # polish and extension rows are no voice commands
    # ties go by name: assistant comes before os-control, snap left and snap right
    assert result["top_commands"] == [
        {"kind": "open", "count": 3},
        {"kind": "close", "count": 2},
        {"kind": "assistant", "count": 1},
    ]


def test_command_kind_keeps_two_word_actions_apart():
    assert _command_kind("[nexus] snap left notepad") == "snap left"
    assert _command_kind("[nexus] snap right word") == "snap right"
    assert _command_kind("[nexus] Open github") == "open"
    assert _command_kind("[assistant] hi") == "assistant"


def test_overview_polish_and_commands_without_dictations(session_factory):
    now = datetime.now()
    _seed(
        session_factory,
        [
            {
                "text": "[polish] formal",
                "language": "en",
                "duration_ms": 1,
                "created_at": now,
                "app": COMMAND_APP,
                "polish_status": "applied",
                "polish_ms": 100,
            },
            {"text": "[nexus] open x", "language": "en", "duration_ms": 1, "created_at": now, "app": COMMAND_APP},
        ],
    )
    result = get_overview(session_factory)
    assert result["polish_applied"] == 1 and result["command_count"] == 1


def test_overview_command_stats_empty(session_factory):
    result = get_overview(session_factory)
    assert result["command_count"] == 0 and result["top_commands"] == []
    _seed(session_factory, [{"text": "a", "language": "en", "duration_ms": 1, "created_at": datetime.now()}])
    result = get_overview(session_factory)
    assert result["command_count"] == 0 and result["top_commands"] == []


def test_overview_command_stats_without_dictations(session_factory):
    _seed(
        session_factory,
        [
            {
                "text": "[nexus] open x",
                "language": "en",
                "duration_ms": 1,
                "created_at": datetime.now(),
                "app": COMMAND_APP,
            }
        ],
    )
    result = get_overview(session_factory)
    assert result["command_count"] == 1
    assert result["top_commands"] == [{"kind": "open", "count": 1}]


def _upload(**fields):
    return FileTranscription(
        text="t", language="en", duration_ms=fields.pop("duration_ms", 3_600_000), original_filename="a.wav", **fields
    )


def test_upload_overview(session_factory):
    two = json.dumps(
        [{"word": "a", "start": 0, "end": 1, "speaker": 1}, {"word": "b", "start": 1, "end": 2, "speaker": 2}]
    )
    three = json.dumps([{"word": "a", "speaker": n} for n in (1, 2, 3)])
    with session_factory() as session:
        session.add_all(
            [
                _upload(processing_ms=72_000, words=two),
                _upload(processing_ms=144_000, words=three),
                _upload(),  # from before processing time was measured: counts, but not in the timing
                _upload(words=json.dumps([{"word": "a", "start": 0, "end": 1}])),  # no speaker detection
                _upload(kind="meeting", processing_ms=1, words=two),  # meetings are not uploads
            ]
        )
        session.commit()

    result = get_upload_overview(session_factory)

    assert result["upload_count"] == 4
    assert result["upload_audio_hours"] == 4.0
    assert result["avg_upload_processing_ms"] == 108_000
    assert result["upload_rtf"] == 0.03  # 216 s of processing for 2 h of audio
    assert result["avg_upload_speakers"] == 2.5


def test_upload_overview_empty_and_date_range(session_factory):
    empty = get_upload_overview(session_factory)
    assert empty["upload_count"] == 0 and empty["avg_upload_processing_ms"] is None
    assert empty["upload_rtf"] is None and empty["avg_upload_speakers"] is None

    with session_factory() as session:
        session.add_all([_upload(created_at=datetime(2026, 1, 5)), _upload(created_at=datetime(2026, 3, 5))])
        session.commit()

    assert get_upload_overview(session_factory, start="2026-03-01", end="2026-03-31")["upload_count"] == 1


def test_upload_overview_ignores_broken_words_json(session_factory):
    with session_factory() as session:
        session.add(_upload(words="not json"))
        session.commit()

    assert get_upload_overview(session_factory)["avg_upload_speakers"] is None


# ---- get_app_breakdown ----------------------------------------------------


def _dictation(app, text="one two", day=15):
    return {"text": text, "language": "en", "duration_ms": 1000, "created_at": datetime(2026, 3, day), "app": app}


def test_app_breakdown_groups_by_friendly_name(session_factory):
    _seed(
        session_factory,
        [
            _dictation("outlook.exe"),
            _dictation("olk.exe", "a b c"),
            _dictation("code.exe"),
            _dictation("orca.exe"),
            _dictation("orca.exe"),
            _dictation("another.exe"),
            _dictation(None),
        ],
    )

    result = get_app_breakdown(session_factory)

    assert result == [
        {"app": "Outlook", "count": 2, "words": 5},
        {"app": "orca", "count": 2, "words": 4},
        {"app": "VS Code", "count": 1, "words": 2},
        {"app": "another", "count": 1, "words": 2},
        {"app": "Unknown", "count": 1, "words": 2},
    ]


def test_app_breakdown_folds_the_tail_into_other(session_factory):
    rows = [_dictation(f"app{i:02d}.exe") for i in range(12)] + [_dictation("app00.exe")]
    _seed(session_factory, rows + [_dictation(None)])

    result = get_app_breakdown(session_factory)

    assert [g["app"] for g in result][:2] == ["app00", "app01"]
    assert result[-2:] == [{"app": "Other", "count": 2, "words": 4}, {"app": "Unknown", "count": 1, "words": 2}]
    assert len(result) == 12


def test_app_breakdown_puts_other_and_unknown_last_even_when_biggest(session_factory):
    _seed(session_factory, [_dictation(None), _dictation(None), _dictation("x.exe"), _dictation("code.exe")])

    assert [g["app"] for g in get_app_breakdown(session_factory)] == ["VS Code", "x", "Unknown"]


def test_app_breakdown_respects_the_date_range(session_factory):
    _seed(session_factory, [_dictation("code.exe", day=1), _dictation("chrome.exe", day=20)])

    result = get_app_breakdown(session_factory, start="2026-03-10", end="2026-03-31")

    assert [g["app"] for g in result] == ["Chrome"]


def test_app_breakdown_leaves_out_command_rows(session_factory):
    _seed(session_factory, [_dictation("code.exe"), _dictation(COMMAND_APP, "[nexus] open github")])

    assert get_app_breakdown(session_factory) == [{"app": "VS Code", "count": 1, "words": 2}]


def test_app_breakdown_empty(session_factory):
    assert get_app_breakdown(session_factory) == []


# ---- accuracy and dictionary stats ------------------------------------------


def test_accuracy_counts_corrected_words_per_100(session_factory):
    _seed(
        session_factory,
        [
            {
                "text": "one two three four five six seven eight nine ten",
                "corrected_text": "one two three four five six seven eight nine tenth",
                "language": "en",
                "duration_ms": 1000,
                "created_at": datetime(2026, 3, 1, 10),
            },
            {
                "text": "a b c d e f g h i j",
                "language": "en",
                "duration_ms": 1000,
                "created_at": datetime(2026, 3, 1, 11),
            },
            {"text": "x y", "language": "en", "duration_ms": 1000, "created_at": datetime(2026, 3, 2, 9)},
        ],
    )

    result = get_accuracy_over_time(session_factory)

    assert result["labels"] == ["2026-03-01", "2026-03-02"]
    assert result["values"] == [5.0, 0.0]
    assert result["corrections"] == 1
    assert result["words"] == 22


def test_accuracy_counts_accepted_suggestions(db, session_factory):
    db.save_transcription("hello world " * 5, "en", 1000)
    db.add_dictionary_suggestions([DictionaryEntry("nexus fox", "NexusVox")])
    suggestion_id = db.list_dictionary_suggestions()[0]["id"]
    db.accept_dictionary_suggestion(suggestion_id)

    result = get_accuracy_over_time(session_factory)

    assert result["corrections"] == 1
    assert result["values"] == [10.0]


def test_accuracy_empty_db(session_factory):
    assert get_accuracy_over_time(session_factory) == {"labels": [], "values": [], "corrections": 0, "words": 0}


def test_accuracy_respects_the_date_range(session_factory):
    _seed(
        session_factory,
        [
            {
                "text": "a b",
                "corrected_text": "a c",
                "language": "en",
                "duration_ms": 1,
                "created_at": datetime(2026, 1, 5),
            },
            {"text": "a b", "language": "en", "duration_ms": 1, "created_at": datetime(2026, 2, 5)},
        ],
    )

    result = get_accuracy_over_time(session_factory, start="2026-02-01", end="2026-02-28")

    assert result["labels"] == ["2026-02-05"]
    assert result["corrections"] == 0


def test_most_corrected_groups_by_phrase(session_factory):
    _seed(
        session_factory,
        [
            {"text": "ask cloud code now", "corrected_text": "ask Claude Code now", "language": "en", "duration_ms": 1},
            {"text": "cloud code again", "corrected_text": "Claude Code again", "language": "en", "duration_ms": 1},
            {"text": "send it", "corrected_text": "send that", "language": "en", "duration_ms": 1},
            {"text": "untouched", "language": "en", "duration_ms": 1},
        ],
    )

    items = get_most_corrected(session_factory)["items"]

    assert items[0] == {"wrong": "cloud code", "right": "Claude Code", "count": 2}
    assert {"wrong": "it", "right": "that", "count": 1} in items


def test_learn_outcomes_survive_in_the_database(db, session_factory):
    for outcome in ("suggested", "suggested", "too_many_changes", "terminal"):
        db.record_learn_event(outcome)
    db.record_learn_event("not_an_outcome")

    result = get_learn_outcomes(session_factory)

    assert [(o["outcome"], o["count"]) for o in result["outcomes"]] == [
        ("suggested", 2),
        ("terminal", 1),
        ("too_many_changes", 1),
    ]
    assert result["watched"] == 3
    assert result["skipped"] == 1
    assert result["suggested"] == 2
    assert result["accepted"] == 0


def test_dictionary_usage_counts_a_hit_after_local_midnight_on_the_next_day(db, session_factory, berlin, monkeypatch):
    monkeypatch.setattr("nexusvox.storage.db.utc_now", lambda: _NEAR_MIDNIGHT)
    db.record_dictionary_hits({DictionaryEntry("nexus fox", "NexusVox"): 1})

    assert get_dictionary_usage(session_factory)["items"][0]["last_used"] == "2026-01-05"


def test_dictionary_usage_follows_the_clock_of_this_machine(db, session_factory, monkeypatch):
    monkeypatch.setattr("nexusvox.storage.db.utc_now", lambda: _NEAR_MIDNIGHT)
    db.record_dictionary_hits({DictionaryEntry("nexus fox", "NexusVox"): 1})

    assert get_dictionary_usage(session_factory)["items"][0]["last_used"] == _local_day(_NEAR_MIDNIGHT)


def test_dictionary_usage_counts_per_entry_and_day(db, session_factory):
    db.add_dictionary_entry("nexus fox", "NexusVox")
    db.add_dictionary_entry("never used", "Unused")
    entry = DictionaryEntry("nexus fox", "NexusVox")
    db.record_dictionary_hits({entry: 2})
    db.record_dictionary_hits({entry: 3})

    result = get_dictionary_usage(session_factory)

    assert result["total_hits"] == 5
    assert result["entries"] == 2
    assert [(i["wrong"], i["hits"]) for i in result["items"]] == [("nexus fox", 5), ("never used", 0)]
    assert result["items"][0]["last_used"] == _local_day(utc_now())
    assert result["items"][1]["last_used"] is None


def test_dictionary_usage_keeps_history_of_deleted_entries(db, session_factory):
    row = db.add_dictionary_entry("nexus fox", "NexusVox")
    db.record_dictionary_hits({DictionaryEntry("Nexus  Fox", "NexusVox"): 1})
    db.delete_dictionary_entry(row["id"])

    items = get_dictionary_usage(session_factory)["items"]

    assert items == [
        {
            "wrong": "nexus fox",
            "right": "NexusVox",
            "hits": 1,
            "last_used": _local_day(utc_now()),
            "removed": True,
        }
    ]


def test_dictionary_usage_respects_the_date_range(db, session_factory):
    db.add_dictionary_entry("nexus fox", "NexusVox")
    db.record_dictionary_hits({DictionaryEntry("nexus fox", "NexusVox"): 4})

    assert get_dictionary_usage(session_factory, start="2000-01-01", end="2000-01-31")["total_hits"] == 0
    assert get_dictionary_usage(session_factory, start="2000-01-01")["total_hits"] == 4


def test_accuracy_ignores_command_rows(session_factory):
    _seed(
        session_factory,
        [
            {"text": "a b c d", "language": "en", "duration_ms": 1},
            {"text": "[os-control] open the browser now", "language": "en", "duration_ms": 1, "app": COMMAND_APP},
        ],
    )

    assert get_accuracy_over_time(session_factory)["words"] == 4


def test_accuracy_keeps_accepted_suggestions_of_a_day_without_dictation(db, session_factory):
    db.save_transcription("one two three four", "en", 1000)
    db.add_dictionary_suggestions([DictionaryEntry("a b", "c")])
    db.accept_dictionary_suggestion(db.list_dictionary_suggestions()[0]["id"])
    with session_factory() as session:
        session.query(Transcription).update({Transcription.created_at: datetime(2000, 1, 1)})
        session.commit()

    result = get_accuracy_over_time(session_factory)

    assert result["corrections"] == 1
    assert result["labels"][0] == "2000-01-01"
    assert result["values"][1:] == [None]


def test_dictionary_usage_shows_the_latest_replacement_of_a_removed_entry(db, session_factory):
    row = db.add_dictionary_entry("nexus fox", "NexusVox")
    db.record_dictionary_hits({DictionaryEntry("nexus fox", "Nexusvox"): 1})
    with session_factory() as session:
        session.query(DictionaryUsageRow).update({DictionaryUsageRow.day: "2000-01-01"})
        session.commit()
    db.record_dictionary_hits({DictionaryEntry("nexus fox", "NexusVox"): 1})
    db.delete_dictionary_entry(row["id"])

    (item,) = get_dictionary_usage(session_factory)["items"]

    assert (item["right"], item["hits"], item["removed"]) == ("NexusVox", 2, True)


def test_language_distribution_skips_undetermined(session_factory):
    _seed(
        session_factory,
        [
            {"text": "hello", "language": "en", "duration_ms": 1000, "created_at": datetime(2026, 3, 15)},
            {"text": "[polish] x", "language": "und", "duration_ms": 0, "created_at": datetime(2026, 3, 15)},
        ],
    )

    assert get_language_distribution(session_factory)["labels"] == ["EN"]


# -- command rows stay out of every chart, weekly buckets, bounded ranges -------------------------


def _mixed_rows():
    def row(text, **fields):
        return {"text": text, "language": "en", "duration_ms": 6000, "created_at": datetime(2026, 3, 15, 12), **fields}

    return [row("one two three"), row("[nexus] open github", app=COMMAND_APP, transcribe_ms=5, model="m-cmd")]


def test_every_chart_counts_dictations_like_the_overview_and_skips_command_rows(session_factory):
    from nexusvox.dashboard.analytics import (
        get_activity_heatmap,
        get_language_distribution,
        get_latency_over_time,
        get_model_breakdown,
        get_peak_usage_hours,
        get_transcriptions_over_time,
    )

    _seed(session_factory, _mixed_rows())

    assert get_transcriptions_over_time(session_factory)["values"] == [1]
    assert sum(get_peak_usage_hours(session_factory)["values"]) == 1
    assert sum(sum(r) for r in get_activity_heatmap(session_factory)["grid"]) == 1
    assert get_language_distribution(session_factory)["values"] == [1]
    assert get_latency_over_time(session_factory)["labels"] == []  # the only timed row is a command
    breakdown = get_model_breakdown(session_factory)
    assert [m["count"] for m in breakdown] == [1] and "m-cmd" not in [m["model"] for m in breakdown]


def test_a_week_that_crosses_new_year_is_one_bucket(session_factory):
    from nexusvox.dashboard.analytics import get_transcriptions_over_time

    def row(day):
        return {"text": "a b", "language": "en", "duration_ms": 1, "created_at": day}

    # Wed 2025-12-31 and Thu 2026-01-01 are in the week of Monday 2025-12-29; Mon 2026-01-05 starts the next.
    _seed(
        session_factory, [row(datetime(2025, 12, 31, 12)), row(datetime(2026, 1, 1, 12)), row(datetime(2026, 1, 5, 12))]
    )

    result = get_transcriptions_over_time(session_factory, "week")

    assert result == {"labels": ["2025-12-29", "2026-01-05"], "values": [2, 1]}


def test_words_per_day_caps_a_user_supplied_start(session_factory):
    from nexusvox.dashboard.analytics import get_words_per_day
    from nexusvox.dashboard.analytics_usage import MAX_WORDS_PER_DAY_SPAN

    result = get_words_per_day(session_factory, start="0001-01-01")

    assert len(result["labels"]) == MAX_WORDS_PER_DAY_SPAN
    assert result["labels"][-1] == date.today().isoformat()


def test_words_per_day_survives_a_range_near_the_start_of_the_calendar(session_factory):
    from nexusvox.dashboard.analytics import get_words_per_day

    result = get_words_per_day(session_factory, start="0001-01-01", end="0002-01-01")

    assert result["labels"][0] == "0001-01-01" and result["labels"][-1] == "0002-01-01"


def test_words_per_day_does_not_read_rows_older_than_the_cap(session_factory):
    from nexusvox.dashboard.analytics import get_words_per_day

    _seed(
        session_factory,
        [{"text": "old words here", "language": "en", "duration_ms": 1, "created_at": datetime(2001, 1, 1, 12)}],
    )

    result = get_words_per_day(session_factory, start="1999-01-01", end="2026-11-01")

    assert sum(result["values"]) == 0 and result["labels"][0] > "2016-01-01"


def test_most_corrected_and_new_queries_leave_command_rows_out_by_default(session_factory):
    from nexusvox.dashboard.analytics_common import _apply_date_filter

    _seed(session_factory, _mixed_rows())
    with session_factory() as session:
        default = _apply_date_filter(session.query(Transcription), None, None).count()
        with_commands = _apply_date_filter(session.query(Transcription), None, None, commands=True).count()

    assert (default, with_commands) == (1, 2)
