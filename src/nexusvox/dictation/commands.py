"""Commands: spoken phrases that rewrite the selected text, kept in the dashboard under Settings > Commands.

Saying a command's phrase as the polish instruction ("make shorter") uses its stored instruction; words after
the phrase are added to it ("make shorter, and keep the numbers"). A command can answer to several phrases, told
apart by "/" in its name ("make shorter / mach kürzer"): the English phrase and a German alias. The default
command applies when the polish key is tapped without a word.
A spoken instruction in a script nobody here writes is a mishearing (`unexpected_script`), unless it names a command.
Phrases are the user's own, in their own language, so the bilingual rule is met by the starter commands
(`storage.vocabulary.STARTER_COMMANDS`) and by the user, as with snippets.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from collections import Counter

from ..snippets import SnippetOption, best_option
from ..storage.vocabulary import Command


def _script(ch: str) -> str:
    """The script of a letter: "LATIN", "CYRILLIC", "CJK", "KATAKANA", ...

    Latin-1 and Latin Extended-A/B (up to U+024F) are Latin without a lookup: their names are not
    script names (``ª`` is "FEMININE ORDINAL INDICATOR", ``µ`` "MICRO SIGN"). Compatibility forms
    (Kelvin sign, fullwidth letters) are folded first. Anything else is the first word of its Unicode
    name, with the Katakana-Hiragana mark counted as Katakana.
    """
    if ord(ch) < 0x250:
        return "LATIN"
    ch = unicodedata.normalize("NFKC", ch)[:1]
    if ord(ch) < 0x250:
        return "LATIN"
    try:
        word = unicodedata.name(ch).split()[0]
    except ValueError:
        return "UNKNOWN"
    return "KATAKANA" if word.startswith("KATAKANA") else word


def unexpected_script(spoken: str, commands: list[Command]) -> str | None:
    """The script of *spoken* when most of its letters are in one that is neither Latin nor a command's, else ``None``.

    The speech model detects the language itself and no language is sent to it, so a short
    instruction ("Brief") can come back in another script ("Бриф."). NexusVox speaks English and
    German, so Latin is expected. A foreign script is accepted only when the words are a saved
    command's phrase (`resolve_instruction` finds it): the phrases are the user's own words, but a
    Cyrillic command does not make every other Cyrillic text an instruction.
    """
    counts = Counter(_script(ch) for ch in spoken if ch.isalpha())
    foreign = {script: n for script, n in counts.items() if script != "LATIN"}
    if sum(foreign.values()) * 2 <= sum(counts.values()):
        return None
    if resolve_instruction(spoken, commands)[1] is not None:
        return None
    return max(foreign, key=lambda script: foreign[script])


# `best_option` scores a whole phrase at once, so one different word in a long phrase still passes ("translate to
# French" scores close to "translate to English"). A multi-word phrase is therefore also checked word by word.
MIN_WORD_SCORE = 0.85
_WORD = re.compile(r"[^\W_]+(?:['’][^\W_]+)*")
_TRANSLITERATION = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})


def _fold(word: str) -> str:
    """A word as compared: lower case, umlauts as ae/oe/ue/ss (a speech model writes either), no apostrophes."""
    return unicodedata.normalize("NFC", word).lower().translate(_TRANSLITERATION).replace("'", "").replace("’", "")


def _says_phrase(heard: str, phrase: str) -> bool:
    """Whether *heard* is *phrase*: for one word `best_option` has already judged it, for several every word must
    be there and close to its own counterpart, so a different word (a language, a tone) never passes."""
    wanted = _WORD.findall(phrase)
    if len(wanted) < 2:
        return True
    said = _WORD.findall(heard)
    return len(said) == len(wanted) and all(
        difflib.SequenceMatcher(a=_fold(a), b=_fold(b), autojunk=False).ratio() >= MIN_WORD_SCORE
        for a, b in zip(said, wanted, strict=True)
    )


def resolve_instruction(spoken: str, commands: list[Command]) -> tuple[str, str | None]:
    """The instruction for the model and the name of the command it came from, if any.

    Nothing said: the default command, or "" (polish then uses `polish.DEFAULT_INSTRUCTION`).
    A command phrase at the start is matched like a snippet option (`snippets.best_option`: case,
    spaces and hyphens ignored, close spellings accepted; a phrase of several words only when each of its words
    is heard, `_says_phrase`) and the words after it are added to its instruction.
    Anything else is the instruction as spoken.
    """
    spoken = spoken.strip()
    if not spoken:
        default = next((c for c in commands if c.is_default), None)
        return (default.instruction, default.name) if default else ("", None)
    by_phrase = {phrase: c for c in commands for phrase in c.phrases}
    options = [SnippetOption(phrase, phrase) for phrase in by_phrase]
    match = None
    while options:
        found = best_option(spoken, tuple(options))
        if found is None:
            break
        if _says_phrase(spoken[: found[1]], found[0]):
            match = found
            break
        options = [o for o in options if o.text != found[0]]  # another phrase may still fit
    if match is None:
        return spoken, None
    command = by_phrase[match[0]]
    rest = spoken[match[1] :].strip(" ,.:;!?")
    return (f"{command.instruction}\nAlso: {rest}" if rest else command.instruction), command.name
