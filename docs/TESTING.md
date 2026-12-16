# NexusVox Testing Guide

A beginner-friendly guide to understanding, running, and writing tests for NexusVox.

## What Are Tests and Why Do They Matter?

Tests are small programs that check whether your code works correctly. Each test calls a function with known inputs and verifies the output matches what you expect.

**Why bother?**

- **Catch bugs early** — A test fails immediately when something breaks, before it reaches users.
- **Refactor safely** — When you change code, tests tell you if you accidentally broke something.
- **Document behavior** — Tests show exactly how each function is supposed to work, with real examples.
- **CI guardrail** — Our GitHub Actions pipeline runs the suite on every push and pull request, across Linux and Windows on Python 3.11–3.13. A failing job shows up as a red check on the PR; treat it as blocking even though nothing enforces that mechanically yet.

## Quick Start

```bash
# Run all tests (from the project root)
pytest

# Run with verbose output (shows each test name)
pytest -v

# Stop on first failure (useful when debugging)
pytest -x

# Run a specific test file
pytest tests/test_config.py

# Run a single test function
pytest tests/test_config.py::test_save_config_roundtrip

# Combine: verbose + stop on first failure
pytest -v -x
```

## Reading Test Output

When you run `pytest -v`, you'll see output like this:

```
tests/test_config.py::test_config_dataclass_defaults PASSED
tests/test_config.py::test_load_config_from_valid_toml PASSED
tests/test_db.py::test_flag_nonexistent_id PASSED
```

- **PASSED** (green) — The test worked as expected.
- **FAILED** (red) — Something went wrong. pytest shows you exactly what happened:

```
FAILED tests/test_db.py::test_flag_nonexistent_id
    assert db.flag_transcription(9999) is True
AssertionError: assert False is True
```

This tells you: the function returned `False` when the test expected `True`. The file, line number, and actual vs expected values are all shown.

