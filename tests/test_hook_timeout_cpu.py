"""The dictation hooks get 6 s without an NVIDIA GPU and 3 s with one; every other caller keeps 3 s."""

from __future__ import annotations

import asyncio
import sys
import threading

import pytest
from app_parts import patch_app

from nexusvox.extensions import (
    HOOK_TIMEOUT_CPU_S,
    HOOK_TIMEOUT_S,
    ActiveApp,
    ExtensionRegistry,
    dictation_hook_timeout_s,
)


def _gpu(monkeypatch, present: bool) -> None:
    monkeypatch.setattr("nexusvox.config.cuda_available", lambda: present)


def test_the_limits_are_three_and_six_seconds():
    assert (HOOK_TIMEOUT_S, HOOK_TIMEOUT_CPU_S) == (3.0, 6.0)


def test_the_dictation_limit_is_six_seconds_without_a_gpu(monkeypatch):
    _gpu(monkeypatch, False)
    assert dictation_hook_timeout_s() == 6.0


def test_the_dictation_limit_is_three_seconds_with_a_gpu(monkeypatch):
    _gpu(monkeypatch, True)
    assert dictation_hook_timeout_s() == 3.0


def test_other_callers_keep_three_seconds_and_never_probe_the_gpu(monkeypatch):
    def probe():
        raise AssertionError("a caller outside the dictation path must not probe the hardware")

    monkeypatch.setattr("nexusvox.config.cuda_available", probe)
    registry = ExtensionRegistry()
    assert registry.dictation("text", ActiveApp()) == "text"  # no budget given: HOOK_TIMEOUT_S, no probe
    assert HOOK_TIMEOUT_S == 3.0


if sys.platform != "win32":  # the app module needs the Windows runtime
    pytest.skip("nexusvox.app.core needs the Windows runtime", allow_module_level=True)

from test_app_os_control import _dictation_app, _run_cycle  # noqa: E402

from nexusvox.extensions import API_VERSION, Extension  # noqa: E402


class _Hooked(Extension):
    name = "hooked"
    api_version = API_VERSION

    def on_dictation(self, text, app):
        return None


class _Quiet(Extension):
    name = "quiet"
    api_version = API_VERSION


def _registry(*extensions) -> ExtensionRegistry:
    registry = ExtensionRegistry()
    for extension in extensions:
        assert registry.add(extension)
    return registry


@pytest.mark.parametrize(("gpu", "expected"), [(False, 6.0), (True, 3.0)], ids=["cpu", "gpu"])
def test_a_dictation_starts_with_the_limit_that_applies(monkeypatch, gpu, expected):
    _gpu(monkeypatch, gpu)
    app, _ = _dictation_app(monkeypatch, lambda text, delay, enter: None)
    patch_app(monkeypatch, "loaded_extensions", lambda: _registry(_Hooked()))
    _run_cycle(app)
    assert app._hook_budget_s == expected


def test_the_hardware_check_does_not_run_on_the_event_loop(monkeypatch):
    loop_thread = []
    checked = []

    def check():
        checked.append(threading.get_ident())
        return 6.0

    app, _ = _dictation_app(monkeypatch, lambda text, delay, enter: None)
    patch_app(monkeypatch, "loaded_extensions", lambda: _registry(_Hooked()))
    patch_app(monkeypatch, "dictation_hook_timeout_s", check)

    async def cycle():
        loop_thread.append(threading.get_ident())
        app._record_stop_event = asyncio.Event()
        await app._transcription_cycle()

    asyncio.run(cycle())
    assert len(checked) == 1 and checked[0] != loop_thread[0]


@pytest.mark.parametrize("registry", [None, _registry(), _registry(_Quiet())], ids=["loading", "none", "no-hooks"])
def test_without_a_dictation_hook_the_hardware_is_not_probed(monkeypatch, registry):
    def probe():
        raise AssertionError("no dictation hook spends the budget: no probe")

    monkeypatch.setattr("nexusvox.config.cuda_available", probe)
    app, _ = _dictation_app(monkeypatch, lambda text, delay, enter: None)
    patch_app(monkeypatch, "loaded_extensions", lambda: registry)
    _run_cycle(app)
    assert app._hook_budget_s == HOOK_TIMEOUT_S


@pytest.mark.parametrize("hook", ["on_command", "protect", "on_dictation"])
def test_each_hook_of_the_dictation_path_counts(hook):
    extension = type("Hook", (Extension,), {"name": "h", "api_version": API_VERSION, hook: lambda self, *a: None})()
    assert _registry(extension).has_dictation_hooks() is True
    assert _registry(_Quiet()).has_dictation_hooks() is False
