"""Dashboard API: the correction dictionary and the rewrite commands."""

from __future__ import annotations

from ..storage.vocabulary import MAX_COMMAND_NAME_WORDS, STARTER_COMMANDS, Command
from .api_base import DashboardState


class VocabularyMixin(DashboardState):
    """Dictionary entries, commands and the suggestions learned from edits."""

    # ---- Correction dictionary ---------------------------------------------

    def get_dictionary(self) -> dict:
        return {"entries": self._db.list_dictionary() if self._db else []}

    def add_dictionary_entry(self, wrong: str, right: str) -> dict:
        if self._db is None:
            return {"ok": False, "error": "DB not available"}
        entry = self._db.add_dictionary_entry(wrong, right)
        if entry is None:
            return {"ok": False, "error": "Both fields are required"}
        return {"ok": True, "entry": entry}

    def delete_dictionary_entry(self, entry_id: int) -> dict:
        if self._db is None:
            return {"ok": False, "error": "DB not available"}
        return {"ok": self._db.delete_dictionary_entry(entry_id)}

    def get_dictionary_suggestions(self) -> dict:
        return {"suggestions": self._db.list_dictionary_suggestions() if self._db else []}

    def accept_dictionary_suggestion(self, suggestion_id: int) -> dict:
        if self._db is None:
            return {"ok": False, "error": "DB not available"}
        entry = self._db.accept_dictionary_suggestion(suggestion_id)
        if entry is None:
            return {"ok": False, "error": "Suggestion not found"}
        return {"ok": True, "entry": entry}

    def delete_dictionary_suggestion(self, suggestion_id: int) -> dict:
        if self._db is None:
            return {"ok": False, "error": "DB not available"}
        return {"ok": self._db.delete_dictionary_suggestion(suggestion_id)}

    # ---- Commands ----------------------------------------------------------

    def get_commands(self) -> dict:
        return {
            "commands": self._db.list_commands() if self._db else [],
            "starters": [c.name for c in STARTER_COMMANDS],
        }

    def save_command(self, name: str, instruction: str, is_default: bool, command_id: int | None) -> dict:
        """Add a command, or change the one with ``command_id``. Read on every polish, so this is live."""
        if self._db is None:
            return {"ok": False, "error": "DB not available"}
        saved = self._db.save_command(command_id, Command(name, instruction, is_default))
        if saved is None:
            return {
                "ok": False,
                "error": f"A phrase (up to {MAX_COMMAND_NAME_WORDS} words, not used by another command) "
                "and an instruction are required",
            }
        return {"ok": True, "command": saved}

    def delete_command(self, command_id: int) -> dict:
        if self._db is None:
            return {"ok": False, "error": "DB not available"}
        return {"ok": self._db.delete_command(command_id)}