- **SKIPPED** (yellow) — The test was intentionally skipped (e.g., a required library isn't installed).
- **ERROR** — The test couldn't even run (usually an import error or broken fixture).

### The summary line

```
145 passed in 0.28s
```

Warnings are usually harmless deprecation notices. Focus on passed/failed counts.

## Test File Structure

```
tests/
├── conftest.py                    # Shared fixtures (reusable setup code)
├── app_parts.py                   # patch_app: replaces a name in every part of NexusVoxApp
├── fake_sounddevice.py            # Stands in for sounddevice in every test
├── isolation.py                   # Keeps a test run away from your models and user data
├── test_isolation.py              # The guard itself (isolation_probe.py runs in a pytest of its own)
├── test_transcription_result.py   # TranscriptionResult: text + confidence math
├── test_config.py                 # Config loading, saving, defaults
├── test_config_exports.py         # Every name nexusvox.config has to keep exporting
├── test_lang_detect.py            # Language detection (en/de/unknown)
├── test_db.py                     # Database CRUD operations
├── test_analytics.py              # Dashboard analytics queries
├── test_analytics_exports.py      # Every name dashboard.analytics has to keep exporting
├── test_analytics_js.py           # The Analytics views: markup, address, week and date helpers (Node)
├── test_analytics_week.py         # The weekly report and the words-per-day series
├── test_pip_greeting.py           # Pip's daily bubble on Home: the counts, the texts, the choice (Node)
├── test_dashboard_api.py          # Flask API endpoint integration tests
├── test_dashboard_routes.py       # Every routes_*.py module is registered
├── test_transcriber.py            # Transcriber ABC, factory, and implementations
├── test_docker_compose.py         # Container ports bound to this PC only
├── test_docker_ctl.py             # Docker profile start/stop and health checks
├── test_file_transcribe.py        # Audio file upload conversion and transcription
├── test_file_cleanup.py           # Optional LLM cleanup of uploaded transcripts
├── test_upload_audio.py          # The kept, playable copy of an uploaded file
├── test_file_jobs.py              # Background job registry behind the upload progress bar
├── test_recordings_js.py          # Recordings tab under Node (stand-in DOM fake_dom.js): list, upload dialog, extension tabs
├── test_extensions.py             # Extension interface: entry points, failing extensions, the three hooks (dummy extension)
├── test_os_commands.py            # Nexus OS command parsing and dispatch
├── test_window_manager.py         # Which windows an action may touch, close and open
├── test_experimental.py           # [experimental] dashboard side: endpoints not registered and elements hidden by default, back with the flag
├── test_experimental_voice.py     # [experimental] voice side: OS commands and "nexus flag" typed as text by default
├── test_hotkey.py                 # Hotkey modes, bindings, swallowing, command and paste marker keys
├── test_app_os_control.py         # Transcription cycle: os-control hide on skipped/failed cycles, paste last
├── test_app_lifecycle.py          # Run loop and takes: Quit, model switch guards, stale stops, press times, saving off the loop
├── test_edit_watch.py             # Learn from edits: span mapping, suggestions, watcher thread
├── test_snippets.py               # Snippet matcher kept for extensions: triggers, options best match
├── test_cleanup.py                # Auto cleanup prompts, plausibility guard, every fallback (no server needed)
├── test_clipboard.py              # Clipboard writes excluded from the Windows clipboard history (Windows only)
├── test_commands.py               # Command phrases and aliases, default command, starters, preset migration, storage
├── test_polish.py                 # Language model client (Ollama/OpenAI protocols, failures) and polish prompts
├── test_hub_files.py              # Parakeet's download: stalls, trickles, resume, the figures
├── test_package_layout.py         # Logger names, layers, package inits, the paths Pro imports
├── test_pipeline.py               # Text pipeline: typed vs saved text, press enter, translation, learnable
└── test_voice_commands.py         # Voice command text formatting substitutions
```

### What each file tests

| File | Source Module | What It Verifies |
|------|-------------|-----------------|
| `test_transcription_result.py` | `transcription/transcriber.py` | Text accumulation from streaming deltas, confidence calculation from logprobs |
| `test_config.py` | `config.py` | TOML loading with missing files/sections/keys, save/load roundtrip, default values |
| `test_config_exports.py` | `config.py`, `config_sections/` | The names `nexusvox.config` must keep exporting, sections never importing it back, hardware patches reaching the defaults |
| `test_lang_detect.py` | `dictation/lang_detect.py` | English detection, German detection, unknown for unsupported languages |
| `test_db.py` | `storage/db.py` | Save, retrieve, flag, correct transcriptions; empty database edge cases |
| `test_analytics.py` | `dashboard/analytics_*.py` | Overview stats, word counting, time grouping, heatmap shape, date filtering |
| `test_analytics_exports.py` | `dashboard/analytics.py` | The names `nexusvox.dashboard.analytics` must keep exporting |
| `test_analytics_week.py` | `dashboard/analytics_week.py`, `analytics_usage.get_words_per_day` | Week boundaries (Monday to Sunday), words per day, meetings, new dictionary entries, the headline, the endpoints |
| `test_pip_greeting.py` | `dashboard/analytics_pip.py`, `static/dashboard-pip-texts.js`, `static/dashboard-pip-greeting.js` | The counts behind Pip's bubble (counts only, formatting-command detection, cached totals), the texts rules, the order milestone / tip / statistic, once a day, dismissal, the catch-up for an existing history, never-used detection |
| `test_pip_tour.py` | `static/dashboard-pip-whats-new.js`, `static/dashboard-pip-tour.js` | The what's-new data file, once per version, no entries = no popup, a first installation, the popup replacing the daily bubble (and not using it up), Show Pip off, the steps and their buttons, Show me continuing the tour, the sidebar's What's new link |
| `test_analytics_js.py` | `static/dashboard-analytics.js` | The three Analytics views in the markup, the view in the address, week and date helpers |
| `test_dashboard_routes.py` | `dashboard/__init__.py`, `dashboard/routes_*.py` | Every topic module's routes reach the app |
| `test_dashboard_api.py` | `dashboard/routes_*.py` | All `/api/*` HTTP endpoints return correct status codes and JSON shape |
| `test_transcriber.py` | `transcription/transcriber.py` | BaseTranscriber ABC, factory function, VoxtralRealtimeTranscriber (the custom realtime client), OpenAIHttpTranscriber |
| `test_docker_compose.py` | `docker/docker-compose.yml`, `config.py` | Ports published on 127.0.0.1 only; `localhost` container URLs sent to 127.0.0.1 |
| `test_model_note.py` | `dashboard/api_model_move.py`, `dashboard/model_move.py`, `static/dashboard-model-note.js` | Who sees Home's note about Parakeet Ultra, closing it, the download that ends in a switch, the model of a new install, v3 as the way out when Ultra cannot be fetched |
| `test_docker_ctl.py` | `system/docker_ctl.py` | Docker profile start/stop, health-check waiting |
| `test_file_transcribe.py` | `transcription/file_transcribe.py` | Extension detection, WAV passthrough, audio conversion, chunking |
| `test_file_cleanup.py` | `file_cleanup.py` | Chunking at paragraphs and sentences (English and German), speaker labels kept, per-passage fallback, giving up on a dead model, progress |
| `test_upload_audio.py` | `dashboard/api_files.py` | Copy kept, played (byte ranges), switched off, deleted; failed copy, full disk, failed job, quit while saving, start-up sweep; file in use, drive not connected, changed audio folder; original file untouched |
| `test_file_jobs.py` | `dashboard/file_jobs.py` | Upload job stages and progress, done/error mapping, one running job at a time, pruning, unread finished job |
| `test_dashboard_scripts.py` | `dashboard/static/dashboard-*.js` | The fixed load order in `index.html`, no script left out, no function declared twice, and all scripts running together under Node against a stand-in page, `DOMContentLoaded` included: a name used before a later file defines it, or an id missing from `index.html` and used at load, fails. Code that runs only after a reply or a user action is not exercised |
| `test_extensions.py` | `extensions.py` | Entry-point loading, a failing / mis-versioned / badly named extension skipped, the upload hook with a dummy extension, the dictation hook (order, chaining, failure and timeout fallback) and the selected-text command hook, panel static files and blueprint, export download |
| `test_os_commands.py` | `dictation/os_commands.py` | Nexus command parsing, action dispatch, unknown app handling |
| `test_window_manager.py` | `system/window_manager.py` | Window matching by process, close never kills a prompting app, open with special paths (Windows only) |
| `test_experimental.py` | `config.py`, `dashboard/routes_*.py` | `[experimental]` flags: strict bool parsing, endpoints not registered and page elements hidden by default, each flag bringing back only its feature |
| `test_experimental_voice.py` | `app/commands.py` | The voice commands "nexus <window action>" and "nexus flag" are typed as text by default and run with their flag |
| `test_hotkey.py` | `dictation/hotkey.py` | Hold/toggle modes, key bindings and swallowing, the voice command key and the paste key (first marker wins, typed normally outside a recording) |
| `test_app_os_control.py` | `app/cycle.py`, `app/polish.py` | The cycle's control flow with mocked collaborators: `::hide` after a skipped or failed command recording, pasting the last text |
| `test_app_lifecycle.py` | `app/core.py`, `app/cycle.py`, `app/models.py` | Quit reaches the shutdown, a model switch is refused during a dictation, a stale stop does not skip a held press, press times stay per take, saving stays off the event loop |
| `test_edit_watch.py` | `dictation/edit_watch.py` | Locating the pasted span, ignoring text typed around it, rejecting rewrites and language mix-ups (English and German), watcher thread with fake fields |
| `test_snippets.py` | `snippets.py` | Trigger matching (English and German), longest trigger first, placeholders surviving voice commands, option best match (the matcher extensions import) |
| `test_cleanup.py` | `dictation/cleanup.py` | Off and short dictations skip the model, the short timeout, tag stripping, model failures, replies that answer, carry out, translate or lose a line break |
| `test_clipboard.py` | `dictation/clipboard.py` | Text round-trips through the real clipboard with the history-exclusion formats set; empty text (skipped off Windows) |
| `test_commands.py` | `dictation/commands.py`, `storage/db.py` | Default command, phrase matching (case, hyphens, German aliases), words after the phrase, the nine starters, the one-time migration of the old presets and the one-time seeding, storage with one default and unique phrases |
| `test_polish.py` | `llm.py`, `dictation/polish.py` | Request shape for both protocols, every failure as `LlmError`, default instruction, code-fence stripping (no server needed) |
| `test_hub_files.py` | `system/hub_files.py` | The Parakeet download goes on after a stall or a trickle, leaves a slow steady line alone, reports bytes, speed and stall; the server and the clock are fakes |
| `test_package_layout.py` | the whole package | Fixed logger names, `storage/` and `system/` import nothing built on them, every package `__init__.py` is a docstring only, the paths Pro imports stay real modules |
| `test_pipeline.py` | `dictation/pipeline.py` | Order of dictionary, press enter, voice commands and translation; typed vs saved text; when an edit can be learned |
| `test_voice_commands.py` | `dictation/voice_commands.py` | New line/paragraph/tab/all-caps substitutions (English and German), structural category toggles, German number words, comma interactions, passthrough |

### What we DON'T test (and why)

These modules depend on Windows APIs or real hardware and can't run in a test environment:

- `dictation/injector.py` — Win32 SendInput, clipboard access
- `dictation/hotkey.py` — pynput keyboard hooks
- `audio/capture.py` — sounddevice microphone capture
- `system/tray.py` — pystray system tray
- `dictation/feedback.py` — sounddevice audio output
- `app/` — orchestrates all of the above

## Key Concepts

### No real audio

`conftest.py` replaces `sounddevice` with `tests/fake_sounddevice.py` before any test is collected, on every platform. The real library raises `OSError` at import where PortAudio is missing (the Ubuntu CI runners), and a test must not play a sound or open a microphone. The stand-in behaves like a PC without audio devices; a test that needs a device or a stream replaces the name it uses:

```python
monkeypatch.setattr(audio_module.sd, "InputStream", lambda **kw: fake_stream)
```

### Your models and data stay untouched

Every test gets temporary folders for all the app reads and writes: the Hugging Face cache (`HF_HOME`, `HF_HUB_CACHE` and the other `HF_*` folders, also the values huggingface_hub read at import), config, data, logs, database and audio (`APPDATA`, `LOCALAPPDATA`, `HOME`, `USERPROFILE` and the working directory). No fixture is needed for it, so on your PC a test sees what it sees in CI: no model is downloaded.

`tests/isolation.py` also installs an audit hook that raises `RealDataError` on any change below your real Hugging Face folders, `%APPDATA%\NexusVox`, `%LOCALAPPDATA%\NexusVox` and the checkout's `config.toml`, `nexusvox.db` and `audio/`. It covers the test process's Python code; a subprocess or a native library is held back by the temporary folders alone.

A test that needs a model that is really on the PC asks for the `real_model_cache` fixture. It points the hub cache at your real one, read only, and returns the folder; skip the test when the model is not in it.

Servers on this PC (Docker, Ollama) are not covered by this: replace `docker_ctl` and the language model calls in a test that reaches them.

### Fixtures (`conftest.py`)

Fixtures are reusable setup functions. Instead of repeating database setup in every test, you define it once as a fixture:

```python
@pytest.fixture
def db():
    """Fresh in-memory SQLite database for each test."""
    config = DatabaseConfig(path=":memory:")
    return Database(config)
```

Any test that needs a database just adds `db` as a parameter:

```python
def test_save_transcription(db):  # pytest automatically provides `db`
    record = db.save_transcription("hello", "en", 1000)
    assert record.text == "hello"
```

pytest sees the parameter name `db`, finds the matching fixture, runs it, and passes the result. No manual setup needed.

**Our fixtures:**

| Fixture | What It Provides |
|---------|-----------------|
| `db` | Fresh in-memory SQLite `Database` instance |
| `session_factory` | SQLAlchemy session factory (for analytics functions) |
| `sample_transcriptions` | Pre-populated database with 8 varied records |
| `flask_client` | Flask test client for HTTP endpoint testing |
| `real_model_cache` | The PC's real Hugging Face cache, read only (opt-in) |

### In-Memory SQLite

Instead of creating a real `.db` file, we use `sqlite:///:memory:`. This means:

- **Isolated** — Each test gets a completely empty database. Tests can't interfere with each other.
- **Fast** — No disk I/O, everything lives in RAM.
- **No cleanup** — The database disappears when the test ends. No leftover files.

### Flask Test Client

Flask provides a built-in test client that simulates HTTP requests without starting a real server:

```python
def test_get_settings(flask_client):
    resp = flask_client.get("/api/settings")
    assert resp.status_code == 200
    data = resp.get_json()
    assert "language" in data
```

No port binding, no threading, no network. Just fast, deterministic tests.

### `monkeypatch`

A built-in pytest fixture that lets you temporarily replace things during a test:

```python
def test_load_config_defaults_when_no_file(tmp_path, monkeypatch):
    # Make EXAMPLE_CONFIG_PATH point to a nonexistent file
    monkeypatch.setattr(config_module, "EXAMPLE_CONFIG_PATH", tmp_path / "nope.toml")
    cfg = load_config(tmp_path / "config.toml")
    assert cfg.language == "en"  # Falls back to default
```

The change is automatically undone after the test finishes.

`NexusVoxApp` is spread over the modules in `app/`, and each module holds its own imports, so a name such as `inject_text` exists in several of them. Replace it with `patch_app(monkeypatch, "inject_text", fake)` from `tests/app_parts.py`, which patches every part that holds the name and fails when none does.

### `pytest.approx`

For floating-point comparisons where exact equality might fail due to rounding:

```python
assert result.confidence == pytest.approx(0.2231, rel=1e-4)
```

This passes if the values are within 0.01% of each other.

### `pytest.importorskip`

Skips tests gracefully when a library isn't installed:

```python
lingua = pytest.importorskip("lingua", reason="lingua-language-detector not installed")
```

If `lingua` can't be imported, the entire test file is skipped (not failed).

## How to Write a New Test

### Step 1: Decide where it goes

- Testing a new function in `storage/db.py`? Add to `tests/test_db.py`.
- Testing a new analytics query? Add to `tests/test_analytics.py`.
- Testing a completely new module? Create `tests/test_<module_name>.py`.

### Step 2: Write the test function

Every test function must start with `test_`:

```python
def test_my_new_feature(db):
    """Describe what this test verifies."""
    # Arrange — set up the data
    db.save_transcription("hello world", "en", 2000)

    # Act — call the function you're testing
    result = db.get_recent(limit=1)

    # Assert — check the result
    assert len(result) == 1
    assert result[0].text == "hello world"
```

The **Arrange-Act-Assert** pattern keeps tests readable:
1. **Arrange** — Set up whatever data or state the test needs.
2. **Act** — Call the function under test.
3. **Assert** — Verify the result is correct.

### Step 3: Run it

```bash
pytest tests/test_db.py::test_my_new_feature -v
```

### Step 4: Lint it

```bash
ruff check tests/
ruff format tests/
```

## Evaluating Auto Cleanup Against a Real Model

The unit tests replace the language model. To see what a real model does with the cleanup prompts, run the evaluation script against your model server (Ollama by default, model and URL from `config.toml`):

```bash
python scripts/cleanup_eval.py                    # light and medium
python scripts/cleanup_eval.py --level light --model gemma4:e4b
```

It sends 15 English and German dictations - fillers, false starts, questions, orders, a prompt injection, mixed language, digits, and line breaks - and reports every word that was lost or filler that was kept, plus the median time per dictation. A reply the plausibility guard rejected counts as safe. Nothing is typed or saved. Run it after changing a prompt or switching models.

## Running Tests in CI

Tests run automatically on every push and pull request via GitHub Actions (`.github/workflows/ci.yml`). The pipeline:

1. Installs Python and dependencies (`pip install -e ".[dev]"`)
2. Runs `ruff check src/` and `ruff format --check src/`
3. Runs `pytest`

If any step fails, the CI check goes red on your PR. Fix the issue and push again.

## Troubleshooting

### "ModuleNotFoundError: No module named 'nexusvox'"

Install the package in development mode:

```bash
pip install -e ".[dev]"
```

### "1 skipped" for lang_detect tests

This is normal if `lingua-language-detector` isn't installed. Install it to run those tests:

```bash
pip install lingua-language-detector
```

### Tests pass locally but fail in CI

Check if the CI environment has all dependencies. Look at the GitHub Actions log for the exact error message.
