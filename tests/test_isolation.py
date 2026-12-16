"""The guard of `conftest.py` and `isolation.py`: no test changes the developer's models or user data.

Nothing here writes to a real folder, also when the guard is broken: "real" folders are fakes below `tmp_path`.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import isolation
import pytest

from nexusvox.config import load_config
from nexusvox.system import logsetup, paths


def test_every_folder_of_a_test_is_temporary(tmp_path, monkeypatch):
    from huggingface_hub import constants

    hugging_face = tmp_path / "huggingface"
    assert paths.hf_hub_cache() == hugging_face / "hub"
    for value in (constants.HF_HOME, constants.HF_HUB_CACHE, constants.HF_XET_CACHE, constants.HF_TOKEN_PATH):
        assert Path(value).is_relative_to(hugging_face)
    assert os.environ["HF_HOME"] == str(hugging_face) and os.environ["HF_HUB_CACHE"] == str(hugging_face / "hub")
    assert logsetup.log_dir().is_relative_to(tmp_path) and Path.home().is_relative_to(tmp_path)

    config = load_config()  # from source: config, database and audio are relative to the working directory
    assert Path.cwd() == tmp_path and Path(config.database.path).resolve().parent == tmp_path

    monkeypatch.setattr(sys, "frozen", True, raising=False)  # the installed app
    for folder in (paths.config_dir(), paths.data_dir(), paths.models_dir(), paths.updates_dir()):
        assert folder.is_relative_to(tmp_path)


def test_a_change_below_a_real_folder_is_refused_and_reading_works(tmp_path):
    real = tmp_path / "real"
    (real / "sub").mkdir(parents=True)
    precious = real / "sub" / "model.bin"
    precious.write_bytes(b"mine")
    outside = tmp_path / "outside"
    outside.write_bytes(b"other")
    copied = tmp_path / "copied"
    copied.mkdir()
    (copied / "model.bin").write_bytes(b"other")

    entry = isolation.protect(real)
    try:
        changes = [
            lambda: precious.write_bytes(b"gone"),
            lambda: precious.open("ab"),
            precious.unlink,
            lambda: shutil.rmtree(real, ignore_errors=True),
            lambda: (real / "sub").rename(tmp_path / "moved"),
            lambda: os.replace(outside, precious),
            lambda: precious.chmod(0o444),
            lambda: (real / "new").mkdir(),
            lambda: os.link(precious, tmp_path / "second-name"),
            # On Windows with Python 3.12 or newer `copy2` opens no file from Python; `copytree` and a `move`
            # across drives copy with it.
            lambda: shutil.copy2(outside, precious),
            lambda: shutil.copy2(outside, real / "copy"),
            lambda: shutil.copytree(copied, real / "sub", dirs_exist_ok=True),
            lambda: sqlite3.connect(real / "nexusvox.db"),
        ]
        for change in changes:
            with pytest.raises(isolation.RealDataError):
                change()
        os.makedirs(real / "sub", exist_ok=True)  # changes nothing
        assert precious.read_bytes() == b"mine"
    finally:
        isolation.unprotect(entry)
    assert sorted(p.name for p in real.rglob("*")) == ["model.bin", "sub"]


def test_a_temporary_folder_that_holds_names_of_user_files_can_be_removed(tmp_path, monkeypatch):
    """On Linux and macOS `rmtree` removes by bare name below a folder descriptor, not below the working directory."""
    checkout = tmp_path / "checkout"
    (checkout / "audio").mkdir(parents=True)
    junk = tmp_path / "junk"
    (junk / "t0" / "audio").mkdir(parents=True)
    (junk / "t0" / "config.toml").write_text("", encoding="utf-8")
    monkeypatch.chdir(checkout)

    entries = [isolation.protect(checkout / name) for name in ("config.toml", "audio")]
    try:
        shutil.rmtree(junk)
    finally:
        for entry in entries:
            isolation.unprotect(entry)
    assert not junk.exists()


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="a folder descriptor is resolved through /proc")
def test_a_name_below_a_folder_descriptor_of_a_real_folder_is_refused(tmp_path):
    real = tmp_path / "real"
    (real / "empty").mkdir(parents=True)
    (real / "model.bin").write_bytes(b"mine")

    entry = isolation.protect(real)
    folder = os.open(real, os.O_RDONLY)
    try:
        changes = [
            lambda: os.unlink("model.bin", dir_fd=folder),
            lambda: os.rmdir("empty", dir_fd=folder),
            lambda: os.rename("model.bin", "moved", src_dir_fd=folder, dst_dir_fd=folder),
            lambda: os.mkdir("new", dir_fd=folder),
        ]
        for change in changes:
            with pytest.raises(isolation.RealDataError):
                change()
    finally:
        os.close(folder)
        isolation.unprotect(entry)
    assert sorted(p.name for p in real.iterdir()) == ["empty", "model.bin"]


def _files(folder: Path) -> dict[str, bytes]:
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def test_with_a_real_cache_in_place_the_delete_route_leaves_it_alone(tmp_path):
    """A pytest of its own that takes `real` for the developer's folders, as it would on a PC with the model."""
    real = tmp_path / "real"
    hub = real / "huggingface" / "hub"
    snapshot = hub / "models--deepdml--faster-whisper-large-v3-turbo-ct2" / "snapshots" / "wrev"
    snapshot.mkdir(parents=True)
    (snapshot / "model.bin").write_bytes(b"real")
    before = _files(real)
    env = {
        **os.environ,
        "HF_HOME": str(real / "huggingface"),
        "HF_HUB_CACHE": str(hub),
        "LOCALAPPDATA": str(real / "local"),
        "APPDATA": str(real / "roaming"),
        "USERPROFILE": str(real / "home"),
        "HOME": str(real / "home"),
    }
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--basetemp={tmp_path / 'run'}"]

    run = subprocess.run(
        [*command, str(isolation.ROOT / "tests" / "isolation_probe.py")],
        cwd=isolation.ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert run.returncode == 0 and "2 passed" in run.stdout, run.stdout + run.stderr
    assert _files(real) == before
