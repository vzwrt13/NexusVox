# Dashboard API endpoints

The JSON routes the dashboard page calls, by topic in `src/nexusvox/dashboard/routes_*.py`. Rules: `src/nexusvox/dashboard/CLAUDE.md`.

A route reads its JSON body through `_json_object` in `routes_base.py`: valid JSON that is no object is a 400 (`tests/test_dashboard_routes.py` fails on a route that reads it directly). A switch route reads `{enabled}` through `_switch`, in the same module: anything but a boolean is a 400 (`"false"` would otherwise turn the feature on), and a request without the field keeps the route's default.

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/api/settings` | Translate, hotkey mode + modifiers + key (+ the allowed modifier/key options) |
| POST | `/api/settings/hotkey` | Set the binding `{modifiers, key}` (400 on an unusable one, or on a key the paste, polish or enabled os-control command key uses: the listener would drop that marker silently) |
| POST | `/api/settings/hotkey-mode` | Set `hold` or `toggle` (400 on anything else) |
| POST | `/api/settings/feedback-mode` | Set dictation feedback `{mode}`: `sound`, `visual`, `both` (400 otherwise) |
| GET | `/api/setup` | `{needed}`: whether the first-run setup is due (`[general].setup_done` is false). The page asks at start |
| GET | `/api/setup/microphones` | `{inputs, device}`: the input devices to choose from (WASAPI names where there is that host API) and the chosen one (`[audio].device`, empty: the system default) |
| POST | `/api/setup/microphone` | Choose the dictation microphone `{device}` (400 on a name over 200 characters); returns the settings (`audio_device`). Read at every recording, so it is live |
| GET | `/api/setup/mic-level` | `{level}` 0..1 (dB scale) of the chosen microphone, the loudest chunk since the last read, or `{level: 0, error}`. The first read opens an input stream; it closes by itself 3 s after the last read |
| POST | `/api/setup/mic-level/stop` | Closes the level stream at once |
| POST | `/api/setup/complete` | Finished or skipped: sets `[general].setup_done` to true and returns the settings |
| POST | `/api/settings/mic-guard` | Toggle muting other apps' microphone sessions while recording |
| POST | `/api/settings/show-pip` | Toggle Pip, the dashboard mascot, and his speech bubbles `{enabled}` (`[general].show_pip`, live) |
| POST | `/api/settings/log-full-text` | Toggle full dictated text in the file log `{enabled}` (`[general].log_full_text`, live) |
| POST | `/api/feedback/preview` | The report the Feedback tab would send, as text: `{kind, message, include_log}` -> `{ok, preview, log_included}`; sends nothing; the reply has a `token` for this report. Errors (`{error, message}`): 400 `invalid` (unknown kind, message under 3 characters), 413 `too_large` (message over 5,000), 404 `disabled` (`[support].feedback_form_url` empty, not https, or not on `nexusvox.app`) |
| POST | `/api/feedback/send` | Posts that report to `https://nexusvox.app/api/app-feedback` (host of `feedback_form_url`, only if it is on the allow-list); only the Send click calls it. `{kind, message, include_log[, token]}` -> `{ok, log_included}`; with the `token` of the preview the user saw, that report goes out, 409 `stale` when the inputs changed since. Errors `{error, message[, retry_after]}`: the preview's errors plus 429 `rate` / `daily_cap`, 503 `offline` (no connection), 502 `server` (any other refusal) |
| POST | `/api/update/install` | *Install update* (`system/update_install.py`): download the installer the last check offered (never a URL from the page), verify its Authenticode signature, start it through a hidden waiter and quit the app; returns the status below at once, the work runs in a thread. 409 `{error, message}` (`no_update`: no check found one, `unavailable`: not the installed app, `busy`) |
| POST | `/api/update/cancel` | Stop a running download (the part file is deleted); returns the status |
| GET | `/api/update/status` | `{state, version, received, total, message}`; `state` is `idle`, `downloading`, `verifying`, `installing`, `failed` or `cancelled` |
| POST | `/api/update-check/open` | Open a project releases page in the default browser: `{url}`; 400 `{error}` for any other URL |
| POST | `/api/update-check` | Ask GitHub for the newest release (`system/update_check.py`, one GET to `api.github.com`, 5 s per phase and 8 s in total, redirects followed, only on the *Check for updates* click): `{ok, current, latest, newer, url, installer, can_install, message}` (`installer` is `{url, size, sha256}` of the newer release's `NexusVox-Update.exe` (an installer copy that keeps GitHub's download counts for updates apart), else its `NexusVox-Setup.exe`, else null; `can_install` is true when the installed app may install it, and the check is then remembered as the one offer `/api/update/install` uses); 502 `{error, message}` (`offline`, `server`, `unreadable`) when it cannot tell. `GET /api/settings` carries `app_version` |
| POST | `/api/log-folder/open` | Open the log folder in Explorer (`{ok, path}`, 500 with `error`) |
| GET | `/api/diagnostics` | The *Copy diagnostics* text (`system/diagnostics.py`): app version, Windows build, Python, CPU/GPU, model status, package versions, the config with secrets removed and the last 200 log lines without dictated text -> `{text}`; 500 `{error}`. Builds text only; no network call, no database read |
| POST | `/api/settings/store-audio` | Toggle keeping a WAV per dictation (`[database].store_audio`); the reply is the settings, with `review_tab` |
| GET | `/api/settings/stored-audio` | `{files, bytes, missing}`: stored dictation audio files that exist and their size, the dictations that name a file that is gone (the deletion clears those names), and `unreachable: true` when the audio folder and the folder it sits in are missing (a drive that is not connected; nothing else is known then) |
| POST | `/api/settings/stored-audio/delete` | Delete the audio files of all dictations (inside the database folder or the configured audio folder, never `failed`) and clear their `audio_path` (`ok`, `deleted`, `bytes`, `failed`, then the `files`/`bytes` left); 500 with `error` when the database is unavailable or the audio folder is unreachable (nothing is changed then) |
| GET | `/api/models` | List available models (filtered: GPU-only hidden on CPU systems) |
| GET | `/api/models/current` | Active model, `diarization_fallback` (true for a model without the flag when an upload with speakers can run on Parakeet v3: always from source, in the installed app only while its container answers), `diarization` (whether it can detect speakers in uploads: the model has it and the running transcriber supports it, so false for Parakeet in-process on CPU), `diarization_models` (display names of the models that can) and `diarization_hint` ("Speaker detection needs the GPU container" when only the CPU engine is the reason; in the installed app without the fallback the note about NexusVox Pro, or the container sentence with a licensed Pro; else empty; the upload toggle shows it) |
| POST | `/api/models/switch` | Switch model |
| GET | `/api/models/status` | Switch progress (polled every 2s); `downloading` / `loading` / `error` while an in-process model loads or failed to load, and `missing` while it is not downloaded and waits for the user's click, once no switch is in flight |
| GET | `/api/models/download` | The speech model's download box (first-run setup, Settings > Models): `{hardware: gpu/cpu, model, name, size, runs: local/docker/custom/no_server, backup, state: none/missing/downloading/ready/error, progress, downloaded_mb, error, offline}`; `backup` is engine "auto" on a GPU, whose CPU copy serves while the container is down. `progress` is null (a moving bar) until one percent is on disk; `downloaded_mb` only while downloading. The installed app (`is_frozen`) answers `docker` or `backup` only while a GPU server answers, else `local`, or `no_server` for a model with nothing to run here |
| GET | `/api/models/downloads` | The Settings > Models cards: one row per Parakeet model (`id`, `active`, `inprocess_only`, `speakers`: `own` / `fallback` / `none`, `fallback_name`) with the fields of the box above. The active model's row is the box's answer; another model's row has `runs` `local` (state from its copy and download job) or `docker` (state `none`: its container fetches it) |
| POST | `/api/models/download` | The user's click on *Download* or *Retry*: allows the download of the running engine's in-process model and starts it in a thread (`transcription/model_download.py`); returns the state. With `{model}` naming another Parakeet model that runs in-process (Ultra while v3 is active) it downloads and checks that model without loading it into memory (`LocalParakeetTranscriber.download_unloaded`). 400 with `refused` when the model has nothing to download on this PC |
| GET | `/api/device` | Current device: requested, resolved, cuda_available, active (`cpu`/`gpu` the running transcriber really uses, null for a custom server) |
| POST | `/api/device` | Set requested device (`auto`/`cuda`/`cpu`) — requires app restart |
| GET | `/api/voice-commands` | Voice commands config + all symbol info |
| POST | `/api/voice-commands/enabled` | Toggle voice commands |
| POST | `/api/voice-commands/numbers` | Toggle numbers-as-digits |
| POST | `/api/voice-commands/press-enter` | Toggle the trailing "press enter" command |
| POST | `/api/voice-commands/symbols` | Update active symbol list |
| POST | `/api/voice-commands/bypass-symbols` | Toggle bypass symbol commands |
| POST | `/api/voice-commands/structural` | Update active structural command list |
| POST | `/api/voice-commands/bypass-structural` | Toggle bypass structural commands |
| GET | `/api/features` | The `[experimental]` flags; the page shows `data-feature="<flag>"` elements only when on |
| GET | `/api/os-commands` | OS commands config (only with `[experimental].os_commands`) |
| POST | `/api/os-commands/enabled` | Toggle OS commands |
| POST | `/api/os-commands/apps` | Update registered apps |
| GET | `/api/flagged/<id>` | Get flagged transcription |
| POST | `/api/flagged/<id>/correct` | Save correction |
| GET | `/api/audio/<tid>` | Serve WAV audio file |
| POST | `/api/file-transcribe` | Upload an audio file and start transcribing it in the background (form field `diarize=1` labels speakers, `cleanup=light|medium` also cleans the text up with the [llm] model); 202 `{ok, job_id}`, 400 on a bad file, 409 while another job runs, 413 `{ok, error}` for a body above the 2 GB limit plus 1 MB of framing |
| GET | `/api/file-transcribe/<job_id>` | Job status: `state` (`running`/`done`/`error`), `message`, `percent`, `result`, `error` (404 for an unknown id) |
| GET | `/api/file-transcribe/current` | `{job}`: the running job, or the latest unread finished one, else `null` |
| GET | `/api/file-transcriptions` | List file transcription results (`?kind=upload` / `?kind=meeting` narrows them) |
| DELETE | `/api/file-transcriptions/<id>` | Delete an upload or a meeting with its audio files (404 unknown id) |
| GET | `/api/file-transcriptions/<id>/turns` | `{turns: [{speaker, start, end}]}` in seconds, one per speaker paragraph of the text in order (`speaker_turns` over the stored word timing; it groups words through `speaker_runs`, the same helper `speaker_paragraphs` uses, so turns and paragraphs never split differently); empty without speaker-labelled words; 404 unknown id. The Recordings tab times its speaker lines with it |
| GET | `/api/meetings/status` | `{recording, elapsed_s, folder}` |
| POST | `/api/meetings/start` | Start recording a meeting (500 with `error` when a device cannot be opened or one runs already) |
| POST | `/api/meetings/stop` | Stop it and start the transcription job: `{ok, job_id, folder}`, or `busy` when another file is being transcribed |
| GET | `/api/meetings/live` | `?after=<n>`: `{enabled, recording, segments: [{n, speaker, label, text, at_s}], status: {active, windows, load, skipped_s, error, count} \| null}` |
| POST | `/api/settings/meeting-live-transcript` | Show the live transcript during a meeting `{enabled}` (default off; applies from the next meeting) |
| GET | `/api/meetings/pending` | Recordings without a transcript `[{name, started_at}]` |
| POST | `/api/meetings/pending/<name>/transcribe` | Transcribe one (409 busy, 404 unknown) |
| DELETE | `/api/meetings/pending/<name>` | Delete one with its audio files (404 unknown) |
| GET | `/api/meetings/devices` | `{inputs, outputs, mic_device, output_device}` |
| POST | `/api/settings/meeting-hotkey` | Set the meeting hotkey `{modifiers, key}` (400 on an unusable one or a clash with dictation) |
| POST | `/api/settings/meeting-devices` | Set `{mic, output}` device names (`""` = default) |
| POST | `/api/settings/meeting-consent-hint` | Show the consent hint before a recording `{enabled}` |
| POST | `/api/settings/meeting-own-voice-label` | Name of the microphone's speaker in meeting transcripts `{label}` (empty = `Speaker 1`; read at transcription time) |
| POST | `/api/settings/meeting-store-audio` | Keep the `meeting.wav` mix after transcription `{enabled}` (default on; read at transcription time; tracks are always deleted after a successful one) |
| POST | `/api/settings/meeting-leave-dictation-out` | Drop dictated words from a meeting transcript `{enabled}` (default on; read at transcription time) |
| GET | `/api/extensions` | Loaded extensions, their dashboard panels (`id`, `title`, `script`, and `recording_script` and `badge` when the panel has one), their Settings pages (`settings_pages`: `id`, `title`, `script`, and `badge`, `section_of` and `icon` when set) and export targets (`id`, `label`, `extension`, `mimetype`); the built-in `txt`, `srt`, `vtt` exports are always listed, panels, Settings pages and extensions are empty when none is installed |
| GET | `/ext/<panel_id>/<path>` | Static file of an extension's dashboard panel or Settings page (404 for an unknown id or file) |
| GET | `/api/file-transcriptions/<id>/audio` | Playable audio kept for a row (a meeting's `meeting.wav` mix; 404 for an upload). `GET /api/file-transcriptions` adds `kind` (`upload`/`meeting`) and `has_audio`; the Recordings detail pane shows its player when there is audio |
| GET | `/api/file-transcriptions/<id>/export/<target_id>` | Download a stored upload through an export target (built-in `txt`, `srt`, `vtt`, or an extension's) (404 unknown id or target, 500 with `error` when the export raises) |
| GET | `/api/review` | Page of unreviewed recordings, newest id first (`?before_id=` cursor; returns `items` + `remaining`) |
| POST | `/api/review/<tid>/retry` | Transcribe the stored audio again with the current model (`ok`, `text`, `model`; nothing saved) |
| GET | `/api/failed-takes` | Kept recordings without text, newest first: `[{id, created_at_ms, duration_ms, stored, retrying}]`; `stored` false: only when the disk refused the file (it is in memory, gone when the app ends); with `store_audio` off they are on disk too, in `<audio_dir>/failed` |
| POST | `/api/failed-takes/<id>/retry` | Transcribe one again with the current model and save its text as a dictation (blocking; `ok`, `text` or `error`) |
| DELETE | `/api/failed-takes/<id>` | Discard one |
| POST | `/api/settings/polish-key` | Set the polish-selected-text key `{key}` (`""` = off; 400 on a clash) |
| POST | `/api/settings/cleanup-level` | Set auto cleanup `{level}`: `off`, `light`, `medium` (400 otherwise); a level other than off warms up every model in use (`llm.active_models`), the fast one included |
| POST | `/api/settings/polish-terminals` | Toggle polish in terminals `{enabled}` (`[polish].in_terminals`) |
| POST | `/api/settings/llm-model` | Set the `[llm]` model name `{model}` (400 when blank); warms it up while cleanup is on |
| GET | `/api/settings/llm-models` | Dropdown data: `recommended` (installed flag, `size_gb`, `recommended_here` from the hardware rule in docs/llm-cpu-test.md), `other` installed models from Ollama `/api/tags`, `servers` (every saved server: `name`, `url`, `protocol`, `active`, `reachable`, `models` or a short `error` such as `connection refused`, asked in parallel by `llm.server_models` and reused for 20 s (`SERVER_LIST_TTL_S`, dropped when a server is added, removed or picked), the one in use is not asked twice; `ollama` is the fixed built-in entry for Ollama at `http://127.0.0.1:11434` (`name`, `url`, `protocol`, `active`, `reachable`, `models`; never in `servers`, no `error`, plus `state`: `running`, `stopped` (not answering, but `llm.ollama_executable` finds `ollama.exe` in `%LOCALAPPDATA%\Programs\Ollama` or on PATH) or `not_installed` - neither is red: the page says "Ollama is installed but not running." with a *Start Ollama* button, or "Not installed yet" with an install link); the server in use is also in `recommended`/`other`, for an OpenAI-compatible one `other` holds its `/v1/models`), `selected`, `reachable`, `device` and `loaded`: the selected model as Ollama's `/api/ps` reports it (`llm.loaded_model`; `{plausible: true, vram_gb, ram_gb}`, or `{plausible: false, on_gpu}` when `size` is under `PLAUSIBLE_SIZE_RATIO` (0.5) of the size on disk, as Ollama does for gemma4:e2b; null when not loaded). The Models card polls this every 5 s while it is on screen and the page is visible (`createLlmRefresher`), draws only on a change and rebuilds the dropdown only when its options changed. Also `url` (the main model's server) and `roles` (`enabled`, `main_server`: the main model's server named by the same rule as every server entry, `fast`: `{url, protocol, model, server}` or null, `tasks`: `{id, label, role}` per task) for the Advanced per-task section |
| POST/DELETE | `/api/settings/llm-servers` | Save a custom server `{url, api_key?, name?}`: `llm.detect_server` asks Ollama's `/api/tags`, then the OpenAI-compatible `/v1/models` and `/models` (the three probes run at once; Ollama wins over its own `/v1` address, so an Ollama entered as `http://host:11434/v1` is saved as Ollama) and stores the address the request needs (Ollama base, or up to `/v1`) with the protocol it found; 400 with the short reason when nothing answers or the address is already saved. DELETE `{url}` forgets one (the server in `[llm]` keeps working) |
| POST | `/api/settings/ollama-start` | Start the installed Ollama (`llm.start_ollama`: its tray app `ollama app.exe` like the Start menu, else `ollama serve`, detached) and wait up to `OLLAMA_START_WAIT_S` (15 s) for its server; `{ok, running: true}`, or `{ok, running: false, hint}` when it did not answer in time, 400 `{error}` when it is not installed or cannot be started. Downloads and pulls nothing |
| POST | `/api/settings/llm-per-task` | The Advanced switch "Use different models per task" `{enabled}`; returns the `llm-models` payload. A model that falls out of use is released, one that comes into use is warmed up while cleanup is on |
| POST | `/api/settings/llm-task-role` | Move a task `{task, role}` (`dictation_cleanup`/`polish`/`file_cleanup`, `fast`/`main`) to the other model; returns the `llm-models` payload; 400 for an unknown task or role |
| POST | `/api/settings/llm-select` | Use a model of a saved server `{url, model, role}` (`role` `main`, the default, or `fast`; the fast model may also come from the main model's own server or the fast model's own server, saved or not; with cleanup on the picked model is warmed up, even when it is the one in use already): `[llm]` (or `[llm.fast]`) takes its url, protocol, api key and the model; the built-in Ollama's address is accepted too (that is how the user switches back); nothing is saved about the server used until now; 400 for an unknown server or a blank model |
| GET/POST/DELETE | `/api/settings/llm-pull` | State / start `{model}` / cancel an Ollama `/api/pull` (`llm.ModelPull`: status `idle/pulling/done/error/cancelled`, `completed`, `total`). The dashboard asks for confirmation first and selects the model only after `done` |
| GET | `/api/settings/llm-status` | `url`, `protocol`, `model`, `reachable` of the `[llm]` server and `model_installed` (false: server up, configured model missing; null: unknown). Without `protocol` every non-Ollama server would get the Ollama install link |
| POST | `/api/settings/paste-key` | Set the paste-last-text key `{key}` (`""` = off; 400 on an unknown key) |
| POST | `/api/review/<tid>` | Submit review (correct/incorrect + correction); returns dictionary `suggestions` diffed from the correction |
| GET | `/api/dictionary` | List correction-dictionary entries |
| POST | `/api/dictionary` | Add or update an entry (`wrong`, `right`) |
| DELETE | `/api/dictionary/<id>` | Remove an entry |
| GET | `/api/commands` | List commands (sorted by name) and the names of the `starters` |
| POST | `/api/commands` | Add, or update with `id` (`name`, `instruction`, `is_default`; 400 on a clash, a blank field or a wrong type) |
| DELETE | `/api/commands/<id>` | Remove a command |
| GET | `/api/dictionary/suggestions` | Pending suggestions learned from edits |
| POST | `/api/dictionary/suggestions/<id>/accept` | Turn a suggestion into an entry |
| DELETE | `/api/dictionary/suggestions/<id>` | Dismiss a suggestion |
| POST | `/api/settings/learn-from-edits` | Toggle learning from edits after a paste |
| GET | `/api/accuracy` | Corrections per 100 words over time (`period`, date range), `most_corrected`, stored `learn` outcomes and `dictionary` usage per entry |
| GET | `/api/settings/learn-from-edits-status` | How the pastes since start ended for learning: `{counts, watched, last: {outcome, message, at}}`; `watched` lists the outcome keys of watches that ran to their end (the rest were skipped; also answered without the app) |
| GET | `/api/words-per-day` | `{labels, values}`: dictated words per local day between `start` and `end` (`YYYY-MM-DD`, both optional), every day listed with 0 for a quiet one; the Overview chart |
| GET | `/api/transcription-speed` | "Transcription speed by model": a list of `{model, device, count, median_ms, median_rtf}` per transcription model and device (`cpu`, `gpu`, `local`, `remote`, `unknown` for rows saved before the device was stored), over the date range; dictations with a model and a `transcribe_ms` only; `median_rtf` is `transcribe_ms / duration_ms` (null when no dictation has a duration) |
| GET | `/api/model-speed` | "Speed by model": a list of `{model, server, level, device, count, median_ms, timeout_share}` per language model, its server (`host:port`, no credentials), cleanup level (`light`, `medium`, or `polish` for polish on selected text) and transcription device (`cpu`, `gpu`, `local`, `remote`, or null; always null for polish), over the date range; only rows that stored their model |
| GET | `/api/week` | The report behind Analytics > Your week for the Monday-to-Sunday week containing `week` (`YYYY-MM-DD`; this week when missing, unreadable or in the future): `start`, `end`, `is_current`, `first_week`, `words`, `dictations`, `time_saved_minutes`, `previous_words`, `days`, `days_dictated`, `days_counted` (the days that have started: Monday to today in the current week, 7 in a past one), `meetings` (`count`, `seconds`), `learned` (`total`, `entries`, `entries_total`, `suggestions_accepted`) |
| GET | `/api/pip/facts` | The counts behind Pip's daily bubble on Home, counts only (never a text, file name or entry): `words`, `dictations` (dictations so far), `meetings`, `uploads` (saved meeting recordings and transcribed files), `dictionary_entries`, `formatting_commands` (1 once a saved dictation contains "new paragraph", "new line" or a German form, else 0; a 0 reads as "never used"; the totals are kept until a dictation is added), `week_words`, `week_dictations`, `week_time_saved_minutes` (the This week card's numbers) and `typing_wpm` (the basis of the time estimate) |
| GET | `/api/benchmarks` | List benchmark files with summary stats |
| GET | `/api/benchmarks/compare` | Cross-model comparison with pass/fail |
| GET | `/api/benchmarks/<filename>` | Full benchmark data (summary + samples) |
