"""Measure how Parakeet's language drift depends on the audio given to one model call.

Synthesises podcast-style sentences dense with English terms with Kokoro TTS and transcribes them in the app's 60 s file
chunks, each cut further at pauses into windows of at most W seconds. W = 60 is what the GPU container gets for a
meeting or upload today, W = 20 what the in-process CPU path does. "accent" rows are an English voice reading German or
Spanish, which is what triggers the drift; native voices are the control. Results: docs/parakeet-language-drift.md.

    uv run --with kokoro-onnx python scripts/parakeet_language_drift.py --kokoro-dir <folder>
    uv run --with kokoro-onnx python scripts/parakeet_language_drift.py --kokoro-dir <folder> \
        --gpu-url http://127.0.0.1:8002/v1/audio/transcriptions

<folder> holds kokoro-v1.0.onnx and voices-v1.0.bin. Without --gpu-url the in-process CPU model (int8 ONNX) is used; it
must already be in the Hugging Face cache, nothing is downloaded.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Callable
from difflib import SequenceMatcher
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

SR = 16_000
CHUNK_S = 60  # file_transcribe.MAX_CHUNK_MS
PAUSE_S = 0.2
ROTATIONS = (0, 5, 10)  # three start points, so the cuts fall in different places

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

# (label, sentences, Kokoro voice, phonemizer language, speed)
CLIPS = [
    ("de, accent 1", "de", "am_michael", "de", 1.1),
    ("de, accent 2", "de", "af_heart", "de", 1.1),
    ("es, native", "es", "em_alex", "es", 1.0),
    ("es, accent 1", "es", "am_michael", "es", 1.1),
    ("es, accent 2", "es", "af_heart", "es", 1.1),
    ("en, US", "en", "am_michael", "en-us", 1.0),
    ("en, GB", "en", "bf_emma", "en-gb", 1.15),
]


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


def synthesise(kokoro, sentences: list[str], voice: str, lang: str, speed: float) -> list[np.ndarray]:
    """One 16 kHz float clip per sentence."""
    clips = []
    for sentence in sentences:
        audio, rate = kokoro.create(sentence, voice=voice, speed=speed, lang=lang)
        positions = np.arange(0, len(audio), rate / SR)
        clips.append(np.interp(positions, np.arange(len(audio)), audio).astype(np.float32))
    return clips


def transcribe(audio: np.ndarray, window_s: int, decode: Callable[[np.ndarray], str]) -> str:
    """The app's 60 s chunks, each cut at pauses into pieces of at most `window_s`, one model call per piece."""
    from nexusvox.transcribers.local_parakeet import split_at_pauses

    texts = []
    for start in range(0, len(audio), CHUNK_S * SR):
        chunk = audio[start : start + CHUNK_S * SR]
        # split_at_pauses, not speech_segments: the latter drops quiet audio.
        for a, b in split_at_pauses(chunk, max_s=float(window_s)):
            if b - a >= SR // 10:
                texts.append(decode(chunk[a:b]))
    return " ".join(t for t in texts if t)


def cpu_decoder() -> Callable[[np.ndarray], str]:
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    import onnx_asr

    model = onnx_asr.load_model("nemo-parakeet-tdt-0.6b-v3", quantization="int8", providers=["CPUExecutionProvider"])
    return lambda chunk: model.recognize(chunk, sample_rate=SR).strip()


def gpu_decoder(url: str) -> Callable[[np.ndarray], str]:
    import httpx

    from nexusvox.transcription.transcriber import pcm16_to_wav_bytes

    client = httpx.Client(timeout=120)

    def decode(chunk: np.ndarray) -> str:
        pcm = np.clip(chunk * 32767, -32768, 32767).astype(np.int16).tobytes()
        reply = client.post(url, files={"file": ("audio.wav", pcm16_to_wav_bytes(pcm), "audio/wav")})
        reply.raise_for_status()
        return reply.json()["text"]

    return decode


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--kokoro-dir", type=Path, required=True, help="folder with the two Kokoro model files")
    parser.add_argument("--gpu-url", help="transcription URL of the running Parakeet container")
    parser.add_argument("--windows", type=int, nargs="+", default=[10, 15, 20, 30, 60], help="seconds")
    parser.add_argument("--show", action="store_true", help="print the first transcript of every clip and window")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    from kokoro_onnx import Kokoro

    kokoro = Kokoro(str(args.kokoro_dir / "kokoro-v1.0.onnx"), str(args.kokoro_dir / "voices-v1.0.bin"))
    decode = gpu_decoder(args.gpu_url) if args.gpu_url else cpu_decoder()

    print(f"{'clip':16}" + "".join(f"  W={w:<4}" for w in args.windows))
    for label, lang_key, voice, lang, speed in CLIPS:
        sentences = SENTENCES[lang_key]
        spoken = synthesise(kokoro, sentences, voice, lang, speed)
        cells = []
        for window in args.windows:
            recalls: list[float] = []
            for rotation in ROTATIONS:
                order = [*range(rotation, len(sentences)), *range(rotation)]
                gap = np.zeros(int(PAUSE_S * SR), dtype=np.float32)
                audio = np.concatenate([part for i in order for part in (spoken[i], gap)])
                text = transcribe(audio, window, decode)
                recalls += recall_per_sentence([sentences[i] for i in order], text)
                if args.show and rotation == 0:
                    print(f"--- {label}, W={window}: {text}")
            cells.append(f"{np.mean(recalls) * 100:3.0f}/{sum(r < 0.2 for r in recalls):<2}")
        print(f"{label:16}" + "".join(f"  {c:<6}" for c in cells), flush=True)
    total = len(ROTATIONS) * len(SENTENCES["de"])
    print(f"cells: mean word recall % / sentences lost (of {total}; lost = under 20 % of its words)")


if __name__ == "__main__":
    main()
