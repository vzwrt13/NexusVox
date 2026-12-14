"""Dashboard analytics: the totals behind the overview cards."""

from __future__ import annotations

import json
import statistics
from collections import Counter
from urllib.parse import urlsplit

from sqlalchemy import func
from sqlalchemy.orm import sessionmaker

from ..dictation.os_commands import NEXUS_ACTIONS
from ..storage.models import COMMAND_APP, FileTranscription, Transcription
from .analytics_common import _apply_date_filter

# Assumed average typing speed for "time saved" calculation.
_TYPING_WPM = 40


def time_saved_minutes(words: int, duration_ms: int) -> float:
    """Minutes typing `words` would have taken, minus the time spent speaking; never negative."""
    return max(words / _TYPING_WPM - duration_ms / 60_000, 0)


def _dictations(query, start: str | None, end: str | None):
    """The date-filtered query without command rows: a command is no dictation, so no total counts it."""
    return _apply_date_filter(query, start, end)


def get_overview(session_factory: sessionmaker, *, start: str | None = None, end: str | None = None) -> dict:
    """Totals, WPM, duration, latency, and estimated time saved."""
    with session_factory() as session:
        query = session.query(Transcription.text, Transcription.duration_ms)
        rows = _dictations(query, start, end).all()

    command_rows = _command_row_stats(session_factory, start, end)
    if not rows:
        return {
            "total_transcriptions": 0,
            "total_words": 0,
            "avg_duration_ms": 0,
            "longest_duration_ms": 0,
            "longest_words": 0,
            "avg_wpm": 0,
            "min_wpm": 0,
            "max_wpm": 0,
            "time_saved_minutes": 0,
            "avg_transcribe_ms": None,
            "avg_latency_ms": None,
            "avg_rtf": None,
            "translated_count": 0,
            "avg_translate_ms": None,
            "translate_failures": 0,
            **_EMPTY_CLEANUP,
            **command_rows,
        }

    total = len(rows)
    total_duration_ms = sum(r.duration_ms for r in rows)
    word_counts = [len(r.text.split()) for r in rows]
    total_words = sum(word_counts)

    avg_duration_ms = total_duration_ms / total
    avg_wpm = (total_words / (total_duration_ms / 60_000)) if total_duration_ms > 0 else 0
    time_saved_min = time_saved_minutes(total_words, total_duration_ms)

    # Per-transcription WPM for min/max.
    per_wpm = []
    for r in rows:
        if r.duration_ms > 0:
            per_wpm.append(len(r.text.split()) / (r.duration_ms / 60_000))

    # Timing: how long the transcript took to arrive, how long until it was typed,
    # and the real-time factor (transcribe time / audio length; below 1 is faster
    # than real time). Only rows recorded since these columns exist count.
    with session_factory() as session:
        timing_query = session.query(
            func.avg(Transcription.transcribe_ms),
            func.avg(Transcription.latency_ms),
            func.sum(Transcription.transcribe_ms),
            func.sum(Transcription.duration_ms).filter(Transcription.transcribe_ms.isnot(None)),
        )
        avg_transcribe_ms, avg_latency_ms, timed_transcribe_ms, timed_duration_ms = _dictations(
            timing_query, start, end
        ).one()
    avg_rtf = timed_transcribe_ms / timed_duration_ms if timed_transcribe_ms and timed_duration_ms else None

    # Translate-before-inject: how often it ran, what it cost, how often it fell back.
    with session_factory() as session:
        tr_query = session.query(
            func.sum(Transcription.translated),
            func.avg(Transcription.translate_ms),
            func.count(Transcription.translate_error),
        )
        translated_count, avg_translate_ms, translate_failures = _dictations(tr_query, start, end).one()

    # Auto cleanup: how often the model's pass was used, and how it ended when it was not.
    with session_factory() as session:
        cl_query = session.query(Transcription.cleanup_status, func.count(), func.avg(Transcription.cleanup_ms))
        cleanup_rows = _dictations(cl_query, start, end).filter(Transcription.cleanup_status.isnot(None))
        cleanup_rows = cleanup_rows.group_by(Transcription.cleanup_status).all()
    cleanup_counts = {status: count for status, count, _ in cleanup_rows}
    timed = [(count, avg) for _, count, avg in cleanup_rows if avg is not None]
    timed_count = sum(count for count, _ in timed)
    avg_cleanup_ms = sum(count * avg for count, avg in timed) / timed_count if timed_count else None

    return {
        "total_transcriptions": total,
        "total_words": total_words,
        "avg_duration_ms": round(avg_duration_ms),
        "longest_duration_ms": max(r.duration_ms for r in rows),
        "longest_words": max(word_counts),
        "avg_wpm": round(avg_wpm, 1),
        "min_wpm": round(min(per_wpm), 1) if per_wpm else 0,
        "max_wpm": round(max(per_wpm), 1) if per_wpm else 0,
        "time_saved_minutes": round(time_saved_min, 1),
        "avg_transcribe_ms": round(avg_transcribe_ms) if avg_transcribe_ms is not None else None,
        "avg_latency_ms": round(avg_latency_ms) if avg_latency_ms is not None else None,
        "avg_rtf": round(avg_rtf, 2) if avg_rtf is not None else None,
        "translated_count": int(translated_count or 0),
        "avg_translate_ms": round(avg_translate_ms) if avg_translate_ms is not None else None,
        "translate_failures": int(translate_failures or 0),
        "cleanup_applied": cleanup_counts.get("applied", 0),
        "cleanup_unchanged": cleanup_counts.get("unchanged", 0),
        "cleanup_rejected": cleanup_counts.get("rejected", 0),
        "cleanup_timeouts": cleanup_counts.get("timeout", 0),
        "cleanup_failed": cleanup_counts.get("failed", 0),
        "cleanup_skipped": cleanup_counts.get("skipped", 0),
        "avg_cleanup_ms": round(avg_cleanup_ms) if avg_cleanup_ms is not None else None,
        **command_rows,
    }


