"""Tests for commands: resolving a spoken instruction, migrating the old presets, the starters and storage."""

from __future__ import annotations

from nexusvox.dictation.commands import resolve_instruction, unexpected_script
from nexusvox.storage.vocabulary import STARTER_COMMANDS, Command

PROMPT = Command("prompt engineer", "Rewrite this as a precise prompt for an AI assistant.")
FORMAL = Command("formelle Mail", "Schreib das als formelle E-Mail.", is_default=True)
PRESETS = [PROMPT, FORMAL]


def test_nothing_said_uses_the_default_preset():
    assert resolve_instruction("", PRESETS) == (FORMAL.instruction, "formelle Mail")


def test_nothing_said_without_a_default_is_the_built_in_instruction():
    assert resolve_instruction("  ", [PROMPT]) == ("", None)


def test_a_spoken_preset_name_uses_its_instruction():
    assert resolve_instruction("Prompt engineer.", PRESETS) == (PROMPT.instruction, "prompt engineer")


def test_close_spellings_and_german_names_match():
    assert resolve_instruction("prompt-engineer", PRESETS)[1] == "prompt engineer"
    assert resolve_instruction("Formelle Mail", PRESETS)[1] == "formelle Mail"


def test_words_after_the_name_are_added():
    instruction, name = resolve_instruction("formelle Mail, und halte es kurz", PRESETS)
    assert name == "formelle Mail"
    assert instruction == "Schreib das als formelle E-Mail.\nAlso: und halte es kurz"


def test_anything_else_is_the_instruction_as_spoken():
    assert resolve_instruction("make it shorter", PRESETS) == ("make it shorter", None)
    assert resolve_instruction("mach es kürzer", PRESETS) == ("mach es kürzer", None)


def test_a_slightly_misheard_name_still_selects_the_preset():
    brief = Command("Brief", "Make it brief.")
    assert resolve_instruction("Brif", [brief, PROMPT]) == ("Make it brief.", "Brief")
    assert resolve_instruction("Brief.", [brief, PROMPT])[1] == "Brief"
    assert resolve_instruction("Brif, und bitte höflich", [brief])[0] == "Make it brief.\nAlso: und bitte höflich"


# -- scripts ----------------------------------------------------------------------


def test_latin_text_in_either_language_is_expected():
    assert unexpected_script("Brief", PRESETS) is None
    assert unexpected_script("mach es kürzer, bitte", PRESETS) is None
    assert unexpected_script("", PRESETS) is None
    assert unexpected_script("123 ...", PRESETS) is None


def test_another_script_is_not_an_instruction():
    assert unexpected_script("Бриф.", PRESETS) == "CYRILLIC"
    assert unexpected_script("簡潔に", PRESETS) == "CJK"
    assert unexpected_script("Сделай короче please", PRESETS) == "CYRILLIC"


def test_a_few_foreign_letters_in_latin_text_are_tolerated():
    assert unexpected_script("make it shorter, Привет", PRESETS) is None


def test_a_preset_name_in_another_script_is_accepted_when_it_is_said():
    russian = Command("Бриф", "Сделай короче.")
    assert unexpected_script("Бриф.", [*PRESETS, russian]) is None
    assert unexpected_script("Бриф, и вежливо", [*PRESETS, russian]) is None
    assert unexpected_script("Бриф.", PRESETS) == "CYRILLIC"


def test_one_preset_in_a_script_does_not_open_that_script_for_other_text():
    russian = Command("Бриф", "Сделай короче.")
    assert unexpected_script("Сделай короче", [*PRESETS, russian]) == "CYRILLIC"


def test_latin_letters_whose_unicode_name_is_not_a_script_count_as_latin():
    for text in ("2ª", "µs", "Å", "K", "Ｂｒｉｅｆ", "Straße", "łódź"):  # Kelvin sign, Angstrom sign, fullwidth
        assert unexpected_script(text, PRESETS) is None, text


def test_japanese_text_is_one_script_including_the_prolonged_sound_mark():
    assert unexpected_script("コーヒー", PRESETS) == "KATAKANA"


# -- phrases and aliases -------------------------------------------------------------


def test_every_phrase_of_a_command_selects_it():
    shorter = Command("make shorter / mach kürzer", "Shorten it.")
    for spoken in ("make shorter", "Make shorter.", "mach kürzer", "Mach kuerzer", "mach kürzer, aber behalte Zahlen"):
        assert resolve_instruction(spoken, [shorter, PROMPT])[1] == "make shorter / mach kürzer", spoken
    assert resolve_instruction("mach kürzer, aber behalte Zahlen", [shorter])[0] == (
        "Shorten it.\nAlso: aber behalte Zahlen"
    )


