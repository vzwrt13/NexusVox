"""Give every word of a transcript a time, also the ones the engine returned without one.

An engine's word list can differ from its text. NeMo, for example, writes a character the model has no token for as a
word of its own in the text ("R ⁇ D") but glues it to the next word in the list, so the list is one word short although
all the sound is timed. The text is what counts: `time_words` lines the list up with it and returns exactly the
text's words, in order. A word the list lacks gets a time estimated from its neighbours.

Pure functions on seconds from the start of one piece of audio; `file_transcribe` shifts the result to the file.
"""

from __future__ import annotations

import difflib
import math
import unicodedata
from collections import Counter

from .transcriber import Word

# How long an estimated word lasts at most, per character and as a whole: an estimate next to a long pause stays with
# its neighbour instead of filling the pause.
EST_CHAR_S = 0.08
EST_WORD_MIN_S = 0.1
EST_WORD_MAX_S = 1.5
# What NeMo writes for a character the model has no token for.
UNKNOWN_CHARACTER = "⁇"

_SENTENCE_END = (".", "!", "?", "\u2026")

_Entry = tuple[str, float, float]  # characters without spaces, start, end


def _flat(text: str) -> str:
    return "".join(text.split())


def _usable(word: Word, duration: float) -> bool:
    """Whether the times are real ones inside the audio (a second of rounding is allowed at its end)."""
    return (
        math.isfinite(word.start)
        and math.isfinite(word.end)
        and 0 <= word.start <= word.end
        and word.start <= duration + 1.0
        and bool(_flat(word.word))
    )


def has_timing(words: list[Word], duration: float) -> bool:
    """Whether at least one word has a usable time."""
    return any(_usable(w, duration) for w in words)


def is_complete(text: str, words: list[Word], duration: float) -> bool:
    """Whether `words` carry the whole `text` with usable times, so they can be used as they are."""
    return (
        len(words) >= len(text.split())
        and all(_usable(w, duration) for w in words if _flat(w.word))
        and _flat(text) == "".join(_flat(w.word) for w in words)
    )


def spread(tokens: list[str], start: float, end: float) -> list[Word]:
    """`tokens` one after the other over `start`..`end`, each with a share that fits its length."""
    total = sum(len(t) for t in tokens)
    words, done = [], 0
    for token in tokens:
        at = start + (end - start) * done / total
        done += len(token)
        until = start + (end - start) * done / total
        words.append(Word(token, at, min(until, at + EST_WORD_MAX_S)))
    return words


def _regroup(tokens: list[str], entries: list[_Entry]) -> list[tuple[Word, bool]]:
    """The times of `entries` on `tokens`, for two lists that hold the same characters but are split differently.
    True marks a word that begins or ends inside an entry: its time is a share of the entry's."""
    out = []
    index = used = 0  # the entry being read and how many of its characters are taken
    for token in tokens:
        first: float | None = None
        shared = used > 0
        until = 0.0
        need = len(token)
        while need:
            chars, start, end = entries[index]
            if first is None:
                first = start + (end - start) * used / len(chars)
            take = min(need, len(chars) - used)
            used += take
            need -= take
            until = start + (end - start) * used / len(chars)
            if used == len(chars):
                index, used = index + 1, 0
        out.append((Word(token, first or 0.0, until), shared or used > 0))
    return out


def time_words(
    text: str, words: list[Word], speech: tuple[float, float], duration: float
) -> tuple[list[Word], list[str]]:
    """Exactly the words of `text`, each with a time, and those of them whose time is an estimate.

    `words` is what the engine returned, with at least one usable time. `speech` is where the piece's speech starts
    and ends: the bounds for a first or last word without a time. Starts never step back.
    """
    tokens = text.split()
    entries: list[_Entry] = [(_flat(w.word), w.start, w.end) for w in words if _usable(w, duration)]
    placed: list[Word | None] = [None] * len(tokens)
    estimated = [False] * len(tokens)
    matcher = difflib.SequenceMatcher(None, tokens, [chars for chars, _, _ in entries], autojunk=False)
    for tag, a, b, c, d in matcher.get_opcodes():
        if tag == "equal" or (
            tag == "replace" and b - a == d - c
        ):  # the same number: the same words, written differently
            placed[a:b] = [Word(t, s, e) for t, (_, s, e) in zip(tokens[a:b], entries[c:d], strict=True)]
        elif tag == "replace":
            if "".join(tokens[a:b]) == "".join(chars for chars, _, _ in entries[c:d]):
                regrouped = _regroup(tokens[a:b], entries[c:d])
                placed[a:b] = [word for word, _ in regrouped]
                estimated[a:b] = [shared for _, shared in regrouped]
            else:
                placed[a:b] = spread(tokens[a:b], entries[c][1], max(e for _, _, e in entries[c:d]))
                estimated[a:b] = [True] * (b - a)
        # "delete": words without a time, filled below. "insert": timed words the text does not have.

    at = 0
    while at < len(tokens):
        if placed[at] is not None:
            at += 1
            continue
        stop = at
        while stop < len(tokens) and placed[stop] is None:
            stop += 1
        placed[at:stop] = _between(
            tokens[at:stop], placed[at - 1] if at else None, placed[stop] if stop < len(tokens) else None, speech
        )
        estimated[at:stop] = [True] * (stop - at)
        at = stop

    out: list[Word] = []
    for word in placed:
        start = max(word.start, out[-1].start) if out else word.start
        out.append(Word(word.word, start, max(word.end, start)))
    return out, [t for t, e in zip(tokens, estimated, strict=True) if e]


def _between(tokens: list[str], before: Word | None, after: Word | None, speech: tuple[float, float]) -> list[Word]:
    """Times for words between two timed neighbours (or the bounds of the speech), no longer than the words need.

    They follow the word before them, except those that start a new sentence: these lead up to the word after them, so
    a pause between two speakers is not bridged by the first word of the second one.
    """
    ends = [before is None or before.word.endswith(_SENTENCE_END), *(t.endswith(_SENTENCE_END) for t in tokens[:-1])]
    split = len(tokens)
    if any(ends):
        split = len(ends) - 1 - ends[::-1].index(True)  # from the last sentence start on
    low = before.end if before is not None else min(speech[0], after.start if after is not None else speech[0])
    high = after.start if after is not None else max(speech[1], low)
    if high < low:  # the engine let the word before run into the one after
        low = high = max(high, before.start if before is not None else 0.0)
    middle = min(high, low + _length(tokens[:split]))
    return [
        *spread(tokens[:split], low, middle),
        *spread(tokens[split:], max(middle, high - _length(tokens[split:])), high),
    ]


def _length(tokens: list[str]) -> float:
    """Seconds an estimate gives these words at most."""
    return sum(max(EST_WORD_MIN_S, len(t) * EST_CHAR_S) for t in tokens)


def token_kind(token: str) -> str:
    """What sort of word it is, for the log: never the word itself."""
    if UNKNOWN_CHARACTER in token:
        return "unknown character"
    categories = [unicodedata.category(c)[0] for c in token]
    if "N" in categories:
        return "number"
    return "punctuation" if all(c in "PS" for c in categories) else "other"


def describe_kinds(tokens: list[str]) -> str:
    """ "number 2, other 1": how many words there are of each kind."""
    return ", ".join(f"{kind} {count}" for kind, count in sorted(Counter(map(token_kind, tokens)).items()))
