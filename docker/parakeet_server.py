"""Minimal OpenAI-compatible transcription server for Parakeet TDT 0.6B: NVIDIA's v3, or Moondream's Ultra.

The environment variable PARAKEET_MODEL picks the model, "v3" (the default) or "ultra". `/health` and every
transcription name the model that is loaded: both containers use one port, and the app sends nothing to the wrong one.
v3 loads before the server answers at all. Ultra's first start downloads and converts it (`parakeet_ultra.py`), which
takes minutes, so it happens in the background and `/health` says "preparing" meanwhile.

Also serves speaker diarization for file uploads (`/v1/audio/diarization`, NVIDIA Streaming
Sortformer, at most 4 speakers). That model is loaded on the first diarization request only, and
lives in CPU memory between runs, so the GPU holds only Parakeet unless a diarization is running.
Loading it also turns off Parakeet's CUDA-graph decoder (see `_disable_cuda_graph_decoding`).
"""

import logging
import os
import tempfile
import threading
import time
from pathlib import Path

import nemo.collections.asr as nemo_asr
import soundfile as sf
import torch
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

logger = logging.getLogger("uvicorn.error")  # the one that prints in this container

app = FastAPI()

MODELS = {"v3": "nvidia/parakeet-tdt-0.6b-v3", "ultra": "moondream/parakeet-ultra"}


def model_name(setting: str | None) -> str:
    """The Hugging Face name of the model PARAKEET_MODEL asks for."""
    key = (setting or "v3").strip().lower()
    if key not in MODELS:
        raise ValueError(f"PARAKEET_MODEL is {setting!r}; it must be one of {', '.join(MODELS)}")
    return MODELS[key]


MODEL_NAME = model_name(os.environ.get("PARAKEET_MODEL"))
# How often Ultra's preparation is tried before the container gives up (a dropped connection resumes the download).
ULTRA_ATTEMPTS = 5
ULTRA_RETRY_S = 30.0

model = None
# What `/health` says while `model` is None: "loading", "preparing" (download and conversion) or "error".
load_state = {"status": "loading"}

DIARIZATION_MODEL = "nvidia/diar_streaming_sortformer_4spk-v2"
diar_model = None
_diar_load_lock = threading.Lock()
# One model on the GPU at a time: a transcription waits for a running diarization and the other
# way round, so the two never add up their memory (chunk sizes are set for 16 GB with Parakeet alone).
_gpu_lock = threading.Lock()


@app.on_event("startup")
def load_model() -> None:
    global model  # noqa: PLW0603
    if MODEL_NAME == MODELS["ultra"]:
        threading.Thread(target=_load_ultra, name="load-ultra", daemon=True).start()
        return
    model = nemo_asr.models.ASRModel.from_pretrained(MODEL_NAME)


def _load_ultra() -> None:
    """Get Ultra ready and load it; a failure that may pass (the network) is tried again, the last one is kept."""
    global model  # noqa: PLW0603
    import parakeet_ultra

    for attempt in range(1, ULTRA_ATTEMPTS + 1):
        try:
            load_state["status"] = "loading" if parakeet_ultra.converted_file().exists() else "preparing"
            path = parakeet_ultra.prepare()
            load_state["status"] = "loading"
            model = nemo_asr.models.ASRModel.restore_from(str(path))
            return
        except Exception as exc:
            logger.exception("Parakeet Ultra could not be loaded (attempt %d of %d)", attempt, ULTRA_ATTEMPTS)
            if attempt == ULTRA_ATTEMPTS or isinstance(exc, parakeet_ultra.ChecksumMismatch):
                load_state.update(status="error", error=str(exc) or type(exc).__name__)
                return
        time.sleep(ULTRA_RETRY_S)


@app.get("/health")
def health() -> dict:
    if model is None:
        status_code = 500 if load_state["status"] == "error" else 503
        return JSONResponse(status_code=status_code, content={**load_state, "model": MODEL_NAME})
    return {"status": "ok", "model": MODEL_NAME}


def _require_model() -> None:
    if model is None:
        raise HTTPException(status_code=503, detail="The model is not loaded yet")


@app.post("/v1/audio/transcriptions")
async def transcribe(
    file: UploadFile = File(...),
    model: str = Form(default=""),  # ignored: the answer names the model that was used
    response_format: str = Form(default="json"),
    timestamp_granularities: list[str] = Form(default=[], alias="timestamp_granularities[]"),
) -> dict:
    # Word timestamps only on the OpenAI-style request (verbose_json + word granularity);
    # every other request gets the plain {"text": ...} reply.
    want_words = response_format == "verbose_json" and "word" in timestamp_granularities
    audio_bytes = await file.read()
    suffix = Path(file.filename).suffix if file.filename else ".wav"
    # In the thread pool: waiting for the GPU lock must not block the event loop (health checks).
    return await run_in_threadpool(_transcribe, audio_bytes, suffix, want_words)


def _transcribe(audio_bytes: bytes, suffix: str, want_words: bool) -> dict:
    _require_model()
    # Write to a temp file — NeMo transcribe() expects file paths
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(audio_bytes)
        tmp_path = tmp.name

    try:
        _ensure_16k(tmp_path)

        # Any non-None `timestamps` makes NeMo rebuild its decoding strategy, so dictation passes None.
        with _gpu_lock:
            result = model.transcribe([tmp_path], timestamps=True if want_words else None)
        text = result[0].text if hasattr(result[0], "text") else str(result[0])
        words = _words(result[0], text) if want_words else None
    finally:
        Path(tmp_path).unlink(missing_ok=True)

    reply = {"text": text, "model": MODEL_NAME}
    if words is not None:
        reply["words"] = words
    return reply


