"""Parakeet Ultra for the container: downloaded and checked once, converted once, kept in the Hugging Face volume.

Moondream ships Ultra's weights in another layout than NeMo's, so `parakeet_ultra_convert.py` puts them onto NVIDIA's
own v3 `.nemo` (fetched too if this volume has none). The converted file gets its final name only when it is complete:
a start that was interrupted finds no such file and does the work again, resuming a half download.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = "moondream/parakeet-ultra"
REVISION = "73175eb7aeb0d82f1e2a6b53b3aabc10a90bcd0b"
WEIGHTS = "model.safetensors"
WEIGHTS_SHA256 = "c9608f36d0ab956c14bfcc525479b0746b3b42a56f6949ec85c14eb7466717dc"

BASE_REPO = "nvidia/parakeet-tdt-0.6b-v3"
BASE_FILE = "parakeet-tdt-0.6b-v3.nemo"

FOLDER = Path("/root/.cache/huggingface/nexusvox")  # in the volume
CONVERTER = Path(__file__).with_name("parakeet_ultra_convert.py")


class ChecksumMismatch(RuntimeError):
    """The downloaded weights are not the ones this file names."""


def converted_file(folder: Path = FOLDER) -> Path:
    """Where the converted model is once it is complete; a new revision gets a new name, so it is converted again."""
    return folder / f"parakeet-ultra-{REVISION[:12]}.nemo"


def prepare(folder: Path = FOLDER) -> Path:
    """The converted model; downloads, checks and converts first when it is not there yet. Blocking, for minutes."""
    done = converted_file(folder)
    if done.exists():
        return done
    from huggingface_hub import hf_hub_download

    folder.mkdir(parents=True, exist_ok=True)
    download = folder / "download"
    weights = Path(hf_hub_download(REPO, WEIGHTS, revision=REVISION, local_dir=download))
    with weights.open("rb") as handle:
        found = hashlib.file_digest(handle, "sha256").hexdigest()
    if found != WEIGHTS_SHA256:
        weights.unlink()
        raise ChecksumMismatch(f"{WEIGHTS} of {REPO} has the SHA-256 {found} instead of {WEIGHTS_SHA256}: deleted")
    base = hf_hub_download(BASE_REPO, BASE_FILE)

    part = folder / "converting.nemo"
    part.unlink(missing_ok=True)
    # A process of its own: its memory (both models) is gone before the server loads the result.
    subprocess.run(
        [sys.executable, str(CONVERTER), "--nemo", str(base), "--weights", str(weights), "--out", str(part)],
        check=True,
    )
    with part.open("rb+") as handle:
        os.fsync(handle.fileno())  # on the disk before it counts as complete
    os.replace(part, done)
    shutil.rmtree(download, ignore_errors=True)  # 1.3 GB nothing needs any more
    return done