def test_the_default_command_keeps_its_whole_name_in_the_history_label():
    default = Command("make shorter / mach kürzer", "Shorten it.", is_default=True)
    assert resolve_instruction("", [default]) == ("Shorten it.", "make shorter / mach kürzer")


def test_every_starter_is_found_by_its_english_phrase_and_its_german_alias():
    for starter in STARTER_COMMANDS:
        english, german = starter.phrases
        for spoken in (english, german):
            assert resolve_instruction(spoken, list(STARTER_COMMANDS))[1] == starter.name, spoken


def test_the_nine_starters_are_the_ones_the_ticket_names():
    assert [c.phrases[0] for c in STARTER_COMMANDS] == [
        "make shorter",
        "make longer",
        "bullet points",
        "fix grammar",
        "make formal",
        "make casual",
        "summarise it",
        "translate to English",
        "translate to German",
    ]
    assert all(len(c.phrases) == 2 for c in STARTER_COMMANDS)
    assert not any("polish" in c.instruction.lower() for c in STARTER_COMMANDS)  # a prompt never says "polish"


def test_a_different_word_in_a_starter_phrase_is_no_match():
    """`best_option` scores the whole phrase, so "translate to French" is close to "translate to English"."""
    starters = list(STARTER_COMMANDS)
    for spoken in (
        "translate to French",
        "translate to Italian",
        "übersetze ins Französische",
        "übersetze ins Italienische",
        "make it sharper",
        "make stronger",
        "make lower case",
        "make it formal",
    ):
        assert resolve_instruction(spoken, starters) == (spoken, None), spoken


def test_close_spellings_and_umlaut_spellings_of_a_whole_phrase_still_match():
    starters = list(STARTER_COMMANDS)
    for spoken, phrase in (
        ("summarize it", "summarise it"),
        ("fix grammer", "fix grammar"),
        ("bullet point", "bullet points"),
        ("mach kuerzer", "mach kürzer"),
        ("Translate to English, please", "translate to English"),
        ("übersetze ins englische", "übersetze ins Englische"),
    ):
        name = resolve_instruction(spoken, starters)[1]
        assert name is not None and phrase in name, spoken


def test_a_phrase_that_misses_still_lets_another_phrase_match():
    shorter, longer = Command("make shorter", "S."), Command("make longer / mach länger", "L.")
    assert resolve_instruction("mach länger", [shorter, longer])[1] == "make longer / mach länger"
    assert resolve_instruction("make loud", [shorter, longer]) == ("make loud", None)


# -- storage ----------------------------------------------------------------------


def _own(db):
    """The commands of a test: the starters are in every fresh database and stay out of the way."""
    starters = {c.name for c in STARTER_COMMANDS}
    return [c for c in db.list_commands() if c["name"] not in starters]


def test_commands_roundtrip_and_one_default(db):
    first = db.save_command(None, Command(" prompt   engineer ", " Rewrite it. ", is_default=True))
    assert first["name"] == "prompt engineer" and first["instruction"] == "Rewrite it." and first["is_default"]
    second = db.save_command(None, FORMAL)
    assert [c["is_default"] for c in _own(db)] == [True, False]  # sorted: formelle, prompt
    assert _own(db)[0]["id"] == second["id"]
    assert {"formelle Mail", "prompt engineer"} <= {c.name for c in db.get_commands()}


def test_commands_need_a_unique_phrase_and_an_instruction(db):
    saved = db.save_command(None, PROMPT)
    assert db.save_command(None, Command("", "x")) is None
    assert db.save_command(None, Command(" / ", "x")) is None
    assert db.save_command(None, Command("short", "  ")) is None
    assert db.save_command(None, Command("PROMPT ENGINEER", "other")) is None
    assert db.save_command(None, Command("other / prompt engineer", "other")) is None  # a phrase of another command
    assert db.save_command(None, Command("same / SAME", "x")) is None  # the same phrase twice
    assert db.save_command(999, Command("other", "x")) is None
    assert db.save_command(None, Command("rewrite as a formal business email", "x")) is None
    edited = db.save_command(saved["id"], Command("Prompt Engineer", "New text."))
    assert edited == {"id": saved["id"], "name": "Prompt Engineer", "instruction": "New text.", "is_default": False}
    assert db.delete_command(saved["id"]) and not db.delete_command(saved["id"])


def test_a_refused_command_says_why(db):
    db.save_command(None, PROMPT)
    why = lambda name, instruction="x", command_id=None: db.command_refusal(command_id, Command(name, instruction))  # noqa: E731
    assert "required" in why("") and "required" in why("short", "  ")
    assert "too long" in why("a" * 201)
    assert "5 words" in why("rewrite as a formal business email")
    assert "twice" in why("shorter / Shorter")
    assert 'phrase "Prompt Engineer" is already used by another command' in why("fresh / Prompt Engineer")
    assert "no longer exists" in why("other", command_id=999)
    assert why("fresh phrase") is None


