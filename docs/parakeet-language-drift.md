# Parakeet language drift on long audio

Measured 2026-12-01 after a hand test: a German podcast in a meeting recording (Docker GPU path) started with about 80 s
of English-like nonsense and then switched to correct German. The same stretch through the CPU path came out as German
from the start.

## Cause

**Nothing chooses the language, and the GPU path gives the model 60 s at a time.**

Parakeet TDT 0.6B v3 has no language input. It decides token by token from the audio of one model call and what it has
emitted so far, so the language can change, or stay wrong, in the middle of a call. How much audio one call gets differs
between the two paths:

| Step | GPU (Docker) | CPU (in-process ONNX) |
|---|---|---|
| Meeting track or upload cut into 60 s chunks | `meetings/transcribe.py` `convert_track`, `file_transcribe.py` `MAX_CHUNK_MS` | the same |
| One transcriber cycle per chunk | `file_transcribe.py` `transcribe_file` | the same |
| Audio of one model call | the whole chunk: `docker/parakeet_server.py` `_transcribe` calls `model.transcribe` once | at most 20 s (`MAX_DIRECT_S`): `local_parakeet.py` `_recognize` cuts with the shared meeting cutter `speech_cut.cut_ranges` (Silero VAD finds the speech, so quiet speech stays; silence and noise are not decoded) |
| Language passed | none: `OpenAIHttpTranscriber.finish` sends `model` (plus word-timestamp fields), the server accepts nothing else | none: `local_parakeet.py` `_decode` calls `recognize` without one |

