"""Optional extensions, discovered through Python entry points.

An installed package registers an `Extension` under the `nexusvox.extensions` entry-point group:

    [project.entry-points."nexusvox.extensions"]
    my_extension = "my_package:MyExtension"

The entry point may name an `Extension` subclass, an instance, or a zero-argument function returning one.
NexusVox loads every extension once at start. An extension that cannot be imported, targets an
another `API_VERSION`, is built wrongly or raises in a hook is logged and skipped; it never stops the app.
With no extension installed nothing changes. The hooks are documented in docs/EXTENSIONS.md.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from importlib.metadata import entry_points
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from xml.etree import ElementTree

from .system.logsetup import Text
from .transcription.transcriber import Word

if TYPE_CHECKING:
    from flask import Blueprint

    from .storage.models import FileTranscription

logger = logging.getLogger(__name__)

# Bumped on a change that breaks existing extensions; an additive change keeps it.
API_VERSION = 1
ENTRY_POINT_GROUP = "nexusvox.extensions"
# Developer switch: exactly "1" starts the app without any entry-point extension (docs/EXTENSIONS.md).
DISABLE_ENV_VAR = "NEXUSVOX_NO_EXTENSIONS"
# The reserved `name` of the NexusVox Pro extension: the core never imports it, it only reads `pro_licensed()`.
PRO_EXTENSION_NAME = "nexusvox-pro"
# How long a dictation or selection hook may take before its result is dropped and the text stays as it was.
HOOK_TIMEOUT_S = 3.0
# The same limit for the dictation hooks on a PC without an NVIDIA GPU, where the local language model is slow
# (`dictation_hook_timeout_s`). Every other caller keeps `HOOK_TIMEOUT_S`.
HOOK_TIMEOUT_CPU_S = 6.0
# A selection command may wait for a local language model; nobody types meanwhile and the core polish allows longer.
SELECTION_COMMAND_TIMEOUT_S = 15.0
# Extra time per text for `display_text`, which is called for every cue of a subtitle export.
DISPLAY_TEXT_S = 0.01
# The longest `SettingsPage.icon` sent to the dashboard: far more than a 16 px glyph needs.
MAX_ICON_CHARS = 8192

_ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]*")
_SUFFIX_PATTERN = re.compile(r"\.[A-Za-z0-9][A-Za-z0-9._-]*")
_MIMETYPE_PATTERN = re.compile(r"[\w.+-]+/[\w.+-]+(; ?charset=[\w-]+)?")
# The core's own Settings pages, by the name their address carries (`#settings/<name>`): a `SettingsPage` may add a
# section to one of them (`section_of`). A test keeps this in step with index.html.
CORE_SETTINGS_PAGES = (
    "dictation",
    "vocabulary",
    "commands",
    "text-polish",
    "models",
    "meetings",
    "privacy",
    "advanced",
)


@dataclass(frozen=True)
class FileTranscript:
    """A stored file transcription, as the hooks receive it. Read-only: the extension keeps its own results."""

    id: int
    text: str  # as transcribed (with `Speaker N:` paragraphs when speaker detection ran)
    language: str
    duration_ms: int
    original_filename: str
    model: str | None = None
    created_at: str | None = None  # ISO 8601
    cleaned_text: str | None = None  # the LLM-cleaned version, when text cleanup ran and changed something
    cleanup_level: str | None = None
    words: tuple[Word, ...] = ()  # per-word timing in seconds; empty when the engine reported none
    # "upload" for a file, "meeting" for a two-track recording (speaker 1 is the microphone, 2 and up the system
    # audio). Added without an API_VERSION bump: a hook that ignores it keeps working.
    kind: str = "upload"
    # Names that replace "Speaker N" in `text`, by speaker number (a meeting names its own voice). Also additive.
    speaker_names: dict[int, str] = field(default_factory=dict)
    # The name the user gave the row, if any; `original_filename` stays the file or meeting folder name. Also additive.
    title: str | None = None
    # An upload's audio as a 16 kHz mono 16-bit WAV, set only while `on_file_transcribed` runs for an upload (it is
    # `None` for a meeting and in every later view of the row). The file is deleted when the hooks have returned
    # (the copy the core may keep for playback is another file): read it inside the hook; do not keep the path or
    # copy the audio unless the user asked for that. Also additive.
    audio_path: Path | None = None
    # True when the speaker detection request for this transcription succeeded, so one speaker (or none) is what the
    # GPU server heard; False when detection was not wanted, unavailable, skipped or failed. Set only for
    # `on_file_transcribed`: it is not stored, so every later view of the row says False. Also additive.
    speaker_detection_ran: bool = False

    @property
    def best_text(self) -> str:
        """The cleaned text when there is one, else the transcript as transcribed."""
        return self.cleaned_text or self.text


def _speaker_names_from_json(raw: str | None) -> dict[int, str]:
    try:
        return {int(number): str(name) for number, name in json.loads(raw or "{}").items()}
    except (ValueError, TypeError, AttributeError):
        return {}


def file_transcript_from_record(record: FileTranscription) -> FileTranscript:
    """The hook view of a `file_transcriptions` row. `audio_path` and `speaker_detection_ran` are not stored and
    keep their defaults: the job that made the row sets them.
    """
    words: list[Word] = []
    if record.words:
        try:
            words = [
                Word(w["word"], float(w["start"]), float(w["end"]), w.get("speaker")) for w in json.loads(record.words)
            ]
        except (ValueError, KeyError, TypeError):
            logger.warning("Word timings of file transcription %s are unreadable; passing none on", record.id)
    return FileTranscript(
        id=record.id,
        text=record.text,
        language=record.language,
        duration_ms=record.duration_ms,
        original_filename=record.original_filename,
        model=record.model,
        created_at=record.created_at.isoformat() if record.created_at else None,
        cleaned_text=record.cleaned_text,
        cleanup_level=record.cleanup_level,
        words=tuple(words),
        kind=record.kind or "upload",
        speaker_names=_speaker_names_from_json(record.speaker_names),
        title=record.title,
    )


@dataclass(frozen=True)
class ActiveApp:
    """The app that has the focus: where a dictation is about to be typed, or whose selection is rewritten."""

    process: str = ""  # executable file name, e.g. `Code.exe`; empty when it could not be read
    title: str = ""  # the window title; empty when it could not be read


@dataclass(frozen=True)
class DashboardPanel:
    """An extra dashboard tab.

    `static_dir` is served at `/ext/<id>/`; the browser loads `/ext/<id>/<script>`, which registers a render
    function with `NexusVoxExt.registerPanel("<id>", container => ...)`. `blueprint` (optional) is mounted at
    `/api/ext/<id>/`, so its routes are the panel's backend. `recording_script` (optional, also in `static_dir`)
    is loaded when the dashboard's Recordings tab opens, so it can add tabs to the recording detail pane with
    `NexusVoxExt.registerRecordingTab`; keep it light, it runs whether or not the panel's own tab is ever opened.
    `badge` (optional, e.g. "Pro") is a small label next to the tab's title.

    `icon` (optional) is the tab's icon in the sidebar, as inline SVG markup like `SettingsPage.icon`: the same
    checks (well-formed SVG, at most `MAX_ICON_CHARS`), the same rendering as an image. Without one, or with one
    that cannot be drawn (a warning is logged; the tab stays), the tab keeps its dot. `last` asks for the tab to
    stand at the end of the sidebar's main group, after the tabs of other extensions whatever the registration
    order; tabs that both ask keep their registration order.
    """

    id: str  # lower-case letters, digits, `-` and `_`; unique across all extensions
    title: str
    static_dir: Path
    script: str = "panel.js"
    blueprint: Blueprint | None = None
    recording_script: str | None = None
    badge: str = ""
    icon: str = ""  # optional inline SVG; empty shows the dot
    last: bool = False  # True: at the end of the sidebar's main group


@dataclass(frozen=True)
class SettingsPage:
    """An extra page under Settings, or a section on one of the core's Settings pages.

    `static_dir` is served at `/ext/<id>/`; the browser loads `/ext/<id>/<script>` when the page is first shown (a
    section: when its core page is) or when the user first searches Settings, and the script registers a render
    function with `NexusVoxExt.registerSettingsPage("<id>", container => ...)` (it may be async), which then draws
    the page once. `blueprint` (optional) is mounted at `/api/ext/<id>/`. The page is addressed as
    `#settings/ext-<id>`. With `section_of` (a name of `CORE_SETTINGS_PAGES`) there is no page of its own: the
    content is a section, headed by `title`, at the end of that core page.

    `icon` is the page's icon in the Settings navigation and next to its heading, as inline SVG markup like the
    core's own (`<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">...</svg>`). The dashboard draws it as
    an image, so scripts, event handlers and external files in it do nothing. An icon that is not well-formed SVG,
    not a string or longer than `MAX_ICON_CHARS` leaves the default dot; the page stays. A section has no
    navigation entry, so its icon is not used.
    """

    id: str  # same rules as `DashboardPanel.id`; panels and Settings pages share one set of ids
    title: str
    static_dir: Path
    script: str = "settings.js"
    blueprint: Blueprint | None = None
    badge: str = ""  # optional small label next to the title, e.g. "Pro"
    section_of: str = ""
    icon: str = ""  # optional inline SVG; empty shows the dot of an extension entry


@dataclass(frozen=True)
class ExportTarget:
    """A way to export a stored file transcription, offered in the Export menu of the Recordings tab."""

    id: str  # same rules as `DashboardPanel.id`
    label: str  # shown on the download link
    extension: str  # file name suffix with the dot, e.g. `.docx`
    mimetype: str
    export: Callable[[FileTranscript], bytes | str]
    # Optional, per upload: True/None offers the link; any other falsy answer (False, 0, ...) greys it out;
    # a string greys it out with that text as the tooltip. A dict shows a state instead: `{"pending": "<label>"}`
    # (label with a spinner; the dashboard keeps refreshing until it is gone) or `{"error": "<reason>", "retry":
    # "<upload action id>"}` (the reason plus a Retry button that runs that action). Called while the Upload list
    # is built, so keep it cheap.
    available: Callable[[int], bool | str | dict | None] | None = None
    # Optional, where the Export menu puts the entry: one row per `group`, the entries of a group as format chips on
    # that row (the chip shows `extension`'s last part in capitals, e.g. `.speakers.docx` is DOCX). `"transcript"`,
    # `"subtitles"` and `"speakers"` are the rows the core knows (label, hint and icon come with them); any other
    # string opens a row of its own, titled `group_label` (else the target's `label`) with the one-line `hint`
    # under it. Without a group the entry gets a row of its own. Additive: older dashboards ignore all three.
    group: str = ""
    group_label: str = ""
    hint: str = ""


@dataclass(frozen=True)
class UploadAction:
    """A button on an upload's result card.

    Either `endpoint` (the browser POSTs to it; `{id}` stands for the upload id; it answers JSON, `error` or
    `note`/`message` is shown) or `panel` (the id of one of the extension's own panels: its script registers
    `NexusVoxExt.registerUploadAction("<id>", (upload, button) => ...)`).
    """

    id: str  # same rules as `DashboardPanel.id`
    label: str
    endpoint: str = ""  # an absolute path on this server, e.g. `/api/ext/my-tab/summarise/{id}`
    panel: str = ""
    # Optional, per upload, with the same answers as `ExportTarget.available`: a falsy answer or a string greys the
    # button out (the string is its tooltip); a dict shows a pending or failed state. Called while the Upload list
    # is built, so keep it cheap.
    available: Callable[[int], bool | str | dict | None] | None = None


class Extension:
    """Base class of an extension. Override what you need; every hook has a no-op default."""

    name: str = ""  # required: shown in logs and results, must be unique
    version: str = ""
    # Required, and deliberately without a default: a literal such as `api_version = 1`, the API this extension
    # was written for. A default of API_VERSION would be inherited as the new value after a bump.
    api_version: int | None = None

    def on_file_transcribed(self, transcript: FileTranscript) -> dict[str, Any] | None:
        """Post-process a file upload that was transcribed and stored.

        Runs on the upload's worker thread, after the save, so a slow hook delays the end of the job but
        cannot lose the transcript. Return a JSON-serialisable dict to add it to the job's result under
        `extensions[<name>]`; a `note` string in it is also shown as a note. Return None to add nothing.

        For an upload, `transcript.audio_path` is the audio (16 kHz mono 16-bit WAV). The path is valid only while
        this hook runs: the core deletes the file afterwards. Whether the core keeps a playable copy of its own is
        the user's setting (`[meeting].store_audio`); that copy is not this path. Do not keep the path, and do not
        copy the audio, unless the user asked you to. It is `None` for a meeting recording.
        """
        return None

    def on_command(self, text: str, app: ActiveApp) -> tuple[str, bool] | None:
        """Consume a dictation as a command (a spoken action) instead of letting it be typed.

        *text* is the transcript as spoken (nothing of the text pipeline has run). Return None when it is not
        this extension's command. Otherwise return `(label, opened)`: the core saves the dictation under *label*
        (e.g. `[nexus] open <target>`), types nothing, and plays the error cue when *opened* is False (the command
        was recognised but failed). Called before the core's own commands (but after "nexus flag", which the core
        handles first when `[experimental].flag_command` is on), so an extension can take over a phrase; the first
        extension that answers wins. Several extensions run in entry-point order and, together with `on_dictation`,
        share one `HOOK_TIMEOUT_S` per dictation. A hook that is too slow or raises is skipped and the dictation is
        typed, so do the action itself quickly (or on a thread of your own). Never called for a phone (remote-mic)
        dictation.
        """
        return None

    def protect(self, text: str, app: ActiveApp) -> tuple[str, Callable[[str], str | None]] | None:
        """Shield parts of a dictation from the text pipeline, and put them back at its end.

        Called with the transcript after the correction dictionary and before voice commands, cleanup and
        translation, for a dictation typed on this PC and for a phone (remote-mic) one; for the phone *app* is an
        empty `ActiveApp`. Return None to leave the text alone. Otherwise return `(protected, restore)`: the
        pipeline works on *protected* (e.g. a trigger phrase swapped for a placeholder that cleanup and the
        translator leave alone), and at the end calls `restore(text)` on the text to type and on the text to save.
        `restore` returns the final text, or None when it cannot (e.g. the translator dropped a placeholder); the
        core then runs the dictation again without any `protect`. A hook that raises, is too slow or answers
        anything else is skipped and the dictation goes through unprotected. Several extensions run in entry-point
        order, each seeing the previous one's *protected* text; their `restore` calls run in reverse order. The
        `protect` and `restore` calls share the dictation's `HOOK_TIMEOUT_S` with `on_command` and `on_dictation`.
        """
        return None

    def on_dictation(self, text: str, app: ActiveApp) -> str | None:
        """Change a dictation just before it is typed into *app*.

        *text* is what would be typed (dictionary, voice commands, cleanup and translation are done).
        Return the text to type instead, or None to leave it. Blocking is fine (it runs off the UI and
        hotkey threads) but a hook that takes longer than `HOOK_TIMEOUT_S` is ignored. Several extensions run
        in the order of their entry-point names, each seeing the previous one's result.
        """
        return None

    def on_selection_command(self, selection: str, command: str, app: ActiveApp) -> str | None:
        """Handle a spoken command on the selected text (the polish key, see docs/EXTENSIONS.md).

        Return the replacement for *selection*, or None when this extension does not know *command*; the
        first extension that returns text wins and the core pastes it over the selection. When none does,
        the built-in language-model polish runs as before.
        """
        return None

    def expand_instruction(self, instruction: str, app: ActiveApp) -> str | None:
        """Rewrite the polish instruction just before it goes to the language model.

        *instruction* is what the model would be told: the spoken words, or the command's instruction once a command
        phrase is resolved (`commands.resolve_instruction`). Return the instruction to send instead, or None
        to leave it (an empty answer is ignored). Runs only when no `on_selection_command` extension handled the
        command. Several extensions run in entry-point order, each seeing the previous result; one that raises,
        answers with something that is not a string or is too slow is logged and skipped, and the polish runs with
        the instruction as it was.
        """
        return None

    def polish_result(self, result: str, app: ActiveApp, model: str) -> str | None:
        """Change the language model's polish result just before it is pasted over the selection.

        *result* is what the model answered, *app* the window the polish was started in and *model* the name of the
        model that answered (`[llm]` model of the polish task). Return the text to paste instead, or None to leave
        it (an empty answer is ignored). Runs only when the model polished, not when an `on_selection_command`
        extension handled the command. Several extensions run in entry-point order, each seeing the previous result;
        one that raises, answers with something that is not a string or is too slow is logged and skipped.
        """
        return None

    def display_text(self, transcript: FileTranscript, text: str) -> str | None:
        """Change a transcript text the core shows or exports for a stored upload or meeting.

        *text* is the upload's transcript, its cleaned version, or a subtitle cue (`Speaker 1: ...`); it is
        called once per text, for the Recordings tab and the built-in TXT, SRT and VTT exports. Return the text to
        show instead (e.g. with `Speaker 1` replaced by a name), or None to leave it. The stored transcript
        never changes. Several extensions run in entry-point order, each seeing the previous result; one that
        raises, answers with something that is not a string, or is too slow (`HOOK_TIMEOUT_S`) is skipped.
        """
        return None

    def speaker_note(self, transcript: FileTranscript, note: str) -> str | None:
        """Change or drop the note that says why the speakers of a stored recording were not told apart.

        The Recordings tab shows *note* with the transcript and, while there is one, does not count a meeting's
        tracks as detected speakers. An extension that has labelled the speakers itself returns "" to drop it,
        another text to show instead, or None to leave it. Called only for recordings that have such a note; a
        failing or slow call (`HOOK_TIMEOUT_S`) leaves it. Keep it a lookup.
        """
        return None

    def dashboard_panels(self) -> list[DashboardPanel]:
        """Extra dashboard tabs."""
        return []

    def settings_pages(self) -> list[SettingsPage]:
        """Extra pages under Settings, and sections on the core's Settings pages."""
        return []

    def export_targets(self) -> list[ExportTarget]:
        """Extra ways to export a stored file transcription."""
        return []

    def upload_actions(self) -> list[UploadAction]:
        """Extra buttons on an upload's result card."""
        return []


