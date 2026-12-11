"""Consent for speech model downloads: no model is downloaded until the user has started it.

The in-process engines (Parakeet and Whisper on the CPU) load their model from the Hugging Face cache and would
download it there on first use. They ask `require` first: a copy that is known to be missing, and whose download the
user has not started in this session, raises `ModelNotDownloaded` instead of downloading. The dashboard (first-run
setup, Settings > Models) shows the model and its size and starts the download with `start`, which allows it and
runs the engine's load in a thread; `job` and `progress` report on it. A failed download takes the permission back,
so only the next click (Retry) downloads again.

A copy that cannot be checked (the cache is unreadable) counts as present: the engine then loads as before. A model
the registry pins to a revision and checksums (`fetch_pinned`) is the exception: it counts only when all its files
are there and passed their check.
"""

from __future__ import annotations

import logging
import os
import socket
import threading
from collections.abc import Callable
from pathlib import Path

from ..config import MODEL_REGISTRY, model_download_state
from ..system.paths import hf_hub_cache, models_dir
from ..system.pinned_files import PinnedFiles

logger = logging.getLogger(__name__)

MISSING_MESSAGE = (
    "The speech model is not downloaded yet. Download it in the dashboard: in the first-run setup or under "
    "Settings > Models."
)
OFFLINE_MESSAGE = (
    "Hugging Face, where the speech model is downloaded from, cannot be reached. Check that this PC is online, "
    "then click Retry."
)

# Exception class names that mean "no connection": requests, httpx, urllib3 and huggingface_hub's own (which it
# raises when the files are neither reachable nor cached). Matched by name, so none of those libraries is imported.
_OFFLINE_NAMES = frozenset(
    {
        "ConnectionError",
        "ConnectError",
        "ConnectTimeout",
        "ConnectTimeoutError",
        "NewConnectionError",
        "MaxRetryError",
        "NameResolutionError",
        "LocalEntryNotFoundError",
        "OfflineModeIsEnabled",
    }
)


class ModelNotDownloaded(RuntimeError):
    """The model is not on this PC and the user has not started its download."""

    def __init__(self, model_id: str) -> None:
        super().__init__(MISSING_MESSAGE)
        self.model_id = model_id


_lock = threading.Lock()
_allowed: set[str] = set()
# model id -> {"state": "downloading" | "ready" | "error", "error": str | None, "offline": bool}
_jobs: dict[str, dict] = {}
# model id -> the partial files (path -> size) that were there when its last download was started
_leftovers: dict[str, dict[str, int]] = {}


def is_allowed(model_id: str) -> bool:
    """Whether the user started the download of `model_id` in this session (and it has not failed since)."""
    with _lock:
        return model_id in _allowed


def is_downloaded(model_id: str) -> bool | None:
    """Whether the in-process copy is on disk; None when that cannot be told (or the model has no such copy)."""
    return model_download_state(model_id, models_dir())["downloaded"]  # type: ignore[return-value]


def failed(model_id: str) -> bool:
    """Whether the last download of `model_id` in this session failed."""
    with _lock:
        return (_jobs.get(model_id) or {}).get("state") == "error"


def missing(model_id: str | None) -> bool:
    """True when the copy of `model_id` is known to be missing and the user has not started its download.

    After a failed download the copy counts as missing even when its probe file is there: the probe may have
    finished before the connection dropped, and a load would then fetch the rest without asking.
    """
    if not model_id or is_allowed(model_id):
        return False
    return failed(model_id) or is_downloaded(model_id) is False


def require(model_id: str | None) -> None:
    """Raise `ModelNotDownloaded` instead of letting an engine download a model the user has not asked for."""
    if missing(model_id):
        raise ModelNotDownloaded(str(model_id))


def fetch_pinned(model_id: str) -> Path | None:
    """The folder with the checked files of a model the registry pins; None for a model it does not pin. Blocking.

    Files that are missing or not checked yet are downloaded and checked, but only once the user has started the
    download; a complete copy needs no network.
    """
    pinned = PinnedFiles.of(MODEL_REGISTRY.get(model_id, {}), models_dir())
    if pinned is None:
        return None
    if not pinned.checked() and not is_allowed(model_id):
        raise ModelNotDownloaded(model_id)
    return pinned.fetch()


def job(model_id: str) -> dict:
    """The last download the user started for `model_id`: `state` is idle, downloading, ready or error."""
    with _lock:
        return dict(_jobs.get(model_id) or {"state": "idle", "error": None, "offline": False})