def test_a_commands_aliases_are_tidied_and_each_may_be_a_phrase_of_its_own_only(db):
    saved = db.save_command(None, Command("  make   it  small/  mach klein ", "Shrink."))
    assert saved["name"] == "make it small / mach klein"
    assert db.save_command(None, Command("mach klein", "again")) is None


def test_command_phrases_clash_across_non_ascii_case(db):
    assert db.save_command(None, Command("über", "x")) is not None
    assert db.save_command(None, Command("ÜBER", "y")) is None
    db.save_command(None, Command("zeta", "z"))
    assert [c["name"] for c in _own(db)] == ["über", "zeta"]


# -- starters and the migration of the old presets ------------------------------------


def _database(tmp_path):
    from nexusvox.config import DatabaseConfig
    from nexusvox.storage.db import Database

    return Database(DatabaseConfig(path=str(tmp_path / "commands.db")))


def test_a_new_database_starts_with_the_nine_starters_and_no_default(tmp_path):
    db = _database(tmp_path)
    assert sorted(c.name for c in db.get_commands()) == sorted(c.name for c in STARTER_COMMANDS)
    assert not any(c.is_default for c in db.get_commands())


def test_a_deleted_or_edited_starter_stays_that_way_after_a_restart(tmp_path):
    db = _database(tmp_path)
    by_name = {c["name"]: c["id"] for c in db.list_commands()}
    db.delete_command(by_name["make longer / mach länger"])
    db.save_command(by_name["make casual / mach locker"], Command("make casual / mach locker", "Be relaxed."))

    again = _database(tmp_path)

    names = {c.name: c.instruction for c in again.get_commands()}
    assert len(names) == 8 and "make longer / mach länger" not in names
    assert names["make casual / mach locker"] == "Be relaxed."


def _database_with_presets(tmp_path, presets):
    """A database as an older version left it: a ``polish_presets`` table and no ``commands`` table."""
    import sqlite3

    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE polish_presets (id INTEGER PRIMARY KEY AUTOINCREMENT, name VARCHAR(100) NOT NULL UNIQUE,"
        " instruction TEXT NOT NULL, is_default BOOLEAN NOT NULL)"
    )
    con.executemany("INSERT INTO polish_presets (name, instruction, is_default) VALUES (?, ?, ?)", presets)
    con.commit()
    con.close()
    from nexusvox.config import DatabaseConfig
    from nexusvox.storage.db import Database

    return Database(DatabaseConfig(path=str(path))), path


def test_existing_presets_become_commands_once_with_their_default(tmp_path):
    db, path = _database_with_presets(
        tmp_path,
        [("prompt engineer", "Rewrite it as a prompt.", 0), ("formelle Mail", "Schreib formell.", 1)],
    )
    commands = {c.name: c for c in db.get_commands()}
    assert commands["prompt engineer"].instruction == "Rewrite it as a prompt."
    assert commands["formelle Mail"].is_default and not commands["prompt engineer"].is_default
    assert len(commands) == 2 + len(STARTER_COMMANDS)

    from nexusvox.config import DatabaseConfig
    from nexusvox.storage.db import Database

    again = Database(DatabaseConfig(path=str(path)))  # no second copy
    assert sorted(c.name for c in again.get_commands()) == sorted(commands)


def test_a_migrated_preset_beats_a_starter_with_the_same_phrase(tmp_path):
    db, _ = _database_with_presets(tmp_path, [("Make Shorter", "My own way of shortening.", 0)])
    commands = {c.name: c.instruction for c in db.get_commands()}
    assert commands["Make Shorter"] == "My own way of shortening."
    assert "make shorter / mach kürzer" not in commands
    assert len(commands) == len(STARTER_COMMANDS)  # 8 starters and the preset
    assert resolve_instruction("make shorter", db.get_commands())[0] == "My own way of shortening."


def test_a_migrated_default_preset_is_what_a_bare_tap_uses(tmp_path):
    db, _ = _database_with_presets(tmp_path, [("kürzer", "Mach den Text kürzer.", 1)])
    assert resolve_instruction("", db.get_commands()) == ("Mach den Text kürzer.", "kürzer")


def test_a_migrated_preset_name_with_a_slash_is_read_as_phrases_and_never_steals_a_phrase(tmp_path):
    db, _ = _database_with_presets(
        tmp_path,
        [
            ("formal", "My formal.", 0),
            ("email/formal", "My email.", 0),
            ("a / A", "Twice.", 0),
            ("Formal", "Duplicate of the first.", 0),
        ],
    )
    commands = {c.name: c.instruction for c in db.get_commands()}
    assert commands["formal"] == "My formal."
    assert commands["email"] == "My email."  # only the phrase nobody else has
    assert commands["a"] == "Twice."
    assert "email/formal" not in commands and "Formal" not in commands
    assert resolve_instruction("formal", db.get_commands())[0] == "My formal."
    assert resolve_instruction("email", db.get_commands())[0] == "My email."


