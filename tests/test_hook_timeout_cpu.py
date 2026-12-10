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


@pytest.mark.parametrize(("gpu", "expected"), [(False, 6.0), (True, 3.0)], ids=["cpu", "gpu"])
def test_a_dictation_starts_with_the_limit_that_applies(monkeypatch, gpu, expected):
    _gpu(monkeypatch, gpu)
    app, _ = _dictation_app(monkeypatch, lambda text, delay, enter: None)
    _run_cycle(app)
    assert app._hook_budget_s == expected


def test_the_hardware_check_does_not_run_on_the_event_loop(monkeypatch):
    loop_thread = []
    checked = []

    def check():
        checked.append(threading.get_ident())
        return 6.0

    app, _ = _dictation_app(monkeypatch, lambda text, delay, enter: None)
    patch_app(monkeypatch, "dictation_hook_timeout_s", check)

    async def cycle():
        loop_thread.append(threading.get_ident())
        app._record_stop_event = asyncio.Event()
        await app._transcription_cycle()

    asyncio.run(cycle())
    assert len(checked) == 1 and checked[0] != loop_thread[0]
