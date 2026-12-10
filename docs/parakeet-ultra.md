# Parakeet Ultra against Parakeet v3

Measured 2026-12-10 (issue #449) to decide whether Parakeet Ultra can ship in 1.0 (2026-12-16). **Nothing in the app
changed**: this is a benchmark, the scripts to repeat it and a plan. The default model stays v3 either way.

**Verdict: ship Ultra as a selectable model on 2026-12-16, not as the default.** On FLEURS it makes fewer mistakes than
v3 in German and English, on CPU and on GPU, at the same speed and the same size, and it behaves like v3 everywhere
else that was checked (dictation, word timestamps, long audio, speaker detection, the dictionary). The cost is an
integration of about 4.5 working days for CPU and GPU together (about 3 for CPU alone), a third-party
download host that has to be pinned and hash-checked, and a weight conversion for the GPU container. Details and
estimates under [What shipping needs](#what-shipping-needs).

## What Ultra is

[`moondream/parakeet-ultra`](https://huggingface.co/moondream/parakeet-ultra) is NVIDIA's Parakeet TDT 0.6B v3
post-trained by Moondream: same architecture, same tokenizer, same 25 languages, different weights (CC-BY-4.0,
inherited from v3). [`docs/model-research.md`](model-research.md) dropped it because it only ran in Moondream's
proprietary Photon runtime. That is no longer true:

| Where | Copy | How it runs |
|---|---|---|
| CPU | [`Masterx/parakeet-tdt-0.6b-ultra-onnx`](https://huggingface.co/Masterx/parakeet-tdt-0.6b-ultra-onnx): the v3 ONNX graphs of `istupakov/parakeet-tdt-0.6b-v3-onnx` with Ultra's weights, int8 files of the same size and with the same file and tensor names | `onnx-asr`, unchanged code path; revision `99b09f03` |
| GPU | `model.safetensors` of `moondream/parakeet-ultra` (1.3 GB, fp16 and fp32 tensors), converted by us onto NVIDIA's own v3 `.nemo` with [`scripts/parakeet_ultra_convert.py`](../scripts/parakeet_ultra_convert.py): every tensor renamed and cast to fp32, the VAD head dropped; the conversion stops if a v3 tensor has no source, a shape differs, or the file holds a tensor it does not know. 723 of 729 tensors are used, the six `vad_head.*` ones are dropped, 651 differ from v3 | NeMo, the same container image as v3 |

The two copies agree with each other: on clips that need no cutting, the CPU copy's text differs from the GPU copy's by
3.4 % of the words in German and 2.9 % in English, less than v3's own int8-versus-fp32 difference (5.2 % and 4.8 %). So
the third-party ONNX export matches the weights we converted ourselves.

## How it was measured

| | |
|---|---|
| Machine | AMD Ryzen 7 5800X (16 threads), RTX 5070 Ti, Windows 11, the app's NeMo container image |
| Data | the first 300 clips of the FLEURS `test` split per language, `de_de` (4066 s of audio) and `en_us` (2892 s); the same clips for both models and both devices |
| Raw output | the text the model returns, **nothing else**: no dictionary, voice commands, cleanup, number conversion or polish, for either model |
| Normalisation | one normaliser for the reference and for both models: lower case, punctuation and hyphens removed, and numbers written one way, so "23", "twenty-three" and "dreiundzwanzig" are the same word (digits with thousands separators and decimals, number words, German compounds, years such as "nineteen ninety" or "neunzehnhundertneunzig", ordinals, percent) |
| Order | both models see every clip, one after the other, in swapped order on every second clip, in one process: load from other work hits both alike. The warm-up call of each model is not timed |
| CPU | `onnx-asr` int8 on the CPU provider, the call `LocalParakeetTranscriber` makes; clips over 20 s are cut at pauses (`split_at_pauses`), the same for both models |
| GPU | NeMo, fp32, the whole clip in one call as the container does. CUDA graphs are off for both models: two NeMo models in one process crash with "illegal memory access" otherwise (the container turns them off after a diarization for the same reason); this costs about 35 ms per dictation on each |
| Intervals | the 95 % interval of "Ultra minus v3" is a paired bootstrap over clips (2000 rounds) |

The WER figures in the README were made with a different clip sample and normaliser; compare only within this page.

## Accuracy

WER in % after number normalisation (lower is better). "No number" is the control: only the clips whose reference
contains no number at all (219 German, 185 English), so number style cannot matter.

| | Clips | v3 | Ultra | Ultra minus v3, 95 % interval | Ultra better / v3 better (clips) |
|---|---|---|---|---|---|
| **CPU German** | 300 | 7.32 | **5.28** | −2.83 to −1.33 | 83 / 25 |
| CPU German, no number | 219 | 6.71 | **4.63** | −3.12 to −1.21 | |
| **CPU English** | 300 | 6.54 | **5.60** | −1.60 to −0.34 | 71 / 33 |
| CPU English, no number | 185 | 5.78 | **5.03** | −1.36 to −0.13 | |
| **GPU German** | 300 | 4.90 | **4.38** | −0.92 to −0.12 | 54 / 30 |
| GPU German, no number | 219 | 4.11 | 3.94 | −0.61 to +0.24 (not significant) | |
| **GPU English** | 300 | 5.63 | **4.81** | −1.19 to −0.48 | 56 / 17 |
| GPU English, no number | 185 | 5.00 | **4.19** | −1.27 to −0.40 | |

Without number normalisation (letters only) the picture is the same: CPU 7.54 / 5.38 German and 7.59 / 5.93 English,
GPU 5.03 / 4.53 German and 5.93 / 5.17 English.

By clip length (number-normalised, v3 / Ultra):

| | up to 8 s | 8 to 20 s | over 20 s |
|---|---|---|---|
| CPU German (52 / 205 / 43 clips) | 4.95 / 4.95 | 7.02 / 5.58 | 9.90 / 4.43 |
| CPU English (110 / 187 / 3 clips) | 4.84 / 4.56 | 6.95 / 5.88 | 14.6 / 9.49 (3 clips) |
| GPU German | 4.21 / 4.83 | 5.45 / 4.49 | 3.40 / 3.72 |
| GPU English | 4.56 / 4.05 | 6.04 / 5.10 | 5.84 / 5.11 (3 clips) |

Reading it: the gain is real and sits in the 8 to 20 s clips; for the shortest clips (typical dictation, up to 8 s) the
two models are level, and on GPU Ultra is 0.6 points worse on the 52 short German clips (inside the noise of that
sample). Ultra loses less from int8 quantisation than v3 (CPU against GPU, 8 to 20 s German: v3 +1.6 points, Ultra
+1.1). Over 20 s the CPU numbers include the pause cutter, so they say more about cutting than about the model.

### Number style, not an error

Ultra writes numbers as digits much more consistently. In the 600 clips the references hold 93 (German) and 100
(English) digit groups; CPU v3 wrote 73 and 69 of them as digits (the rest as words), Ultra 93 and 116; on GPU v3 90 and
109, Ultra 92 and 115. This is not counted as an error above, but users see it, and the app's own number handling is
affected by it. Examples (v3 | Ultra, English, CPU):

| v3 | Ultra |
|---|---|
| Twentieth century research | 20th century research |
| in eighteen eighty nine | in 1889 |
| Since nineteen sixty six | Since 1966 |
| four hundred royal Bengal tigers and about thirty thousand | 400 royal Bengal tigers and about 30,000 |
| with one hundred percent certainty | with 100% certainty |
| a wild card / micro expressions | a wildcard / microexpressions |
| German: geteilt durch zwölf | geteilt durch 12 |
| German: Cheops-Pyramide, Sahelzone | Cheopspyramide, Sahel-Zone |
| German: Tausend, bis tausenddreihundert nach Christus | 1000 bis 1300 nach Christus |
| German: G B P | GBP |

Compounds and hyphens differ in both directions (GPU: v3 "Trex" / Ultra "T-rex", v3 "interdistrict" / Ultra
"inter-district"). One Ultra slip on GPU: "80 km50 miles" where v3 kept the space. 24 clips on CPU and 23 on GPU are
such pure style differences.

## Speed and size

| | v3 | Ultra |
|---|---|---|
| CPU real-time factor, German / English | 0.0383 / 0.0379 | 0.0386 / 0.0383 |
| CPU median latency per clip, German / English | 0.450 s / 0.351 s | 0.457 s / 0.355 s |
| CPU dictation latency, 3 s / 8 s of speech (median) | 0.149 s / 0.288 s | 0.147 s / 0.289 s |
| CPU model load | 1.8 s | 1.9 s |
| CPU RAM after load | 743 MB | about 680 MB more than v3 when both are loaded (1424 MB together) |
| GPU real-time factor, German / English | 0.0157 / 0.0184 | 0.0157 / 0.0184 |
| GPU median latency per clip, German / English | 0.203 s / 0.173 s | 0.204 s / 0.171 s |
| GPU dictation through the container's code, 3 s / 8 s (median) | 0.120 s / 0.149 s | 0.115 s / 0.141 s |
| Download CPU | about 670 MB (`istupakov`) | about 670 MB (`Masterx`): 652 MB + 18 MB + vocabulary |
| `.nemo` on disk, GPU | 2.5 GB | 2.5 GB |

Same graph, same speed: nothing to gain or lose here.

## Does Ultra work where v3 does?

All with the app's or the container's own code and only the model swapped (`scripts/parakeet_ultra_features.py`):
the CPU numbers use `LocalParakeetTranscriber._recognize` with the app's pause and VAD cutting, the GPU numbers
`docker/parakeet_server.py` `_transcribe` and, for speakers, its Sortformer functions.

| Check | Result |
|---|---|
| **Dictation** | Works through the same paths. Latency level (table above), short-clip WER level. |
| **Word timestamps** | Every clip returned a complete, ordered word list for both models (one entry per word of the text, ends never before starts). Where both models wrote the same word, the start times differ by a median of 0 ms and at most one 80 ms frame at the 95th percentile (about 1000 aligned words per language). Words on the wrong side of a known boundary (clip, 1 s silence, clip): CPU 7 of 2661 (v3 11 of 2634), GPU 2 of 2657 (v3 7 of 2618). |
| **Long recordings, CPU** (the app's cut at pauses, two 5-minute items per language) | German 5.76 % (v3) / 4.52 % (Ultra), English 7.27 % / 6.43 %; the same real-time factor of about 0.03; no out-of-order words. |
| **Long recordings, GPU** (60 s chunks, as `file_transcribe` sends them) | German 6.78 % / 4.01 %. **English 33.31 % / 5.68 %**: v3 dropped about 30 % of the words (459 of 664 on the first item, checked with a single model and with CUDA graphs on and off), Ultra kept them (660 of 664). This is the known weakness of 60 s windows ([parakeet-language-drift.md](parakeet-language-drift.md)); Ultra does not show it on this audio, but one audio sample is no proof that it is gone. |
| **Language drift on real speech** (10 windows each, results as WER; windows over 50 % in brackets) | CPU, 20 s windows: English then German 11.3 (0) / 7.9 (0); German then English 12.5 (0) / 8.7 (0); German at about −34 dB 12.3 (1) / 9.1 (0); English at −34 dB 23.3 (1) / 19.3 (1). GPU, 60 s windows: English then German 40.3 (2) / 31.7 (0); German then English 43.6 (3) / 45.4 (4); quiet German 5.9 (0) / 4.3 (0); quiet English 56.1 (5) / 45.7 (4). Ultra is better in seven of eight rows and slightly worse in one, but it **still drifts** in 60 s windows: the 20 s windows of the CPU path are what keeps both models usable. |
| **Speaker detection** | Runs end to end: Sortformer (the container's code, a separate model, untouched by the choice of speech model) on a file of alternating female and male English FLEURS clips, then Ultra's words. Both models' words all fall on their own clip's majority speaker. The file itself was a poor test: Sortformer found 4 speakers and only 2 of the 19 turn changes (short clips from different recordings, 0.5 s apart), which is a property of the diarizer and the same for both models. The word timing above is what speaker assignment depends on, and it is level. German could not be used: the FLEURS German test set has only male speakers. |
| **Vocabulary** | Neither model takes vocabulary hints; the app corrects words afterwards with the correction dictionary. On held-out halves of the clips (entries learned from one half, applied to the other with the app's `apply_dictionary`, both ways round): the dictionary lowers WER for both models by 0.1 to 0.2 points and hurts at most one clip. Entries learned from v3's mistakes applied to Ultra's output still help (German 5.28 to 5.13, English 5.60 to 5.49, one clip hurt) because many mistakes are shared (names, loanwords); Ultra needs its own entries for the rest. Existing entries stay valid. `scripts/parakeet_ultra_vocab.py` |

Not run: `scripts/parakeet_language_drift.py`. It needs the Kokoro text-to-speech package and voices, which were not
part of the approved downloads; the check above uses real FLEURS speech instead (English next to German in one window,
very quiet speech), not accented synthetic speech, which is what triggers the drift most.

## What shipping needs

Registry-driven code means most of the app follows from a new registry entry. The model is hard-coded in four places.
Effort in working days, one person, including tests.

| # | What | Where | Effort |
|---|---|---|---|
| 1 | **Registry entry** `parakeet-tdt-0.6b-ultra`: display name, description, `hf_name` `moondream/parakeet-ultra` (stored with each transcript), `docker_profile` `parakeet-ultra`, `diarization`, `word_timestamps`, `onnx_model` / quantisation, `download_repo` `Masterx/parakeet-tdt-0.6b-ultra-onnx`, `download_probe`, `download_size`, `download_bytes`, and a new `download_revision` | `src/nexusvox/config_sections/inference.py` | 0.25 |
| 2 | **Download host and pinned revision.** The ONNX copy is a third-party account (`Masterx`), not NVIDIA or Moondream, and the cache check ignores revisions. Pin revision `99b09f030a5a6efeaa13cf2cf54592100ce2c3f1`, fetch through `huggingface_hub.snapshot_download(revision=..., allow_patterns=[int8 files, vocab.txt, config.json])` into the app's models folder, and check the SHA-256 of the two `.onnx` files against values kept in the registry; refuse a mismatch. If the repository disappears, the model cannot be downloaded: mirror it before release or accept that risk (see below) | `transcription/model_download.py`, `transcribers/local_parakeet.py` | 0.75 |
| 3 | **CPU engine takes more than one model.** `local_parakeet.py` has `MODEL_ID = "parakeet-tdt-0.6b"` for the download state, preload and consent, its status and preload flags are class-wide, and it loads by `onnx-asr` model name (which fetches the `istupakov` repository). Ultra loads from the pinned snapshot with `onnx_asr.load_model("nemo-conformer-tdt", path=..., quantization="int8")`. Needs the model id per instance, the load status per model, and care for a switch while a download runs | `transcribers/local_parakeet.py`, `transcribers/auto_parakeet.py` (already uses `config.model`) | 0.75 |
| 4 | **GPU container.** `docker/parakeet_server.py` loads `nvidia/parakeet-tdt-0.6b-v3` at start and as the default of the request's `model` field. It needs a model setting (environment variable) and, for Ultra, the conversion: download the pinned `model.safetensors` (1.3 GB, hash-checked), run `parakeet_ultra_convert.py` once and keep the 2.5 GB `.nemo` in the Hugging Face volume. New compose service/profile `parakeet-ultra` with its own container name on the same port 8002 (one GPU container runs at a time; `docker_ctl` already starts and stops by profile). The first start takes about a minute longer than today. The image has to be rebuilt, which the user does with `docker compose up --build` | `docker/parakeet_server.py`, `docker/Dockerfile.parakeet`, `docker/docker-compose.yml`, `scripts/parakeet_ultra_convert.py` copied into the image, `system/docker_ctl.py` | 1.0 |
| 5 | **Auto device switch and speaker fallback** use `DEFAULT_MODEL` in places (`speaker_fallback.py` starts the default model's profile for uploads that need speakers). With Ultra selected on CPU, a speaker upload falls back to v3's container: correct, but the dashboard hint ("transcribed by Parakeet") should name it | `transcription/speaker_fallback.py`, `dashboard/static/dashboard-upload.js` | 0.25 |
| 6 | **Dashboard and texts.** The model cards are built from the registry, so they follow. Text to change by hand: first-run setup and Settings > Models wording that says "Parakeet ~670 MB", the README model and performance tables, `GettingStarted.md`, `config.example.toml` (model comment), `docs/internals/transcription.md` and `configuration.md`, `THIRD_PARTY_LICENSES.md` (CC-BY-4.0 attribution for Moondream and NVIDIA, and the `Masterx` ONNX redistribution) | see list | 0.5 |
| 7 | **Tests.** `tests/test_config.py` (unknown-model fallback, the new key), `test_model_download.py` (revision and hash), `test_local_parakeet.py` (two models, snapshot path), `test_auto_parakeet.py`, `test_dashboard_api.py` (model list), the server's model setting, the conversion helpers (already covered by `tests/test_parakeet_ultra_scripts.py`) | `tests/` | 0.5 |
| 8 | **Real-hardware check before release**: switch default to Ultra and back on a CPU-only profile and on the GPU, download from scratch, a hotkey dictation, a meeting and a speaker upload on each | manual | 0.5 |

About 4.5 days for everything; items 1 to 3, 6 and 7 alone (CPU only, the model marked as in-process only in the
registry so a GPU user is not offered a container that does not exist yet) are about 2.75 days, and a legitimate cut if
the GPU part does not fit. Do not make Ultra the default in either variant: this measurement is 300 read-speech clips per language, and nothing here says how Ultra
behaves on meetings, music or noisy rooms.

### Risks and open points

- **Third-party host.** The CPU copy lives in a personal Hugging Face repository. Pinning the revision and the file
  hashes protects against a changed repository but not a deleted one. The safer path is to ship the same files from a
  repository the project controls (CC-BY-4.0 allows it with attribution); that is an upload of 0.7 GB and a decision
  for the maintainer.
- **Claims not verified.** The model card quotes lower WERs than measured here (different normalisation and sample).
  Only the measurements on this page are the project's own. The int8 export was checked against our own conversion
  (see above), not against Moondream's reference runtime.
- **60 s windows.** Ultra drifts too (table above). The recommendation in
  [parakeet-language-drift.md](parakeet-language-drift.md) to cut the GPU path into windows of at most 20 s is still
  open and independent of the model.
- **Digits.** Ultra writes more digits than v3; text pipelines and users who liked v3's spelled-out numbers will notice.
- **Disk.** GPU: the Hugging Face volume holds the v3 `.nemo`, the Ultra safetensors and the converted `.nemo`: 3.8 GB
  more (1.3 GB weights, 2.5 GB converted `.nemo`). The image is already large.

## Reproduce

The FLEURS folders are the ones `scripts/parakeet_cpu_bench.py --fetch` writes (`de_de`, `en_us`). The paths below are the ones used on 2026-12-10; downloads and
converted files were kept in `E:/nexusvox-ultra-test/`, outside the repository and the app's model folder.

```bash
# 1. Data and models (about 0.7 GB for the CPU copy; the revision is the one measured)
uv run python scripts/parakeet_ultra_bench.py fetch E:/test/fleurs --count 300
# CPU copies: istupakov/parakeet-tdt-0.6b-v3-onnx and Masterx/parakeet-tdt-0.6b-ultra-onnx at 99b09f03, the
# *.int8.onnx files, vocab.txt and config.json of each, into E:/test/models/v3 and E:/test/models/ultra

# 2. CPU: both models, alternating, raw output
uv run python scripts/parakeet_ultra_bench.py cpu E:/test/fleurs --v3 E:/test/models/v3 \
    --ultra E:/test/models/ultra --out E:/test/results/cpu.jsonl

# 3. GPU: convert once (in a second container from the app's image; it never touches the running one), then bench
docker run --rm -v E:/test:/data -v $PWD/scripts:/scripts nexusvox-parakeet:latest python /scripts/parakeet_ultra_convert.py \
    --nemo /data/models/v3.nemo --weights /data/models/moondream-ultra.safetensors --out /data/models/ultra.nemo
docker run --rm --gpus all --ipc=host -v E:/test:/data -v $PWD/scripts:/scripts nexusvox-parakeet:latest \
    python /scripts/parakeet_ultra_bench.py gpu /data/fleurs --v3 /data/models/v3.nemo \
    --ultra /data/models/ultra.nemo --out /data/results/gpu.jsonl

# 4. Scores, number style, vocabulary
uv run python scripts/parakeet_ultra_score.py E:/test/results/cpu.jsonl --json E:/test/results/cpu-score.json
uv run python scripts/parakeet_ultra_score.py E:/test/results/gpu.jsonl --json E:/test/results/gpu-score.json
uv run python scripts/parakeet_ultra_vocab.py E:/test/results/cpu.jsonl

# 5. Features: dictation, timestamps, long audio, drift (CPU), plus speakers on GPU (see the script's docstring)
uv run python scripts/parakeet_ultra_features.py cpu E:/test/fleurs --v3 E:/test/models/v3 \
    --ultra E:/test/models/ultra --out E:/test/results/features-cpu.json
```

`v3.nemo` is NVIDIA's `parakeet-tdt-0.6b-v3.nemo` from the container's Hugging Face cache volume and
`moondream-ultra.safetensors` the `model.safetensors` of `moondream/parakeet-ultra` (revision `73175eb`, SHA-256
`c9608f36…`), copied out of the volumes the earlier hand test left behind. The CPU run takes about 10 minutes, the GPU
run about 10 minutes plus about a minute to load each model, the feature runs 6 to 8 minutes each.

| Script | What it does |
|---|---|
| `scripts/parakeet_ultra_bench.py` | both models, alternating, on FLEURS; raw output and timing as JSON lines |
| `scripts/parakeet_ultra_score.py` | WER with number-aware normalisation, number-free control, length buckets, speed, style differences |
| `scripts/parakeet_ultra_vocab.py` | dictionary learned from one half of the clips, applied to the other, for both models |
| `scripts/parakeet_ultra_features.py` | dictation latency, word timestamps, long audio, language drift, speakers (GPU) with the app's or the container's own code |
| `scripts/parakeet_ultra_convert.py` | Ultra weights onto NVIDIA's v3 `.nemo` for the container |
