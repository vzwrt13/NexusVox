"""Check that Parakeet Ultra works wherever Parakeet v3 does: dictation, word timestamps, long audio, drift, speakers.

Both models go through the code the app really runs, with only the model swapped:

    cpu  `LocalParakeetTranscriber._recognize` (in-process ONNX int8: cuts long audio at pauses, word timing from the
         token timestamps) with the Ultra weights put into the transcriber's model cache
    gpu  `docker/parakeet_server.py` `_transcribe`, `_load_diar_model` and `_run_on_gpu` (the container's code) with
         `parakeet_server.model` set to the Ultra model, inside the NeMo container

    uv run python scripts/parakeet_ultra_features.py cpu E:/test/fleurs --v3 E:/test/models/v3 \\
        --ultra E:/test/models/ultra --out E:/test/results/features-cpu.json
    docker run --rm --gpus all -v E:/test:/data -v <repo>/scripts:/scripts -v <repo>/docker:/docker \\
        -v docker_huggingface-cache:/root/.cache/huggingface:ro -e HF_HUB_OFFLINE=1 nexusvox-parakeet:latest \\
        python /scripts/parakeet_ultra_features.py gpu /data/fleurs --v3 /data/models/v3.nemo \\
        --ultra /data/models/ultra.nemo --genders /data/fleurs/genders.json --out /data/results/features-gpu.json

What is measured, for v3 and Ultra on the same audio, alternating:

- dictation: latency of 3 s and 8 s of speech;
- word timestamps: valid and complete word lists, how far the two models' word starts differ, and how many words land
  on the wrong side of a known boundary between two clips (what speaker assignment depends on);
- long audio: 5-minute items made of consecutive FLEURS clips, WER against the joined references;
- language drift on real speech: English next to German in one window, and very quiet German (the conditions that
  trigger it in `docs/parakeet-language-drift.md`; the synthetic-voice script `parakeet_language_drift.py` needs
  Kokoro, which is not part of this run);
- speakers (gpu only): Sortformer on a file of alternating female and male FLEURS clips (English: the German
  test set has only male speakers), then how many words of each model land on their own clip's speaker.

Needs the FLEURS folders `parakeet_cpu_bench.py --fetch` writes; `--genders` (gpu speakers test) is a JSON map
"<file>": "FEMALE"|"MALE" that `--write-genders` creates from the public FLEURS `test.tsv`.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import time
import urllib.request
from collections.abc import Callable
from difflib import SequenceMatcher
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from parakeet_cpu_bench import FLEURS_URL, read_wav, wav_bytes  # noqa: E402
from parakeet_ultra_bench import no_cuda_graphs  # noqa: E402
from parakeet_ultra_score import edit_distance, normalize  # noqa: E402

SR = 16_000
MODELS = ("v3", "ultra")
MIN_CLIPS = 150  # the tests take clips up to number 150 of each language
LANG_OF = {"de_de": "de", "en_us": "en"}
Words = list[tuple[str, float, float]]
TEXTS: dict[str, str] = {}  # the long items as decoded, written next to the report


def clips_of(root: Path, lang: str) -> list[tuple[Path, str]]:
    rows = [ln.split("\t", 1) for ln in (root / lang / "refs.tsv").read_text("utf-8").splitlines() if ln]
    return [(root / lang / name, ref) for name, ref in rows]


def join(clips: list[tuple[Path, str]], gap_s: float = 0.6) -> tuple[np.ndarray, str]:
    gap = np.zeros(int(gap_s * SR), dtype=np.float32)
    parts: list[np.ndarray] = []
    for path, _ in clips:
        parts += [read_wav(path), gap]
    return np.concatenate(parts), " ".join(ref for _, ref in clips)


def wer_of(ref: str, hyp: str, lang: str) -> tuple[int, int]:
    r = normalize(ref, lang)
    return edit_distance(r, normalize(hyp, lang)), len(r)


def pct(values: list[float], q: float) -> float:
    return sorted(values)[min(len(values) - 1, int(q * len(values)))]


# ---- recognisers: the app's path and the container's path --------------------------------------


class CpuRecognizer:
    """`LocalParakeetTranscriber._recognize` with one ONNX model in its cache."""

    def __init__(self, folder: str) -> None:
        import threading

        import onnx_asr

        from nexusvox.config import InferenceConfig
        from nexusvox.transcribers import local_parakeet

        self.tr = local_parakeet.LocalParakeetTranscriber(InferenceConfig(model="parakeet-tdt-0.6b"))
        self.tr.word_timestamps = True
        self.never = threading.Event()
        self.model = onnx_asr.load_model(
            "nemo-conformer-tdt", folder, quantization="int8", providers=["CPUExecutionProvider"]
        )

    def use(self) -> None:
        self.tr._model_cache[(self.tr._onnx_model, self.tr._quantization)] = self.model

    def recognize(self, audio: np.ndarray, words: bool = True) -> tuple[str, Words]:
        """Text and word times; `words=False` is the plain dictation call (no word timestamps)."""
        self.use()
        self.tr.word_timestamps = words
        # The app records 16-bit audio: quiet speech loses its fine detail before the model hears it.
        audio = (np.clip(audio, -1, 1) * 32767).astype("<i2").astype(np.float32) / 32768.0
        text, words = self.tr._recognize(audio, self.never)
        return text, [(w.word if hasattr(w, "word") else w.text, w.start, w.end) for w in words]


class GpuRecognizer:
    """The container's `_transcribe` with its global model set to this one."""

    def __init__(self, name: str, server) -> None:
        import nemo.collections.asr as nemo_asr

        cls = nemo_asr.models.ASRModel
        self.model = (cls.restore_from(name) if name.endswith(".nemo") else cls.from_pretrained(name)).cuda().eval()
        self.server = server
        no_cuda_graphs(self.model)

    def use(self) -> None:
        self.server.model = self.model

    def recognize(self, audio: np.ndarray, words: bool = True) -> tuple[str, Words]:
        """Text and word times; `words=False` is the plain dictation request, which skips the timestamps."""
        self.use()
        reply = self.server._transcribe(wav_bytes(audio), ".wav", words)
        return reply["text"], [(w["word"], w["start"], w["end"]) for w in reply.get("words", [])]


