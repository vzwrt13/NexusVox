# Extensions

NexusVox can load optional extension packages. An extension is an ordinary Python package that is
installed next to NexusVox (`pip install ...`) and announces itself through an entry point. With none
installed nothing changes: no tab, no Settings page, no export link, no extra step after an upload.

The interface lives in `nexusvox.extensions` and is part of the NexusVox core (PolyForm Noncommercial 1.0.0).

## Registering an extension

Declare an entry point in the `nexusvox.extensions` group in the extension's `pyproject.toml`:

```toml
[project.entry-points."nexusvox.extensions"]
my_extension = "my_package:MyExtension"
```

The entry point names an `Extension` subclass, an instance, or a function that takes no arguments and
returns one. NexusVox loads every extension once, when the app starts, and logs each one it loads.

```python
from nexusvox.extensions import Extension


class MyExtension(Extension):
    name = "my-extension"  # required, unique, shown in logs and results
    version = "1.0.0"
    api_version = 1  # the extension API this package was written against: a literal, see Versioning
```

**A broken extension never stops NexusVox.** One that cannot be imported, has no `name`, reuses a taken
name, targets another `api_version`, fails while registering its panels or targets, or raises inside a hook
is logged and skipped (a hook failure only skips that call). This holds for `sys.exit()` too, at import, in a
factory, in `on_file_transcribed` and in every other hook: the exit is logged and treated as a failure. An extension
that does not override a text hook (`on_dictation`, `on_selection_command`, `display_text`, ...) is not called for it
and costs nothing.

### The reserved name `nexusvox-pro`

The name `nexusvox-pro` belongs to NexusVox Pro; do not use it. It matters in the installed app while no speaker
detection container is running: without that extension the core's speaker note says speaker separation comes with
NexusVox Pro. With it, the core calls the `available` checks of its upload actions with upload id 0: when all answer
True it counts as licensed and no note is shown; otherwise (or with no such check) the note says a valid licence is
needed.

## Starting without extensions (developers)

To test the plain Free app while an extension package stays installed (for example an editable install in
your development environment), set `NEXUSVOX_NO_EXTENSIONS=1` before starting NexusVox. No entry point of
the `nexusvox.extensions` group is loaded and the log says so once at start. Only the exact value `1`
counts; unset or any other value loads extensions as usual.

```powershell
$env:NEXUSVOX_NO_EXTENSIONS = "1"; python -m nexusvox
```

## Versioning

`nexusvox.extensions.API_VERSION` is an integer. It is bumped when a change breaks existing extensions
(a hook renamed, a field removed or retyped); adding a hook, an optional field or a keyword with a default
keeps it. The dictation, selected-text and command hooks below were added this way: the version stays at 1 and every extension built before them loads and behaves as before. NexusVox loads an extension only when its `api_version` equals the core's, so an extension built
for another version is skipped with a log line instead of misbehaving. Every extension must set
`api_version` itself, as a literal (`api_version = 1`, not `API_VERSION`): there is no default, and an extension
that does not declare one is skipped.

## Hook 1: after a file upload was transcribed

```python
def on_file_transcribed(self, transcript: FileTranscript) -> dict | None: ...
```

Called for every file uploaded in the dashboard's Recordings tab, and for every transcribed meeting recording, once the transcript is stored, with a read-only
`FileTranscript`:

| Field | Meaning |
|-------|---------|
| `id` | Row id in the `file_transcriptions` table |
| `text` | The transcript as transcribed (with `Speaker N:` paragraphs when speaker detection ran) |
| `cleaned_text`, `cleanup_level` | The LLM-cleaned text and its level, or `None` when cleanup was off or changed nothing |
| `best_text` | `cleaned_text` if there is one, else `text` |
| `language`, `duration_ms`, `model`, `original_filename`, `created_at` | As stored |
| `words` | Tuple of `Word(word, start, end, speaker)` (seconds); empty when the engine reported no timing. A single word the engine returned without a time has an estimated one |
| `kind` | `"upload"` for a file, `"meeting"` for a two-track meeting recording: `text` then has numbered `Speaker N:` paragraphs, like an upload with speaker detection (speaker 1 is the microphone and may carry the name set under `[meeting].own_voice_label` instead of `Speaker 1`; the system audio is speaker 2 and up), and `words` carry `speaker` 1, 2, ...; `speaker_names` maps a speaker number to the name used in `text` instead of `Speaker N` (a meeting stores `{1: <own voice name>}`; empty for an upload). Added later, without an `API_VERSION` change: a hook that ignores it keeps working |
| `title` | The name the user gave the row in the dashboard, or `None`; `original_filename` stays the file or meeting folder name. A hook that names its output after the row should prefer `title`. Added without an `API_VERSION` change, like `kind` |
| `audio_path` | A `pathlib.Path` to the upload's audio as a 16 kHz mono 16-bit WAV, or `None` (a meeting recording, and every view of the row outside this hook). The file exists only while the hook runs: the core deletes it once all hooks have returned. The playable copy the core keeps of an upload while *Store audio of meetings and uploads* is on is another file, served by `GET /api/file-transcriptions/<id>/audio`. Read it inside the hook; do not keep the path, and do not copy the audio unless the user asked for that. Added without an `API_VERSION` change, like `kind` |
| `speaker_detection_ran` | `True` only when the speaker detection request for this transcription succeeded (a meeting: the one for the system audio), so a single speaker, or none, is what the server heard. `False` when detection was not requested, not available (no Parakeet GPU server or container, the installed app without one), skipped (recording too long, no word timing at all, no text) or failed, and for a meeting whose several detected speakers were dropped because a track has no word timing. Set only in this hook: it is not stored, so every later view of the row says `False`. Added without an `API_VERSION` change, like `kind` |