def test_the_migration_log_counts_the_presets_it_added(tmp_path, caplog):
    import logging

    with caplog.at_level(logging.INFO, logger="nexusvox.db"):
        _database_with_presets(tmp_path, [("one", "1.", 0), ("ONE", "dup.", 0)])
    assert "Migrated 1 of 2 polish presets into commands" in caplog.text


# -- built-in commands the user still has ------------------------------------------------------------------------


def test_deleting_a_starter_removes_it_from_the_built_in_list_for_good(tmp_path):
    db = _database(tmp_path)
    by_name = {c["name"]: c["id"] for c in db.list_commands()}
    db.delete_command(by_name["make longer / mach länger"])
    expected = [c.name for c in STARTER_COMMANDS if not c.name.startswith("make longer")]
    assert db.list_starters() == expected
    assert _database(tmp_path).list_starters() == expected  # after a restart

    db.save_command(None, Command("make longer / mach länger", "My own."))  # adding by hand brings nothing back
    assert db.list_starters() == expected
    assert _database(tmp_path).list_starters() == expected


def test_an_edited_or_extended_starter_stays_in_the_built_in_list(tmp_path):
    db = _database(tmp_path)
    by_name = {c["name"]: c["id"] for c in db.list_commands()}
    db.save_command(by_name["bullet points / als Stichpunkte"], Command("bullet points / als Stichpunkte / test", "x"))
    db.save_command(by_name["make casual / mach locker"], Command("totally renamed", "Be relaxed."))
    assert db.list_starters() == [c.name for c in STARTER_COMMANDS]  # names shown in their original form
    assert _database(tmp_path).list_starters() == [c.name for c in STARTER_COMMANDS]


def test_with_every_starter_deleted_the_list_is_empty(tmp_path):
    db = _database(tmp_path)
    for command in db.list_commands():
        db.delete_command(command["id"])
    assert db.list_starters() == [] and _database(tmp_path).list_starters() == []


def _seeded_before_the_link_existed(tmp_path, rows):
    """A database seeded by an older version: a ``commands`` table without ``starter`` and the seeded flags set."""
    import sqlite3

    path = tmp_path / "seeded.db"
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE commands (id INTEGER PRIMARY KEY AUTOINCREMENT, name VARCHAR(200) NOT NULL UNIQUE,"
        " instruction TEXT NOT NULL, is_default BOOLEAN NOT NULL)"
    )
    con.execute("CREATE TABLE db_flags (key VARCHAR(50) PRIMARY KEY)")
    con.executemany("INSERT INTO commands (name, instruction, is_default) VALUES (?, ?, 0)", rows)
    con.executemany("INSERT INTO db_flags (key) VALUES (?)", [("commands_migrated",), ("commands_seeded",)])
    con.commit()
    con.close()
    from nexusvox.config import DatabaseConfig
    from nexusvox.storage.db import Database

    return Database(DatabaseConfig(path=str(path)))


def test_an_already_seeded_database_is_matched_to_the_starters_once(tmp_path):
    starters = {c.name: c for c in STARTER_COMMANDS}
    bullets = "bullet points / als Stichpunkte"
    rows = [
        (bullets + " / test", "Own wording."),  # extended: shares a phrase
        ("renamed completely", starters["make shorter / mach kürzer"].instruction),  # same instruction
        ("my own command", "Something else."),  # not a starter
    ]
    db = _seeded_before_the_link_existed(tmp_path, rows)
    assert db.list_starters() == ["make shorter / mach kürzer", bullets]  # the other seven count as deleted

    db.save_command(None, Command("make formal / mach förmlich", "Mine."))  # a hand-made command later: no revival
    assert _database_at(tmp_path / "seeded.db").list_starters() == ["make shorter / mach kürzer", bullets]


def _database_at(path):
    from nexusvox.config import DatabaseConfig
    from nexusvox.storage.db import Database

    return Database(DatabaseConfig(path=str(path)))


def test_a_database_whose_starter_column_cannot_be_added_still_starts_and_retries(tmp_path, monkeypatch):
    from nexusvox.storage.db import Database

    _seeded_before_the_link_existed(tmp_path, [("bullet points / als Stichpunkte", "x")])  # path is seeded.db
    path = tmp_path / "seeded.db"
    monkeypatch.setattr(Database, "_migrate", lambda self: None)  # the ALTER failed (database is locked)
    db = _database_at(path)  # must not raise
    assert isinstance(db, Database)
    monkeypatch.undo()
    assert _database_at(path).list_starters() == ["bullet points / als Stichpunkte"]  # next start links it