@app.post("/v1/audio/diarization")
def diarize(file: UploadFile = File(...)) -> dict:
    """Speaker turns for a whole file: {"segments": [{"speaker", "start", "end"}, ...]}, seconds.

    Runs once over the complete recording, so a speaker keeps one index for the whole file.
    A sync handler, so FastAPI runs it in its thread pool. The model is loaded (and on first use
    downloaded) outside the GPU lock, so transcriptions keep running meanwhile; only the run itself
    holds the GPU, and the model goes back to CPU memory afterwards.
    """
    _require_model()
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        tmp.write(file.file.read())
        tmp_path = tmp.name
    try:
        _ensure_16k(tmp_path)
        diarizer = _load_diar_model()
        with _gpu_lock:
            lines = _run_on_gpu(diarizer, tmp_path)
    finally:
        Path(tmp_path).unlink(missing_ok=True)
    return {"segments": _segments(lines)}


def _run_on_gpu(diarizer, path: str) -> list:
    """Diarize `path` with the model moved to the GPU for this run only."""
    device = "cuda" if torch.cuda.is_available() else "cpu"
    diarizer.to(device)
    try:
        return diarizer.diarize(audio=[path], batch_size=1, verbose=False)[0]
    finally:
        diarizer.to("cpu")
        if device == "cuda":
            torch.cuda.empty_cache()  # hand the run's memory back, not just to PyTorch's cache


def _load_diar_model():
    global diar_model  # noqa: PLW0603
    with _diar_load_lock:
        if diar_model is None:
            loaded = _new_diar_model()
            with _gpu_lock:
                _disable_cuda_graph_decoding()
            diar_model = loaded
    return diar_model


def _disable_cuda_graph_decoding() -> None:
    """Turn off Parakeet's CUDA-graph decoder for the rest of the container's life.

    Once Sortformer has run, the next transcription with graphs captured before it fails with
    "CUDA error: an illegal memory access" and kills the process (NeMo 2.7.3, verified
    2026-10-19). Without graphs a dictation takes ~35 ms longer, so they stay on until the
    first diarization request.
    """
    from omegaconf import open_dict

    decoding = model.cfg.decoding
    with open_dict(decoding):
        decoding.greedy.use_cuda_graph_decoder = False
    model.change_decoding_strategy(decoding)


def _new_diar_model():
    from nemo.collections.asr.models import SortformerEncLabelModel

    loaded = SortformerEncLabelModel.from_pretrained(DIARIZATION_MODEL, map_location="cpu")
    loaded.eval()
    # The model card's "very high latency" preset (in 80 ms frames): the largest chunks give the
    # best accuracy, and a file upload has no latency to keep low. The speaker cache keeps the
    # speaker order stable across chunks, so long files work in one pass.
    modules = loaded.sortformer_modules
    modules.chunk_len = 340
    modules.chunk_right_context = 40
    modules.fifo_len = 40
    modules.spkcache_update_period = 300
    modules.spkcache_len = 188
    modules._check_streaming_parameters()
    return loaded


def _segments(lines) -> list[dict]:
    """Parse NeMo's "<start> <end> speaker_<n>" lines; anything else is skipped."""
    segments = []
    for line in lines:
        try:
            start, end, speaker = str(line).split()
            segments.append({"speaker": int(speaker.rsplit("_", 1)[-1]), "start": float(start), "end": float(end)})
        except ValueError:
            continue
    return segments


def _ensure_16k(path: str) -> None:
    """Resample the file in place to 16 kHz, the rate both models expect."""
    data, sr = sf.read(path)
    if sr != 16000:
        import librosa

        data = librosa.resample(data, orig_sr=sr, target_sr=16000)
        sf.write(path, data, 16000)


def _words(hypothesis, text: str = "") -> list[dict]:
    """Per-word {word, start, end} (seconds) from a NeMo hypothesis, OpenAI verbose_json style, split like `text`.

    An entry without usable timing is skipped, so a NeMo version with another shape costs the
    word list, never the transcript.
    """
    timestamp = getattr(hypothesis, "timestamp", None)
    entries = timestamp.get("word") if isinstance(timestamp, dict) else None
    words = []
    for entry in entries or []:
        try:
            words.append({"word": entry["word"], "start": float(entry["start"]), "end": float(entry["end"])})
        except (KeyError, TypeError, ValueError):
            continue
    return _split_like(text, words)


def _split_like(text: str, words: list[dict]) -> list[dict]:
    """`words` with one entry per word of `text`, when both hold the same characters; else `words` as they are.

    NeMo writes a character the model has no token for as a word of its own in the text, but glues it to the next
    word in its list; a lone "%" it keeps apart in the list and joins in the text. Inside an entry time is shared
    by characters.
    """
    times = []  # (start, end) of every character that is not a space
    for word in words:
        chars = "".join(word["word"].split())
        step = (word["end"] - word["start"]) / len(chars) if chars else 0.0
        times += [
            (word["start"] + step * i, word["end"] if i + 1 == len(chars) else word["start"] + step * (i + 1))
            for i in range(len(chars))
        ]
    if "".join(text.split()) != "".join("".join(word["word"].split()) for word in words):
        return words
    split, at = [], 0
    for token in text.split():
        split.append({"word": token, "start": times[at][0], "end": times[at + len(token) - 1][1]})
        at += len(token)
    return split