def chunked(rec, audio: np.ndarray, chunk_s: float) -> tuple[str, Words]:
    """Cut `audio` into chunks of `chunk_s` (the file transcription's 60 s chunks) and join the results."""
    texts: list[str] = []
    words: Words = []
    n = int(chunk_s * SR)
    for start in range(0, len(audio), n):
        text, w = rec.recognize(audio[start : start + n])
        texts.append(text)
        words += [(a, s + start / SR, e + start / SR) for a, s, e in w]
    return " ".join(t for t in texts if t), words


# ---- the tests ---------------------------------------------------------------------------------


def alternate(recs: dict, work: Callable[[object], object], rounds: int) -> dict[str, list]:
    """Run `work(recognizer)` for both models, order swapped every round; the results per model."""
    out: dict[str, list] = {m: [] for m in MODELS}
    for i in range(rounds):
        for m in MODELS if i % 2 == 0 else reversed(MODELS):
            out[m].append(work(recs[m], i))
    return out


def test_latency(recs: dict, root: Path) -> dict:
    result = {}
    pool = [read_wav(p) for lang in ("de_de", "en_us") for p, _ in clips_of(root, lang)[:60]]
    for secs in (3, 8):
        bases = [x[: secs * SR] for x in pool if len(x) >= secs * SR][:30]

        def work(rec, i, bases=bases):
            t = time.perf_counter()
            rec.recognize(bases[i], words=False)  # a dictation asks for no word timestamps
            return time.perf_counter() - t

        times = alternate(recs, work, len(bases))
        result[f"{secs}s"] = {
            m: {"median_s": round(statistics.median(v), 3), "p95_s": round(pct(v, 0.95), 3)} for m, v in times.items()
        }
    return result


def word_key(w: str) -> str:
    return "".join(c for c in w.lower() if c.isalnum())


def align_diffs(a: Words, b: Words) -> list[float]:
    """|start difference| of the words both models wrote the same (compared lower case, letters only)."""

    key = word_key
    sm = SequenceMatcher(a=[key(w) for w, _, _ in a], b=[key(w) for w, _, _ in b], autojunk=False)
    return [
        abs(a[i + k][1] - b[j + k][1]) for i, j, n in sm.get_matching_blocks() for k in range(n) if key(a[i + k][0])
    ]