def _start_call(fn: Callable[..., Any], *args: Any) -> tuple[threading.Thread, list[tuple[bool, Any]]]:
    """Start *fn* on a helper thread; the list gets `(True, result)` or `(False, exception)` when it ends.

    Anything the hook raises, `SystemExit` included, comes back as an ordinary exception: a misbehaving
    extension must never end the caller's thread or the app.
    """
    outcome: list[tuple[bool, Any]] = []

    def run() -> None:
        try:
            outcome.append((True, fn(*args)))
        except Exception as exc:
            outcome.append((False, exc))
        except BaseException as exc:  # SystemExit, KeyboardInterrupt, ...
            outcome.append((False, RuntimeError(f"{type(exc).__name__}: {exc}")))

    worker = threading.Thread(target=run, name="extension-hook", daemon=True)
    worker.start()
    return worker, outcome


def dictation_hook_timeout_s() -> float:
    """The limit for the hooks of one dictation (`on_command`, `protect`, `restore`, `on_dictation`):
    `HOOK_TIMEOUT_CPU_S` without a CUDA GPU, `HOOK_TIMEOUT_S` with one.

    The GPU check may probe the hardware (a "no" is cached for 30 s), so call this from a worker thread, not from
    the event loop. An extension reads the limit that applies from here.
    """
    from . import config  # lazy: a patch of `nexusvox.config.cuda_available` has to reach this call

    return HOOK_TIMEOUT_S if config.cuda_available() else HOOK_TIMEOUT_CPU_S