def start(model_id: str, load: Callable[[], object]) -> bool:
    """Allow the download of `model_id` and run `load` (the engine's model load) in a thread.

    False when a download of it is already running. `load` raises on failure; the reason is kept for the dashboard,
    with `offline` set when there was no connection.
    """
    leftovers = {path: stat.st_size for path, stat in _files(model_id, "blobs") if path.endswith(".incomplete")}
    with _lock:
        if (_jobs.get(model_id) or {}).get("state") == "downloading":
            return False
        _allowed.add(model_id)
        _leftovers[model_id] = leftovers
        _jobs[model_id] = {"state": "downloading", "error": None, "offline": False}
    logger.info("Download of the speech model %s started by the user", model_id)
    threading.Thread(target=_run, args=(model_id, load), name="model-download", daemon=True).start()
    return True


def _run(model_id: str, load: Callable[[], object]) -> None:
    try:
        load()
    except Exception as exc:
        offline = is_offline(exc)
        logger.warning(
            "Download of the speech model %s failed%s", model_id, " (offline)" if offline else "", exc_info=True
        )
        with _lock:
            _allowed.discard(model_id)  # the next attempt is the user's click again
            _jobs[model_id] = {
                "state": "error",
                "error": OFFLINE_MESSAGE if offline else f"The download failed: {exc}",
                "offline": offline,
            }
        return
    logger.info("Speech model %s downloaded and loaded", model_id)
    with _lock:
        _jobs[model_id] = {"state": "ready", "error": None, "offline": False}


def is_offline(exc: BaseException) -> bool:
    """Whether `exc`, or an exception it was raised from, says that the network could not be reached."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (ConnectionError, socket.gaierror, TimeoutError)):
            return True
        if any(cls.__name__ in _OFFLINE_NAMES for cls in type(current).__mro__):
            return True
        current = current.__cause__ or current.__context__
    return False


def _files(model_id: str, part: str) -> list[tuple[str, os.stat_result]]:
    """The files under `part` ("blobs" or "snapshots") of the model's repository in the cache, symlinks left out.

    The sizes come from `os.stat`, never from the directory listing: on Windows the listing keeps the old size of a
    file that is still being written, so the download would read as 0 bytes until it is done.
    """
    info = MODEL_REGISTRY.get(model_id, {})
    repo = info.get("download_repo") or info.get("hf_name")
    if not repo:
        return []
    found = []
    for root, _dirs, files in os.walk(hf_hub_cache() / ("models--" + str(repo).replace("/", "--")) / part):
        for name in files:
            path = os.path.join(root, name)
            try:
                if not os.path.islink(path):  # a link points at a blob that is counted as itself
                    found.append((path, os.stat(path)))
            except OSError:  # moved or removed meanwhile
                continue
    return found


def downloaded_bytes(model_id: str) -> int:
    """How many bytes of the model's repository are in the cache so far, partial files included.

    Finished files are counted in `snapshots` too, because without symlinks (the usual Windows PC) huggingface_hub
    moves or copies them there out of `blobs`. Each is counted once: a blob that is also in a snapshot is skipped,
    whether it was moved between the two walks (same file id) or copied (same size). A partial file that was there
    before this download started counts only once it has grown (a resumed one), so what an earlier, killed attempt
    left behind does not.
    """
    with _lock:
        leftovers = _leftovers.get(model_id, {})
    blobs = _files(model_id, "blobs")  # first: a file moved meanwhile is then seen twice, not missed
    snapshots = _files(model_id, "snapshots")
    ids = {(stat.st_dev, stat.st_ino) for _path, stat in snapshots if stat.st_ino}
    sizes = {stat.st_size for _path, stat in snapshots}
    total = sum(stat.st_size for _path, stat in snapshots)
    for path, stat in blobs:
        partial = path.endswith(".incomplete")
        if (stat.st_dev, stat.st_ino) in ids or (not partial and stat.st_size in sizes):
            continue
        if partial and leftovers.get(path) == stat.st_size:
            continue
        total += stat.st_size
    return total


def progress(model_id: str, done: int | None = None) -> int | None:
    """Percent of the download that is on disk (1-99 while it runs); None when it cannot be told: the expected size is
    unknown, or not even one percent has reached the disk. The dashboard shows a moving bar then, never a stuck 0%.

    `done` is a `downloaded_bytes` answer the caller already has.
    """
    expected = MODEL_REGISTRY.get(model_id, {}).get("download_bytes")
    if not isinstance(expected, int) or expected <= 0:
        return None
    if done is None:
        done = downloaded_bytes(model_id)
    return min(99, int(done * 100 / expected)) or None


def _reset() -> None:
    """Forget every permission and job (tests)."""
    with _lock:
        _allowed.clear()
        _jobs.clear()
        _leftovers.clear()