def test_words(recs: dict, root: Path) -> dict:
    out: dict = {}
    for lang in ("de_de", "en_us"):
        clips = clips_of(root, lang)[:60]
        diffs: list[float] = []
        stats = {m: {"clips": 0, "ok": 0, "words": 0, "text_words": 0} for m in MODELS}
        for path, _ in clips:
            audio = read_wav(path)
            if len(audio) > 20 * SR:
                continue
            got = {m: recs[m].recognize(audio) for m in MODELS}
            for m, (text, words) in got.items():
                s = stats[m]
                s["clips"] += 1
                starts = [w[1] for w in words]
                s["ok"] += bool(words) and starts == sorted(starts) and all(e >= b for _, b, e in words)
                s["words"] += len(words)
                s["text_words"] += len(text.split())
            diffs += align_diffs(got["v3"][1], got["ultra"][1])
        out[lang] = {
            "per_model": stats,
            "start_diff_median_ms": round(1000 * statistics.median(diffs)),
            "start_diff_p95_ms": round(1000 * pct(diffs, 0.95)),
            "aligned_words": len(diffs),
        }
    # Boundary test: clip A, 1 s of silence, clip B. The words of the joined decode are matched by text with the
    # words of A and of B decoded alone, so a word the joined decode drops or adds cannot shift the others. A
    # matched word whose middle is on the other side of the middle of the silence than its own clip would be given
    # to the wrong speaker.
    pairs = []
    for lang in ("de_de", "en_us"):
        c = clips_of(root, lang)
        pairs += [(c[i][0], c[i + 1][0]) for i in range(60, 120, 2)]
    wrong = {m: 0 for m in MODELS}
    matched = {m: 0 for m in MODELS}
    expected_total = {m: 0 for m in MODELS}
    for pa, pb in pairs:
        a, b = read_wav(pa), read_wav(pb)
        audio = np.concatenate([a, np.zeros(SR, dtype=np.float32), b])
        mid = len(a) / SR + 0.5
        for m in MODELS:
            expected = [(word_key(w), 0) for w, _, _ in recs[m].recognize(a)[1]]
            expected += [(word_key(w), 1) for w, _, _ in recs[m].recognize(b)[1]]
            joined = recs[m].recognize(audio)[1]
            sm = SequenceMatcher(a=[k for k, _ in expected], b=[word_key(w) for w, _, _ in joined], autojunk=False)
            expected_total[m] += len(expected)
            for i, j, n in sm.get_matching_blocks():
                for k in range(n):
                    _, start, end = joined[j + k]
                    matched[m] += 1
                    wrong[m] += ((start + end) / 2 > mid) != (expected[i + k][1] == 1)
    out["boundary"] = {
        m: {"words_alone": expected_total[m], "matched_in_joined": matched[m], "wrong_side": wrong[m]} for m in MODELS
    }
    return out


def test_long(recs: dict, root: Path, gpu: bool, minutes: float, items: int) -> dict:
    out: dict = {}
    for lang_code in ("de_de", "en_us"):
        lang = LANG_OF[lang_code]
        clips = clips_of(root, lang_code)
        per = {m: {"err": 0, "words": 0, "wall": 0.0, "bad_words": 0, "audio": 0.0} for m in MODELS}
        pos = 0
        for _ in range(items):
            group, total = [], 0.0
            while total < minutes * 60 and pos < len(clips):
                group.append(clips[pos])
                total += len(read_wav(clips[pos][0])) / SR + 0.6
                pos += 1
            audio, ref = join(group)
            for m in MODELS:
                t = time.perf_counter()
                text, words = chunked(recs[m], audio, 60.0) if gpu else recs[m].recognize(audio)
                per[m]["wall"] += time.perf_counter() - t
                TEXTS[f"{lang_code}/{m}/{len(TEXTS)}"] = text
                TEXTS[f"{lang_code}/ref/{len(TEXTS)}"] = ref
                e, n = wer_of(ref, text, lang)
                per[m]["err"] += e
                per[m]["words"] += n
                per[m]["audio"] += len(audio) / SR
                starts = [w[1] for w in words]
                per[m]["bad_words"] += sum(1 for a, b in zip(starts, starts[1:], strict=False) if b < a)
        out[lang_code] = {
            m: {
                "wer_pct": round(100 * v["err"] / v["words"], 2),
                "audio_min": round(v["audio"] / 60, 1),
                "rtf": round(v["wall"] / v["audio"], 4),
                "out_of_order_words": v["bad_words"],
            }
            for m, v in per.items()
        }
    return out