_EMPTY_CLEANUP = {
    "cleanup_applied": 0,
    "cleanup_unchanged": 0,
    "cleanup_rejected": 0,
    "cleanup_timeouts": 0,
    "cleanup_failed": 0,
    "cleanup_skipped": 0,
    "avg_cleanup_ms": None,
}


_POLISH_TAGS = ("polish", "extension")


def _split_label(label: str) -> tuple[str, str]:
    """A stored command label ``[tag] detail`` as (tag, detail); the tag is the label itself when it has none."""
    tag, _, detail = label.removeprefix("[").partition("] ")
    return tag, detail


def _is_polish_label(label: str) -> bool:
    """Whether a command label belongs to polish on selected text (``[polish ...]``, ``[extension ...]``)."""
    return _split_label(label)[0].split(" ")[0] in _POLISH_TAGS


def _command_kind(label: str) -> str:
    """The kind a stored label stands for: ``[nexus] snap left x`` -> "snap left", ``[assistant] x`` -> "assistant"."""
    tag, detail = _split_label(label)
    if tag.split(" ")[0] == "nexus":  # "nexus failed" too: the command was recognised, it just did not run
        words = detail.lower().split()
        # Longest action first, so a two-word action ("snap left") is not taken for a shorter one.
        for action in sorted((a["action"] for a in NEXUS_ACTIONS), key=len, reverse=True):
            if words[: len(action.split())] == action.split():
                return action
        return words[0] if words else tag
    return tag