def _valid_id(value: object) -> bool:
    return isinstance(value, str) and _ID_PATTERN.fullmatch(value) is not None


def _is_local_path(value: object) -> bool:
    """True for an absolute path on this server: no scheme or host, no backslash (browsers read it as `/`)."""
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//") or "\\" in value:
        return False
    parts = urlsplit(value)
    return not parts.scheme and not parts.netloc


def _problem_with_page(page: DashboardPanel | SettingsPage) -> str:
    """Why a tab or a Settings page cannot be served, or an empty string: the checks both share."""
    if not isinstance(page.title, str) or not page.title:
        return "it has no title"
    folder = Path(page.static_dir)
    if not folder.is_absolute():
        return f"static_dir {str(folder)!r} is not absolute (use Path(__file__).parent / ...)"
    if not folder.is_dir():
        return f"static_dir {str(folder)!r} is not a folder"
    if not isinstance(page.badge, str):
        return "badge is not a string"
    return ""


def _problem_with_settings_page(page: SettingsPage) -> str:
    """Why a Settings page cannot be shown, or an empty string."""
    if reason := _problem_with_page(page):
        return reason
    if not isinstance(page.script, str) or not page.script:
        return "script must be a file name in static_dir"
    if page.section_of not in ("", *CORE_SETTINGS_PAGES):
        return f"section_of {page.section_of!r} is not a core Settings page ({', '.join(CORE_SETTINGS_PAGES)})"
    # A cosmetic problem never drops the page, and a section shows no icon at all.
    if not page.section_of and page.icon != "" and (reason := _problem_with_icon(page.icon)):
        logger.warning("Settings page %r keeps the default dot: its icon %s", page.id, reason)
    return ""


