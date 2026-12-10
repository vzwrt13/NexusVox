"""The plain records of the vocabulary tables: dictionary entries and rewrite commands.

They live here, not next to the code that applies them, so the database needs nothing from `dictation/`.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..snippets import MAX_NAME_WORDS

# A spoken phrase is matched on its first words only (`snippets.best_option`); a longer one never matches in full.
MAX_COMMAND_NAME_WORDS = MAX_NAME_WORDS
# The whole "When I say" field, all phrases together (the `commands.name` column holds 200).
MAX_COMMAND_NAME_LENGTH = 200

# A command's "When I say" field holds one or more phrases, told apart by this mark ("make shorter / mach kürzer").
PHRASE_SEPARATOR = "/"


@dataclass(frozen=True)
class DictionaryEntry:
    wrong: str
    right: str


@dataclass(frozen=True)
class Command:
    """A spoken phrase and the instruction it stands for. ``name`` may list several phrases (`phrases`)."""

    name: str
    instruction: str
    is_default: bool = False

    @property
    def phrases(self) -> list[str]:
        """Every phrase that selects this command: the parts of ``name`` around ``/``, blanks dropped."""
        return phrase_list(self.name)


def phrase_list(name: str) -> list[str]:
    """The phrases of a "When I say" field: ``"make shorter / mach kürzer"`` is two, ``"fix grammar"`` one."""
    return [" ".join(part.split()) for part in name.split(PHRASE_SEPARATOR) if part.strip()]


# The commands a database starts with, seeded once (`Database._seed_starter_commands`): the user edits and deletes
# them like their own. English phrase and German alias in one name; the instruction is the model's prompt (the
# answer follows the language of the selected text, so it is written once, in English).
STARTER_COMMANDS: tuple[Command, ...] = (
    Command(
        "make shorter / mach kürzer",
        "Shorten this text. Keep the meaning and the key facts, drop filler and repetition.",
    ),
    Command(
        "make longer / mach länger",
        "Expand this text with more detail and a fuller explanation. Keep the meaning and the tone.",
    ),
    Command(
        "bullet points / als Stichpunkte",
        "Turn this text into a short list of bullet points, one idea per point.",
    ),
    Command(
        "fix grammar / korrigiere Grammatik",
        "Correct spelling, grammar and punctuation. Change nothing else: keep the wording and the tone.",
    ),
    Command(
        "make formal / mach förmlich",
        "Rewrite this text in a formal, professional tone. Keep the meaning.",
    ),
    Command(
        "make casual / mach locker",
        "Rewrite this text in a relaxed, friendly, casual tone. Keep the meaning.",
    ),
    Command(
        "summarise it / fass zusammen",
        "Summarise this text in a few sentences. Keep the key points.",
    ),
    Command(
        "translate to English / übersetze ins Englische",
        "Translate this text into English.",
    ),
    Command(
        "translate to German / übersetze ins Deutsche",
        "Translate this text into German.",
    ),
)


def normalize_phrase(phrase: str) -> str:
    return " ".join(phrase.split())


def usage_key(wrong: str) -> str:
    """The key under which an entry's applications are counted: its ``wrong`` phrase, whitespace and case folded."""
    return normalize_phrase(wrong).lower()
