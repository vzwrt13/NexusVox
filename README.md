<img src="src/nexusvox/dashboard/static/logo.svg" alt="NexusVox logo" width="72" align="left">

# NexusVox

[![CI](https://github.com/vzwrt13/NexusVox/actions/workflows/ci.yml/badge.svg)](https://github.com/vzwrt13/NexusVox/actions/workflows/ci.yml)
[![License: PolyForm Noncommercial 1.0.0](https://img.shields.io/badge/license-PolyForm%20Noncommercial%201.0.0-blue.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-Windows%2011-blue.svg)](#download)

**Your voice stays on your device.**

NexusVox is a Windows app that turns speech into text on your own PC: hold a hotkey, speak, release, and your words
appear at the cursor in whatever app you are using. It also records and transcribes meetings. Nothing is sent to a
cloud service, and there is no subscription. The app is free and source-available under the
[PolyForm Noncommercial License 1.0.0](#license).

## Download

**[Download NexusVox-Setup.exe](https://github.com/vzwrt13/NexusVox/releases/latest/download/NexusVox-Setup.exe)**
(all releases: [Releases](https://github.com/vzwrt13/NexusVox/releases))

- **Windows 10 (version 2004 or newer) or Windows 11**, 64-bit. The installer is per-user and needs no administrator rights.
- **Works on the CPU.** The speech model runs in the app itself, with no Docker and no GPU. The first-run setup shows
  the model and its size (about 670 MB) and downloads it when you click *Download*; nothing is downloaded before that.
- **An NVIDIA GPU is optional** and makes dictation much faster; see [Performance](#performance) and
  [Run from source](#run-from-source) for the GPU setup.

The installer is signed with the NightShift AI GmbH code-signing certificate, but Windows SmartScreen builds trust per
download, so a new release can still show *"Windows protected your PC"*. Click **More info**, then **Run anyway**. A
release published before its signature is ready says so in its notes and shows *Unknown publisher*; the same two
clicks apply. Check a download in the file's Properties, Digital Signatures tab, or with
`signtool verify /pa /v NexusVox-Setup.exe`. How releases are signed: [docs/SIGNING.md](docs/SIGNING.md).

After the install, the dashboard opens and walks you through the microphone and the hotkey.
[GettingStarted.md](GettingStarted.md) has the full guide with configuration and troubleshooting.

![The NexusVox analytics dashboard: a dark interface with tiles for words dictated, dictations, words per minute and time saved, above a bar chart of words per day and a ranking of the apps you dictate into.](docs/images/dashboard-analytics.png)

*Every transcription is stored locally and analysed in the built-in dashboard: words per minute, session length, usage over time.*

---

## What it does

**Dictation**

- **Push-to-talk.** Hold `Ctrl+Win`, speak, release. Or press once to start and again to stop. The hotkey is yours to change.
- **Voice commands.** Say "new line", "new paragraph" or a punctuation mark, in English or German.
- **Clean-up and rewriting.** Optionally remove fillers and fix punctuation, or select text and say how to rewrite
  it, with a language model that runs on your PC.
- **Your words.** A correction dictionary and suggestions learned from your edits, plus voice commands that rewrite selected text.
- **English and German**, detected automatically; other languages with the Whisper model.

**Meetings and files**

- **Meeting recording** without a bot in the call: your microphone and the system audio become one transcript with
  numbered speakers.
- **File transcription.** Drop in an audio file and download the text as TXT, SRT or VTT.
- **History.** Every transcription is stored locally with its audio, to replay, correct and search.

**Private by design.** Audio and text stay on your PC unless you point NexusVox at a server of your own. See
[SECURITY.md](SECURITY.md) for what the app does on your machine.

Summaries of meetings are part of [NexusVox Pro](https://nexusvox.app/pro). Everything above is the free app.

---

## Feature reference

The full list, with the settings behind each feature.

- **Push-to-talk** — hold `Ctrl+Win`, speak, release; text is injected at the cursor instantly. Or switch to *Toggle* mode in Settings: press once to start, press again to stop
- **Your own hotkey** — any modifiers, optionally ending in a key (`Ctrl+Shift+A`, `F9`, ...), set in Settings → Dictation with a *Record* button or in `config.toml`. A bound letter is swallowed while it is held as part of the combo, so it never lands in the app you are dictating into
- **GPU-backed transcription** — Parakeet runs on an NVIDIA GPU via Docker; Whisper Large V3 Turbo runs there too and is far quicker than on CPU
- **CPU fallback** — Parakeet (ONNX, int8) and Whisper Large V3 Turbo run in-process with no Docker and no GPU, for machines that have no other option
- **Three transcription models and a custom slot** — Parakeet Ultra (what a new installation starts with), Parakeet v3 (the model before it) and Whisper Large V3 Turbo for other languages; the dashboard marks which are already downloaded
- **Voice commands** — spoken formatting shortcuts (new line, new paragraph, tab, all caps, punctuation symbols), and an opt-in "press enter" / "Enter drücken" at the end of a dictation that sends a chat message
- **Paste the last text again** — hold the hotkey, tap `V` (`Ctrl+Win+V`), let go: nothing is transcribed, the text NexusVox pasted last is pasted once more. The key is set in Settings → Text & Commands (or `[hotkey].paste_key`)
- **Rewrite selected text by voice** — select text, hold the hotkey, tap your text command key and say what to do ("make it shorter", "mach es formeller") or nothing for a general clean-up; a local language model rewrites the selection in place (Ctrl+Z undoes it). Needs a model server you run — [Ollama](https://ollama.com) by default, `ollama pull gemma4:e4b` (~4.6 GB VRAM; `gemma4:e2b` without an NVIDIA GPU, which is what an unset `[llm].model` picks there) — or any OpenAI-compatible one under `[llm]`. Off until you pick a key in Settings → Text & Commands
- **Commands** — select text, hold the hotkey, tap the text command key and say what to do: "make shorter", "mach kürzer", "bullet points", "translate to English". Nine starter commands come with NexusVox, each in English and German; Settings → Commands holds them and your own (a phrase and an instruction), words after the phrase adjust it ("make shorter, and keep the numbers"), and one command can be the default for a tap of the text command key without a word
- **Auto cleanup** — off by default; *Light* removes fillers ("um", "äh"), false starts and repeated words and fixes punctuation, *Medium* also grammar. Every dictation goes through the same local model as Commands (~0.6 s with `gemma4:e4b` on a GPU, about 2-6 s on the CPU); a reply that does not look like your words cleaned up - an answer, a translation, a lost line break - is ignored and the dictation is typed as spoken. Settings → Text & Commands → *Auto Cleanup*
- **Retry a transcription** — in the Review tab, *Retry* transcribes a recording's stored audio again with the current model, e.g. after switching models. Needs *Store Audio Recordings* turned on (it is off for a new installation; the Review tab shows only while it is on or stored audio is left)
- **Learn from edits** — fix a misheard word right in the app you dictated into, and NexusVox suggests a correction-dictionary entry for it; you accept or dismiss it in Settings → Vocabulary → Correction Dictionary. It reads the text field through UI Automation for 20 seconds after a paste (`window_s`), never password fields or terminals (they expose no readable text). Under the toggle the dashboard says how the last paste ended - suggestions, nothing corrected, or why it was skipped. Off by default, `[learn_from_edits]` in `config.toml`
- **Assistant forward** — "nexus assistant <anything>" hands the sentence to a local voice assistant over a TCP port instead of typing it (off by default, `[assistant]` in `config.toml`); if nothing answers, the text is typed as usual. The assistant is a separate program you provide — see [docs/CONTROL_PORT.md](docs/CONTROL_PORT.md)
- **Command recordings** — add `Y` to the hotkey (`Ctrl+Win+Y`) and that recording is not typed but sent as a command to a local program over a TCP port, for example a window switcher that understands "focus 3" (off by default, `[os_control]` in `config.toml`). Without the full chord `Y` types normally. The receiving program is not part of this project — see [docs/CONTROL_PORT.md](docs/CONTROL_PORT.md) for the contract
- **Translate to English** — dictate in German, English or a mix and have the English version typed, while the recording and transcript are stored as spoken; a tray or dashboard toggle (off by default, `[translator]` in `config.toml`). NexusVox does not translate itself: it needs a separate local translator server that is not part of this project — see [docs/TRANSLATOR.md](docs/TRANSLATOR.md). If the server does not answer, the original text is typed
- **Meeting recording** — record a call without a bot in it: your microphone and the system audio are captured on your PC and turned into one transcript with numbered speakers (*Speaker 1* is you, the other participants follow). Start and stop it from the dashboard's Recordings tab or with its own hotkey (`Ctrl+Shift+F9`, `[meeting]` in `config.toml`); dictation keeps working meanwhile. A reminder to inform all participants appears before each recording. Meetings play back in the dashboard and can be deleted with their audio. Read [docs/MEETINGS.md](docs/MEETINGS.md) first: consent (§ 201 StGB), headset, Bluetooth
- **Flask dashboard** — analytics, settings, transcription history, audio review, and file upload, opened from the tray icon
- **Dictation feedback** — audio chimes on recording start and stop, a small live waveform at the bottom centre of the screen instead, or both (Settings > Dictation); the waveform never takes focus and ignores the mouse
- **SQLite history** — every transcription is saved; with *Store Audio Recordings* on (off by default), its audio is kept too, for review and flagging
- **Automatic language detection** — no language setting: English and German are always recognised, and every stored row is labelled with the language detected from its text

---

## Run from source

For developers and for the GPU setup. Most people want the [installer](#download).

### Requirements

- **Windows 10 (version 2004 or newer) or Windows 11** (Win32 `SendInput` and `WM_PASTE` for text injection, pynput win32 hooks for the hotkey; not portable to macOS or Linux)
- **Python 3.11+**

**Recommended — NVIDIA GPU** (Parakeet, and a much faster Whisper):
- **NVIDIA GPU** with CUDA runtime installed (VRAM depends on model — see table below)
- **Docker Desktop** + [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)

**Fallback — CPU only** (Whisper in-process, no Docker):
- No additional dependencies — `pip install` and you're done.
- Expect a noticeable wait after every utterance. Read [Performance](#performance) first; on CPU you are choosing between accuracy and responsiveness, and cannot have both.

**Optional — a local translator server:** only needed for the *Translate to English* toggle. It is a separate program, not shipped with NexusVox; [docs/TRANSLATOR.md](docs/TRANSLATOR.md) describes the one-endpoint HTTP contract so you can run your own. Without it the toggle has no effect and the dashboard says so.

**Optional — a program on the control port:** only needed for *Command recordings* and the *Assistant forward*. It is a separate program, not shipped with NexusVox; [docs/CONTROL_PORT.md](docs/CONTROL_PORT.md) describes the one-line TCP contract and has a minimal example server. Both features are off by default.

**Optional — an extension package:** NexusVox loads installed packages that register under the `nexusvox.extensions` entry-point group and can add a step after a file upload, dashboard tabs, Settings pages and export formats. None ships with NexusVox; [docs/EXTENSIONS.md](docs/EXTENSIONS.md) describes the interface. Without one nothing changes.

### GPU (recommended for speed)

```bash
# 1. Start the inference server of Parakeet Ultra, the default model (~2 GB VRAM)
cd docker && docker compose --profile parakeet-ultra up --build

# 2. Install
pip install -e .

# 3. Run
python -m nexusvox
```

The inference servers are local-only (published on `127.0.0.1`: Parakeet 8002, Whisper 8003). For LAN access, remove `127.0.0.1:` from the port line in `docker/docker-compose.yml`, at your own risk: they have no password.

A new installation starts with Parakeet Ultra: in the project's tests it made fewer mistakes than Parakeet v3, mostly in longer speech, at the same speed and size ([docs/parakeet-ultra.md](docs/parakeet-ultra.md)); its container detects speakers and needs only ~2 GB of VRAM. Start the container of the model you dictate with: while only Parakeet v3's runs, Parakeet Ultra dictates on the CPU. The first start of Parakeet Ultra's container downloads and converts the model, which takes several minutes ([GettingStarted.md](GettingStarted.md)). An existing `config.toml` keeps its model. Choose **Whisper Large V3 Turbo** in the dashboard Settings tab for languages Parakeet does not cover (it knows 25 European languages); the server URL follows automatically.

### CPU

```bash
pip install -e .
python -m nexusvox
```

Without a usable GPU, Parakeet runs in-process on the CPU (ONNX, int8 — no Docker). A config that names a model that no longer exists (Voxtral, Cohere, the smaller Whisper sizes, Distil-Whisper) falls back to Parakeet v3 with one log line. Open the dashboard from the tray icon → Settings → **Models** to pick `whisper-large-v3-turbo` for languages Parakeet does not cover, or set `[inference].model = "whisper-large-v3-turbo"` in `config.toml` before the first run.

An in-process model is downloaded only when you click *Download* in the first-run setup or under Settings → **Models** (~670 MB for Parakeet or Parakeet Ultra on CPU, ~1.6 GB for `whisper-large-v3-turbo`); it caches under `%USERPROFILE%\.cache\huggingface`, and the box shows the progress, a *Retry* after a failure and a note when the PC is offline. Until then a hotkey press plays the error sound and opens the dashboard where the button is. Speaker detection for uploads needs a Parakeet GPU container.

See [GettingStarted.md](GettingStarted.md) for the full setup guide including configuration, model selection, and troubleshooting.

---

## Model Backends

| Model | Hugging Face ID | Model license | Runtime | Resources | Docker? |
|---|---|---|---|---|---|
| Whisper Large V3 Turbo | `deepdml/faster-whisper-large-v3-turbo-ct2` | MIT | in-process (CPU) / Docker (GPU) | CPU or ~4 GB VRAM | **No** on CPU |
| Parakeet v3 | `nvidia/parakeet-tdt-0.6b-v3` | CC-BY-4.0 ¹ | Docker (GPU) / in-process ONNX int8 (CPU) | ~2 GB VRAM, or CPU (~670 MB download) | Yes on GPU |
| Parakeet Ultra (default) | `moondream/parakeet-ultra` ³ | CC-BY-4.0 ¹ | in-process ONNX int8 (CPU) / Docker (GPU, optional) | CPU (~670 MB download), or ~2 GB VRAM | **No** |
| Custom server ² | — | your server's | your own server | none on this PC | **No** |

¹ **Attribution required.** CC-BY-4.0 obliges you to credit NVIDIA (for Parakeet Ultra also Moondream) if you redistribute the model.
² **Your own backend.** Any server that speaks the OpenAI-compatible HTTP or realtime WebSocket protocol, set under `[inference.custom]`. Audio leaves this PC if the server is remote — see [docs/CUSTOM_SERVER.md](docs/CUSTOM_SERVER.md).
³ Parakeet v3 post-trained by Moondream; downloaded as the ONNX copy `Masterx/parakeet-tdt-0.6b-ultra-onnx`, pinned to one revision and checked against known checksums. If that copy cannot be fetched, the first-run setup and Settings → **Models** offer Parakeet v3 instead. Its GPU container (from source) is started with `docker compose --profile parakeet-ultra up --build`: [GettingStarted.md](GettingStarted.md). Measurements: [docs/parakeet-ultra.md](docs/parakeet-ultra.md).

Model licenses are **separate from NexusVox's own license** — NexusVox is PolyForm Noncommercial 1.0.0, but no model weights ship with it; each model is downloaded from Hugging Face under its own terms. Check the license of the model you pick, especially for commercial use.

Select your device in the dashboard Settings tab: `Auto` (detect CUDA, fall back to CPU; with Parakeet on a CUDA machine each dictation, meeting and upload uses the Docker server while it answers and CPU Parakeet when it does not, without speaker detection, and the app warms the server up at start), `GPU (CUDA)`, or `CPU`. On CPU, only the entries that run in-process are shown (Parakeet among them, without speaker detection).

---

## Performance

Measured on the FLEURS test set with `scripts/benchmark.py`. **RTF** (real-time factor) is wall time divided by audio duration — RTF 0.05 means a 10-second utterance takes half a second to transcribe. **WER** is word error rate. Lower is better for both.

| Model | Device | Language | RTF | WER | 10 s of speech takes |
|---|---|---|---:|---:|---:|
| Parakeet v3 | GPU | English | 0.017 | 5.8 % | 0.17 s |
| Parakeet v3 | GPU | German | 0.012 | 5.2 % | 0.12 s |
| Whisper Large V3 Turbo | GPU | English | 0.055 | 5.6 % | 0.55 s |
| Whisper Large V3 Turbo | GPU | German | 0.048 | 5.8 % | 0.48 s |
| Whisper Medium | CPU | English | 0.681 | 5.6 % | **6.8 s** |
| Whisper Small | CPU | English | 0.235 | 7.5 % | 2.4 s |
| Whisper Small | CPU | German | 0.186 | 10.3 % | 1.9 s |

**Why a GPU is recommended.** On CPU you have to choose between accuracy and responsiveness, and you cannot have both:

- **Whisper Medium** reaches GPU-grade accuracy on CPU — 5.6 % WER, the same as Whisper Large V3 Turbo on GPU — but takes **6.8 seconds** for a 10-second utterance. That is 12× slower than the same accuracy on GPU, and 40× slower than Parakeet. Push-to-talk stops feeling like dictation and starts feeling like a batch job.
- **Whisper Small** is quick enough to be usable, but pays for it in errors: 7.5 % WER in English and **10.3 % in German** — twice Parakeet's German error rate. Word error rate is per word, not per sentence: at 10.3 %, a 15-word sentence averages more than one wrong word, so you are correcting almost every sentence by hand.
- On GPU there is no trade-off. Parakeet delivers 5.2 % WER in German *and* returns a 10-second utterance in about an eighth of a second.

A responsive push-to-talk experience needs roughly **RTF ≤ 0.20** (see [docs/BENCHMARK_GUIDE.md](docs/BENCHMARK_GUIDE.md)). Only the German Whisper Small run clears that bar on CPU, and it is the least accurate configuration measured.

**How to read these numbers.** They come from one machine — a 16 GB NVIDIA GPU for the GPU rows, that machine's CPU for the CPU rows — so treat the ratios as meaningful and the absolute values as indicative. The GPU rows cover the full FLEURS test split (647 English / 862 German samples); the CPU rows use 200 samples each, because a full CPU run takes hours. FLEURS is read speech, so real dictation with background noise and hesitation will score worse than any row here.

Reproduce with `python scripts/benchmark.py` — see [docs/BENCHMARK_GUIDE.md](docs/BENCHMARK_GUIDE.md).

---

## Dashboard

Starting NexusVox from the Start menu or a shortcut opens the dashboard; the Windows autostart keeps it in the tray. Otherwise open it from the NexusVox tray icon (left-click) while NexusVox is running. Typing `http://localhost:47392` into the browser does not work: the dashboard only answers the page the tray opens, which carries a one-time key.

| Tab | Description |
|---|---|
| Analytics | Word count, session stats, usage charts |
| Settings | Model switcher, config editor, voice command toggles |
| Edit | Correct transcriptions in-line |
| Upload | Transcribe audio files (WAV, MP3, FLAC, OGG, WEBM, up to 2 GB); optional speaker detection with Parakeet; optional text cleanup with the local language model; download as TXT, SRT or VTT (subtitles need Parakeet's word timing). NexusVox keeps its own copy for playback, never touching your file; *Store audio of meetings and uploads* in Settings > Meetings turns that off |
| Review | Flag and replay recordings; shown only while *Store Audio Recordings* is on or stored audio is left |

![The NexusVox settings tab on the Dictation page: the hotkey with its modifier checkboxes, the hotkey mode, the microphone, the feedback style and a hint on keeping calls from hearing a dictation.](docs/images/dashboard-settings.png)

**Speaker detection (Parakeet on GPU only).** In the Recordings tab, click the upload button, choose a file, switch on *Detect speakers* and click *Transcribe*; the transcript comes back as `Speaker 1: …` paragraphs, one per turn. The Parakeet container runs NVIDIA's [Streaming Sortformer](https://huggingface.co/nvidia/diar_streaming_sortformer_4spk-v2) (`nvidia/diar_streaming_sortformer_4spk-v2`, CC-BY-4.0, ~0.5 GB download, no token) once over the whole file; it is loaded on the first upload that asks for it and only occupies the GPU while it runs, so a dictation made during that run waits a few seconds. It tells **at most 4 speakers** apart — with more, voices get merged. If the container was built before this feature, rebuild it (`docker compose --profile parakeet-ultra up --build`, or `--profile parakeet` for Parakeet v3).

*Models are switched from the Settings tab. Selecting a GPU-backed model restarts the matching Docker container and points the app at the right port; the panel below shows what you are switching to.*

---

## Documentation

- [GettingStarted.md](GettingStarted.md) — full setup guide
- [CONTRIBUTING.md](CONTRIBUTING.md) — dev setup, lint, tests, PR conventions
- [docs/TESTING.md](docs/TESTING.md) — running the test suite
- [docs/SIGNING.md](docs/SIGNING.md) — signing a release locally with the Certum certificate
- [docs/architecture.html](docs/architecture.html) — interactive component diagram: inputs, transcription backends, storage, dashboard and the local services NexusVox talks to (download and open in a browser)
- [docs/text-pipeline.html](docs/text-pipeline.html) — interactive diagram of one dictation: which commands end the cycle early, the text pipeline in order, injection and learn from edits
- [docs/TRANSLATOR.md](docs/TRANSLATOR.md) — the external translator server behind *Translate to English*
- [docs/CONTROL_PORT.md](docs/CONTROL_PORT.md) — the external program behind *Command recordings* and the *Assistant forward*
- [docs/MEETINGS.md](docs/MEETINGS.md) — recording meetings: consent, headset advice, deleting
- [docs/CUSTOM_SERVER.md](docs/CUSTOM_SERVER.md) — pointing NexusVox at your own transcription server, and the two protocols it must speak
- [SECURITY.md](SECURITY.md) — what NexusVox does on your machine, and how to report a vulnerability

---

## Free and Pro

The **core of NexusVox stays free and source-available under the PolyForm Noncommercial License 1.0.0**. That includes dictation, Commands, auto cleanup, file upload transcription and speaker detection. Basic export (TXT, SRT, VTT) is free. Nothing listed here is going to become paid.

**Pro** is a separate, commercial extension that sits next to the core. It adds on top of NexusVox and does not take anything away from it.

Pro is on sale from 1.0.6 on, with a 7-day free trial that you start in the Pro tab of the app. Pro 1.0 adds:

- **App modes**: give an app its own style (casual, formal, concise, clean-up only or your own instruction), rewritten by a local language model.
- **Snippets**: save text you type often under a short name and insert it by voice.
- **Automatic summaries** of each meeting. They start by themselves on a PC with an NVIDIA GPU (CUDA); on other PCs you start a summary by hand.
- **Ask your recordings**: search uploads and meetings offline and get an answer from the matching passages.
- **Talk analysis**: interruptions and the longest monologue per speaker, on top of the share, talk time and turns that the free app already shows.
- **Voice profiles**: with your consent, NexusVox remembers a voice you have named; the profiles stay on your PC.
- **Speaker detection without an NVIDIA GPU**, on the processor.

Details and the trial: [nexusvox.app/pro](https://nexusvox.app/pro).

Commercial use of the core needs NexusVox Pro or a commercial licence, available on request: info@nightshift-ai.de. Contributions are accepted under the [CLA](CONTRIBUTING.md#contributor-license-agreement-cla), which is what makes this possible.

---

## Contributing

Bug reports and pull requests are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md) for the dev setup, lint and test commands, and branch conventions. Please read the notes in CONTRIBUTING.md first.

---

## License

NexusVox is **source-available** under the **[PolyForm Noncommercial License 1.0.0](LICENSE)**. The licence does not allow commercial use.

In plain words:

- **Free** for private use, and for schools, public bodies, research institutions and charitable organisations. You can read, change and run the code for those purposes.
- **Commercial use** (for example inside a company) needs NexusVox Pro or a commercial licence. Write to the copyright holder, NightShift AI GmbH, info@nightshift-ai.de.

The licence text in [LICENSE](LICENSE) is the only binding wording; this summary is not legal advice.

[THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md) covers the bundled Chart.js (MIT), the licenses of the runtime dependencies and the speaker detection model.

Speech recognition models are **not** covered by this license. They are downloaded from Hugging Face at runtime under their own terms — see the [model table](#model-backends) above.

