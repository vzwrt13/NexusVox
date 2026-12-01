"""Measure how Parakeet's language drift depends on the audio given to one model call.

Synthesises podcast-style sentences dense with English terms with Kokoro TTS, puts them into the app's 60 s file
chunks and decodes them with the app's own transcriber classes and word timestamps, as a meeting job does: HTTP requests
to the container with --gpu-url, else the in-process CPU model. Each chunk is cut further with `split_at_pauses` into
windows of at most W seconds. W = 60 is the container path today. The in-process path today is the extra "app" column
(CPU only): it cuts with `speech_segments`, which also drops quiet stretches. "accent" rows are an English voice reading
German or Spanish, which is what triggers the drift; native voices are the control. Results:
docs/parakeet-language-drift.md.

    uv run --with kokoro-onnx python scripts/parakeet_language_drift.py --kokoro-dir <folder>
    uv run --with kokoro-onnx python scripts/parakeet_language_drift.py --kokoro-dir <folder> \
        --gpu-url http://127.0.0.1:8002/v1/audio/transcriptions

--mixed runs the cases with English passages next to German or Spanish, --whisper the same speech through faster-whisper
large-v3-turbo on the CPU. <folder> holds kokoro-v1.0.onnx and voices-v1.0.bin. Kokoro has no German voice: the rows
with a native German voice need --german-dir, a folder with 00.wav to 14.wav (the "de" sentences below, in order) and
quote00.wav to quote02.wav (the three QUOTES). Models must already be in the Hugging Face cache, nothing is downloaded.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import os
import re
import sys
import threading
import time
import wave
from collections.abc import Callable
from difflib import SequenceMatcher
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

SR = 16_000
CHUNK_S = 60  # file_transcribe.MAX_CHUNK_MS
PAUSE_S = 0.2
ROTATIONS = (0, 5, 10)  # three start points, so the cuts fall in different places
APP = "app"  # the column for the in-process path as it is today

SENTENCES = {
    "de": [
        "Der IPO von OpenAI und Anthropic ist das Thema der Woche.",
        "Alle reden über KI, Productivity und Enterprise Software.",
        "Das Business Model von Nvidia, Microsoft und Google Cloud wirkt stabil.",
        "Aber bei vielen Startups ist der Cash Burn viel zu hoch.",
        "Die Investoren schauen auf Revenue Growth, Gross Margin und Free Cash Flow.",
        "Salesforce, Snowflake und Palantir haben gerade ihre Earnings gemeldet.",
        "Ich glaube, der Productivity Gain durch Coding Agents ist real.",
        "Trotzdem ist die Valuation von manchen AI Companies ziemlich verrückt.",
        "Ein Chief Financial Officer fragt zuerst nach dem Return on Investment.",
        "Wenn der Market Share sinkt, hilft auch das beste Marketing nicht.",
        "Meta investiert Milliarden in Data Center und Custom Chips.",
        "Am Ende zählt, ob die Kunden das Subscription Model wirklich bezahlen.",
        "Das Narrativ vom Game Changer hören wir inzwischen jeden Tag.",
        "Beim Direct Listing gibt es keine Lock-up Period wie beim klassischen Börsengang.",
        "Unser Take dazu: abwarten, die Zahlen lesen und nicht dem Hype folgen.",
    ],
    "es": [
        "La IPO de OpenAI y Anthropic es el tema de la semana.",
        "Todo el mundo habla de AI, productivity y enterprise software.",
        "El business model de Nvidia, Microsoft y Google Cloud parece estable.",
        "Pero en muchas startups el cash burn es demasiado alto.",
        "Los inversores miran el revenue growth, el gross margin y el free cash flow.",
        "Salesforce, Snowflake y Palantir acaban de publicar sus earnings.",
        "Creo que el productivity gain gracias a los coding agents es real.",
        "Aun así, la valuation de algunas AI companies es una locura.",
        "Un Chief Financial Officer pregunta primero por el return on investment.",
        "Si baja el market share, ni el mejor marketing ayuda.",
        "Meta invierte miles de millones en data centers y custom chips.",
        "Al final importa si los clientes pagan de verdad el subscription model.",
        "El relato del game changer lo escuchamos ya todos los días.",
        "En un direct listing no hay lock-up period como en una salida a bolsa clásica.",
        "Nuestro take: esperar, leer los números y no seguir el hype.",
    ],
    "en": [
        "The initial public offerings of OpenAI and Anthropic are the topic of the week.",
        "Everyone is talking about AI, productivity and enterprise software.",
        "The business model of Nvidia, Microsoft and Google Cloud looks stable.",
        "But at many startups the cash burn is far too high.",
        "Investors look at revenue growth, gross margin and free cash flow.",
        "Salesforce, Snowflake and Palantir have just reported their earnings.",
        "I believe the productivity gain from coding agents is real.",
        "Still, the valuation of some AI companies is pretty crazy.",
        "A chief financial officer first asks about the return on investment.",
        "When market share drops, even the best marketing does not help.",
        "Meta is investing billions in data centers and custom chips.",
        "In the end it matters whether customers really pay for the subscription.",
        "We now hear the story of the game changer every single day.",
        "A direct listing has no lock-up period, unlike a classic public offering.",
        "Our take: wait, read the numbers and do not follow the hype.",
    ],
}
# Whole English sentences, as a podcast quotes someone or reads a headline.
QUOTES = [
    "As the CEO said on the earnings call, we are just getting started.",
    "Move fast, ship the product, and let the market decide.",
    "This is the biggest platform shift since the internet.",
]

# label: (sentences, Kokoro voice, phonemizer language, speed). No voice: the files of --german-dir.
VOICES = {
    "de, accent 1": ("de", "am_michael", "de", 1.1),
    "de, accent 2": ("de", "af_heart", "de", 1.1),
    "de, native": ("de", None, "de", 1.0),
    "es, native": ("es", "em_alex", "es", 1.0),
    "es, accent 1": ("es", "am_michael", "es", 1.1),
    "es, accent 2": ("es", "af_heart", "es", 1.1),
    "en, US": ("en", "am_michael", "en-us", 1.0),
    "en, GB": ("en", "bf_emma", "en-gb", 1.15),
}
QUIET = 0.02  # level of the "quiet" row, which shows what the in-process path's dropping of quiet stretches costs


def words(text: str) -> list[str]:
    return re.sub(r"[^\w\s]", " ", text.casefold()).split()


def recall_per_sentence(sentences: list[str], hypothesis: str) -> list[float]:
    """Share of each reference sentence's words found, in order, in the hypothesis."""
    reference: list[str] = []
    owner: list[int] = []
    for i, sentence in enumerate(sentences):
        reference += words(sentence)
        owner += [i] * len(words(sentence))
    hits = [0] * len(sentences)
    matcher = SequenceMatcher(None, reference, words(hypothesis), autojunk=False)
    for block in matcher.get_matching_blocks():
        for k in range(block.a, block.a + block.size):
            hits[owner[k]] += 1
    return [hit / owner.count(i) for i, hit in enumerate(hits)]