The hook runs on the upload's worker thread, after the save: a slow hook delays the end of the job, a
failing one cannot lose the transcript. Return a JSON-serialisable `dict` to add it to the job result under
`extensions["<name>"]`; a `note` string in it is also shown as a note under the upload. Return `None` to add
nothing. An exception, or a return value that is not a JSON-serialisable dict, becomes the note
"Extension <name> failed: ...". The hook does not change the stored transcript; keep your own results
wherever you like.

## Hook 2: dashboard tabs

```python
def dashboard_panels(self) -> list[DashboardPanel]:
    return [DashboardPanel("my-tab", "My Tab", static_dir=Path(__file__).parent / "static", blueprint=bp)]
```

| `DashboardPanel` field | Meaning |
|------------------------|---------|
| `id` | Lower-case letters, digits, `-` and `_`; unique across all extensions (a taken id is skipped) |
| `title` | The tab's label |
| `badge` | Optional small label next to the title, e.g. `"Pro"`; see [older releases](#older-releases) |
| `icon` | Optional icon in the sidebar, in place of the dot: inline SVG markup with the same format, checks and rendering as `SettingsPage.icon` (see below): `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">…</svg>`, at most 8,192 characters (`MAX_ICON_CHARS`), drawn as an image. Anything that cannot be drawn leaves the dot and logs a warning; the tab stays. Added after `badge`, so a positional call keeps working |
| `last` | `True` puts the tab at the end of the sidebar's main group, below the tabs of every other extension whatever the registration order (tabs that both ask keep their registration order). Default `False`: registration order. Added after `icon` |
| `static_dir` | Absolute path of an existing folder, served at `/ext/<id>/` (use `Path(__file__).parent / "static"`; a relative or missing one drops the panel) |
| `script` | File in `static_dir` the browser loads when the tab is first opened (default `panel.js`) |
| `blueprint` | Optional Flask `Blueprint`, mounted at `/api/ext/<id>/`: the tab's backend |
| `recording_script` | Optional file in `static_dir` the browser loads when the Recordings tab first opens, whether or not this tab is ever opened; it registers tabs for the recording detail pane (see below). Keep it light. An empty value drops the panel |

The script draws into its tab by registering a render function:

```js
NexusVoxExt.registerPanel("my-tab", (container) => {
  container.textContent = "Hello";
  fetch("/api/ext/my-tab/hello").then((r) => r.json()).then(console.log);
});
```

Every dashboard route, yours included, sits behind the core access check (Host, Origin and a session cookie). Same-origin `fetch("/api/ext/...")` from the panel script carries the cookie automatically, so an extension needs no change; requests from other programs or web pages get 403.

The dashboard is local-only (127.0.0.1) and has no CDN: ship what the tab needs in `static_dir`.

**Text fields.** Every single-line text field and textarea in your panel, Settings page or recording tab gets the dashboard's one field style (near-black ground, 1px border, rounded corners, 13px text, grey placeholder, violet border and glow on focus, dimmed when disabled), with no class needed: a plain `<input>`, `<input type="text">` (or `search`, `password`, `email`, `url`, `tel`, `number`) or `<textarea>`. `.dict-input` stays a valid class for it and also works on other elements. The style has specificity zero (`:where()`), so a field that sets its own class and rules is not overridden; add only layout (width, flex) and leave the look to it. Checkbox, radio, range, file and date inputs and `select` are not touched (a select uses the class `select-input`). The one rule above zero is the placeholder colour (0,0,1). If your own class sets the border or `box-shadow`, the violet focus border and glow give way to it; the page's focus outline (2px, `:focus-visible`) stays on every field, so keyboard focus is always visible, also in Windows high-contrast mode: do not remove it.
Blueprint names must be unique across the app; a blueprint that cannot be mounted is logged and the tab
stays without its backend.

Every tab, an extension's included, opens at the top of the page. A panel that links to a stored transcript (for example from a summary) calls `NexusVoxExt.showTranscript(id)` with the upload id as listed by `GET /api/file-transcriptions`: the dashboard opens the Recordings tab with that recording in the detail pane, on its Transcript tab, and highlights its row in the list. The call returns a promise that resolves with `false` when no such recording exists among the 100 newest (deleted, or older); the page then stays where it is.

### Tabs in the Recordings detail pane

The Recordings tab shows one recording (a meeting or an uploaded file) at a time, with a tab row: *Summary*, *Transcript*, *Speakers*, then the tabs extensions add. An extension adds one from its panel script:

```js
NexusVoxExt.registerRecordingTab("my-notes", {
  title: "Notes",
  render(container, recording) {
    container.textContent = "Notes for " + (recording.title || recording.original_filename);
  },
  available: (recording) => recording.kind === "meeting", // optional; without it the tab is on every recording
});
```

| Call | What it does |
|------|--------------|
| `registerRecordingTab(id, {title, render, available})` | Adds a tab. `id` follows the panel id rules; `transcript` and `speakers` are taken, and so is an id registered before. Returns `false` (and logs why) when the tab was not added. `render(container, recording)` runs once per recording, the first time its tab is shown; `recording` is the row as listed by `GET /api/file-transcriptions`. The container is kept: switching tabs, choosing another recording and coming back, and every redraw of the pane (a list refresh, a rename, a finished upload action) put the same element back with what you drew in it, and the tab stays chosen. The dashboard keeps the containers of the 24 most recently shown recording tabs (the shown recording's always) and drops a recording's as soon as it is no longer listed; a dropped one is drawn again with `render` when it is shown next, so keep no state only in the DOM that you cannot draw again. A `render` that throws shows "This tab failed to load." in the tab |
| `refreshRecordingTab(id, recordingId)` | Drops what the tab drew for that recording (for all of them without `recordingId`), so the next show calls `render` again; a tab on screen is drawn again at once. Use it when the content changed, for example a summary that has just been generated |
| `selectRecordingTab(id)` | Switches the detail pane to a tab (`summary`, `transcript`, `speakers` or an extension's id). Returns `false` when the shown recording has no such tab |
| `showTranscript(id, {mark})` | As above, and `mark` marks a passage on the Transcript tab and scrolls it into view: `{start, end}` in seconds marks the speaker lines whose turn overlaps that span (needs stored word timing), `{text}` marks the first line that holds the text and highlights it, and `{sentences: [text, ...]}` highlights just those sentences, each where it first occurs in the transcript (several in one turn are all highlighted), and scrolls to the first one given. Sentences are compared without regard to case or repeated spaces; the transcript's own text is highlighted, and nothing from the transcript or the call is inserted as HTML. A sentence matches whole words only ("ok." is not found inside "book."), and when `start`/`end` are given, the turns in that span are searched first, so a short sentence said at several times is marked in the turn you meant. The scroll goes to the highlighted sentence itself, once the recording is on screen. When no sentence is found, or `sentences` is empty, `start`/`end`/`text` apply as before (the whole turn is marked); when only some are found, the turns of `start`/`end` are marked as well, so the rest of the passage is not left out. A mark stays until another one is set |
| `registerSpeakerRows(id, fn)` | Calls `fn({recording, list, rows, setBusy})` every time the Speakers panel of a recording is drawn (also once at registering, when the panel is open), so an extension can add to each speaker's row, for example an inline rename or a ⋯ menu. `id` follows the panel id rules; registering an id again replaces its function, so a script that runs twice adds its controls once. `recording` is the row as listed by `GET /api/file-transcriptions`; `list` is the `ul.rec-speaker-list`; each entry of `rows` is `{speaker, colour, turns, seconds, share, row, name, actions}`: the speaker's label as in the transcript, its colour index (0-3), turns, talk time in seconds, share of the timed talk time in whole percent (the shares add up to 100; `null` without word timing), the `li.rec-speaker` element, its `[data-slot="name"]` element (holds the name as text; put an input next to it or replace its content) and its empty `[data-slot="actions"]` element at the row's right edge (hidden while empty). The hook runs once the panel is in the page, so `focus()`, measuring and `document.querySelector` work. The panel is built again on every draw, so a hook adds its controls each time and keeps no state in the DOM; to keep a half-typed value, keep it in your own variable. While the focus is inside the list, or after `setBusy(true)`, a redraw (a poll, the turns arriving, another extension registering) is held back and the panel is drawn again as soon as the focus leaves or `setBusy(false)` is called; call `setBusy(true)` for a control that has no focus, such as an open menu. A hook that throws is logged and skipped. Returns `false` for an invalid id or a non-function |
| `unregisterSpeakerRows(id)` | Removes the hook of that id and draws the open Speakers panel again; `false` when there was none |

The id `summary` is special: a tab registered under it takes the *Summary* place at the start of the row. Without one, NexusVox shows a short note there that summaries come with NexusVox Pro and links to the Pro page; NexusVox without extensions shows no extension tabs and opens every recording on its Transcript tab.

Register recording tabs from the panel's `recording_script`: the dashboard adds it once, when the Recordings tab first opens. The panel's main `script` is not loaded for this; it still runs only when its own sidebar tab is opened (or an upload action needs its handler), so a panel that polls a server or starts timers stays quiet until then. A main script may call `registerRecordingTab` too, but its tabs appear only after that script has run. These calls and the field are additions: an older NexusVox has no `registerRecordingTab` and ignores `recording_script`, so check for it (`if (NexusVoxExt.registerRecordingTab) ...`) when your extension must run on older releases too.

```python
DashboardPanel("my-tab", "My Tab", static_dir=Path(__file__).parent / "static", recording_script="recording.js")
```

## Settings pages and the locked preview

```python
def settings_pages(self) -> list[SettingsPage]:
    static = Path(__file__).parent / "static"
    return [
        SettingsPage("my-modes", "App modes", static, script="modes.js", badge="Pro"),
        SettingsPage("my-auto", "Auto summary", static, script="auto.js", badge="Pro", section_of="meetings"),
    ]
```

| `SettingsPage` field | Meaning |
|----------------------|---------|
| `id` | Same rules as a panel id; panels and Settings pages share one set of ids (a taken id is skipped) |
| `title` | The page's name in the Settings navigation and its heading |
| `static_dir` | As for `DashboardPanel`: an absolute, existing folder, served at `/ext/<id>/` |
| `script` | File in `static_dir` the browser loads when the page is first shown (default `settings.js`) |
| `blueprint` | Optional Flask `Blueprint`, mounted at `/api/ext/<id>/`; a page may as well call the blueprint of your tab |
| `badge` | Optional small label next to the title, e.g. `"Pro"` |
| `icon` | Optional icon in the Settings navigation and next to the heading: inline SVG markup in the format of the core's own icons, `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">…</svg>` (they use `#6c5ce7` for the shape and `#00d2a0` for the detail). At most 8,192 characters (`MAX_ICON_CHARS`), well-formed XML with an `<svg>` root that declares `xmlns="http://www.w3.org/2000/svg"`; surrounding whitespace, an XML prolog and comments are fine. Anything else leaves the dot and logs a warning; the page stays. It is drawn as an image, so scripts, event handlers and external files in it do nothing and `currentColor` does not follow the page. Empty: a small dot. A section (`section_of`) shows none |
| `section_of` | Empty: a page of its own, listed before *Privacy*. `dictation`, `vocabulary`, `commands`, `text-polish`, `models`, `meetings`, `privacy` or `advanced` (`nexusvox.extensions.CORE_SETTINGS_PAGES`): no page of its own, the content is a section headed by `title` at the end of that core page. Anything else drops the entry |

The script registers what the page shows:

```js
NexusVoxExt.registerSettingsPage("my-modes", (container) => {
  container.textContent = "Your settings";
});
```

`render(container)` runs once, when the page is first shown (a section: when its core page is) or when the user first searches Settings, so that the search can find what it draws. Keep the container if you want to draw it again later, for example once a licence was activated. A script file that several entries name can run once for each of them, so wrap its top-level declarations. `render` may be `async`. A `render` that throws or rejects, or a script that does not load, shows "This page failed to load." `registerSettingsPage` returns `false` for an id the dashboard does not list. A page of its own is addressed as `#settings/ext-<id>` and a tab as `#ext-<id>`, so one of your pages can link to another with a plain `<a href="#settings/ext-my-modes">`. Follow the dashboard's style: one short sentence per setting, with more detail on hover.

### The locked preview

For a feature your extension has locked, draw the core's preview block instead of the controls:

```js
NexusVoxExt.registerSettingsPage("my-modes", async (container) => {
  const { unlocked } = await fetch("/api/ext/my-tab/licence").then((r) => r.json());
  if (unlocked) return drawControls(container);
  NexusVoxExt.lockedPreview(container, {
    text: "App modes write in the style of the app you dictate into.",
    image: "/ext/my-modes/example.png", // optional; made-up data only
    imageAlt: "The App modes page with sample data",
    badge: "", // "Pro" by default; "" leaves it out under a title that has the badge already
    onTry: (button) => startTrial(container),
  });
});
```

`lockedPreview(container, options)` replaces the container's content with a badge, the one sentence in `text`, the example image (left out without `image`, and when it does not load) and a *Try 7 days* button, and returns the block. It works in any container: a Settings page or section, your tab, a recording tab. **The core does no licensing**: your extension decides when to show the preview, and `onTry(button)` is all that the button does. The button is disabled while a promise returned by `onTry` is pending; when it throws or rejects, the block says "That did not work. Please try again." Without an `onTry` function there is no button (an informational block).

### Older releases

Added without an `API_VERSION` change: an older NexusVox never calls `settings_pages` and has no `registerSettingsPage` or `lockedPreview`. It also has no `SettingsPage` class and no `badge` field, so importing the one or passing the other raises there and skips your whole extension. Settings pages (with their `icon`) and the badge need NexusVox 1.0.4 or later: require it in your package's dependencies, or guard the import and pass `badge` only when `nexusvox.extensions` has `SettingsPage`. `DashboardPanel.icon` and `DashboardPanel.last` came later still, also without an `API_VERSION` change: an older `DashboardPanel` has no such fields, so passing them raises there and skips your whole extension. Pass them only when `"icon" in DashboardPanel.__dataclass_fields__` (and `"last"`), or require a NexusVox that has them. The styling of plain text fields needs nothing from you: an older NexusVox shows them in the browser's default look.

## Hook 3: export targets

```python
def export_targets(self) -> list[ExportTarget]:
    return [ExportTarget("my-csv", "CSV", ".csv", "text/csv", self._to_csv)]
```

NexusVox itself ships the targets `txt`, `srt` and `vtt`; they are registered first, so an extension cannot reuse those ids. Each target adds an entry to the *Export* menu of every recording in the Recordings tab. `export(transcript)` receives a
`FileTranscript` and returns `bytes` or `str`; the file is named after the uploaded file plus `extension`.
`id` follows the same rules as a panel id; `extension` must be a file name suffix such as `.docx` or `.tar.gz` (no slash, no spaces) and `mimetype` a media type, or the target is dropped. The entry downloads through the page, so a failing export shows its message inside the open Export menu (`.rec-export-error`; on the page's own error line if the menu was closed or redrawn meanwhile) instead of saving an error file. A failing export answers with a 500 and its message; nothing else
is affected. The link points at `GET /api/file-transcriptions/<id>/export/<target id>`.

### Where an entry sits in the Export menu

The *Export* menu has one row per content, with its formats as chips (the chip shows the last part of `extension`
in capitals: `.speakers.docx` is DOCX; `.tar.gz` is TAR.GZ). `ExportTarget` takes three optional strings to place an entry; they are
additive (the API version stays 1, an older dashboard ignores them):

| Field | Meaning |
|---|---|
| `group` | The row. `"transcript"` (the built-in TXT), `"subtitles"` (SRT, VTT) and `"speakers"` ("By speaker", hint "Uses your speaker names") are the rows the core knows, in that order; put an entry there and it becomes one more chip on that row. Any other string opens a row of its own, after the known ones, in the order the targets are registered; its icon is the summary icon when the string starts with `summary`, else a plain download icon. No `group`: a row of its own for that one entry (a group named like a lone entry's id never joins it) |
| `group_label` | The row's title. The first non-empty `group_label` of any target in the group counts (so an extension can retitle a core row such as `"transcript"`, and the title is the same for every recording, whichever entries can run), else the core's title for a known row, else the `label` of the group's first target without a leading `Summary:` and a trailing `(...)` |
| `hint` | The one line under the title; the first non-empty `hint` in the group counts, else the core's line for a known row, else none |

```python
ExportTarget(
    "my-summary-md",
    "Meeting summary (Markdown)",
    ".md",
    "text/markdown",
    self._md,
    group="summary-meeting",
    group_label="Meeting summary",
    hint="Made today, 17:04",
)
ExportTarget(
    "my-summary-docx",
    "Meeting summary (Word)",
    ".docx",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    self._docx,
    group="summary-meeting",
)  # a second chip on the same row
```

Only what can be exported for the recording is listed: an entry whose `available` check answers anything but
`True`/`None` is left out of the menu (no greyed-out line); a `{"pending"}` or `{"error"}` state still shows under
the recording's title. Every row of an entry that does not exist yet therefore simply does not appear.

The `hint` is a fixed string per target, not a per-recording one. Entries registered before these fields existed keep
working: `pro-transcript` and `pro-research-*` are read as the "By speaker" row, `pro-summary-*` as one row per id.

## Listing what is loaded

`GET /api/extensions` (the built-in `txt`, `srt` and `vtt` exports are always in `exports`) returns `{api_version, extensions, panels, settings_pages, exports, upload_actions}` for the dashboard.

## Availability and upload actions

`ExportTarget.available` and the `upload_actions` hook are additions, not breaking changes: the API version
stays at 1 and extensions that do not use them behave as before. A NexusVox release that predates them ignores the extra field and never calls the hook.
and hook are simply ignored or rejected, so guard with the `nexusvox` version if you must support older ones.

### Marking an export unavailable

`ExportTarget` takes an optional `available(transcription_id) -> bool | str | None`. `True` or `None` offers
the entry as usual; `False` (or any other falsy answer such as `0`) or a string (e.g. `"No summary yet"`) leaves it out of the *Export* menu
(an upload action stays in the More menu, greyed out and not clickable, with "Not available" or the string under it). The answers come with the upload list (`exports_unavailable`, a
`{target id: reason}` object per upload in `GET /api/file-transcriptions`), not one request per link, so keep
the check cheap: it runs once per listed upload (up to 50) for each target that has one. A check that raises leaves the link on, so the export itself reports the problem.

```python
ExportTarget(
    "summary",
    "Summary (Markdown)",
    ".md",
    "text/markdown",
    self._export,
    available=lambda tid: True if self._has_summary(tid) else "No summary yet",
)
```

### Hook 4: upload actions

```python
def upload_actions(self) -> list[UploadAction]:
    return [UploadAction("summarise", "Summarise", endpoint="/api/ext/my-tab/summarise/{id}")]
```

Each action adds an entry to the More menu (⋯) of every recording in the Recordings tab.

| `UploadAction` field | Meaning |
|----------------------|---------|
| `id` | Same rules as a panel id; unique across all extensions |
| `label` | The button's text |
| `endpoint` | An absolute path on this server (no scheme, host or backslash), e.g. a route of your panel's blueprint. The button `POST`s to it, every `{id}` replaced by the upload id. It answers JSON: `error` (or `"ok": false`) is shown as an error, `note` or `message` as a note. The list reloads afterwards, so a newly possible export becomes available |
| `panel` | Instead of `endpoint`: the id of one of the same extension's own panels (any other id drops the action). Its script, loaded on the first click, calls `NexusVoxExt.registerUploadAction("<action id>", (upload, button) => ...)`; `upload` is the upload as listed by `GET /api/file-transcriptions` |

Set exactly one of `endpoint` and `panel`; anything else drops the action.

`UploadAction` also takes an optional `available(transcription_id) -> bool | str | None`, with the same answers
as `ExportTarget.available`: `True` or `None` keeps the button, any other falsy answer greys it out, and a string
greys it out with that text shown under it. The answers come with the upload list (`actions_unavailable`, an
`{action id: reason}` object per upload), so a button never fails on click for a reason you already know. Keep
the check cheap; one that raises, or does not answer within the 3 second budget of a list, leaves the button on.

```python
UploadAction(
    "speakers",
    "Speakers",
    endpoint="/api/ext/my-tab/speakers/{id}",
    available=lambda tid: True if self._licensed() else "Needs a licence",
)
```

### Showing a pending or failed state

Besides the answers above, `available` may return a small dict. It works the same for `ExportTarget` and
`UploadAction`, and it is additive: the extension API version stays 1, and the old answers keep working.

| Answer | Shown on the row |
|---|---|
| `{"pending": "<label>"}` | The label with a spinner under the recording's title; the export stays out of the menu and the button greyed out. While any row is pending, the dashboard re-fetches the Recordings list every few seconds and stops when none is, so a finished export becomes active without a page reload |
| `{"error": "<reason>", "retry": "<action id>"}` | The reason in red and a Retry button that runs the named `UploadAction`. `retry` must be an action your own extension registered; any other id is dropped with a log warning and only the reason is shown. Retry is also hidden while that action is itself greyed out for the row, and disabled while it runs |

```python
def _summary_state(self, tid: int):
    if self._summaries.has(tid):
        return True
    if self._jobs.running(tid):
        return {"pending": "Summarising…"}
    if (reason := self._jobs.failure(tid)) is not None:
        return {"error": reason, "retry": "summarise"}
    return "No summary yet"


ExportTarget("summary", "Summary (Markdown)", ".md", "text/markdown", self._export, available=self._summary_state)
UploadAction("summarise", "Summarise", endpoint="/api/ext/my-tab/summarise/{id}")
```

A dict with neither key greys the row out like `False`. The check is still called once per listed row on each
refresh, so keep it cheap. A refresh in which the check raises or is too slow keeps showing the last `pending`
answer, so a running job never looks finished because of one missed answer; a plain answer (or `True`) ends it.
The dashboard refreshes only the list that has a pending row, and only while the page and that tab are shown.

## Hook 5: change a dictation before it is typed

```python
def on_dictation(self, text: str, app: ActiveApp) -> str | None: ...
```

Called for every dictation that is about to be typed at the cursor, as the last step of the text pipeline:
the dictionary, voice commands, cleanup and translation are done. Return the
text to type instead, or `None` to leave it.

| `ActiveApp` field | Meaning |
|-------------------|---------|
| `process` | The focused app's executable file name, e.g. `Code.exe`; empty when it could not be read |
| `title` | The focused window's title; empty when it could not be read |

- **Order.** Extensions run in the order of their entry-point names (alphabetical); each sees the previous
  one's result.
- **Fallback.** An extension that raises, returns something that is not a string, or does not answer in time is logged and skipped (an `exit` call counts as a failure): the text stays as the step before it left it. All extensions share one budget per dictation: 3 seconds (`nexusvox.extensions.HOOK_TIMEOUT_S`), or 6 seconds on a PC without an NVIDIA GPU (`HOOK_TIMEOUT_CPU_S`), where the local language model is slow. `nexusvox.extensions.dictation_hook_timeout_s()` returns the limit that applies (it may probe the hardware once, so call it from a worker thread, not from an event loop). A timed-out hook keeps running in the background, its result is dropped, and it is not called again until it has returned.
- **Startup.** While the extensions are still loading right after NexusVox starts, a dictation is typed without them.
- **Empty text.** A dictation that types nothing (only "press enter") does not call the hook.
- **What is saved.** The stored transcript is the text as spoken; only what is typed (and what the paste key
  repeats) changes. An edit made by an extension keeps that dictation out of "learn from edits".
- **Not for the phone.** A remote-mic dictation is inserted by the phone, so there is no active app and the hook is not called.
- With no extension installed, dictation is exactly as before.

```python
class AppModes(Extension):
    name = "app-modes"
    api_version = 1

    def on_dictation(self, text, app):
        if app.process.lower() == "slack.exe":
            return text.rstrip(".")  # no full stop at the end of a chat message
        return None
```

## Hook 6: commands on the selected text

```python
def on_selection_command(self, selection: str, command: str, app: ActiveApp) -> str | None: ...
```

Runs on the text command key (`[hotkey].polish_key`): the user selects text, holds the hotkey, taps the text command key and
speaks a command. The core reads the selection (as for polish) and offers the selection and the spoken
`command` (what was said, possibly empty) to the extensions in entry-point order. The first one that returns a
string wins: the core pastes it over the selection, as polish does (Ctrl+Z in the app undoes it), saves the
recording as `[extension] <command>` and the paste key can repeat it. Return `None` for a command the extension
does not know; when no extension answers, the language-model polish runs as before.

The same rules as Hook 5 apply to errors (an extension that fails is skipped). The timeout differs: nobody types
during a selection command, so the hook gets 15 seconds (`SELECTION_COMMAND_TIMEOUT_S`, shared by all extensions)
instead of 3, enough for a local language model. An extension that is slower is skipped and the core polish runs. The core owns
everything around it: nothing selected, a terminal without `[polish].in_terminals`, a password field and a
focus change while the hook worked behave as for polish. Spoken commands must work in English and German; matching them is the extension's job.

```python
class Shout(Extension):
    name = "shout"
    api_version = 1

    def on_selection_command(self, selection, command, app):
        if command.strip().lower() in {"shout", "schrei"}:
            return selection.upper()
        return None
```

## Hook 7: change the text shown and exported for an upload

```python
def display_text(self, transcript: FileTranscript, text: str) -> str | None: ...
```

Called for the transcript texts the core shows or writes for a stored upload or meeting: the transcript and its
cleaned version in the Upload and Meetings lists, the text of the built-in TXT export, and every cue of the
built-in SRT and VTT exports (cue text includes its `Speaker N:` / `Me:` label). `transcript` is the stored row
as for Hook 1; *text* is the one text to change. Return the text to show instead, or `None` to leave it.

- **Stored data is untouched.** Only what is displayed or exported changes; `on_file_transcribed` and other
  extensions' export targets still receive the transcript as stored.
- **Order and fallback.** Extensions run in entry-point order, each seeing the previous result. All texts of one
  list row or one export are handled by an extension in a single call sequence on one helper thread. A text
  your hook raises on, answers with something that is not a string, or answers empty for a non-empty text keeps
  its wording. An extension that is not done in time is skipped for all texts of that call (never for some), and
  until it returns it is not called again, so exports in that window also write the raw text; this is logged.
  The budget is 3 seconds (`HOOK_TIMEOUT_S`) plus 10 ms per text, shared by the whole Upload list and per
  export.
- **Cheap.** The Upload list calls it for the transcript and the cleaned text of each of up to 50 rows, and an
  SRT export for every cue. Keep it a lookup, not a model call.
- **Subtitles.** A changed cue is re-wrapped to the subtitle line width (42 characters); an answer containing
  `-->`, or only whitespace, is dropped and the cue keeps its text. Line breaks you add are not kept.
- **Not covered.** Extension export targets build their own files from the stored transcript.

A recording whose speakers could not be told apart carries a note with the reason. The Recordings tab shows it and
then does not count a meeting's two tracks as detected speakers. The core cannot know that an extension has labelled
the speakers since, so an extension that does says so:

```python
def speaker_note(self, transcript: FileTranscript, note: str) -> str | None: ...
```

Return `""` to drop the note, another text to show instead, or `None` to leave it. It is called while the list is
built, only for recordings that have such a note, within the list's budget; a failing or slow call leaves the note.
The stored note stays as it is.

Added without an `API_VERSION` change: an extension without the hook loads and behaves as before.

```python
class SpeakerNames(Extension):
    name = "speaker-names"
    api_version = 1

    def display_text(self, transcript, text):
        names = self._names.get(transcript.id)  # {1: "Alice", 2: "Bob"}
        if not names:
            return None
        for number, name in names.items():
            text = text.replace(f"Speaker {number}:", f"{name}:")
        return text
```

## Hook 8: take over a spoken command

```python
def on_command(self, text: str, app: ActiveApp) -> tuple[str, bool] | None: ...
```

Called for every dictation before the text pipeline, as the first step of `App._run_command`: before the core's own
commands ("nexus assistant ...", the OS/window commands). The one exception is "nexus flag" (only with
`[experimental].flag_command`): the core handles it first and never offers it to the extensions. *text* is the
transcript as spoken, trimmed; no dictionary, voice command, cleanup or translation has touched it. Return `None`
when the phrase is not yours. Return `(label, opened)` to consume the dictation:

| Answer | What the core does |
|--------|--------------------|
| `None` | Nothing; the next extension is asked, then the core's own commands, then the text is typed as usual |
| `(label, True)` | Saves the dictation under *label* (e.g. `[nexus] open https://example.com`), types nothing |
| `(label, False)` | The same, and plays the error cue: the command was recognised but could not be carried out |

- **Order.** Extensions are asked in entry-point order; the first one that answers with a `(label, opened)` pair wins and the others are not called.
- **Label.** A non-empty string; it is what the dashboard history shows for the dictation. The spoken text is not stored.
- **Fallback.** An extension that raises, answers something that is not a `(non-empty str, bool)` pair, or is too slow is logged and skipped, and the dictation goes on and is typed: a broken extension never loses a dictation. That also means a hook that times out may already have carried out its action, and the phrase is then typed as well. So the hook must be quick: check the phrase, do an action that returns at once (`os.startfile` does), or start a thread of your own and answer `(label, True)`.
- **Budget.** `on_command` and `on_dictation` share the budget of one dictation (3 seconds, 6 without an NVIDIA GPU: `dictation_hook_timeout_s()`): what `on_command` takes is missing from `on_dictation`. An extension that does not override `on_command` is not called and costs nothing.
- **Startup.** While the extensions are still loading right after NexusVox starts, a dictation is not offered to any.
- **Not for the phone.** A remote-mic dictation is inserted by the phone and never runs a command; the hook is not called.
- **Speech.** Spoken commands must work in English and German; matching them is the extension's job.
- Added without an `API_VERSION` change: an extension without the hook loads and behaves as before. With no extension installed, dictation is exactly as before.

```python
class OpenSite(Extension):
    name = "open-site"
    api_version = 1

    def on_command(self, text, app):
        if text.strip().lower().rstrip(".") not in {"open my site", "öffne meine seite"}:
            return None
        os.startfile("https://example.com")  # hands the link to the default browser and returns at once
        return ("[open-site] https://example.com", True)
```

## Hook 9: protect parts of a dictation from the pipeline

```python
def protect(self, text: str, app: ActiveApp) -> tuple[str, Callable[[str], str | None]] | None: ...
```

For an extension that recognises something in the spoken words and must get it through voice commands, cleanup and
translation unharmed (a trigger phrase that stands for a longer text, say). Return `None` to leave the dictation alone.
Otherwise return `(protected, restore)`:

1. The core runs the pipeline on *protected* instead of *text*: swap what you want shielded for a placeholder the
   language model and the translator will not touch (a token without spaces, such as `⟦1⟧`, is safest).
2. At the end of the pipeline the core calls `restore(text)` twice: on the text to type and on the text to save.
   `restore` puts the real content back and returns the final text.

```
dictionary -> press enter -> protect -> voice commands -> cleanup -> translation -> restore -> on_dictation
```

- **When.** *text* is the transcript after the correction dictionary and a trailing "press enter" was split off; no
  voice command, cleanup or translation has touched it. `on_command` has already declined it.
- **Phone too.** The hook is also called for a phone (remote-mic) dictation, with an empty `ActiveApp` (`process` and
  `title` are `""`), and `restore` runs there as well. `on_dictation` is not called for the phone.
- **Restore.** `restore(text) -> str | None` must return the whole text. Return `None` (or raise) when it cannot, for
  example because the translator dropped a placeholder: the core then processes the dictation again without any
  `protect`, so a half-restored text is never typed or saved. That runs cleanup and translation a second time.
- **Fallback.** An extension whose `protect` raises, is too slow or answers something that is not a
  `(str, callable)` pair is logged and skipped; the dictation goes through unprotected. The core never loses a
  dictation to this hook.
- **Order.** Several extensions run in entry-point order and each sees the previous one's *protected* text; their
  `restore` calls run in reverse order. An extension that does not override `protect` is not called and costs nothing.
- **Budget.** `on_command`, `protect`, `restore` and `on_dictation` share the budget of one dictation (3 seconds, 6 without
  an NVIDIA GPU: `dictation_hook_timeout_s()`). Time spent in cleanup and translation between `protect` and `restore` is not charged. Keep all
  of them quick.
- **Learning.** A dictation whose text `restore` changed is not offered to "learn from edits".
- **Speech.** Matching spoken phrases must work in English and German; that is the extension's job.
- Added without an `API_VERSION` change: an extension without the hook loads and behaves as before.

```python
from nexusvox.snippets import Snippet, expand_snippets, mark_snippets, placeholders_intact


class Snippets(Extension):
    name = "snippets"
    api_version = 1

    def protect(self, text, app):
        marked, expansions = mark_snippets(text, self._snippets)
        if not expansions:
            return None
        return marked, lambda out: expand_snippets(out, expansions) if placeholders_intact(out, expansions) else None
```

## Hook 10: rewrite the polish instruction

```python
def expand_instruction(self, instruction: str, app: ActiveApp) -> str | None: ...
```

Runs on the text command key after the core has resolved the spoken words (a command phrase becomes the command's
instruction; nothing said, with no default command, becomes the built-in default instruction) and before the language model is called. Return the instruction to
send instead, or `None` to leave it. An extension can use it to expand a spoken trigger into a longer text.

- **When.** Only when no extension's `on_selection_command` (Hook 6) handled the command. The hook sees the
  instruction the model would get, not the selection.
- **Order and fallback.** Extensions run in entry-point order, each seeing the previous result, within the 15 seconds
  of `SELECTION_COMMAND_TIMEOUT_S`, one budget shared with `on_selection_command`. An extension that raises, answers something that is not a string, answers empty or is too slow is
  logged and skipped; the polish still runs with the instruction as it was. An extension that does not override the
  hook is not called.
- **Unchanged without it.** With no extension the instruction and the polish result are exactly as before. The
  saved recording keeps the spoken words or command name; only the model request sees the rewrite.
- **Speech.** Matching spoken phrases must work in English and German; that is the extension's job.
- Added without an `API_VERSION` change.

## Hook 11: change the polish result

```python
def polish_result(self, result: str, app: ActiveApp, model: str) -> str | None: ...
```

Runs on the text command key after the language model has answered and before the core pastes the answer over the
selection. `result` is the model's answer without the whitespace around the selection (the core puts the selection's leading and trailing whitespace, such as a line's newline, back around whatever the extensions return), `app` the window the polish was started in and `model` the name of the
model that produced it (the `[llm]` model of the polish task). Return the text to paste instead, or `None` to leave
it. An extension can use it to put text in by code instead of trusting the model with it, for example to swap
placeholders for a stored snippet verbatim.

- **When.** Only when the language model polished: not when an extension's `on_selection_command` (Hook 6) handled
  the command, and not when the model failed (nothing is pasted then).
- **Order and fallback.** Extensions run in entry-point order, each seeing the previous result, within the 15 seconds
  of `SELECTION_COMMAND_TIMEOUT_S`, one budget shared by the extensions; it starts after the model has answered, so a
  slow model does not use it up (nor does a wait in the core's thread pool). An extension that raises, answers something that is not a string, answers empty or
  is too slow is logged and skipped; the previous result is pasted. An extension that does not override the hook is
  not called.
- **No veto.** An empty or whitespace-only answer is ignored like `None`: the model's text is pasted, so an
  extension cannot suppress the paste. It sees the window the polish started in; the core still refuses to paste
  when the focus moved to another window meanwhile (beep), so a slow hook raises that risk.
- **Unchanged without it.** With no extension the result is pasted exactly as the model gave it. The saved recording
  and `Paste last` use the text that was pasted.
- **Speech.** The hook sees text, not speech; anything it matches in the result must work in English and German.
- Added without an `API_VERSION` change.

## Calling the language model

An extension that needs the local language model calls `nexusvox.llm.complete(config.llm, system, user)` and gets the reply
text (or `LlmError`). Both functions below take an optional fourth argument, `options`, for per-call settings:

```python
from nexusvox.llm import LlmOptions, complete, complete_reply

text = complete(config.llm, system, user, LlmOptions(max_tokens=64, num_ctx=2048))
reply = complete_reply(config.llm, system, user, LlmOptions(max_tokens=64))
if reply.truncated:  # the server stopped at the cap: `reply.text` is only the beginning of an answer
    ...
```

- **`max_tokens`** caps the reply. Ollama gets it as `num_predict`; an OpenAI-protocol server gets `max_tokens`. A
  server that answers HTTP 400 saying `max_tokens` is not supported (newer OpenAI models) is asked once more with
  `max_completion_tokens`; the model (address and name) is remembered for the session once that retry works. A 400
  about the value ("too large", "exceeds the context length") is an error and is not retried. If a server then
  refuses `max_completion_tokens`, the next try goes back to `max_tokens`.
- **`num_ctx`** sets the context size. Only Ollama reads it (`num_ctx`); an OpenAI-protocol server fixes the context
  when it loads the model, so the field is not sent. **Ollama reloads a loaded model when a request asks for another
  context size than the one it is loaded with**, and the core's own requests (warm-up, cleanup, polish) send none: a
  per-call `num_ctx` that differs from the server default makes the model switch back and forth, and on a CPU PC a load
  takes longer than the hook and cleanup timeouts. Leave `num_ctx` unset unless the extension owns the model it asks.
- **Both are optional** (positive whole numbers, else `ValueError`). With no options, or an `LlmOptions()` with nothing
  set, the request is the same as before options existed. The retry for a server that refuses the no-thinking field
  carries the options too.
- **Cut off.** `complete` returns the text only. `complete_reply` returns an `LlmReply` whose `truncated` is True when the
  server reported that it stopped at its length limit (`done_reason` / `finish_reason` `"length"`); a caller that needs the
  whole answer falls back to its input then. A reply that the cap stopped inside the model's own `<think>` block is no
  answer: both functions raise `LlmError` for it.
- Added without an `API_VERSION` change.

## Snippet matching helpers

The core no longer stores or expands snippets; that is an extension's job (the Pro extension does it). The pure
matcher stays importable from `nexusvox.snippets` for extensions that offer the same feature: `Snippet`,
`SnippetOption`, `mark_snippets(text, snippets) -> (text, expansions)`, `expand_snippets(text, expansions)`,
`placeholders_intact(text, expansions)` and `best_option(spoken, options)`. They are plain functions over plain
data (no database, no I/O). Call `mark_snippets` in `protect` and `expand_snippets` in the `restore` it returns
(Hook 9), so the placeholders pass through voice commands, cleanup and translation, also for a phone dictation. A
database that still holds the `snippets` table of an earlier NexusVox keeps it untouched; the core never reads or
writes it.