def _problem_with_icon(icon: object) -> str:
    """Why an icon cannot be drawn, or an empty string. The browser shows only well-formed SVG as an image."""
    if not isinstance(icon, str):
        return "is not a string"
    if len(icon) > MAX_ICON_CHARS:
        return f"is longer than {MAX_ICON_CHARS} characters"
    try:
        root = ElementTree.fromstring(icon.strip())
    except (ElementTree.ParseError, ValueError, LookupError):  # the last two: text no XML encoding can hold
        return "is not well-formed XML"
    if root.tag != "{http://www.w3.org/2000/svg}svg":
        return 'is not an <svg> element with xmlns="http://www.w3.org/2000/svg"'
    return ""


def _problem_with_panel(panel: DashboardPanel) -> str:
    """Why a panel cannot be served, or an empty string."""
    if reason := _problem_with_page(panel):
        return reason
    if panel.recording_script is not None and (
        not isinstance(panel.recording_script, str) or not panel.recording_script
    ):
        return "recording_script must be a file name in static_dir"
    # A cosmetic problem never drops the tab.
    if panel.icon != "" and (reason := _problem_with_icon(panel.icon)):
        logger.warning("Dashboard panel %r keeps the default dot: its icon %s", panel.id, reason)
    if not isinstance(panel.last, bool):
        logger.warning("Dashboard panel %r keeps its place: last is not a bool", panel.id)
    return ""


def _describe_panel(panel: DashboardPanel) -> dict:
    """A panel as `GET /api/extensions` lists it; optional keys (a drawable `icon` among them) only when set."""
    described = {"id": panel.id, "title": panel.title, "script": f"/ext/{panel.id}/{panel.script}"}
    if panel.recording_script:
        described["recording_script"] = f"/ext/{panel.id}/{panel.recording_script}"
    if panel.badge:
        described["badge"] = panel.badge
    if not _problem_with_icon(panel.icon):
        described["icon"] = panel.icon.strip()  # whitespace before an XML prolog would break the image
    if panel.last is True:
        described["last"] = True
    return described


def _describe_settings_page(page: SettingsPage) -> dict:
    """A Settings page as `GET /api/extensions` lists it; `badge`, `section_of` and a drawable `icon` only when set."""
    described = {"id": page.id, "title": page.title, "script": f"/ext/{page.id}/{page.script}"}
    described.update({k: v for k in ("badge", "section_of") if (v := getattr(page, k))})
    if not page.section_of and not _problem_with_icon(page.icon):
        described["icon"] = page.icon.strip()  # whitespace before an XML prolog would break the image
    return described


def _problem_with_target(target: ExportTarget) -> str:
    """Why an export target cannot be offered, or an empty string."""
    if not isinstance(target.label, str) or not target.label:
        return "it has no label"
    if not isinstance(target.extension, str) or _SUFFIX_PATTERN.fullmatch(target.extension) is None:
        return f"extension {target.extension!r} is not a file name suffix such as '.docx'"
    if not isinstance(target.mimetype, str) or _MIMETYPE_PATTERN.fullmatch(target.mimetype) is None:
        return f"mimetype {target.mimetype!r} is not a media type such as 'text/csv'"
    if not callable(target.export):
        return "export is not callable"
    if target.available is not None and not callable(target.available):
        return "available is not callable"
    for name in ("group", "group_label", "hint"):
        if not isinstance(getattr(target, name), str):
            return f"{name} is not a string"
    return ""


def _describe_export(target: ExportTarget) -> dict:
    """An export target as the dashboard lists it; the row fields only when the extension set them."""
    described = {"id": target.id, "label": target.label, "extension": target.extension, "mimetype": target.mimetype}
    described.update({k: v for k in ("group", "group_label", "hint") if (v := getattr(target, k))})
    return described


def _availability_state(answer: dict) -> str | dict:
    """A pending or failed state from an `available` check, cleaned for the dashboard; anything else greys out."""
    if isinstance(answer.get("pending"), str):
        return {"pending": answer["pending"] or "Working"}
    if isinstance(answer.get("error"), str):
        state = {"error": answer["error"] or "Failed"}
        if isinstance(answer.get("retry"), str) and answer["retry"]:
            state["retry"] = answer["retry"]
        return state
    return "Not available"


def _problem_with_action(action: UploadAction, own_panels: set[str]) -> str:
    """Why an upload action cannot be offered, or an empty string."""
    if not isinstance(action.label, str) or not action.label:
        return "it has no label"
    if bool(action.endpoint) == bool(action.panel):
        return "it needs exactly one of endpoint and panel"
    if action.endpoint and not _is_local_path(action.endpoint):
        return f"endpoint {action.endpoint!r} is not an absolute path on this server"
    if action.panel and action.panel not in own_panels:
        return f"panel {action.panel!r} is not one of the extension's own panels"
    if action.available is not None and not callable(action.available):
        return "available is not callable"
    return ""


