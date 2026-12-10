"""Run Parakeet v3 and Parakeet Ultra side by side on FLEURS clips and keep the raw model output.

Both models see the same clips, one after the other, in alternating order (v3 first on even clips, Ultra
first on odd ones), so load from other work on the machine hits both the same. Nothing is post-processed: the
text is what the model returns, no dictionary, voice commands, cleanup or number rewriting. Scoring (WER with
a number-aware normaliser, the number-free control, style differences) is `parakeet_ultra_score.py`.

    # once: the first 300 test clips per language (about 0.1 GB; the tarball is streamed and cut short)
    uv run python scripts/parakeet_ultra_bench.py fetch E:/test/fleurs --count 300

    # CPU: the in-process ONNX int8 path the app uses (onnx-asr); clips over 20 s are cut
    # by the app's speech cutter (Silero VAD), the same way for both models
    uv run python scripts/parakeet_ultra_bench.py cpu E:/test/fleurs --v3 E:/test/models/v3 \\
        --ultra E:/test/models/ultra --out E:/test/results/cpu.jsonl

    # GPU: NeMo, inside the Parakeet container (needs the converted Ultra .nemo, see parakeet_ultra_convert.py);
    # every clip goes to the model whole, as the container does
    python parakeet_ultra_bench.py gpu /data/fleurs --v3 nvidia/parakeet-tdt-0.6b-v3 \\
        --ultra /data/models/ultra.nemo --out /data/results/gpu.jsonl

`--v3` and `--ultra` are folders with the ONNX files for `cpu`, a NeMo model name or a `.nemo` path for `gpu`.
Each output line is one JSON object: model, lang, file, audio_s, wall_s, ref, hyp. A line with `"event": "load"`
holds a model's load time and, on CPU, the process RAM after loading it. The FLEURS folders are the ones
`parakeet_cpu_bench.py --fetch` writes (one folder per language code with the WAV files and a refs.tsv).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

SR = 16_000
MODELS = ("v3", "ultra")


def load_clips(root: Path, langs: list[str], limit: int | None) -> list[tuple[str, str, Path, str]]:
    """(lang, file name, path, reference) for the first `limit` clips of each language."""
    clips = []
    for lang in langs:
        rows = [ln.split("\t", 1) for ln in (root / lang / "refs.tsv").read_text("utf-8").splitlines() if ln]
        clips += [(lang, name, root / lang / name, ref) for name, ref in rows[:limit]]
    return clips


class OnnxBackend:
    """`LocalParakeetTranscriber._recognize` with one onnx-asr int8 model in its cache: the app's own CPU path.

    Audio up to 20 s goes to the model in one call; longer audio is cut with the app's speech cutter (Silero VAD,
    silence dropped), the same for both models. No word timestamps, no text processing.
    """

    def __init__(self, folder: str) -> None:
        import threading

        import onnx_asr

        from nexusvox.config import InferenceConfig
        from nexusvox.transcribers import local_parakeet

        self.tr = local_parakeet.LocalParakeetTranscriber(InferenceConfig(model="parakeet-tdt-0.6b"))
        self.tr.word_timestamps = False
        self.never = threading.Event()
        self.model = onnx_asr.load_model(
            "nemo-conformer-tdt", folder, quantization="int8", providers=["CPUExecutionProvider"]
        )

    def recognize(self, path: Path) -> str:
        from parakeet_cpu_bench import read_wav

        key = (self.tr._onnx_model, self.tr._quantization)
        self.tr._model_cache[key] = self.model  # the transcriber's cache holds whichever model is being measured
        return self.tr._recognize(read_wav(path), self.never)[0].strip()


def no_cuda_graphs(model) -> None:
    """Turn off the CUDA-graph decoder, as the container does once a diarization has run.

    Two NeMo models in one process (what an alternating comparison needs) make the graph decoder fail with
    "CUDA error: an illegal memory access" and kill the process. Without graphs a dictation takes about 35 ms
    longer, for both models alike.
    """
    from omegaconf import open_dict

    decoding = model.cfg.decoding
    with open_dict(decoding):
        decoding.greedy.use_cuda_graph_decoder = False
    model.change_decoding_strategy(decoding)


class NemoBackend:
    """NeMo `transcribe` on one file, as `docker/parakeet_server.py` calls it (fp32, CUDA graphs on)."""

    def __init__(self, name: str) -> None:
        import nemo.collections.asr as nemo_asr
        import torch

        self.torch = torch
        cls = nemo_asr.models.ASRModel
        model = cls.restore_from(name) if name.endswith(".nemo") else cls.from_pretrained(name)
        self.model = model.cuda().eval()
        no_cuda_graphs(self.model)

    def recognize(self, path: Path) -> str:
        self.torch.cuda.synchronize()
        result = self.model.transcribe([str(path)], verbose=False)[0]
        return (result.text if hasattr(result, "text") else str(result)).strip()


def ram_mb() -> int:
    """Working set of this process in MB (Windows only; 0 elsewhere)."""
    if sys.platform != "win32":
        return 0
    from parakeet_cpu_bench import mem_mb

    return round(mem_mb()[0])


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["fetch", "cpu", "gpu"])
    ap.add_argument("fleurs_dir", type=Path)
    ap.add_argument("--v3")
    ap.add_argument("--ultra")
    ap.add_argument("--count", type=int, default=300, help="fetch: clips per language to download")
    ap.add_argument("--langs", nargs="+", default=["de_de", "en_us"])
    ap.add_argument("--limit", type=int, help="clips per language (default: all in the folder)")
    ap.add_argument("--threads", type=int, help="CPU only: pin to the first N logical processors")
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()

    if args.mode == "fetch":
        from parakeet_cpu_bench import fetch_fleurs

        args.fleurs_dir.mkdir(parents=True, exist_ok=True)
        fetch_fleurs(args.fleurs_dir, args.langs, args.count)
        return
    if not (args.v3 and args.ultra and args.out):
        ap.error("--v3, --ultra and --out are required for cpu and gpu")

    if args.threads and args.mode == "cpu":
        from parakeet_cpu_bench import limit_threads

        limit_threads(args.threads)
    backend_cls = OnnxBackend if args.mode == "cpu" else NemoBackend
    clips = load_clips(args.fleurs_dir, args.langs, args.limit)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    out = args.out.open("w", encoding="utf-8")

    def emit(obj: dict) -> None:
        out.write(json.dumps(obj, ensure_ascii=False) + "\n")
        out.flush()

    backends = {}
    for name, where in zip(MODELS, (args.v3, args.ultra), strict=True):
        t = time.perf_counter()
        backends[name] = backend_cls(where)
        emit(
            {
                "event": "load",
                "model": name,
                "mode": args.mode,
                "load_s": round(time.perf_counter() - t, 2),
                "ram_mb": ram_mb(),
            }
        )

    # Warm-up: the first call of each model pays one-off setup (graph optimisation, CUDA kernels).
    first = clips[0][2]
    for b in backends.values():
        b.recognize(first)

    from parakeet_cpu_bench import read_wav

    for i, (lang, name, path, ref) in enumerate(clips):
        audio_s = round(len(read_wav(path)) / SR, 2)
        for model in MODELS if i % 2 == 0 else reversed(MODELS):
            t = time.perf_counter()
            hyp = backends[model].recognize(path)
            wall = time.perf_counter() - t
            emit(
                {
                    "model": model,
                    "lang": lang,
                    "file": name,
                    "audio_s": audio_s,
                    "wall_s": round(wall, 4),
                    "ref": ref,
                    "hyp": hyp,
                }
            )
        if (i + 1) % 50 == 0:
            print(f"{i + 1}/{len(clips)} clips", flush=True)
    out.close()
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
