"""Keeps a test run away from the developer's models and user data.

`conftest.py` calls `start` before it imports anything that could read a folder (huggingface_hub reads its own when it
is imported). Two layers: every folder variable points to a temporary folder, and an audit hook refuses every change
below the real folders, for a test that finds its way there anyway. The hook sees this process's Python code only: a
subprocess or a native library is held back by the variables alone.
"""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# The variables that name a Hugging Face folder or file, with their place below the temporary Hugging Face home.
_HF_PLACES = {
    "HF_HOME": "",
    "HF_HUB_CACHE": "hub",
    "HUGGINGFACE_HUB_CACHE": "hub",
    "HF_ASSETS_CACHE": "assets",
    "HUGGINGFACE_ASSETS_CACHE": "assets",
    "HF_XET_CACHE": "xet",
    "HF_TOKEN_PATH": "token",
}

# The variables the app finds its per-user folders with, the home folder fallbacks included.
_APP_PLACES = {"LOCALAPPDATA": "localappdata", "APPDATA": "appdata", "USERPROFILE": "home", "HOME": "home"}

# The Hugging Face hub cache of this PC, as it was before the run: what `real_model_cache` hands out.
REAL_HUB = Path()

_protected: list[str] = []


class RealDataError(AssertionError):
    """A test tried to change the developer's own files. Not an OSError, so no `except OSError` swallows it."""


def redirect(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point every folder variable, and what huggingface_hub already read from them, below `base`."""
    places = {name: base / "huggingface" / place for name, place in _HF_PLACES.items()}
    for name, path in (places | {name: base / place for name, place in _APP_PLACES.items()}).items():
        monkeypatch.setenv(name, str(path))
    constants = sys.modules.get("huggingface_hub.constants")
    if constants is not None:
        places["HF_STORED_TOKENS_PATH"] = base / "huggingface" / "stored_tokens"
        for name, path in places.items():
            monkeypatch.setattr(constants, name, str(path), raising=False)


def _normal(path: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.realpath(path))


def protect(path: str | os.PathLike[str]) -> str:
    """Refuse changes to `path` and everything below it; returns the entry for `unprotect`."""
    entry = _normal(path)
    _protected.append(entry)
    return entry


def unprotect(entry: str) -> None:
    _protected.remove(entry)


def _check(path: object, *, follow: bool = True) -> None:
    """`follow=False` for removing and renaming: a link is changed itself, not what it points at."""
    if not isinstance(path, (str, bytes, os.PathLike)):
        return  # a file descriptor: it was checked when it was opened
    name = os.path.abspath(os.fsdecode(path))
    if follow:
        name = _normal(name)
    else:
        head, tail = os.path.split(name)
        name = os.path.join(_normal(head), os.path.normcase(tail))
    for root in _protected:
        if name == root or name.startswith(root + os.sep):
            raise RealDataError(f"a test tried to change the real {path!r}; tests work in temporary folders only")


_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC


def _at(path: object, dir_fd: int | None) -> object:
    """The full path of a name that is relative to a folder descriptor, which is how `rmtree` removes on Linux and
    macOS. None, so nothing is checked, where the folder cannot be told (no /proc); `rmtree`'s own event has checked
    its top folder by then."""
    if dir_fd is None or dir_fd < 0 or not isinstance(path, (str, bytes, os.PathLike)):
        return path
    name = os.fsdecode(path)
    if os.path.isabs(name):
        return name
    try:
        return os.path.join(os.readlink(f"/proc/self/fd/{dir_fd}"), name)
    except OSError:
        return None


def _audit(event: str, args: tuple) -> None:
    """The `open` event carries no folder descriptor: a relative name there is read against the working directory."""
    if event == "open":
        if isinstance(args[2], int) and args[2] & _WRITE_FLAGS:
            _check(args[0])
    elif event in ("os.remove", "os.rmdir"):
        _check(_at(args[0], args[1]), follow=False)
    elif event == "os.rename":  # os.replace too
        _check(_at(args[0], args[2]), follow=False)
        _check(_at(args[1], args[3]), follow=False)
    elif event == "os.mkdir":
        path = _at(args[0], args[2])
        if not (isinstance(path, (str, bytes, os.PathLike)) and os.path.isdir(path)):
            _check(path)  # `makedirs(exist_ok=True)` on a folder that is there changes nothing
    elif event == "os.chmod":
        _check(_at(args[0], args[2]))
    elif event == "os.utime":
        _check(_at(args[0], args[3]))
    elif event == "shutil.rmtree":
        _check(_at(args[0], args[1]))
    elif event in ("os.truncate", "sqlite3.connect"):
        _check(args[0])
    elif event == "os.link":  # a write through the new name would change the old one
        _check(_at(args[0], args[2]))
        _check(_at(args[1], args[3]))
    elif event == "os.symlink":
        _check(_at(args[1], args[2]), follow=False)
    elif event == "_winapi.CopyFile2":  # `shutil.copy2` on Windows from Python 3.12: no `open` event
        _check(args[1])
    elif event == "_winapi.CreateJunction":
        _check(args[1], follow=False)


def _real_folders() -> tuple[Path, list[Path]]:
    """The hub cache and every folder or file of this PC that holds models or user data."""
    home = Path.home()

    def folder(variable: str, fallback: Path) -> Path:
        value = os.environ.get(variable)
        return Path(os.path.expandvars(value)).expanduser() if value else fallback

    hf_home = folder("HF_HOME", folder("XDG_CACHE_HOME", home / ".cache") / "huggingface")
    hub = folder("HF_HUB_CACHE", folder("HUGGINGFACE_HUB_CACHE", hf_home / "hub"))
    app = [
        folder("LOCALAPPDATA", home / "AppData" / "Local") / "NexusVox",  # database, audio, logs, models
        folder("APPDATA", home / "AppData" / "Roaming") / "NexusVox",  # config
    ]
    # From source the app keeps them in the working directory, normally the checkout.
    checkout = [ROOT / name for name in ("config.toml", "nexusvox.db", "nexusvox.db-wal", "nexusvox.db-shm", "audio")]
    return hub, [hf_home, hub, *app, *checkout]


def start() -> None:
    """Once per test run, before the first import of nexusvox or huggingface_hub."""
    global REAL_HUB
    REAL_HUB, folders = _real_folders()
    temp = _normal(tempfile.gettempdir())
    for path in folders:
        root = _normal(path)
        if not (temp == root or temp.startswith(root.rstrip(os.sep) + os.sep)):  # else every test would be refused
            _protected.append(root)
    sys.addaudithook(_audit)

    base = Path(tempfile.mkdtemp(prefix="nexusvox-tests-"))  # for imports and collection; each test gets its own
    atexit.register(shutil.rmtree, base, ignore_errors=True)
    redirect(base, pytest.MonkeyPatch())
    try:
        import huggingface_hub.constants  # noqa: F401  # read now, so that `redirect` can replace it per test
    except ImportError:
        pass