@dataclass
class ExtensionRegistry:
    """The loaded extensions and the dispatch of the hooks."""

    extensions: list[Extension] = field(default_factory=list)
    _panels: dict[str, DashboardPanel] = field(default_factory=dict)
    _settings_pages: dict[str, SettingsPage] = field(default_factory=dict)
    _targets: dict[str, ExportTarget] = field(default_factory=dict)
    _actions: dict[str, UploadAction] = field(default_factory=dict)
    _target_owner: dict[str, str] = field(default_factory=dict)  # id -> the name of the extension that registered it
    _action_owner: dict[str, str] = field(default_factory=dict)
    _panel_owner: dict[str, str] = field(default_factory=dict)
    # The last pending state each check answered, `{(kind, item id, upload id): state}`: a check that is skipped or too
    # slow on a later refresh keeps showing it, so a running job never looks finished (and the polling never stops).
    _last_pending: dict[tuple[str, str, int], dict] = field(default_factory=dict)
    _stuck: dict[tuple[str, str], threading.Thread] = field(default_factory=dict)
    _stuck_lock: threading.Lock = field(default_factory=threading.Lock)  # the dashboard calls hooks from many threads
    _pending_lock: threading.Lock = field(default_factory=threading.Lock)  # guards the three fields below
    _checking: dict[int, int] = field(default_factory=dict)  # upload id -> availability checks running for it
    _forgotten: set[int] = field(default_factory=set)  # ids deleted while one of their checks ran

    # ---- Loading -----------------------------------------------------------

    def load(self, entry_point_list: list | None = None) -> None:
        """Load every extension of the entry-point group; skip, and log, any that fails.

        `entry_point_list` replaces the discovery (tests pass fakes). With `NEXUSVOX_NO_EXTENSIONS=1`
        nothing is loaded.
        """
        if os.environ.get(DISABLE_ENV_VAR) == "1":
            logger.info("Extensions are disabled by %s=1; none loaded", DISABLE_ENV_VAR)
            return
        try:
            found = (
                list(entry_point_list) if entry_point_list is not None else list(entry_points(group=ENTRY_POINT_GROUP))
            )
        except Exception:
            logger.exception("Could not look up the %s entry points; no extensions loaded", ENTRY_POINT_GROUP)
            return
        for point in sorted(found, key=lambda p: p.name):
            try:
                self.add(point.load(), source=point.name)
            except (Exception, SystemExit):  # an extension that calls sys.exit() at import must not stop the app
                logger.exception("Extension %r could not be loaded and is skipped", point.name)

    def add(self, loaded: object, *, source: str = "") -> bool:
        """Register an extension (class, instance or factory); False, with a log line, when it is unusable."""
        try:
            extension = loaded if isinstance(loaded, Extension) else loaded() if callable(loaded) else loaded
            if not isinstance(extension, Extension):
                logger.error("Extension %r is not a nexusvox.extensions.Extension; skipped", source or loaded)
                return False
            label = extension.name or source
            if not extension.name:
                logger.error("Extension %r has no name; skipped", source or extension)
                return False
            if extension.api_version != API_VERSION:
                logger.error(
                    "Extension %r targets extension API %s (None: it declares none), this NexusVox provides %s; "
                    "skipped",
                    label,
                    extension.api_version,
                    API_VERSION,
                )
                return False
            if any(e.name == extension.name for e in self.extensions):
                logger.error("Extension name %r is already taken; skipped", label)
                return False
            served = {**self._panels, **self._settings_pages}  # one set of ids: both are served at /ext/<id>/
            panels = self._claim(
                extension.dashboard_panels(), served, DashboardPanel, label, "panel", _problem_with_panel
            )
            pages = self._claim(
                extension.settings_pages(),
                {**served, **{p.id: p for p in panels}},
                SettingsPage,
                label,
                "Settings page",
                _problem_with_settings_page,
            )
            targets = self._claim(
                extension.export_targets(), self._targets, ExportTarget, label, "export target", _problem_with_target
            )
            own_panels = {p.id for p in panels}
            actions = self._claim(
                extension.upload_actions(),
                self._actions,
                UploadAction,
                label,
                "upload action",
                lambda action: _problem_with_action(action, own_panels),
            )
        except (Exception, SystemExit):  # sys.exit() in a factory must not stop the app
            logger.exception("Extension %r failed while registering and is skipped", source or loaded)
            return False
        self._panels.update({p.id: p for p in panels})
        self._settings_pages.update({p.id: p for p in pages})
        self._targets.update({t.id: t for t in targets})
        self._actions.update({a.id: a for a in actions})
        self._target_owner.update({t.id: extension.name for t in targets})
        self._action_owner.update({a.id: extension.name for a in actions})
        self._panel_owner.update({p.id: extension.name for p in panels})
        self.extensions.append(extension)
        logger.info("Loaded extension %s %s", extension.name, extension.version)
        return True

    @staticmethod
    def _claim(items: list, taken: dict, kind: type, extension: str, what: str, problem: Callable) -> list:
        """The items of an extension that are well formed and whose id is free; the others are logged."""
        claimed: list = []
        for item in items:
            if not isinstance(item, kind) or not _valid_id(item.id):
                logger.error("Extension %r offers a malformed %s %r; skipped", extension, what, item)
            elif reason := problem(item):
                logger.error("Extension %r: %s %r is skipped: %s", extension, what, item.id, reason)
            elif item.id in taken or any(c.id == item.id for c in claimed):
                logger.error("Extension %r: %s id %r is already taken; skipped", extension, what, item.id)
            else:
                claimed.append(item)
        return claimed

    def add_builtin_exports(self) -> None:
        """Register the export targets NexusVox ships (TXT, SRT, VTT) before the extensions, so their ids stay ours."""
        try:
            from .transcription.exports import builtin_export_targets  # imported here: exports imports this module

            self._targets.update({t.id: t for t in builtin_export_targets(self.display_texts)})
        except Exception:
            logger.exception("The built-in export targets could not be registered; continuing without them")

    def pro_licensed(self) -> bool | None:
        """None without NexusVox Pro; else whether its licence is valid, as its upload actions' `available` say
        (False when it offers none that can be asked)."""
        if not any(e.name == PRO_EXTENSION_NAME for e in self.extensions):
            return None
        own = [a for a in self._actions.values() if self._action_owner[a.id] == PRO_EXTENSION_NAME and a.available]
        # Id 0 is no upload: the licence is the same for every one.
        return bool(own) and not self._unavailable(own, 0, "Upload action", None, self._action_owner)

    # ---- Hook: file upload transcribed ---------------------------------------

    def file_transcribed(self, transcript: FileTranscript) -> tuple[dict[str, Any], list[str]]:
        """Run every extension's post-processing step: `({name: result}, notes)`.

        A hook that raises or returns something that is not a JSON-serialisable dict adds a note instead.
        """
        results: dict[str, Any] = {}
        notes: list[str] = []
        for extension in self.extensions:
            try:
                result = extension.on_file_transcribed(transcript)
                if result is None:
                    continue
                if not isinstance(result, dict):
                    raise TypeError(f"expected a dict, got {type(result).__name__}")
                json.dumps(result, sort_keys=True)  # what jsonify does: mixed key types would fail every poll
            except (Exception, SystemExit) as exc:  # a SystemExit must not end the upload worker
                logger.exception("Extension %s failed on file transcription %s", extension.name, transcript.id)
                notes.append(f"Extension {extension.name} failed: {type(exc).__name__}: {exc}"[:200])
                continue
            results[extension.name] = result
            if isinstance(result.get("note"), str) and result["note"]:
                notes.append(result["note"])
        return results, notes

    # ---- Hooks: dictation and selection commands -----------------------------

    def has_command_hook(self) -> bool:
        """True when any loaded extension overrides `on_command`; with none, asking costs nothing."""
        return any(type(e).on_command is not Extension.on_command for e in self.extensions)

    def has_dictation_hooks(self) -> bool:
        """True when any loaded extension overrides a hook of the dictation path (`on_command`, `protect`,
        `on_dictation`): only then does the dictation's hook budget matter."""
        return any(
            self._overrides_hook(e, hook) for e in self.extensions for hook in ("on_command", "protect", "on_dictation")
        )

    def has_protect_hook(self) -> bool:
        """True when any loaded extension overrides `protect`; with none, asking costs nothing."""
        return any(type(e).protect is not Extension.protect for e in self.extensions)

    def protect(
        self, text: str, app: ActiveApp, *, budget_s: float | None = None
    ) -> tuple[str, Callable[..., str | None]] | None:
        """`(protected, restore)` from every extension's `protect` in load order, or None when none changed *text*.

        An extension that raises, is too slow or answers something other than a `(non-empty str, callable)` pair is
        logged and skipped; the text stays as the previous extension left it. Extensions that do not override
        `protect` are not called. *budget_s* is the time all of them may take together.

        `restore(text, budget_s=None)` runs the extensions' restores in reverse order, sharing one deadline
        (`HOOK_TIMEOUT_S` by default), and returns the restored text, or None when any of them raised, was too
        slow or did not return a string: a half-restored text must never be typed, the caller starts over without
        `protect`.
        """
        deadline = time.monotonic() + (HOOK_TIMEOUT_S if budget_s is None else budget_s)
        restores: list[tuple[Extension, Callable[[str], str | None]]] = []
        for extension in self.extensions:
            if type(extension).protect is Extension.protect:
                continue
            answer = self._guarded(
                (extension.name, "protect"),
                f"Extension {extension.name}",
                "protect",
                deadline,
                extension.protect,
                text,
                app,
            )
            if answer is None:
                continue
            if (
                isinstance(answer, tuple)
                and len(answer) == 2
                and isinstance(answer[0], str)
                and (answer[0] or not text)
                and callable(answer[1])
            ):
                text = answer[0]
                restores.append((extension, answer[1]))
                continue
            logger.error(
                "Extension %s answered protect with %s, not a (text, restore) pair; ignored",
                extension.name,
                type(answer).__name__,
            )
        if not restores:
            return None

        def restore(restored: str, budget_s: float | None = None) -> str | None:
            restore_deadline = time.monotonic() + (HOOK_TIMEOUT_S if budget_s is None else budget_s)
            for extension, fn in reversed(restores):
                answer = self._guarded(
                    (extension.name, "protect.restore"),
                    f"Extension {extension.name}",
                    "its restore",
                    restore_deadline,
                    fn,
                    restored,
                )
                if not isinstance(answer, str) or (not answer and restored):
                    if answer is not None:
                        logger.error(
                            "Extension %s answered its restore with %s, not text; the dictation starts over",
                            extension.name,
                            type(answer).__name__,
                        )
                    return None
                restored = answer
            return restored

        return text, restore

    def command(self, text: str, app: ActiveApp, *, budget_s: float | None = None) -> tuple[str, bool] | None:
        """`(label, opened)` from the first extension whose `on_command` takes *text*, else None.

        An extension that raises, is too slow or answers something other than a `(non-empty str, bool)` pair
        is logged and skipped; the next one is asked, and when none takes it the dictation goes on as usual (so
        a hook that timed out may already have acted: keep the action quick, see docs/EXTENSIONS.md). Extensions
        that do not override `on_command` are not called. *budget_s* is the time all of them may take together;
        the caller passes what is left of the dictation's `HOOK_TIMEOUT_S` on to `dictation`.
        """
        deadline = time.monotonic() + (HOOK_TIMEOUT_S if budget_s is None else budget_s)
        for extension in self.extensions:
            if type(extension).on_command is Extension.on_command:
                continue
            answer = self._guarded(
                (extension.name, "on_command"),
                f"Extension {extension.name}",
                "on_command",
                deadline,
                extension.on_command,
                text,
                app,
            )
            if answer is None:
                continue
            if (
                isinstance(answer, tuple)
                and len(answer) == 2
                and isinstance(answer[0], str)
                and answer[0].strip()
                and isinstance(answer[1], bool)
            ):
                logger.info("Extension %s handled the command %r", extension.name, Text(text))
                return answer[0], answer[1]
            logger.error(
                "Extension %s answered on_command with %s, not a (label, opened) pair; ignored",
                extension.name,
                type(answer).__name__,
            )
        return None

    def dictation(self, text: str, app: ActiveApp, *, budget_s: float | None = None) -> str:
        """*text* as every extension's `on_dictation` leaves it, in load order.

        An extension that raises, returns something that is not a string, or does not answer in time is
        skipped: the text stays as the previous step left it. The whole chain shares one `HOOK_TIMEOUT_S`, or the
        *budget_s* the caller says is left of it after `command`. With no extension this returns *text* itself.
        """
        deadline = time.monotonic() + (HOOK_TIMEOUT_S if budget_s is None else budget_s)
        for extension in self.extensions:
            if not self._overrides_hook(extension, "on_dictation"):
                continue
            result = self._text_hook(extension, "on_dictation", deadline, text, app)
            if result is not None:
                text = result
        return text

    def display_texts(
        self, transcript: FileTranscript, texts: list[str], *, deadline: float | None = None
    ) -> list[str]:
        """*texts* as every extension's `display_text` leaves them, in load order; always the same number.

        Each extension gets all texts in one helper thread and one budget (`deadline`, a `time.monotonic()`
        value; by default `HOOK_TIMEOUT_S` from now plus `DISPLAY_TEXT_S` per text, so a long subtitle file is not
        cut off half way). An extension that does not finish in time is skipped for all texts, never for some. A
        text whose call raises, answers something that is not a string, or answers empty for a non-empty text
        stays as it was; with no extension the texts come back unchanged.
        """
        out = list(texts)
        if not self.extensions or not out:
            return out
        if deadline is None:
            deadline = time.monotonic() + HOOK_TIMEOUT_S + DISPLAY_TEXT_S * len(out)
        for extension in self.extensions:
            if not self._overrides_hook(extension, "display_text"):
                continue
            current = list(out)
            answers = self._guarded(
                (extension.name, "display_text"),
                f"Extension {extension.name}",
                "display_text",
                deadline,
                self._display_all,
                extension,
                transcript,
                current,
            )
            if answers is not None:
                out = answers
        return out

    def speaker_note(self, transcript: FileTranscript, note: str, *, deadline: float | None = None) -> str:
        """*note* as every extension's `speaker_note` leaves it, in load order; "" once one dropped it."""
        if deadline is None:
            deadline = time.monotonic() + HOOK_TIMEOUT_S
        for extension in self.extensions:
            if not note:
                break
            if self._overrides_hook(extension, "speaker_note"):
                answer = self._text_hook(extension, "speaker_note", deadline, transcript, note)
                note = note if answer is None else answer
        return note

    @staticmethod
    def _display_all(extension: Extension, transcript: FileTranscript, texts: list[str]) -> list[str]:
        """One extension's `display_text` over *texts*; a text it fails on keeps its wording."""
        out = []
        for text in texts:
            try:
                result = extension.display_text(transcript, text)
            except Exception as exc:
                logger.warning("Extension %s failed in display_text: %s", extension.name, exc)
                result = None
            if isinstance(result, str) and (result or not text):
                text = result
            elif result is not None and not isinstance(result, str):
                logger.error(
                    "Extension %s returned %s from display_text, not a string; ignored",
                    extension.name,
                    type(result).__name__,
                )
            out.append(text)
        return out

    def selection_command(
        self, selection: str, command: str, app: ActiveApp, *, deadline: float | None = None
    ) -> str | None:
        """The replacement for *selection* from the first extension that handles *command*, else None.

        *deadline* (a `time.monotonic()` value) lets the caller share one budget with `expand_instruction`.
        """
        if deadline is None:
            deadline = time.monotonic() + SELECTION_COMMAND_TIMEOUT_S
        for extension in self.extensions:
            if not self._overrides_hook(extension, "on_selection_command"):
                continue
            result = self._text_hook(extension, "on_selection_command", deadline, selection, command, app)
            if result is not None:
                logger.info("Extension %s handled the selection command %r", extension.name, Text(command))
                return result
        return None

    @staticmethod
    def selection_deadline() -> float:
        """A `time.monotonic()` deadline `SELECTION_COMMAND_TIMEOUT_S` from now, for the polish hooks to share."""
        return time.monotonic() + SELECTION_COMMAND_TIMEOUT_S

    @staticmethod
    def _overrides_hook(extension: Extension, hook: str) -> bool:
        """True when *extension* overrides *hook*; the default does nothing, so it is not worth a thread."""
        return getattr(type(extension), hook) is not getattr(Extension, hook)

    def _overrides(self, hook: str) -> bool:
        """True when any loaded extension overrides *hook*; with none, asking costs nothing."""
        return any(self._overrides_hook(e, hook) for e in self.extensions)

    def _chain_text(self, hook: str, text: str, *args: Any, deadline: float | None) -> str:
        """*text* as every overriding extension's *hook* leaves it, in load order; *args* follow the text.

        An answer that is empty or whitespace is ignored (the text is never thrown away for nothing), as is one
        that raises, is not a string or is too slow. *deadline* is a `time.monotonic()` value shared by all
        extensions; by default `SELECTION_COMMAND_TIMEOUT_S` from now.
        """
        if deadline is None:
            deadline = time.monotonic() + SELECTION_COMMAND_TIMEOUT_S
        for extension in self.extensions:
            if not self._overrides_hook(extension, hook):
                continue
            answer = self._text_hook(extension, hook, deadline, text, *args)
            if answer is not None and answer.strip():
                text = answer
            elif answer is not None:
                logger.warning("Extension %s returned an empty text from %s; ignored", extension.name, hook)
        return text

    def has_expand_instruction_hook(self) -> bool:
        """True when any loaded extension overrides `expand_instruction`."""
        return self._overrides("expand_instruction")

    def expand_instruction(self, instruction: str, app: ActiveApp, *, deadline: float | None = None) -> str:
        """*instruction* as every extension's `expand_instruction` leaves it, in load order; unchanged with none.

        An empty answer is ignored (the spoken command is never thrown away for the default). *deadline* is shared
        with `selection_command`.
        """
        return self._chain_text("expand_instruction", instruction, app, deadline=deadline)

    def has_polish_result_hook(self) -> bool:
        """True when any loaded extension overrides `polish_result`."""
        return self._overrides("polish_result")

    def polish_result(self, result: str, app: ActiveApp, model: str, *, deadline: float | None = None) -> str:
        """*result* as every extension's `polish_result` leaves it, in load order; unchanged with none.

        An empty answer is ignored: an extension cannot veto the paste. Without *deadline* the budget starts when
        this runs, so neither the model's time nor a wait in a thread pool's queue counts against the extensions.
        """
        return self._chain_text("polish_result", result, app, model, deadline=deadline)

    def _text_hook(self, extension: Extension, hook: str, deadline: float, *args: Any) -> str | None:
        """What one extension's text hook answered, or None: nothing to say, or it failed (logged)."""
        value = self._guarded(
            (extension.name, hook), f"Extension {extension.name}", hook, deadline, getattr(extension, hook), *args
        )
        if value is not None and not isinstance(value, str):
            logger.error(
                "Extension %s returned %s from %s, not a string; ignored", extension.name, type(value).__name__, hook
            )
            return None
        return value

    def _guarded(self, key: tuple[str, str], who: str, hook: str, deadline: float, fn: Callable, *args: Any) -> Any:
        """`fn(*args)` on a helper thread, waiting until *deadline*; None when it failed or was too slow (logged).

        A call still running from an earlier timeout (same *key*) is not started again, so a hanging extension
        costs one thread, not one per dictation.
        """
        with self._stuck_lock:
            stuck = self._stuck.get(key)
            if stuck is not None and not stuck.is_alive():
                del self._stuck[key]
                stuck = None
        if stuck is not None:
            logger.warning("%s is still busy in %s; skipped", who, hook)
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            logger.error("%s: no time left for %s; skipped", who, hook)
            return None
        worker, outcome = _start_call(fn, *args)
        worker.join(remaining)
        if not outcome:
            with self._stuck_lock:
                self._stuck.setdefault(key, worker)
            logger.error("%s did not answer %s in time; skipped", who, hook)
            return None
        ok, value = outcome[0]
        if not ok:
            logger.error("%s failed in %s; skipped", who, hook, exc_info=value)
            return None
        return value

    # ---- Hooks: dashboard panels, Settings pages and export targets ----------

    def panels(self) -> list[DashboardPanel]:
        return list(self._panels.values())

    def panel(self, panel_id: str) -> DashboardPanel | None:
        return self._panels.get(panel_id)

    def pro_panel(self) -> str | None:
        """The id of NexusVox Pro's own dashboard tab (its first panel), None without Pro or without a tab of it."""
        return next((pid for pid, owner in self._panel_owner.items() if owner == PRO_EXTENSION_NAME), None)

    def settings_pages(self) -> list[SettingsPage]:
        return list(self._settings_pages.values())

    def served_page(self, page_id: str) -> DashboardPanel | SettingsPage | None:
        """The tab or Settings page whose `static_dir` is served at `/ext/<page_id>/`."""
        return self._panels.get(page_id) or self._settings_pages.get(page_id)

    def export_targets(self) -> list[ExportTarget]:
        return list(self._targets.values())

    def export_target(self, target_id: str) -> ExportTarget | None:
        return self._targets.get(target_id)

    def upload_actions(self) -> list[UploadAction]:
        return list(self._actions.values())

    def unavailable_exports(self, transcription_id: int, *, deadline: float | None = None) -> dict[str, str | dict]:
        """The export targets that cannot export this upload, `{target id: reason}`.

        A reason is a string, or a state dict: `{"pending": label}` / `{"error": reason, "retry": action id}`.

        A target without `available` is always offered; one whose check raises or is too slow is offered too, so
        the export itself reports what is wrong. *deadline* (`time.monotonic()`) bounds all checks of a list.
        """
        return self._unavailable(
            self._targets.values(), transcription_id, "Export target", deadline, self._target_owner
        )

    def unavailable_actions(self, transcription_id: int, *, deadline: float | None = None) -> dict[str, str | dict]:
        """The upload actions that are greyed out for this upload, `{action id: reason}` (same rules)."""
        return self._unavailable(
            self._actions.values(), transcription_id, "Upload action", deadline, self._action_owner
        )

    def _unavailable(
        self, items, transcription_id: int, what: str, deadline: float | None, owners: dict[str, str]
    ) -> dict[str, str | dict]:
        with self._check_running(transcription_id):  # a delete meanwhile keeps this run from remembering a state
            return self._run_checks(items, transcription_id, what, deadline, owners)

    def _run_checks(
        self, items, transcription_id: int, what: str, deadline: float | None, owners: dict[str, str]
    ) -> dict[str, str | dict]:
        if deadline is None:
            deadline = time.monotonic() + HOOK_TIMEOUT_S
        unavailable: dict[str, str | dict] = {}
        for item in items:
            if item.available is None:
                continue
            who = f"{what} {item.id}"
            memo = (what, item.id, transcription_id)
            try:
                # Wrapped in a tuple, so "the check was skipped or failed" (None) differs from "it answered None".
                outcome = self._guarded(
                    (who, "available"),
                    who,
                    "its availability check",
                    deadline,
                    lambda tid, check=item.available: (check(tid),),
                    transcription_id,
                )
            except Exception:  # _guarded never raises; kept so one odd item cannot hide the others
                logger.exception("%s failed its availability check", who)
                continue
            if outcome is None:
                with self._pending_lock:
                    remembered = self._last_pending.get(memo)
                if remembered is not None:
                    unavailable[item.id] = remembered
                continue
            answer = outcome[0]
            with self._pending_lock:
                self._last_pending.pop(memo, None)
            if isinstance(answer, dict):
                state = _availability_state(answer)
                if isinstance(state, dict) and "retry" in state:
                    owner = owners.get(item.id)
                    if state["retry"] not in self._action_owner or self._action_owner[state["retry"]] != owner:
                        logger.warning(
                            "%s answers retry=%r, which is not an upload action of its extension; Retry dropped",
                            who,
                            state["retry"],
                        )
                        del state["retry"]
                if isinstance(state, dict) and "pending" in state:
                    with self._pending_lock:
                        if transcription_id not in self._forgotten:  # the upload was deleted while this ran
                            self._last_pending[memo] = state
                unavailable[item.id] = state
            elif isinstance(answer, str):
                unavailable[item.id] = answer or "Not available"
            elif answer is not None and not answer:
                unavailable[item.id] = "Not available"
        return unavailable

    def forget_upload(self, transcription_id: int) -> None:
        """Drop what the availability checks remembered for a deleted upload, and what a check still running for it
        would remember once it ends."""
        with self._pending_lock:
            for memo in [m for m in self._last_pending if m[2] == transcription_id]:
                del self._last_pending[memo]
            if transcription_id in self._checking:
                self._forgotten.add(transcription_id)

    @contextmanager
    def _check_running(self, transcription_id: int) -> Iterator[None]:
        with self._pending_lock:
            self._checking[transcription_id] = self._checking.get(transcription_id, 0) + 1
        try:
            yield
        finally:
            with self._pending_lock:
                left = self._checking[transcription_id] - 1
                if left:
                    self._checking[transcription_id] = left
                else:
                    del self._checking[transcription_id]
                    self._forgotten.discard(transcription_id)

    def describe(self) -> dict:
        """What the dashboard needs to show the extensions' tabs, Settings pages and export links."""
        return {
            "api_version": API_VERSION,
            "extensions": [{"name": e.name, "version": e.version} for e in self.extensions],
            # A stable sort: the tabs that ask to be last follow the others, each group in registration order.
            "panels": [_describe_panel(p) for p in sorted(self._panels.values(), key=lambda p: p.last is True)],
            "settings_pages": [_describe_settings_page(p) for p in self._settings_pages.values()],
            "exports": [_describe_export(t) for t in self._targets.values()],
            "upload_actions": [
                {"id": a.id, "label": a.label, "endpoint": a.endpoint, "panel": a.panel} for a in self._actions.values()
            ],
        }


_default = ExtensionRegistry()
_default_loaded = False  # loading has started
_default_ready = False  # loading has finished
_default_lock = threading.RLock()


def load_extensions() -> ExtensionRegistry:
    """The process-wide registry, filled from the installed entry points on the first call."""
    global _default_loaded, _default_ready
    with _default_lock:  # reentrant: an extension calling this while it loads gets the registry as filled so far
        if not _default_loaded:
            _default_loaded = True
            _default.add_builtin_exports()
            _default.load()
            _default_ready = True
    return _default


def loaded_extensions() -> ExtensionRegistry | None:
    """The registry once the entry points are loaded, else None. Never waits: the dictation path uses it so a
    heavy package still loading cannot delay a dictation (which is then typed without extensions)."""
    return _default if _default_ready else None