def lost(recalls: list[float]) -> int:
    return sum(r < 0.2 for r in recalls)


def to_pcm16k(audio: np.ndarray, rate: int) -> np.ndarray:
    """Float samples at `rate` as 16 kHz int16, through FFmpeg's filtered resampler (what an upload goes through)."""
    import av

    frame = av.AudioFrame.from_ndarray(audio[None, :].astype(np.float32), format="flt", layout="mono")
    frame.sample_rate = rate
    resampler = av.AudioResampler(format="s16", layout="mono", rate=SR)
    return np.concatenate([out.to_ndarray().reshape(-1) for f in (frame, None) for out in resampler.resample(f)])


class Speech:
    """The synthesised sentences, one 16 kHz int16 clip each, made once."""

    def __init__(self, kokoro_dir: Path, german_dir: Path | None) -> None:
        from kokoro_onnx import Kokoro

        self.kokoro = Kokoro(str(kokoro_dir / "kokoro-v1.0.onnx"), str(kokoro_dir / "voices-v1.0.bin"))
        self.german_dir = german_dir
        self.cache: dict[tuple, np.ndarray] = {}

    def has(self, label: str) -> bool:
        return VOICES[label][1] is not None or self.german_dir is not None

    def clips(self, label: str, sentences: list[str] | None = None) -> list[tuple[str, np.ndarray]]:
        """(sentence, audio) pairs in the voice of `label`; its own sentences unless others are given."""
        key, voice, lang, speed = VOICES[label]
        result = []
        for i, sentence in enumerate(sentences or SENTENCES[key]):
            if voice is None:
                name = f"quote{i:02d}.wav" if sentences else f"{i:02d}.wav"
                with wave.open(str(self.german_dir / name), "rb") as wf:
                    pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16)
                    result.append((sentence, to_pcm16k(pcm / 32768.0, wf.getframerate())))
                continue
            cached = (sentence, voice, lang, speed)
            if cached not in self.cache:
                self.cache[cached] = to_pcm16k(*self.kokoro.create(sentence, voice=voice, speed=speed, lang=lang))
            result.append((sentence, self.cache[cached]))
        return result


