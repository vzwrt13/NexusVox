"""Consent for speech model downloads: no model is downloaded until the user has started it.

The in-process engines (Parakeet and Whisper on the CPU) load their model from the Hugging Face cache and would
download it there on first use. They ask `require` first: a copy that is known to be missing, and whose download the
user has not started in this session, raises `ModelNotDownloaded` instead of downloading. The dashboard (first-run
setup, Settings > Models) shows the model and its size and starts the download with `start`, which allows it and
runs the engine's load in a thread; `job` and `progress` report on it. A failed download takes the permission back,
so only the next click (Retry) downloads again.

The files of every model are downloaded by `system/hub_files.py` (`fetch_pinned`, `fetch_files`: Parakeet and
Whisper), which survives a connection that hangs and counts what arrives: `figures` gives that to the dashboard. The
engine's own loader then finds them in the cache. Only a model without its file names in the registry would be counted
on disk instead.

A copy that cannot be checked (the cache is unreadable) counts as present: the engine then loads as before. A model
the registry pins to a revision and checksums (`fetch_pinned`) is the exception: it counts only when all its files
are there and passed their check.

`delete_files` is the reverse: it removes one in-process model's own repository folder from the cache (Parakeet or
Whisper), for the ids in the registry only. What decides whether a model may be deleted (in use, downloading) is the
dashboard's and the engine's business; this module only does the removal safely.
"""

from __future__ import annotations

import logging
import os
import socket
import stat as stat_flags
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

from ..config import MODEL_REGISTRY, model_download_state
from ..system.paths import hf_hub_cache, models_dir
from ..system.pinned_files import PinnedFiles
from ..system.transfer import Transfer

logger = logging.getLogger(__name__)

MISSING_MESSAGE = (
    "The speech model is not downloaded yet. Download it in the dashboard: in the first-run setup or under "
    "Settings > Models."
)


def missing_notice(model_id: str | None) -> str:
    """What a hotkey press without the model says: the card's own words, with the model's name."""
    name = MODEL_REGISTRY.get(model_id or "", {}).get("display_name") or "The speech model"
    return f"{name} is not downloaded yet. Download it under Settings > Models, then dictation works."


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
        "OfflineModeIsEnabled",
    }
)
# huggingface_hub's name for "not cached, and the server could not give it": no connection, unless what it was raised
# from says that the server did answer (a 403, a 503, ...).
_MAYBE_OFFLINE_NAME = "LocalEntryNotFoundError"
# The answers that mean the files are not to be had; any other (a busy or broken server, a proxy) may pass.
_GONE_STATUSES = frozenset({401, 403, 404, 410})


class DeleteRefused(RuntimeError):
    """The model may not be deleted now (it is in use, loading or downloading); the message says why."""


class ModelFilesLocked(RuntimeError):
    """Some files of the model could not be removed, usually because a program keeps them open."""

    def __init__(self, model_id: str) -> None:
        name = MODEL_REGISTRY.get(model_id, {}).get("display_name", model_id)
        super().__init__(
            f"Not everything of {name} could be deleted: another program still has some of its files open. "
            "Close it and try again. What is left counts as not downloaded."
        )
        self.model_id = model_id


class ModelNotDownloaded(RuntimeError):
    """The model is not on this PC and the user has not started its download."""

    def __init__(self, model_id: str) -> None:
        super().__init__(MISSING_MESSAGE)
        self.model_id = model_id


_lock = threading.Lock()
_allowed: set[str] = set()
# model id -> {"state": "downloading" | "ready" | "error", "error": str | None, "offline": bool, "temporary": bool}
_jobs: dict[str, dict] = {}
# model id -> the partial files (path -> size) that were there when its last download was started
_leftovers: dict[str, dict[str, int]] = {}
# model id -> how far its last download is
_transfers: dict[str, Transfer] = {}
# Models whose files are being deleted right now: no download starts for them meanwhile.
_deleting: set[str] = set()
# model id -> how many users it has: a transcriber connected for one take, or a whole upload or meeting
# (`acquire` / `hold`). A model with a user is not deleted.
_users: dict[str, int] = {}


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
    transfer = _transfer(model_id)
    folder = pinned.fetch(transfer)
    transfer.enter("loading")
    return folder


