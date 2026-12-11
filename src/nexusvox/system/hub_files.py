"""Downloads files of a public Hugging Face repository into the Hugging Face cache, over one plain HTTP stream.

huggingface_hub's own download does not survive a connection that trickles: its timeouts are idle timeouts, which a
few bytes a second keep resetting, and it throws the partial file away when it gives up. Here a partial file stays in
the cache (`blobs/<etag>.nexusvox-part`, a name only this module writes), every new connection goes on where the last
one stopped (so does a Retry, or the next start of the app), and `transfer.Transfer` counts the bytes as they arrive,
for the page.

A connection is given up when nothing arrives for `STALL_S`, or next to nothing: less than `TRICKLE` of what this same
download has managed before. A slow line is only ever compared with itself, so a slow but steady one is left alone
whatever its speed; and when new connections turn out no faster, the slow pace is taken for the line's own.

A file moves into the snapshot folder only once it is checked against the checksum Hugging Face names for it (the
SHA-256 of a large file, the git blob id of a small one), so whatever this module put there is known to be good.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn
from urllib.parse import urljoin

import httpx

from .pinned_files import ChecksumMismatch
from .transfer import STALL_S, Transfer

logger = logging.getLogger(__name__)

MAX_FAILURES = 5  # connections in a row that brought nothing at all
MAX_ASKS = 3  # tries to learn a file's size and checksum
MAX_RECONNECTS = 2  # new connections in a row against a trickle
PART_SUFFIX = ".nexusvox-part"  # what is written to while a file arrives, next to its blob

_RETRY_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
_COMMIT = re.compile(r"[0-9a-f]{40}")
_ETAG = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")  # a git blob id, or the SHA-256 of a large file

# Replaced by the tests.
_clock = time.monotonic
_sleep = time.sleep
_transport: httpx.BaseTransport | None = None

_locks_guard = threading.Lock()
_locks: dict[Path, threading.Lock] = {}


class _SignedUrlFilter(logging.Filter):
    """Drops httpx's INFO line for Hugging Face's storage: a long signed address that is of no use in the log."""

    def filter(self, record: logging.LogRecord) -> bool:
        return ".hf.co/" not in record.getMessage()


_httpx_logger = logging.getLogger("httpx")
if not any(isinstance(f, _SignedUrlFilter) for f in _httpx_logger.filters):
    _httpx_logger.addFilter(_SignedUrlFilter())


class _Trickle(Exception):
    """The connection brings next to nothing: open a new one."""


@dataclass(frozen=True)
class _RemoteFile:
    name: str
    url: str
    commit: str
    etag: str
    size: int


def repo_folder(cache: Path, repo: str) -> Path:
    """The folder of `repo` in the Hugging Face cache `cache`."""
    return cache / ("models--" + repo.replace("/", "--"))


def sha256_of(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def download(
    repo: str, names: Iterable[str], revision: str, cache: Path, transfer: Transfer, check: bool = True
) -> Path:
    """Put the files `names` of `repo` at the commit `revision` into the cache and return their folder.

    Files that are there are kept, and nothing is asked of the server when all are. A downloaded file is checked against
    the server's checksum before it moves into the folder, unless `check` is False (the caller checks every file
    itself): `ChecksumMismatch` when they differ, and the file is deleted.
    Raises `ConnectionError` when the server cannot be reached (any more); what has arrived stays on disk.
    """
    return _download(repo, list(names), revision, cache, transfer, check)


def download_latest(repo: str, names: Iterable[str], cache: Path, transfer: Transfer) -> Path:
    """Like `download`, for the newest commit of `repo`, which becomes the cache's copy once it is complete.

    A complete copy in the cache is used as it is, without asking for a newer one. Nothing pins these files, so each is
    checked against the checksum the server itself names for it (`download`).
    """
    names = list(names)
    ref = repo_folder(cache, repo) / "refs" / "main"
    try:
        current = ref.read_text(encoding="utf-8").strip()
    except OSError:
        current = ""
    if current:
        folder = repo_folder(cache, repo) / "snapshots" / current
        if all((folder / name).is_file() for name in names):
            return folder
    folder = _download(repo, names, "main", cache, transfer, check=True)
    ref.parent.mkdir(parents=True, exist_ok=True)
    part = ref.with_name("main.part")
    part.write_text(folder.name, encoding="utf-8")
    os.replace(part, ref)
    return folder


def _download(repo: str, names: list[str], revision: str, cache: Path, transfer: Transfer, check: bool) -> Path:
    home = repo_folder(cache, repo)
    with _locks_guard:
        lock = _locks.setdefault(home, threading.Lock())
    with lock, _client() as client:
        missing: list[_RemoteFile] = []
        commit = revision if _COMMIT.fullmatch(revision) else ""
        there = 0
        for name in names:
            path = home / "snapshots" / commit / name
            if commit and path.is_file():
                there += path.stat().st_size
                continue
            if not missing:
                transfer.begin()
            file = _ask(client, repo, name, commit or revision)
            commit = file.commit
            path = home / "snapshots" / commit / name
            if path.is_file():  # only now known: the first file of the newest commit
                there += path.stat().st_size
            else:
                missing.append(file)
        folder = home / "snapshots" / commit
        blobs = home / "blobs"
        parts = {file: blobs / f"{file.etag}{PART_SUFFIX}" for file in missing}
        for file, part in parts.items():
            if _size(part) > file.size:  # not the beginning of this file
                part.unlink()
            _drop_foreign_parts(blobs, file.etag)
        transfer.expect(there + sum(file.size for file in missing), there + sum(map(_size, parts.values())))
        if missing:
            blobs.mkdir(parents=True, exist_ok=True)
            folder.mkdir(parents=True, exist_ok=True)
        for file, part in parts.items():
            transfer.enter("downloading")
            _fetch(client, file, part, transfer)
            if check:
                transfer.enter("checking")
                _check(file, part)
            os.replace(part, folder / file.name)
        return folder


def _check(file: _RemoteFile, part: Path) -> None:
    """Raise `ChecksumMismatch`, and delete `part`, unless it is the file the server named."""
    if len(file.etag) == 64:
        found = sha256_of(part)
    else:  # a small file in git: its blob id
        digest = hashlib.sha1(f"blob {file.size}\0".encode(), usedforsecurity=False)
        with part.open("rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
        found = digest.hexdigest()
    if found != file.etag:
        logger.error("%s has the checksum %s instead of %s", file.name, found, file.etag)
        part.unlink(missing_ok=True)
        raise ChecksumMismatch(file.name)


def _drop_foreign_parts(blobs: Path, etag: str) -> None:
    """Delete what huggingface_hub left of the same file (`<etag>.incomplete`, `<etag>.<id>.incomplete`): its xet
    download need not have written from the first byte on, so nothing of it can be resumed, and it only takes space."""
    if not blobs.is_dir():
        return
    for path in blobs.glob(f"{etag}*.incomplete"):
        try:
            path.unlink()
        except OSError as exc:  # another program may still write it
            logger.warning("Could not delete %s: %s", path, exc)


def _client() -> httpx.Client:
    # The read timeout ends a connection that brings nothing at all; a trickle is noticed as its bytes arrive.
    return httpx.Client(transport=_transport, timeout=httpx.Timeout(STALL_S, connect=10.0), follow_redirects=True)


def _ask(client: httpx.Client, repo: str, name: str, revision: str) -> _RemoteFile:
    """What Hugging Face says about a file: its commit, checksum and size."""
    from huggingface_hub import constants, hf_hub_url
    from huggingface_hub.errors import FileMetadataError, OfflineModeIsEnabled

    if constants.HF_HUB_OFFLINE:
        raise OfflineModeIsEnabled(f"HF_HUB_OFFLINE is set, so {name} cannot be downloaded.")
    url = hf_hub_url(repo, name, revision=revision)
    response = None
    for attempt in range(MAX_ASKS):
        try:
            response = _headers(client, url)
            break
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            # No connection at all is said at once: the user has just clicked Download.
            if attempt == MAX_ASKS - 1 or isinstance(exc, httpx.ConnectError) or not _passing(exc):
                _give_up(exc)
            _sleep(2**attempt)
    assert response is not None
    # Hugging Face answers for a large file with a redirect to its storage, and says all about the file in it.
    commit = response.headers.get("x-repo-commit", "")
    etag = (response.headers.get("x-linked-etag") or response.headers.get("etag", "")).removeprefix("W/").strip('"')
    size = response.headers.get("x-linked-size") or response.headers.get("content-length", "")
    if not (_COMMIT.fullmatch(commit) and _ETAG.fullmatch(etag) and size.isdigit()):
        raise FileMetadataError(f"The answer for {name} is not one of Hugging Face's. Is there a proxy in between?")
    return _RemoteFile(name, hf_hub_url(repo, name, revision=commit), commit, etag, int(size))


def _headers(client: httpx.Client, url: str) -> httpx.Response:
    for _ in range(5):
        response = client.head(url, headers={"Accept-Encoding": "identity"}, follow_redirects=False)
        if not response.is_redirect:
            response.raise_for_status()
            return response
        if "x-linked-etag" in response.headers:
            return response
        url = urljoin(url, response.headers["location"])  # a renamed repository
    return response


def _fetch(client: httpx.Client, file: _RemoteFile, part: Path, transfer: Transfer) -> None:
    """Download the rest of `file` into `part`, over as many connections as it takes."""
    failures = reconnects = 0
    have = _size(part)
    while have < file.size or not part.exists():
        error: Exception | None = None
        line = _Line(have, reconnects)
        try:
            _stream(client, file, part, transfer, line)
        except _Trickle:
            logger.warning("The download of %s only trickles, trying a new connection", file.name)
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            if not _passing(exc):
                raise
            error = exc
        reconnects = line.reconnects
        have = _size(part)
        if have > line.start:  # this connection brought bytes, also when it had to start the file again
            failures = 0
        elif have < file.size:  # nothing new: a connection that ends early but brought something is tried at once
            failures += 1
            logger.warning("The download of %s broke off (%r), attempt %d", file.name, error, failures)
            if failures > MAX_FAILURES:
                _give_up(error)
            _sleep(min(2 ** (failures - 1), 10))
    if have > file.size:
        part.unlink()
        raise ChecksumMismatch(file.name)


@dataclass
class _Line:
    """One connection: the byte it starts at (0 when the server sends the file from its start again), and how many
    new connections in a row have been opened against a trickle."""

    start: int
    reconnects: int


def _stream(client: httpx.Client, file: _RemoteFile, part: Path, transfer: Transfer, line: _Line) -> None:
    """Read one connection to its end, appending to `part`; `line` follows what happened."""
    have = line.start
    headers = {"Accept-Encoding": "identity"}
    if have:
        headers["Range"] = f"bytes={have}-"
    with client.stream("GET", file.url, headers=headers) as response:
        response.raise_for_status()
        resumed = response.status_code == 206 and response.headers.get("content-range", "").startswith(f"bytes {have}-")
        if have and not resumed:  # the server sends the file from its start
            transfer.take_back(have)
            have = line.start = 0
        opened = _clock()
        with part.open("ab" if have else "wb") as handle:
            for chunk in response.iter_bytes():
                handle.write(chunk)
                transfer.add(len(chunk))
                if _clock() - opened < STALL_S:
                    continue
                if not transfer.lull(STALL_S):
                    line.reconnects = 0
                elif line.reconnects < MAX_RECONNECTS:
                    line.reconnects += 1
                    raise _Trickle
                else:
                    transfer.accept_pace()


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _passing(exc: Exception) -> bool:
    """Whether another try may work."""
    return not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code in _RETRY_STATUSES


def _give_up(exc: Exception | None) -> NoReturn:
    """End the download: with a server's refusal as it is, with a lost connection as `ConnectionError`."""
    if isinstance(exc, httpx.HTTPStatusError):
        raise exc
    raise ConnectionError(f"No connection to Hugging Face: {exc!r}") from exc