def join(items: list[tuple[str, np.ndarray]], pause_s: float = PAUSE_S) -> np.ndarray:
    gap = np.zeros(int(pause_s * SR), dtype=np.int16)
    return np.concatenate([part for _, audio in items for part in (audio, gap)])


class Parakeet:
    """The app's transcribers with word timestamps on, as a meeting job sets them."""

    def __init__(self, gpu_url: str | None) -> None:
        from nexusvox.config import InferenceConfig

        self.url = gpu_url
        self.seconds: dict[int | str, float] = {}  # decode time by window
        self.audio_s: dict[int | str, float] = {}
        if gpu_url:
            from nexusvox.transcription.transcriber import OpenAIHttpTranscriber

            self.client = OpenAIHttpTranscriber(InferenceConfig(server_url=gpu_url, device="cuda"))
        else:
            os.environ.setdefault("HF_HUB_OFFLINE", "1")
            from nexusvox.transcribers.local_parakeet import LocalParakeetTranscriber

            self.client = LocalParakeetTranscriber(InferenceConfig(device="cpu"))
        self.client.word_timestamps = True
        self.decode(np.zeros(SR, dtype=np.int16), CHUNK_S)  # load or warm up before anything is timed
        self.seconds.clear()
        self.audio_s.clear()

    async def _request(self, pcm: np.ndarray) -> str:
        await self.client.connect()
        await self.client.send_audio_chunk(pcm.tobytes())
        result = await self.client.finish(timeout=120.0)
        if not result.done:
            raise RuntimeError("the transcription request timed out")
        return result.text

    def _piece(self, pcm: np.ndarray, window: int | str) -> str:
        if self.url:
            return asyncio.run(self._request(pcm))
        samples = pcm.astype(np.float32) / 32768.0
        if window == APP:
            return self.client._recognize(samples, threading.Event())[0]
        # `_decode` is one model call; `_recognize` would cut a window over 20 s again.
        model = self.client._get_model(self.client._onnx_model, self.client._quantization)
        return self.client._decode(model, samples, 0.0)[0]

    def decode(self, audio: np.ndarray, window: int | str) -> str:
        """The app's 60 s chunks, each cut into pieces of at most `window` seconds, one model call per piece."""
        from nexusvox.transcribers.local_parakeet import split_at_pauses

        texts = []
        started = time.perf_counter()
        for start in range(0, len(audio), CHUNK_S * SR):
            chunk = audio[start : start + CHUNK_S * SR]
            if window == APP:
                ranges = [(0, len(chunk))]  # `_recognize` cuts it itself
            else:
                # split_at_pauses, not speech_segments: the latter drops quiet audio.
                ranges = split_at_pauses(chunk.astype(np.float32) / 32768.0, max_s=float(window))
            texts += [self._piece(chunk[a:b], window) for a, b in ranges if b - a >= SR // 10]
        self.seconds[window] = self.seconds.get(window, 0.0) + time.perf_counter() - started
        self.audio_s[window] = self.audio_s.get(window, 0.0) + len(audio) / SR
        return " ".join(t for t in texts if t)


def window_table(speech: Speech, engine: Parakeet, windows: list[int | str], show: bool) -> None:
    print(f"{'clip':18}" + "".join(f"  {w if w == APP else f'W={w}':<6}" for w in windows))
    rows = [(label, label, 1.0) for label in VOICES if speech.has(label)] + [("es, native, quiet", "es, native", QUIET)]
    for name, label, level in rows:
        spoken = speech.clips(label)
        cells = []
        for window in windows:
            recalls: list[float] = []
            for rotation in ROTATIONS:
                items = spoken[rotation:] + spoken[:rotation]
                audio = (join(items) * level).astype(np.int16)
                text = engine.decode(audio, window)
                recalls += recall_per_sentence([s for s, _ in items], text)
                if show and rotation == 0:
                    print(f"--- {name}, {window}: {text}")
            cells.append(f"{np.mean(recalls) * 100:3.0f}/{lost(recalls):<2}")
        print(f"{name:18}" + "".join(f"  {c:<6}" for c in cells), flush=True)
    total = len(ROTATIONS) * len(SENTENCES["de"])
    print(f"cells: mean word recall % / sentences lost (of {total}; lost = under 20 % of its words)")
    for window in windows:
        print(f"decode time {window}: {engine.seconds[window]:.1f} s for {engine.audio_s[window]:.0f} s of audio")


def mixed_cases(speech: Speech) -> list[tuple[str, list[tuple[str, np.ndarray]], float]]:
    """(name, sentences with audio, pause) for English passages before or inside German and Spanish."""
    quotes = speech.clips("en, US", QUOTES)
    cases = []
    if speech.has("de, native"):
        german_voice = speech.clips("de, native", QUOTES)
        passage = quotes + german_voice + quotes  # about 35 s of English
        for pause in (0.2, 0.02):
            cases.append((f"35 s English, then de, pause {pause}", passage + speech.clips("de, native"), pause))
    for label in ("de, native", "es, native"):
        if speech.has(label):
            own = speech.clips(label)
            cases.append((f"3 English sentences inside {label[:2]}", own[:6] + quotes + own[6:], 0.3))
    return cases


def mixed_table(speech: Speech, decode: Callable[[np.ndarray, int | str], str], windows: list[int]) -> None:
    for name, items, pause in mixed_cases(speech):
        cells = []
        for window in windows:
            recalls = recall_per_sentence([s for s, _ in items], decode(join(items, pause), window))
            cells.append(f"W={window}: {lost(recalls):2} lost, recall {np.mean(recalls) * 100:3.0f}")
        print(f"{name:36} (of {len(items)}) " + " | ".join(cells), flush=True)

    # Openers: 1 to 3 English sentences, then German or Spanish, with several pause lengths and start points.
    quotes = speech.clips("en, US", QUOTES)
    languages = [label for label in ("de, native", "es, native") if speech.has(label)]
    totals = {w: [0, 0] for w in windows}  # [English sentences lost, others lost]
    spoken = [0, 0]
    clips = 0
    for label in languages:
        own = speech.clips(label)
        for count in (1, 2, 3):
            for pause in (0.1, 0.3, 0.8, 1.5):
                for rotation in (0, 7):
                    items = quotes[:count] + own[rotation:] + own[:rotation]
                    audio = join(items, pause)
                    clips += 1
                    spoken = [spoken[0] + count, spoken[1] + len(own)]
                    for window in windows:
                        recalls = recall_per_sentence([s for s, _ in items], decode(audio, window))
                        totals[window][0] += lost(recalls[:count])
                        totals[window][1] += lost(recalls[count:])
    for window, (english, other) in totals.items():
        print(
            f"{clips} openers ({', '.join(languages)}) W={window}: English lost {english}/{spoken[0]}, rest lost "
            f"{other}/{spoken[1]}"
        )


def whisper_table(speech: Speech) -> None:
    """The same speech through faster-whisper on the CPU, with the language detected and forced."""
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    from faster_whisper import WhisperModel

    from nexusvox.transcription.transcriber import pcm16_to_wav_bytes

    model = WhisperModel("deepdml/faster-whisper-large-v3-turbo-ct2", device="cpu", compute_type="int8")

    def transcribe(audio: np.ndarray, language: str | None) -> tuple[str, list[str]]:
        texts, detected = [], []
        for start in range(0, len(audio), CHUNK_S * SR):
            wav = pcm16_to_wav_bytes(audio[start : start + CHUNK_S * SR].tobytes(), SR)
            segments, info = model.transcribe(io.BytesIO(wav), beam_size=1, language=language)
            texts.append(" ".join(s.text.strip() for s in segments))
            detected.append(f"{info.language}:{info.language_probability:.2f}")
        return " ".join(texts), detected

    def score(items: list[tuple[str, np.ndarray]], audio: np.ndarray, language: str | None) -> str:
        text, detected = transcribe(audio, language)
        recalls = recall_per_sentence([s for s, _ in items], text)
        return f"{np.mean(recalls) * 100:3.0f}/{lost(recalls):<2} of {len(items)} {detected}"

    started, audio_s = time.perf_counter(), 0.0
    for label in VOICES:
        if speech.has(label):
            items = speech.clips(label)
            audio = join(items)
            audio_s += 2 * len(audio) / SR
            print(f"{label:18} auto {score(items, audio, None)}", flush=True)
            print(f"{label:18} forced {score(items, audio, VOICES[label][0])}", flush=True)
    print(f"{(time.perf_counter() - started) / audio_s:.2f} x real time")
    for name, items, pause in mixed_cases(speech):
        audio = join(items, pause)
        own = "es" if name.endswith("es") else "de"
        for language in (None, own) if "inside" in name else (None, own, "en"):
            text, _ = transcribe(audio, language)
            recalls = recall_per_sentence([s for s, _ in items], text)
            quote = f", the English quotes {[round(r * 100) for r in recalls[6:9]]}" if "inside" in name else ""
            print(f"{name} language={language}: {lost(recalls)} lost of {len(items)}{quote}", flush=True)


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1 second, got {number}")
    return number


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--kokoro-dir", type=Path, required=True, help="folder with the two Kokoro model files")
    parser.add_argument("--german-dir", type=Path, help="folder with native German clips, see above")
    parser.add_argument("--gpu-url", help="transcription URL of the running Parakeet container")
    parser.add_argument("--windows", type=positive_int, nargs="+", help="seconds; default 10 15 20 30 60")
    parser.add_argument("--mixed", action="store_true", help="English passages next to German or Spanish")
    parser.add_argument("--whisper", action="store_true", help="faster-whisper on the CPU instead of Parakeet")
    parser.add_argument("--show", action="store_true", help="print the first transcript of every clip and window")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    speech = Speech(args.kokoro_dir, args.german_dir)
    if args.whisper:
        whisper_table(speech)
        return
    engine = Parakeet(args.gpu_url)
    if args.mixed:
        mixed_table(speech, engine.decode, args.windows or [60, 20, 10])
        return
    windows: list[int | str] = list(args.windows or [10, 15, 20, 30, 60])
    window_table(speech, engine, windows if args.gpu_url else [*windows, APP], args.show)


if __name__ == "__main__":
    main()