def test_drift(recs: dict, root: Path, gpu: bool) -> dict:
    """English next to German in one window (two clips of each language, about 30 to 60 s), and single very quiet
    clips (5 to 20 s, level -34 dB); share of windows that went wrong (WER > 50%)."""
    de, en = clips_of(root, "de_de"), clips_of(root, "en_us")
    cases: dict[str, list[tuple[np.ndarray, str, str]]] = {
        "en_then_de": [],
        "de_then_en": [],
        "quiet_de": [],
        "quiet_en": [],
    }
    for i in range(10):
        d, e = de[120 + 2 * i : 122 + 2 * i], en[120 + 2 * i : 122 + 2 * i]
        a, ra = join(e + d)
        cases["en_then_de"].append((a, ra, "de"))
        a, ra = join(d + e)
        cases["de_then_en"].append((a, ra, "en"))
        a, ra = join(de[140 + i : 141 + i])
        cases["quiet_de"].append((a * 0.02, ra, "de"))
        a, ra = join(en[140 + i : 141 + i])
        cases["quiet_en"].append((a * 0.02, ra, "en"))
    out: dict = {}
    for name, items in cases.items():
        per = {m: {"err": 0, "words": 0, "bad": 0} for m in MODELS}
        for audio, ref, lang in items:
            for m in MODELS:
                text, _ = recs[m].recognize(audio)
                # A mixed window holds both languages: the number rules of both apply.
                e, n = wer_of(ref, text, lang if name.startswith("quiet") else "mixed")
                per[m]["err"] += e
                per[m]["words"] += n
                per[m]["bad"] += e / max(n, 1) > 0.5
        out[name] = {
            m: {"wer_pct": round(100 * v["err"] / v["words"], 2), "windows": len(items), "wer_over_50pct": v["bad"]}
            for m, v in per.items()
        }
    return out