def fetch_files(model_id: str) -> bool:
    """Download the files of a model that is not pinned and that the engine loads by name (Parakeet v3, Whisper), so
    its own loader finds them on disk. Only while the download the user started runs: False otherwise, and for a model
    whose files the registry does not name. Blocking."""
    info = MODEL_REGISTRY.get(model_id, {})
    names = info.get("download_names")
    if not isinstance(names, tuple) or job(model_id)["state"] != "downloading":
        return False
    from ..system import hub_files  # lazily: httpx

    transfer = _transfer(model_id)
    repo = str(info.get("download_repo") or info["hf_name"])
    hub_files.download_latest(repo, names, hf_hub_cache(), transfer)
    transfer.enter("loading")
    return True


def _transfer(model_id: str) -> Transfer:
    with _lock:
        return _transfers.setdefault(model_id, Transfer())


def job(model_id: str) -> dict:
    """The last download the user started for `model_id`: `state` is idle, downloading, ready or error."""
    with _lock:
        return dict(_jobs.get(model_id) or _job("idle"))


def _job(state: str, error: str | None = None, offline: bool = False, temporary: bool = False) -> dict:
    return {"state": state, "error": error, "offline": offline, "temporary": temporary}


def start(model_id: str, load: Callable[[], object]) -> bool:
    """Allow the download of `model_id` and run `load` (the engine's model load) in a thread.

    False when a download of it is already running. `load` raises on failure; the reason is kept for the dashboard,
    with `offline` set when there was no connection, and `temporary` when a later try may work (offline included).
    """
    leftovers = {path: stat.st_size for path, stat in _files(model_id, "blobs") if path.endswith(".incomplete")}
    with _lock:
        if (_jobs.get(model_id) or {}).get("state") == "downloading" or model_id in _deleting:
            return False
        _allowed.add(model_id)
        _leftovers[model_id] = leftovers
        _transfers[model_id] = Transfer()
        _jobs[model_id] = _job("downloading")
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
            error = OFFLINE_MESSAGE if offline else f"The download failed: {_reason(exc)}"
            _jobs[model_id] = _job("error", error, offline, offline or _is_temporary(exc))
        return
    logger.info("Speech model %s downloaded and loaded", model_id)
    with _lock:
        _jobs[model_id] = _job("ready")


def is_offline(exc: BaseException) -> bool:
    """Whether `exc`, or an exception it was raised from, says that the network could not be reached.

    A server that answered, only not with the file, is not "offline": going online would not help.
    """
    maybe = False
    for current in _chain(exc):
        names = {cls.__name__ for cls in type(current).__mro__}
        if _http_status(current) is not None or "FileMetadataError" in names:
            return False
        if isinstance(current, (ConnectionError, socket.gaierror, TimeoutError)) or names & _OFFLINE_NAMES:
            return True
        maybe = maybe or _MAYBE_OFFLINE_NAME in names
    return maybe


def _chain(exc: BaseException) -> Iterator[BaseException]:
    """`exc` and what it was raised from."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _http_status(exc: BaseException) -> int | None:
    """The status of the server's answer an HTTP error carries (requests, httpx, huggingface_hub), else None."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return status if isinstance(status, int) else None


def _refusal(exc: BaseException) -> int | None:
    """The status the server refused the download with; None when the failure was something else."""
    return next((status for status in map(_http_status, _chain(exc)) if status is not None), None)


def _is_temporary(exc: BaseException) -> bool:
    """Whether a later try may work, so the files are not to be called gone: a busy or broken server, a proxy."""
    status = _refusal(exc)
    if status is not None:
        return status not in _GONE_STATUSES
    # huggingface_hub: something answered, but not with what Hugging Face sends (a proxy, a login page).
    return any(cls.__name__ == "FileMetadataError" for current in _chain(exc) for cls in type(current).__mro__)


