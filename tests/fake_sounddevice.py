"""Stand-in for ``sounddevice``, which raises ``OSError`` at import where the PortAudio library is missing.

``conftest.py`` puts it into ``sys.modules`` on every platform, so no test plays a sound or opens a microphone.
It behaves like a PC without audio devices; a test that needs a device or a stream replaces the name it uses.
"""

from __future__ import annotations


class PortAudioError(Exception):
    pass


class CallbackFlags:
    pass


class WasapiSettings:
    def __init__(self, **kwargs: object) -> None:
        pass


class InputStream:
    def __init__(self, *args: object, **kwargs: object) -> None:
        raise PortAudioError("tests have no audio device: replace the stream")


class RawInputStream(InputStream):
    pass


def query_devices(device: object = None, kind: str | None = None) -> list:
    if device is None and kind is None:
        return []
    raise PortAudioError("tests have no audio device: replace query_devices")


def query_hostapis() -> tuple:
    return ()


def play(*args: object, **kwargs: object) -> None:
    pass


def wait() -> None:
    pass


def _initialize() -> None:
    pass


def _terminate() -> None:
    pass