def test_speakers(recs: dict, root: Path, genders: dict[str, str], server) -> dict:
    """Sortformer on a file that alternates female and male FLEURS speakers, then the words of each model on it.

    FLEURS does not say who spoke, only the gender, so the truth is "one clip, one speaker": the clips are cut
    from other recordings, so each clip is its own voice and a turn change falls on every clip boundary. Reported:
    the speakers and turn changes the diarizer found, and per model how many words fall on the diarizer's majority
    speaker of their own clip (a word whose time lies in the neighbouring clip is given to another speaker).
    """
    clips = clips_of(root, "en_us")
    female = [c for c in clips if genders.get(c[0].name) == "FEMALE"][:10]
    male = [c for c in clips if genders.get(c[0].name) == "MALE"][:10]
    order = [c for pair in zip(female, male, strict=False) for c in pair]
    if len(order) < 10:
        return {"error": f"only {len(order)} clips with a known gender"}
    audio_parts: list[np.ndarray] = []
    truth: list[tuple[float, float, int]] = []
    pos = 0.0
    for i, (path, _) in enumerate(order):
        x = read_wav(path)
        truth.append((pos, pos + len(x) / SR, i))
        audio_parts += [x, np.zeros(SR // 2, dtype=np.float32)]
        pos += len(x) / SR + 0.5
    audio = np.concatenate(audio_parts)
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        tmp.write(wav_bytes(audio))
    for m in MODELS:  # as the container does once a diarization has run: no CUDA graphs, for both models
        recs[m].use()
        server._disable_cuda_graph_decoding()
    diarizer = server._load_diar_model()
    segments = server._segments(server._run_on_gpu(diarizer, tmp.name))
    Path(tmp.name).unlink(missing_ok=True)

    def at(t: float, turns: list[tuple[float, float, int]]) -> int | None:
        return next((s for a, b, s in turns if a <= t < b), None)

    seg_turns = [(s["start"], s["end"], s["speaker"]) for s in segments]
    # A turn change is found when the speaker at the end of a clip differs from the one at the start of the next.
    changes = sum(
        1
        for (a, b, _), (c, d, _) in zip(truth, truth[1:], strict=False)
        if at(b - 0.3, seg_turns) != at(c + 0.3, seg_turns)
    )
    out: dict = {
        "clips": len(truth),
        "speakers_found": len({s for _, _, s in seg_turns}),
        "turn_changes_found": changes,
        "turn_changes_true": len(truth) - 1,
        "words_on_majority_speaker_of_own_clip": {},
    }
    for m in MODELS:
        _, words = chunked(recs[m], audio, 60.0)
        n = ok = 0
        for a, b, _ in truth:
            inside = [at((s + e) / 2, seg_turns) for _, s, e in words if a <= (s + e) / 2 < b]
            inside = [x for x in inside if x is not None]
            if inside:
                n += len(inside)
                ok += max(inside.count(x) for x in set(inside))
        out["words_on_majority_speaker_of_own_clip"][m] = {
            "words_transcribed": len(words),
            "words_with_a_speaker": n,
            "on_majority_speaker": ok,
            "reference_words": sum(len(normalize(r, "en")) for _, r in order),
        }
    return out


def write_genders(out: Path, langs: list[str]) -> None:
    import csv
    import io

    genders = {}
    for lang in langs:
        text = urllib.request.urlopen(FLEURS_URL % lang + "test.tsv").read().decode()
        for r in csv.reader(io.StringIO(text), delimiter="\t", quoting=csv.QUOTE_NONE):
            genders[r[1]] = r[-1]
    out.write_text(json.dumps(genders), encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["cpu", "gpu", "genders"])
    ap.add_argument("fleurs_dir", type=Path)
    ap.add_argument("--v3")
    ap.add_argument("--ultra")
    ap.add_argument("--genders", type=Path)
    ap.add_argument("--long-minutes", type=float, default=5.0)
    ap.add_argument("--long-items", type=int, default=2)
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()

    if args.mode == "genders":
        write_genders(args.fleurs_dir / "genders.json", ["en_us"])
        return
    for lang in ("de_de", "en_us"):
        have = len(clips_of(args.fleurs_dir, lang)) if (args.fleurs_dir / lang / "refs.tsv").exists() else 0
        if have < MIN_CLIPS:
            sys.exit(f"{lang} has {have} clips, this run needs {MIN_CLIPS}: parakeet_ultra_bench.py fetch --count 300")
    gpu = args.mode == "gpu"
    if gpu:
        sys.path.insert(0, "/docker")
        import parakeet_server as server

        recs = {"v3": GpuRecognizer(args.v3, server), "ultra": GpuRecognizer(args.ultra, server)}
    else:
        server = None
        recs = {"v3": CpuRecognizer(args.v3), "ultra": CpuRecognizer(args.ultra)}
    for rec in recs.values():  # warm-up
        rec.recognize(read_wav(clips_of(args.fleurs_dir, "de_de")[0][0]))

    out: dict = {"mode": args.mode}
    for name, run in (
        ("dictation_latency", lambda: test_latency(recs, args.fleurs_dir)),
        ("word_timestamps", lambda: test_words(recs, args.fleurs_dir)),
        ("long_audio", lambda: test_long(recs, args.fleurs_dir, gpu, args.long_minutes, args.long_items)),
        ("language_drift", lambda: test_drift(recs, args.fleurs_dir, gpu)),
    ):
        out[name] = run()
        print(name, json.dumps(out[name], ensure_ascii=False), flush=True)
    if gpu and args.genders and args.genders.exists():
        genders = json.loads(args.genders.read_text("utf-8"))
        try:
            out["speakers"] = test_speakers(recs, args.fleurs_dir, genders, server)
        except Exception as exc:  # the diarizer needs its own weights: report what blocked it
            out["speakers"] = {"error": f"{type(exc).__name__}: {exc}"}
        print("speakers", json.dumps(out["speakers"]), flush=True)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
        args.out.with_suffix(".texts.json").write_text(
            json.dumps(TEXTS, indent=1, ensure_ascii=False), encoding="utf-8"
        )


if __name__ == "__main__":
    main()