def _command_row_stats(session_factory: sessionmaker, start: str | None, end: str | None, top: int = 3) -> dict:
    """What the command rows say: polish on selected text, and the voice commands that were saved.

    One query feeds both. Polish attempts (a `polish_status`, or a `[polish ...]` / `[extension ...]` label) are
    counted by their own card; every other `COMMAND_APP` row is a voice command. A command row is saved
    whether or not the command worked, so the count is of commands recognised, not of commands that succeeded.
    Rows saved now are labelled `[command ...]`; they always carry a `polish_status`, which is what counts them.

    Polish rows from before `polish_status` existed carry only their label, and were saved only when the
    polish went through, so a `[polish] ...` or `[extension] ...` row without a status counts as applied or
    handled by an extension.
    """
    with session_factory() as session:
        query = session.query(Transcription.polish_status, Transcription.polish_ms, Transcription.text)
        query = _apply_date_filter(query, start, end, polish=True, commands=True).filter(
            Transcription.polish_status.isnot(None) | (Transcription.app == COMMAND_APP)
        )
        rows = query.all()
    counts = {"applied": 0, "extension": 0, "timeout": 0, "failed": 0}
    times = []
    kinds: Counter[str] = Counter()
    for status, ms, text in rows:
        if status is None and not _is_polish_label(text):
            kinds[_command_kind(text)] += 1
            continue
        if status is None:
            tag = _split_label(text)[0]
            status = "extension" if tag == "extension" else "applied" if tag == "polish" else None
        if status in counts:
            counts[status] += 1
        if status == "applied" and ms is not None:  # a timeout or failure says nothing about the model's speed
            times.append(ms)
    # Ties go by kind, so the card does not change between refreshes.
    ranked = sorted(kinds.items(), key=lambda item: (-item[1], item[0]))[:top]
    return {
        "polish_applied": counts["applied"],
        "polish_extension": counts["extension"],
        "polish_timeouts": counts["timeout"],
        "polish_failed": counts["failed"],
        "avg_polish_ms": round(sum(times) / len(times)) if times else None,
        "command_count": sum(kinds.values()),
        "top_commands": [{"kind": kind, "count": count} for kind, count in ranked],
    }


# The `level` of a "Speed by model" row that is polish on selected text, which has no cleanup level.
POLISH_LEVEL = "polish"


def _server_of(url: str | None) -> str | None:
    """The `host:port` of a stored server URL; never a user name, password, path or query that may be in it."""
    if not url:
        return None
    parts = urlsplit(url if "//" in url else f"//{url}")
    try:
        host, port = parts.hostname, parts.port
    except ValueError:  # an unreadable port
        return None
    if not host:
        return None
    return f"{host}:{port}" if port else host


def get_model_speed(session_factory: sessionmaker, *, start: str | None = None, end: str | None = None) -> list[dict]:
    """Per language model, server, level and transcription device: passes, the median time, the timeout share.

    From the stored rows only: a dictation whose cleanup sent a request to a model, and a polish attempt that
    did (an extension handled it: no model; a cleanup skipped while the model reloaded sent nothing and is
    ignored). Rows from
    before the model was stored have no `llm_model` and are left out. `level` is "light" / "medium" for cleanup
    and `POLISH_LEVEL` for polish; `server` is the `host:port` of the model's server, so one model name on two
    servers stays two rows; `device` is the transcription device ("cpu", "gpu", "remote") or None, and always
    None for polish, which never touches the transcriber. The time is the model's own, over the passes that got
    an answer (a timeout has none); `timeout_share` is timeouts over all passes, 0 to 1. Most passes first,
    ties by model, server, level, device.
    """
    with session_factory() as session:
        query = session.query(
            Transcription.llm_model,
            Transcription.llm_url,
            Transcription.cleanup_level,
            Transcription.transcribe_device,
            Transcription.cleanup_status,
            Transcription.cleanup_ms,
            Transcription.polish_status,
            Transcription.polish_ms,
        )
        rows = (
            _apply_date_filter(query, start, end, polish=True, commands=True)
            .filter(Transcription.llm_model.isnot(None))
            .all()
        )
    groups: dict[tuple[str, str | None, str, str | None], list] = {}
    for model, url, level, device, c_status, c_ms, p_status, p_ms in rows:
        if p_status is not None:
            level, status, ms, device = POLISH_LEVEL, p_status, p_ms, None
        elif c_status is not None:
            status, ms = c_status, c_ms
        else:
            continue
        if level is None or status == "skipped":  # a skipped pass sent no request: it says nothing about the model
            continue
        groups.setdefault((model, _server_of(url), level, device), []).append((status, ms))
    result = []
    for (model, server, level, device), passes in groups.items():
        times = [ms for status, ms in passes if ms is not None and status != "timeout"]
        result.append(
            {
                "model": model,
                "server": server,
                "level": level,
                "device": device,
                "count": len(passes),
                "median_ms": round(statistics.median(times)) if times else None,
                "timeout_share": sum(status == "timeout" for status, _ in passes) / len(passes),
            }
        )
    result.sort(key=lambda r: (-r["count"], r["model"], r["server"] or "", r["level"], r["device"] or ""))
    return result