def _reason(exc: BaseException) -> str:
    """Why a download failed, for the user: huggingface_hub's own text for an HTTP error is a page about tokens."""
    status = _refusal(exc)
    if status is None:
        return str(exc)
    if status in _GONE_STATUSES:
        return f"Hugging Face does not have the model's files available (error {status})."
    return f"Hugging Face cannot deliver the model's files right now (error {status}). Try again later."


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


def figures(model_id: str) -> dict:
    """How far the running download is, for the dashboard.

    `phase` is "downloading", "checking" (the files' checksums) or "loading"; `progress` in percent (None: cannot be
    told), `downloaded_mb`, `total_mb` (None: unknown), `speed` in bytes per second (None: nothing arrives, or it is
    unknown) and `stalled`: nothing has arrived for a while.
    """
    seen = _transfer(model_id).snapshot()
    if not seen["phase"]:  # nothing was asked of the server yet, or the engine downloads by itself
        done = downloaded_bytes(model_id)
        seen = {**seen, "phase": "downloading", "done": done}
        percent = progress(model_id, done)
    elif seen["phase"] == "downloading" and seen["total"]:
        percent = min(99, seen["done"] * 100 // seen["total"]) or None
    else:
        percent = None
    return {
        "phase": seen["phase"],
        "progress": percent,
        "downloaded_mb": seen["done"] // 1_000_000,
        "total_mb": round(seen["total"] / 1_000_000) if seen["total"] else None,
        "speed": seen["speed"],
        "stalled": seen["stalled"],
    }


# ---- Deleting a downloaded model --------------------------------------------------------------------------


def repo_dir(model_id: str) -> Path | None:
    """The model's own repository folder in the cache; None for an id that has no in-process copy (the custom server).

    Built from the registry only, never from a request: the one folder `delete_files` may remove. Whisper's is where
    faster-whisper keeps it: its `download_root` is the models folder of the installed app, which `hf_hub_cache` is too.
    """
    info = MODEL_REGISTRY.get(model_id)
    if not info or not info.get("inprocess_supported"):
        return None
    repo = info.get("download_repo") or info.get("hf_name")
    return hf_hub_cache() / ("models--" + str(repo).replace("/", "--")) if repo else None


def _is_link(path: str | os.PathLike[str]) -> bool:
    """Whether `path` is a symbolic link or a Windows junction (a folder link): never followed, only removed."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if stat_flags.S_ISLNK(info.st_mode):
        return True
    return getattr(info, "st_reparse_tag", 0) == getattr(stat_flags, "IO_REPARSE_TAG_MOUNT_POINT", -1)


def _files_of(folder: str | os.PathLike[str]):
    """(path, stat) of every file under `folder`; links are neither listed nor followed."""
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return
    for entry in entries:
        if _is_link(entry.path):
            continue
        try:
            if entry.is_dir(follow_symlinks=False):
                yield from _files_of(entry.path)
            else:
                yield entry.path, os.stat(entry.path)
        except OSError:  # moved or removed meanwhile
            continue


def size_on_disk(model_id: str) -> int:
    """How many bytes the model's repository folder takes: a file that is in `blobs` and `snapshots` (a hard link
    or a link target) counts once. 0 when the folder is not there."""
    folder = repo_dir(model_id)
    if folder is None:
        return 0
    seen: set[tuple[int, int]] = set()
    total = 0
    for _path, info in _files_of(folder):
        if info.st_ino:
            if (info.st_dev, info.st_ino) in seen:
                continue
            seen.add((info.st_dev, info.st_ino))
        total += info.st_size
    return total


def _remove_file(path: str, failures: list[str]) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        return
    except PermissionError:
        try:  # the cache keeps some files read-only
            os.chmod(path, stat_flags.S_IWRITE)
            os.unlink(path)
        except OSError as exc:
            failures.append(f"{path}: {exc}")
    except OSError as exc:
        failures.append(f"{path}: {exc}")


def _remove_link(path: str, failures: list[str]) -> None:
    """Remove a link itself, never what it points at (a junction and a folder link need rmdir, a file link unlink)."""
    try:
        os.rmdir(path)
        return
    except OSError:
        pass
    _remove_file(path, failures)


def _remove_tree(folder: str, failures: list[str]) -> None:
    if _is_link(folder):
        _remove_link(folder, failures)
        return
    try:
        entries = list(os.scandir(folder))
    except FileNotFoundError:
        return
    except OSError as exc:
        failures.append(f"{folder}: {exc}")
        return
    for entry in entries:
        if _is_link(entry.path):
            _remove_link(entry.path, failures)
        elif entry.is_dir(follow_symlinks=False):
            _remove_tree(entry.path, failures)
        else:
            _remove_file(entry.path, failures)
    try:
        os.rmdir(folder)
    except FileNotFoundError:
        pass
    except OSError as exc:
        failures.append(f"{folder}: {exc}")


def _remove_any(path: str, failures: list[str]) -> None:
    if _is_link(path):
        _remove_link(path, failures)
    elif os.path.isdir(path):
        _remove_tree(path, failures)
    elif os.path.lexists(path):
        _remove_file(path, failures)


def acquire(model_id: str | None) -> None:
    """Count one more user of `model_id` (None: an engine without a local model, nothing to count)."""
    if model_id:
        with _lock:
            _users[model_id] = _users.get(model_id, 0) + 1


def release(model_id: str | None) -> None:
    if model_id:
        with _lock:
            _users[model_id] = max(0, _users.get(model_id, 0) - 1)


def hold(model_id: str | None) -> Callable[[], None]:
    """`acquire` for as long as a job runs (an upload, a meeting): returns the function that ends it, once.

    A job connects and finishes once per piece, and the model must stay between two pieces too.
    """
    acquire(model_id)
    done = threading.Event()

    def end() -> None:
        if not done.is_set():
            done.set()
            release(model_id)

    return end


def in_use(model_id: str) -> bool:
    """Whether a dictation, an upload or a meeting uses the model right now."""
    with _lock:
        return _users.get(model_id, 0) > 0


def is_deleting(model_id: str) -> bool:
    with _lock:
        return model_id in _deleting


def begin_delete(model_id: str) -> bool:
    """Claim the deletion of `model_id`; False when it is downloading or already being deleted."""
    with _lock:
        if model_id in _deleting or (_jobs.get(model_id) or {}).get("state") == "downloading":
            return False
        _deleting.add(model_id)
        return True


def end_delete(model_id: str) -> None:
    with _lock:
        _deleting.discard(model_id)


def delete_files(model_id: str) -> int:
    """Remove the model's repository folder from the cache; returns the bytes it freed.

    Only the folder `repo_dir` names, and links inside it (or the folder itself) are removed without being followed.
    The cache folder above it may be a junction to another drive: it is only a path to walk through, never touched.
    What proves the copy (the refs, the checksum record) goes first and the model files next, so a copy that could
    not be removed completely already counts as not downloaded and a click on Download fetches it again.
    Raises `ModelFilesLocked` when a file could not be removed; everything else is gone by then.
    """
    folder = repo_dir(model_id)
    if folder is None:
        raise DeleteRefused(f"Unknown model: {model_id}")
    freed = size_on_disk(model_id)
    failures: list[str] = []
    try:
        if os.path.lexists(folder):
            if not _is_link(folder):
                for name in os.listdir(folder):
                    if name == "refs" or name.startswith("nexusvox-checked-"):
                        _remove_any(os.path.join(folder, name), failures)
                for part in ("snapshots", "blobs"):
                    _remove_any(os.path.join(folder, part), failures)
            _remove_any(str(folder), failures)
    finally:
        with _lock:  # whatever is left counts as not downloaded, and nothing is allowed to download unasked
            _allowed.discard(model_id)
            _jobs.pop(model_id, None)
            _leftovers.pop(model_id, None)
            _transfers.pop(model_id, None)
    if failures:
        logger.warning("Deleting the speech model %s left files behind: %s", model_id, "; ".join(failures[:5]))
        raise ModelFilesLocked(model_id)
    return freed


def _reset() -> None:
    """Forget every permission and job (tests)."""
    with _lock:
        _allowed.clear()
        _jobs.clear()
        _leftovers.clear()
        _transfers.clear()
        _deleting.clear()
        _users.clear()
