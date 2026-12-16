"""Give every word of a transcript a time, also the ones the engine returned without one.

An engine's word list can differ from its text. NeMo, for example, writes a character the model has no token for as a
word of its own in the text ("R ⁇ D") but glues it to the next word in the list, so the list is one word short although
all the sound is timed. The text is what counts: `time_words` lines the list up with it and returns exactly the
text's words, in order. A word the list lacks gets a time estimated from its neighbours.

Pure functions on seconds from the start of one piece of audio; `file_transcribe` shifts the result to the file.
"""

from __future__ import annotations

import math
import re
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


def _key(token: str) -> str:
    """A word without case and punctuation: the same for two spellings of one word."""
    return re.sub(r"\W+", "", token.casefold())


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


def _align(tokens: list[str], entries: list[_Entry]) -> list[int | None]:
    """Where each of `tokens` starts in the entries' joined characters, or None for one they do not hold.

    As many characters as possible are matched, in order, a token always as a whole; it may take part of an entry or
    run over several. An entry is used up completely or not at all, so no token lands inside a word it is not.
    """
    chars = "".join(text for text, _, _ in entries)
    after: dict[int, int] = {}  # start of an entry -> start of the next one
    at = 0
    for text, _, _ in entries:
        after[at] = at + len(text)
        at += len(text)
    size = len(chars)
    dead = -1  # an entry was begun and cannot be finished
    best = [[dead] * (size + 1) for _ in range(len(tokens) + 1)]  # characters matched from (token, position) on
    for i in range(len(tokens), -1, -1):
        row = best[i]
        for p in range(size, -1, -1):
            score = 0 if i == len(tokens) and p == size else dead
            if i < len(tokens):
                score = best[i + 1][p]
                if chars.startswith(tokens[i], p) and best[i + 1][p + len(tokens[i])] != dead:
                    score = max(score, len(tokens[i]) + best[i + 1][p + len(tokens[i])])
            if p in after:
                score = max(score, row[after[p]])
            row[p] = score
    found: list[int | None] = []
    p = 0
    for i, token in enumerate(tokens):
        while True:
            matched = chars.startswith(token, p) and best[i + 1][p + len(token)] != dead
            if matched and best[i][p] == len(token) + best[i + 1][p + len(token)]:
                found.append(p)
                p += len(token)
                break
            if best[i][p] == best[i + 1][p]:
                found.append(None)
                break
            p = after[p]
    return found


def time_words(
    text: str, words: list[Word], speech: tuple[float, float], duration: float
) -> tuple[list[Word], list[str]]:
    """Exactly the words of `text`, each with a time, and those of them whose time is an estimate.

    `words` is what the engine returned, with at least one usable time. `speech` is where the piece's speech starts
    and ends: the bounds for a first or last word without a time. A word the engine timed keeps that time, whatever is
    missing around it. Starts never step back.
    """
    tokens = text.split()
    entries: list[_Entry] = [(_flat(w.word), w.start, w.end) for w in words if _usable(w, duration)]
    edges = [0]  # where each entry starts in the joined characters, and where the last one ends
    times: list[tuple[float, float]] = []  # of every character: an entry's time is shared by its characters
    for chars, start, end in entries:
        step = (end - start) / len(chars)
        times += [(start + step * n, start + step * (n + 1)) for n in range(len(chars))]
        edges.append(edges[-1] + len(chars))
    whole = set(edges)

    found = _align(tokens, entries)
    placed: list[Word | None] = [None] * len(tokens)
    estimated = [True] * len(tokens)
    for i, (token, at) in enumerate(zip(tokens, found, strict=True)):
        if at is not None:
            placed[i] = Word(token, times[at][0], times[at + len(token) - 1][1])
            estimated[i] = at not in whole or at + len(token) not in whole

    at = 0
    while at < len(tokens):
        if placed[at] is not None:
            at += 1
            continue
        stop = at
        while stop < len(tokens) and placed[stop] is None:
            stop += 1
        low = found[at - 1] + len(tokens[at - 1]) if at else 0
        high = found[stop] if stop < len(tokens) else edges[-1]
        # Timed entries the text spells differently ("twenty" for "20"): they are these words.
        unused = [entry for entry, start in zip(entries, edges, strict=False) if low <= start < high]
        if len(unused) == stop - at:
            placed[at:stop] = [Word(t, s, e) for t, (_, s, e) in zip(tokens[at:stop], unused, strict=True)]
            estimated[at:stop] = [_key(t) != _key(c) for t, (c, _, _) in zip(tokens[at:stop], unused, strict=True)]
        elif unused:
            placed[at:stop] = spread(tokens[at:stop], unused[0][1], max(end for _, _, end in unused))
        else:
            before = placed[at - 1] if at else None
            after = placed[stop] if stop < len(tokens) else None
            placed[at:stop] = _between(tokens[at:stop], before, after, speech)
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


def guess_note(pieces: int, of: int, seconds: float) -> str:
    """The stored warning about pieces whose words have no time at all, only an even share of their piece's speech."""
    length = f"{seconds:.0f} s" if seconds < 90 else f"{seconds / 60:.0f} min"
    return (
        f"{pieces} of {of} piece(s) of audio ({length}) came back without word times. "
        "Their words are placed by a guess, so their order and speakers can be wrong there."
    )


def describe_kinds(tokens: list[str]) -> str:
    """ "number 2, other 1": how many words there are of each kind."""
    return ", ".join(f"{kind} {count}" for kind, count in sorted(Counter(map(token_kind, tokens)).items()))
