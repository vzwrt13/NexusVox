"""`[inference]`: the model registry, the Docker decision and the transcription server settings."""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlsplit, urlunsplit

# The host ports of docker/docker-compose.yml, published on 127.0.0.1 only.
CONTAINER_PORTS = frozenset({8002, 8003})


def container_port(url: str) -> bool:
    """Whether `url` names the port of one of the containers."""
    try:
        return urlsplit(url).port in CONTAINER_PORTS
    except ValueError:  # not a port number: the request itself reports it
        return False


def loopback_url(url: str) -> str:
    """`url` with `localhost` replaced by 127.0.0.1 when it points at a container port.

    Windows tries ::1 first for `localhost`, where no container listens, so every request would wait for that
    refused connection. Applied where a client takes its URL: the configured one is left as written.
    """
    if not container_port(url) or urlsplit(url).hostname != "localhost":  # `hostname` is lower-cased
        return url
    parts = urlsplit(url)
    userinfo, at, _ = parts.netloc.rpartition("@")
    return urlunsplit(parts._replace(netloc=f"{userinfo}{at}127.0.0.1:{parts.port}"))


MODEL_REGISTRY: dict[str, dict[str, object]] = {
    "parakeet-tdt-0.6b": {
        "hf_name": "nvidia/parakeet-tdt-0.6b-v3",
        "default_url": "http://127.0.0.1:8002/v1/audio/transcriptions",
        "protocol": "openai_http",
        "display_name": "Parakeet v3",
        # What its Settings > Models card says: as the recommended model, and (`_alt`) as the other one.
        "card_summary": "Fast and reliable, 25 European languages. About {size}.",
        "card_summary_alt": "The earlier model, about {size}.",
        "card_badge_alt": "Previous version",
        "docker_profile": "parakeet",
        "word_timestamps": True,
        # Speaker detection for file uploads (the container's /v1/audio/diarization endpoint).
        "diarization": True,
        "health_url": "http://127.0.0.1:8002/health",
        "description": "NVIDIA FastConformer-TDT — 25 European languages with auto language detection",
        "parameters": "600M",
        "architecture": "FastConformer-TDT",
        "languages": "25 European languages with auto-detection",
        "streaming": "false",
        "vram_gb": "GPU ~2 GB · CPU ~670 MB download",
        # GPU: the Docker NeMo container. CPU: in-process ONNX int8 through onnx-asr (no Docker).
        "inprocess_supported": True,
        "inprocess_engine": "parakeet-onnx",
        "onnx_model": "nemo-parakeet-tdt-0.6b-v3",
        "onnx_quantization": "int8",
        # The in-process copy the dashboard marks as downloaded (Hugging Face repo, a file that proves it, size).
        "download_repo": "istupakov/parakeet-tdt-0.6b-v3-onnx",
        "download_probe": "encoder-model.int8.onnx",
        # What onnx-asr loads of that repository.
        "download_names": ("config.json", "vocab.txt", "decoder_joint-model.int8.onnx", "encoder-model.int8.onnx"),
        "download_size": "~670 MB",
        "download_bytes": 670_000_000,  # what the progress bar counts to until the server has named the sizes
    },
    "parakeet-tdt-0.6b-ultra": {
        # v3 post-trained by Moondream: same architecture and languages, other weights (docs/parakeet-ultra.md).
        "hf_name": "moondream/parakeet-ultra",
        # v3's port: one of the two containers runs at a time, and `answers_as` tells which one it is.
        "default_url": "http://127.0.0.1:8002/v1/audio/transcriptions",
        "protocol": "openai_http",
        "display_name": "Parakeet Ultra",
        "card_summary": "Fewer mistakes, especially in longer speech.",
        "card_badge_alt": "Newer version",
        "docker_profile": "parakeet-ultra",
        # The container is a bonus on a GPU PC: it must be built first, and without it Ultra runs on the CPU.
        "docker_optional": True,
        "health_url": "http://127.0.0.1:8002/health",
        "word_timestamps": True,
        "diarization": True,  # in its container only
        "description": "Parakeet v3 post-trained by Moondream — fewer mistakes, the same 25 European languages",
        "parameters": "600M",
        "architecture": "FastConformer-TDT",
        "languages": "25 European languages with auto-detection",
        "streaming": "false",
        "vram_gb": "GPU ~2 GB · CPU ~670 MB download",
        "inprocess_supported": True,
        "inprocess_engine": "parakeet-onnx",
        "onnx_model": "nemo-conformer-tdt",
        "onnx_quantization": "int8",
        # A third party's copy, so it is pinned: this commit, and only files with these SHA-256 values.
        "download_repo": "Masterx/parakeet-tdt-0.6b-ultra-onnx",
        "download_revision": "99b09f030a5a6efeaa13cf2cf54592100ce2c3f1",
        "download_files": {
            "config.json": "666903c76b9798caf2c210afd4f6cd60b08a8dbf9800ec8d7a3bc0d2148ac466",
            "vocab.txt": "d58544679ea4bc6ac563d1f545eb7d474bd6cfa467f0a6e2c1dc1c7d37e3c35d",
            "decoder_joint-model.int8.onnx": "2276a335d4c8dc48686e931475a634595954956427d485830e1214c0d1a18d07",
            "encoder-model.int8.onnx": "46e78f85f1ae43b43bd359889c966da5c7ca401df60a42eeffc2e7699b357ba6",
        },
        "download_size": "~670 MB",
        "download_bytes": 670_000_000,
    },
    "whisper-large-v3-turbo": {
        "hf_name": "deepdml/faster-whisper-large-v3-turbo-ct2",
        "default_url": "http://127.0.0.1:8003/v1/audio/transcriptions",
        "protocol": "openai_http",
        "display_name": "Whisper Large V3 Turbo",
        # Measured: 11.8 s of speech took about 12 s on a desktop CPU, where Parakeet took half a second.
        "card_summary": "99 languages. Much slower than Parakeet on the processor.",
        "docker_profile": "whisper",
        "health_url": "http://127.0.0.1:8003/health",
        "description": "OpenAI Whisper Large V3 Turbo via faster-whisper — CTranslate2 optimized, 99 languages",
        "parameters": "809M",
        "architecture": "Transformer encoder-decoder (CTranslate2)",
        "languages": "99 languages",
        "streaming": "false",
        "vram_gb": "~4 GB",
        "inprocess_supported": True,
        "download_probe": "model.bin",
        # What faster-whisper loads of the repository (its `download_model` patterns): fetched by `hub_files`, so the
        # page shows the real progress, and faster-whisper then finds them in the cache.
        "download_names": ("config.json", "preprocessor_config.json", "model.bin", "tokenizer.json", "vocabulary.json"),
        "download_size": "~1.6 GB",
        "download_bytes": 1_620_000_000,
    },
    "custom-server": {
        # Not a model but a slot: any server the user runs, at [inference.custom].url,
        # speaking one of the two wire protocols above. Never started through Docker.
        "hf_name": "",
        "default_url": "",
        "protocol": "custom",
        "display_name": "Custom server",
        "docker_profile": "",
        "health_url": "",
        "description": "Your own server at [inference.custom] in config.toml — "
        "audio leaves this machine if that URL is remote",
        "parameters": "—",
        "architecture": "OpenAI-compatible HTTP or realtime WebSocket",
        "languages": "Depends on the server",
        "streaming": "false",
        "vram_gb": "None locally",
        "inprocess_supported": False,
        "custom": True,
    },
}