**A forced language is not available for Parakeet.** The model card says the language is detected automatically. The
NeMo checkpoint is an `EncDecRNNTBPEModel` with no language or prompt module; language tags such as `<|de|>` exist in the
tokenizer vocabulary only. Checked here (one-off runs): sending `language=de` or `language=en` to the container returns
identical text (the field is ignored). Feeding `<|de|>` or `<|en|>` into the CPU model's decoder before decoding did not
steer the language (single-language clips lost their first words and otherwise stayed the same), and neither did priming
it with a German or English utterance. The [open discussion](https://github.com/NVIDIA-NeMo/Speech/discussions/14620) on
forcing a language shows no maintainer answer.

## How the numbers were made

Synthetic speech only, from `scripts/parakeet_language_drift.py`. It decodes through the app's own transcriber classes
with word timestamps on, as a meeting job does. The commands are in its docstring:

| Table | Run |
|---|---|
| Window length, GPU | `--gpu-url <url> --german-dir <folder>` |
| Window length, CPU | `--german-dir <folder>` |
| English passages | `--mixed --gpu-url <url> --german-dir <folder>` |
| Whisper | `--whisper --german-dir <folder>` |

"Accent" rows are an English Kokoro voice reading German or Spanish; "native" rows are a voice of that language. Kokoro
has no German voice, so the "German, native" clips were synthesised outside the script with the `pocket-tts` German model
(voice `juergen`) and passed in with `--german-dir`; without that folder those rows and cases are skipped.

## Reproduction

At normal level the native voices did not drift. In one-off runs the German one also did not with music, faster tempo,
telephone band, leading silence or shifted start points. What triggers it here is accented speech, an English passage
right before German or Spanish, and very quiet audio. In one-off runs, noise as loud as the speech (CPU) also produced
English fragments from the native German voice, and the German voice reading English was written as nonsense on both
paths (that voice may simply pronounce English badly).

GPU container, one 60 s chunk call, accented German (the reference text is German with English terms):

> The IPO for open are anthropicists that are in productivity they want in enterprise software de business the model for
> Nvidia. In Microsoft they're in Google, the clut work stabil. Aber by feeling startups, is their cash boan feel too.
> [...] If glauba, they're in productivity, they gine do a coding against Israel. Gamma Schanger Huren wie den zwischen
> jeden talk.

That is the reported symptom: English-like text, then German-like again, and much of the middle is missing.

Spanish does the same: "The EPO of OpenI and Anthropique is the thing of the seminary. The model of Nvidia, Microsoft
and Google Cloud is stable, but in many startups, the cash boon is demo."

## Window length

The script cuts the 60 s chunks further with `split_at_pauses` into windows of at most W seconds. Cells are mean word
recall in % / sentences lost (under 20 % of their words), of 45. W = 60 is today's GPU path. The "app" column is today's
CPU path (`speech_segments` at 20 s). Dictations longer than 20 s go to the container in one call too.

GPU container:

| Speech | W=10 | W=15 | W=20 | W=30 | W=60 |
|---|---|---|---|---|---|
| German, accent 1 | 36/8 | 33/10 | 34/9 | 31/11 | **28/14** |
| German, accent 2 | 45/5 | 51/2 | 54/2 | 51/5 | 62/1 |
| German, native | 77/0 | 76/0 | 77/0 | 77/0 | 77/0 |
| Spanish, native | 91/0 | 90/0 | 92/0 | 91/0 | 92/0 |
| Spanish, accent 1 | 56/3 | 43/8 | 42/9 | 30/14 | **21/24** |
| Spanish, accent 2 | 68/2 | 62/7 | 57/5 | 47/13 | **25/25** |
| English, US voice | 97/0 | 98/0 | 98/0 | 98/0 | 97/0 |
| English, GB voice | 99/0 | 99/0 | 99/0 | 99/0 | 99/0 |
| Spanish, native, at 2 % level | 52/8 | 63/5 | 63/7 | 64/8 | 75/6 |

CPU model (int8), same clips:

| Speech | W=10 | W=15 | W=20 | W=30 | W=60 | app |
|---|---|---|---|---|---|---|
| German, accent 1 | 40/8 | 37/11 | 35/13 | 31/19 | **11/36** | 35/13 |
| German, accent 2 | 36/10 | 37/7 | 37/8 | 34/13 | **23/25** | 37/8 |
| German, native | 75/0 | 73/0 | 73/0 | 74/0 | 74/0 | 73/0 |
| Spanish, native | 93/0 | 92/0 | 92/0 | 92/0 | 93/0 | 92/0 |
| Spanish, accent 1 | 67/7 | 52/11 | 53/11 | 40/16 | **20/29** | 53/11 |
| Spanish, accent 2 | 72/2 | 76/1 | 64/4 | 63/5 | **26/27** | 64/4 |
| English, US voice | 97/0 | 97/0 | 97/0 | 96/0 | 96/0 | 97/0 |
| English, GB voice | 100/0 | 100/0 | 99/0 | 99/0 | 100/0 | 99/0 |
| Spanish, native, at 2 % level | 22/27 | 24/24 | 26/21 | 37/19 | 52/16 | **0/45** |

German recall stays below 80 % even when the text is right, because the model spells English terms the German way and
word recall counts that as wrong.

How to read it:

- Spanish with an accent is clearly better in short windows on both paths.
- Accented German is mixed. The CPU model gains a lot, the GPU container gains a little on accent 1 and gets **worse**
  on accent 2. Short windows do not cure a strong accent.
- The CPU model also drifts when it is given 60 s, so the window length likely explains at least part of why the hand
  test differed between the paths.
- At normal level `app` and W=20 are identical: both cutters make the same pieces. On quiet audio they are not, see below.
- Quiet audio is worse in short windows, see "Traps".
- The CPU path got its pause cut for a related drift on long clips ([parakeet-cpu-test.md](parakeet-cpu-test.md)).

### English passages next to German or Spanish (GPU, native voices)

| Case | W=60 | W=20 | W=10 |
|---|---|---|---|
| About 35 s of English (a third of it read by the German voice), then German: sentences lost of 24, two pause lengths | 7 and 12 | 1 and 1 | 5 and 4 |
| Three English sentences inside German / Spanish: sentences lost of 18 | 2 / 3 | 0 / 1 | 0 / 1 |
| 48 clips that open with 1-3 English sentences: English lost of 96 | 14 | 14 | 12 |
| the same clips: German and Spanish lost of 720 | 109 | 27 | 13 |

This is the clearest gain from shorter windows, and no more English is lost. A short passage in another language is
still sometimes dropped at every window length.

### Cost

Request time on the GPU container for the 29 minutes of audio of the window table: 7 s at W=60, 16 s at W=20, 27 s at
W=10. On the CPU, shorter windows were not slower.

## Whisper large-v3-turbo on the same clips

faster-whisper (int8) on CPU, 60 s chunks, one start point: mean word recall % / sentences lost of 15. It does take a
language.

| Speech | Auto | Language forced |
|---|---|---|
| German, accent 1 | 35/4, first chunk taken for English and **translated** | **71/0** |
| German, accent 2 | 77/0 | 77/0 |
| German, native | 77/0 | 77/0 |
| Spanish, native | 92/0 | 92/0 |
| Spanish, accent 1 and 2 | 93/0, 91/0 | 93/0, 91/0 |
| English, US and GB voice | 97/0, 100/0 | 97/0, 100/0 |

Where it is not better:

- Three English sentences inside German or Spanish were dropped entirely, with auto and with the language forced.
  Parakeet at W=20 lost none inside German and 1 sentence inside Spanish.
- About 35 s of English followed by German, of 24 sentences: 8 lost with auto and with German forced, 9 to 10 with
  English forced. Parakeet at W=20 lost 1.
- About real time on this CPU (8 cores).

## Fix options

| | Option | Effort | Risk |
|---|---|---|---|
| 1 | **Cut the GPU Parakeet path at pauses into windows of at most 20 s** (client side, in `transcribe_file`, with word timestamps shifted per piece). Same for every language. | S | Low to medium. English unchanged here, and on LibriSpeech the app's CPU cut equals the GPU full-chunk call (2.4 % WER, [parakeet-cpu-test.md](parakeet-cpu-test.md)). Needs the cutter fix below for quiet recordings. About twice the request time. |
| 2 | **Optional language per meeting or upload (default Auto), decoded by Whisper with `language=` forced.** | M to L | The Whisper server takes no language and returns no word timestamps, so meetings would lose speaker labels and turn order until it does. A wrong or forced language rewrites passages in other languages. A language setting was removed from the app earlier. Off by default, so English is untouched. |
| 3 | **Automatic: find the track's main language over the whole recording, re-run only the stretches that differ** with Whisper forced to it. | L | Highest. The app's text detector knows English and German only, per-chunk audio detection is unreliable on accented speech, and a real English passage would be re-run and translated, which hurts English. |

**Recommendation: option 1 now, with a pause search that does not depend on the recording level.** It is small, treats
every language the same way, uses the window length of the CPU path, which was correct in the hand test, and did not
make English worse. What it buys German is mainly the stretches around English passages; for accented German the gain on
the GPU was small or negative. So run the podcast stretch again afterwards, and build option 2 only if it is still
garbled. Keep option 2 opt-in: Whisper lost more than Parakeet where English and German meet.

Traps for option 1:

- **Quiet recordings.** `split_at_pauses` treats everything under a fixed RMS of 0.002 as pause (`_analyse`). At 2 % of
  the test's level that is most of the speech: all 11 cuts at W=20 fell inside speech. One-off check on the GPU,
  Spanish: the quiet audio lost 7 of 45 sentences with cuts found on the quiet signal, 2 with the same quiet audio cut
  where the normal-level signal has its pauses, and 6 as whole chunks. Find the pauses relative to the recording's
  level.
- Do not use `speech_segments`. It also drops pieces below an absolute speech level (`_SPEECH_RMS`): the quiet clip lost
  45 of 45 sentences. The CPU path used it for audio over 20 s until #427; it now uses `speech_cut.cut_ranges` (German
  `pocket-tts` audio at 2 % of normal level: word error rate 1.00 before, 0.02 after; at normal level 0.04 both).
- Measure 10, 15 and 20 s on real speech (`scripts/parakeet_long_bench.py`) before choosing. 10 s did better after short
  English openers, 20 s after the long English passage.
- The fix proposed for invented text on silent tracks (issue #424: transcribe only the detected speech) changes the same
  step. Build one cutter for both: join neighbouring speech into pieces of up to 20 s. Short isolated speech clips made
  the CPU path drift into other languages before (`docs/internals/transcription.md`, `LocalParakeetTranscriber`).

Other European languages: the model, the missing language input and the window are the same for all 25, and Spanish
drifted like German, so the finding very likely carries over. Only German, Spanish and English were measured.

## Limits

- Synthetic speech only. The accent is an artificial stand-in; the exact trigger in the podcast is not known.
- The accent rows react strongly to small changes of the audio: resampling the test voices without a low-pass filter
  gave clearly different numbers. Meeting tracks are resampled from the device rate that way
  (`meetings/transcribe.py` `resample`, linear interpolation). Its effect was not measured: the test voices carry
  nothing above 12 kHz.
- Why a long window is worse inside the model (decoder state, attention, per-call feature normalisation) was not
  separated.
- Small samples: one text per language, three start points.
