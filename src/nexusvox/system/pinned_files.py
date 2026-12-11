"""Model files pinned to one revision of a Hugging Face repository and checked against known SHA-256 values.

For a model whose repository belongs to a third party: the registry names the revision (a commit) and the checksum
of every file. The files land in the Hugging Face cache like any other model. Hashing 670 MB takes seconds, so the
result is kept in a small record next to them: `checked` believes it only while every file still has the size and
the time it had when it was hashed.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .paths import hf_hub_cache
from .transfer import Transfer

logger = logging.getLogger(__name__)


class ChecksumMismatch(RuntimeError):
    """A downloaded file is not the one it should be."""

    def __init__(self, name: str) -> None:
        super().__init__(
            f"{name} is not the expected file (its checksum differs). It was deleted and nothing of it is used. "
            "Click Retry to download it again."
        )


@dataclass(frozen=True)
class PinnedFiles:
    """The files `sha256` (name -> SHA-256) of `repo` at `revision` in the Hugging Face cache `cache`."""

    repo: str
    revision: str
    sha256: Mapping[str, str]
    cache: Path

    @classmethod
    def of(cls, info: Mapping[str, object], cache: str | Path | None = None) -> PinnedFiles | None:
        """The pinned files of a model registry entry; None when the entry pins nothing."""
        files = info.get("download_files")
        if not isinstance(files, Mapping):
            return None
        folder = Path(cache) if cache is not None else hf_hub_cache()
        return cls(str(info["download_repo"]), str(info["download_revision"]), files, folder)

    @property
    def _repo_dir(self) -> Path:
        return self.cache / ("models--" + self.repo.replace("/", "--"))

    @property
    def folder(self) -> Path:
        """Where the files are once downloaded."""
        return self._repo_dir / "snapshots" / self.revision

    @property
    def _record(self) -> Path:
        # Beside the snapshot, not in it: that folder holds only what the repository does.
        return self._repo_dir / f"nexusvox-checked-{self.revision}.json"

    def checked(self) -> bool:
        """Whether every file is there and passed its check. Reads the disk only; never raises."""
        try:
            record = json.loads(self._record.read_text(encoding="utf-8"))
            return all(record[name] == self._entry(name) for name in self.sha256)
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def fetch(self, transfer: Transfer | None = None) -> Path:
        """Download what is missing, check every file and return their folder; no network when all are checked.

        A file with another checksum is deleted, so the next call downloads it again, and `ChecksumMismatch` is raised.
        `transfer` is told how far the download is.
        """
        if self.checked():
            return self.folder
        from . import hub_files  # lazily: httpx

        transfer = transfer or Transfer()
        # Each file is checked below against the registry, so not against the server as well (670 MB to hash twice).
        hub_files.download(self.repo, self.sha256, self.revision, self.cache, transfer, check=False)
        transfer.enter("checking")
        record = {}
        for name, expected in self.sha256.items():
            record[name] = self._entry(name)  # before hashing: a file that changes meanwhile is not believed later
            path = self.folder / name
            found = hub_files.sha256_of(path)
            if found != expected:
                logger.error("%s of %s has the SHA-256 %s instead of %s", name, self.repo, found, expected)
                self._remove(path)
                raise ChecksumMismatch(name)
        part = self._record.with_suffix(".part")
        part.write_text(json.dumps(record), encoding="utf-8")
        os.replace(part, self._record)
        return self.folder

    def _entry(self, name: str) -> dict[str, object]:
        """What the record holds for a file that passed its check."""
        stat = (self.folder / name).stat()
        return {"sha256": self.sha256[name], "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}

    def _remove(self, path: Path) -> None:
        """Delete a bad file wherever the cache keeps it: the snapshot's entry, the blob a link points at, and (no
        links on most Windows PCs) a copy among the blobs, known by its size. A copy left there would come back."""
        size = path.stat().st_size
        doomed = {path, Path(os.path.realpath(path))}
        blobs = self._repo_dir / "blobs"
        if blobs.is_dir():
            doomed.update(blob for blob in blobs.iterdir() if blob.is_file() and blob.stat().st_size == size)
        for file in doomed:
            try:
                file.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Could not delete %s: %s", file, exc)
