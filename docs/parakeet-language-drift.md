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
| Audio of one model call | the whole chunk: `docker/parakeet_server.py` `_transcribe` calls `model.transcribe` once | at most 20 s: `local_parakeet.py` `_recognize` cuts at pauses (`MAX_DIRECT_S`) |
| Language passed | none: `OpenAIHttpTranscriber.finish` sends `model` (plus word-timestamp fields), the server accepts nothing else | none: `local_parakeet.py` `_decode` calls `model.recognize` without one |

**A forced language is not available for Parakeet.** The model card says the language is detected automatically. The
NeMo checkpoint is an `EncDecRNNTBPEModel` with no language or prompt module; language tags such as `<|de|>` exist in the
tokenizer vocabulary only. Checked here: sending `language=de` or `language=en` to the container returns identical
text (the field is ignored). Feeding `<|de|>` or `<|en|>` into the CPU model's decoder before decoding did not steer the
language (single-language clips lost their first words and otherwise stayed the same), and neither did priming it with
a German or English utterance. The [open discussion](https://github.com/NVIDIA-NeMo/Speech/discussions/14620) on
forcing a language shows no maintainer answer.

## Reproduction

Only synthetic audio. Clean native synthetic voices (German, Spanish, English) did not drift, and neither did the German
one with music, faster tempo, telephone band, leading silence or shifted start points. What triggers it is accented
speech, here an English voice reading German or Spanish, and an English passage right before German or Spanish. Noise as
loud as the speech (CPU) also produced English fragments from the native German voice. The reverse happens too: a German
voice reading English was written as nonsense on both paths (that voice may simply pronounce English badly).

GPU container, one 60 s chunk call, accented German (the reference text is German with English terms):

> The IPO von OpenREON Anthropek is das Thema der Wache. In productivity in enterprise software. In Microsoft they don't
> in Google they clut work stabil. Aber by vielen startups, is their cash boy feel too hot. The investoren showen off
> revenue groft, grasp margin on free the cash flow. Gamma Schanger Hören wie den Zwischen, jeden Tag. Beim
> Direktlisting gibt es keine Lakup, period wie beim klassischen Börsengang, [...]

That is the reported symptom: English-like text, then German again, and most of the middle is missing.

Spanish does the same, less strongly: "The bucine model of Nvidia, Microsoft y Google Cloud parece estable, but in much
startups el cash boon is demasiado alto."

## Window length

`scripts/parakeet_language_drift.py` cuts the 60 s chunks further at pauses into windows of at most W seconds. Cells are
mean word recall in % / sentences lost (under 20 % of their words), of 45. W = 60 is today's GPU path, W = 20 today's CPU
path. Dictations longer than 20 s go to the container in one call too.

GPU container:

| Speech | W=10 | W=15 | W=20 | W=30 | W=60 |
|---|---|---|---|---|---|
| German, accent 1 | 46/5 | 45/5 | 47/6 | 33/16 | **18/26** |
| German, accent 2 | 62/0 | 66/0 | 65/1 | 63/2 | 65/1 |
| German, native voice (*) | 77/0 | 76/0 | 77/0 | 77/0 | 77/0 |
| Spanish, native voice | 92/0 | 93/0 | 93/0 | 93/0 | 94/0 |
| Spanish, accent 1 | 70/1 | 66/1 | 65/1 | 67/3 | **48/13** |
| Spanish, accent 2 | 83/1 | 86/0 | 81/3 | 86/0 | **74/6** |
| English, US voice | 96/0 | 97/0 | 97/0 | 97/0 | 97/0 |
| English, GB voice | 99/0 | 99/0 | 99/0 | 99/0 | 99/0 |

CPU model (int8), same clips:

| Speech | W=10 | W=15 | W=20 | W=30 | W=60 |
|---|---|---|---|---|---|
| German, accent 1 | 38/6 | 36/10 | 32/13 | 22/24 | **11/34** |
| German, accent 2 | 55/3 | 51/5 | 49/8 | 44/13 | **30/23** |
| Spanish, native voice | 92/0 | 92/0 | 93/0 | 92/0 | 93/0 |
| Spanish, accent 1 | 77/1 | 71/3 | 71/3 | 69/4 | **46/14** |
| Spanish, accent 2 | 80/2 | 83/1 | 79/3 | 83/1 | 76/4 |
| English, US voice | 96/0 | 96/0 | 96/0 | 96/0 | 96/0 |
| English, GB voice | 100/0 | 100/0 | 99/0 | 99/0 | 100/0 |

(*) pocket-tts voice, measured outside the script. German recall stays below 80 % even when the text is right, because
the model spells English terms the German way and word recall counts that as wrong.

The CPU model drifts the same way when it is given 60 s, so the window, not the weights, is the most likely reason the
hand test differed between the paths. The CPU path got its pause cut for a related drift on long clips
([parakeet-cpu-test.md](parakeet-cpu-test.md)).

Shorter windows do not cure strong accents: "accent 1" German is still bad at 10 s.

### English passages next to German or Spanish (GPU, native voices)

| Case | W=60 | W=20 | W=10 |
|---|---|---|---|
| 35 s of English (a third of it read by the German voice), then German: sentences lost of 24 | 7 and 12 | 1 and 1 | 5 and 4 |
| Three English sentences inside German / Spanish: sentences lost | 2 / 8 | 0 / 2 | 1 / 1 |
| 48 clips that open with 1-3 English sentences: English lost of 96 | 23 | 19 | 22 |
| the same clips: German and Spanish lost of 720 | 45 | 23 | 8 |

A single clip can come out worse at 20 s than at 60 s (which sentence is lost depends on where the cut falls), but over
all of them shorter windows lose less German and Spanish and no more English. A short passage in another language is
still sometimes dropped at every window length.

### Cost

391 s of audio on the GPU container: 1.8 s at W=60, 5.4 s at W=20, 9.9 s at W=10.

## Whisper large-v3-turbo on the same clips

faster-whisper (int8) on CPU, 60 s chunks, one start point: mean word recall % / sentences lost of 15. It does take a
language.

| Speech | Auto | Language forced |
|---|---|---|
| German, accent 1 | 33/5, first chunk taken for English and **translated** | **72/0** |
| German, accent 2 | 75/0 | 76/0 |
| German, native voice (*) | 77/0 | 77/0 |
| Spanish, native voice | 92/0 | 92/0 |
| Spanish, accent 1 and 2 | 92/0, 91/0 | 92/0, 91/0 |
| English, US and GB voice | 97/0, 100/0 | 97/0, 100/0 |

Where it is not better:

- Three English sentences inside German were dropped entirely, with auto and with German forced (inside Spanish they
  were kept).
- 35 s of English followed by German, of 24 sentences: 8 lost with auto, 8 with German forced, 12 with English forced.
  Parakeet at W=20 lost 1.
- About real time on this CPU (8 cores).

## Fix options

| | Option | Effort | Risk |
|---|---|---|---|
| 1 | **Cut the GPU Parakeet path at pauses into windows of at most 20 s** (client side, in `transcribe_file`, with word timestamps shifted per piece). Same for every language. | S | Low. English unchanged here (97 % and 99 % at both lengths), and CPU-cut equals GPU full-chunk on LibriSpeech (2.4 % WER, [parakeet-cpu-test.md](parakeet-cpu-test.md)). About 3 times the request time. Does not cure strong accents. |
| 2 | **Optional language per meeting or upload (default Auto), decoded by Whisper with `language=` forced.** | M to L | The Whisper server takes no language and returns no word timestamps, so meetings would lose speaker labels and turn order until it does. A wrong or forced language rewrites passages in other languages. A language setting was removed from the app earlier. Off by default, so English is untouched. |
| 3 | **Automatic: find the track's main language over the whole recording, re-run only the stretches that differ** with Whisper forced to it. | L | Highest. The app's text detector knows English and German only, per-chunk audio detection is unreliable on accented speech, and a real English passage would be re-run and translated, which hurts English. |

**Recommendation: option 1 now.** It is small, helps every language the same way, matches the CPU behaviour that was
correct in the hand test, and does not make English worse. Then run the podcast stretch again; build option 2 only if it
is still garbled, and keep it opt-in: Whisper lost more than Parakeet where English and German meet.

Three traps for option 1:

- Use `split_at_pauses`, not `speech_segments`. The latter drops segments below an absolute speech level
  (`_SPEECH_RMS`): a quiet recording (2 % of the test's normal level) lost 14 of 15 sentences when cut that way, and none as a whole
  chunk. The CPU path has this behaviour today for audio over 20 s.
- Measure 10, 15 and 20 s on real speech (`scripts/parakeet_long_bench.py`) before choosing. 10 s did better after
  English passages, but cuts more often in the middle of a sentence.
- The fix proposed for invented text on silent tracks (issue #424: transcribe only the detected speech) changes the same
  step. Build one cutter for both: join neighbouring speech into pieces of up to 20 s. Short isolated speech clips made
  the CPU path drift into other languages before (`docs/internals/transcription.md`, `LocalParakeetTranscriber`).

Other European languages: the model, the missing language input and the window are the same for all 25, and Spanish
behaved like German, so the finding very likely carries over. Only German, Spanish and English were measured.

## Limits

- Synthetic speech only. The accent is an artificial stand-in; the exact trigger in the podcast is not known.
- Why a long window is worse inside the model (decoder state, attention, per-call feature normalisation) was not
  separated.
- Small samples: one text per language, three start points.