# The model every config falls back to: one that names no model or one no longer in the registry, and a
# model that cannot start on this machine.
DEFAULT_MODEL = "parakeet-tdt-0.6b"

# The newer model Home tells users of `DEFAULT_MODEL` about (`[general].ultra_note_closed`). What a new install starts
# with is not decided here but by `model` in `config.example.toml`.
ULTRA_MODEL = "parakeet-tdt-0.6b-ultra"


# Wire protocols a custom server can speak, mapped to the registry protocol they reuse.
CUSTOM_PROTOCOLS = {"http": "openai_http", "realtime": "realtime_ws"}


def model_needs_docker(model_id: str, device: str) -> bool:
    """Whether `model_id` runs in a Docker container on the resolved `device`, and only there."""
    info = MODEL_REGISTRY.get(model_id, {})
    if info.get("custom") or info.get("docker_optional"):
        return False
    return not (info.get("inprocess_supported") and device == "cpu")


def model_may_use_docker(model_id: str, device: str) -> bool:
    """Whether `model_id` uses its container on the resolved `device` when it runs, and the CPU when it does not."""
    return bool(MODEL_REGISTRY.get(model_id, {}).get("docker_optional")) and device == "cuda"


def answers_as(model_id: str, reply: object) -> bool:
    """Whether a server that sent `reply` (the JSON of `/health` or of a transcription) runs `model_id`.

    Parakeet v3 and Ultra share a port. Ultra's server names its model; a reply that names none, or one the app does
    not know, is not Ultra's: an image built before there was a choice says nothing and runs v3.
    """
    info = MODEL_REGISTRY[model_id]
    if info.get("custom"):  # whatever the user runs there
        return True
    named = reply.get("model") if isinstance(reply, dict) else None
    if info.get("docker_optional"):
        return named == info["hf_name"]
    return not any(named == other["hf_name"] for other in MODEL_REGISTRY.values() if other.get("docker_optional"))


@dataclass
class CustomServerConfig:
    """A user-run transcription server, used when the model is "custom-server"."""

    url: str = ""
    # "http": WAV POSTed after recording stops (OpenAI /v1/audio/transcriptions).
    # "realtime": audio streamed while recording (vLLM /v1/realtime WebSocket).
    protocol: str = "http"
    # Sent to the server as the model field, and stored with each transcript.
    model_name: str = "custom-server"


@dataclass
class InferenceConfig:
    server_url: str = str(MODEL_REGISTRY[DEFAULT_MODEL]["default_url"])
    transcription_delay_ms: int = 480
    model: str = DEFAULT_MODEL
    device: str = "auto"
    compute_type: str | None = None
    custom: CustomServerConfig = field(default_factory=CustomServerConfig)
    # True while `model` only stands in for the configured one, which could not start. This session only, never saved.
    stands_in: bool = field(default=False, repr=False, compare=False)