# The device of a "Transcription speed by model" row whose dictation was saved before the device was stored.
UNKNOWN_DEVICE = "unknown"


def get_transcription_speed(
    session_factory: sessionmaker, *, start: str | None = None, end: str | None = None
) -> list[dict]:
    """Per transcription model and device: dictations, the median transcription time, the median real-time factor.

    Dictations only (no command or polish rows), from stored data: a row needs its `model` and its
    `transcribe_ms`, otherwise it is left out. A row from before the device was stored counts under
    `UNKNOWN_DEVICE`, so older history shows. The real-time factor is `transcribe_ms / duration_ms` per
    dictation (below 1 is faster than speaking); a dictation without duration has none and only counts and
    adds its time. Most dictations first, ties by model, device.
    """
    with session_factory() as session:
        query = session.query(
            Transcription.model,
            Transcription.transcribe_device,
            Transcription.transcribe_ms,
            Transcription.duration_ms,
        )
        rows = (
            _dictations(query, start, end)
            .filter(Transcription.model.isnot(None), Transcription.transcribe_ms.isnot(None))
            .all()
        )
    groups: dict[tuple[str, str], list[tuple[int, int]]] = {}
    for model, device, transcribe_ms, duration_ms in rows:
        groups.setdefault((model, device or UNKNOWN_DEVICE), []).append((transcribe_ms, duration_ms))
    result = []
    for (model, device), items in groups.items():
        factors = [ms / duration for ms, duration in items if duration > 0]
        result.append(
            {
                "model": model,
                "device": device,
                "count": len(items),
                "median_ms": round(statistics.median(ms for ms, _ in items)),
                "median_rtf": round(statistics.median(factors), 2) if factors else None,
            }
        )
    result.sort(key=lambda r: (-r["count"], r["model"], r["device"]))
    return result


def _speaker_count(words_json: str | None) -> int:
    """Distinct speakers in a stored `words` JSON; 0 when there is no word list or no speaker detection ran."""
    try:
        words = json.loads(words_json) if words_json else []
        return len({w["speaker"] for w in words if w.get("speaker") is not None})
    except (ValueError, TypeError, AttributeError):
        return 0


def get_upload_overview(session_factory: sessionmaker, *, start: str | None = None, end: str | None = None) -> dict:
    """File uploads (not meetings): count, audio hours, processing time, real-time factor and speakers.

    Uploads saved before processing time was measured still count and add their audio; only the timing
    averages leave them out. Speakers per upload averages over the uploads that had speaker detection.
    """
    with session_factory() as session:
        query = session.query(FileTranscription.duration_ms, FileTranscription.processing_ms, FileTranscription.words)
        query = _apply_date_filter(query, start, end, FileTranscription).filter(FileTranscription.kind == "upload")
        rows = query.all()

    timed = [r for r in rows if r.processing_ms is not None]
    processing_ms = sum(r.processing_ms for r in timed)
    timed_audio_ms = sum(r.duration_ms for r in timed)
    speakers = [n for n in (_speaker_count(r.words) for r in rows) if n]
    return {
        "upload_count": len(rows),
        "upload_audio_hours": round(sum(r.duration_ms for r in rows) / 3_600_000, 2),
        "avg_upload_processing_ms": round(processing_ms / len(timed)) if timed else None,
        "upload_rtf": round(processing_ms / timed_audio_ms, 2) if timed and timed_audio_ms else None,
        "avg_upload_speakers": round(sum(speakers) / len(speakers), 1) if speakers else None,
    }
