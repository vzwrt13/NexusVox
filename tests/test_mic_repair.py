"""The one-time unmute after an earlier version's mic guard. Fakes only: no real microphone is touched."""

from __future__ import annotations

import json

import pytest

from nexusvox.audio import mic_repair

MIC_A = "{0.0.1.00000000}.{aaaaaaaa-0000-0000-0000-000000000000}"
MIC_B = "{0.0.1.00000000}.{bbbbbbbb-0000-0000-0000-000000000000}"


def _state(tmp_path, *session_ids):
    """The file as 1.0.5 wrote it: it has no device id of its own."""
    path = tmp_path / mic_repair.STATE_FILENAME
    entries = [{"pid": 4, "instance_id": f"{s}|1", "session_id": s} for s in session_ids]
    path.write_text(json.dumps({"ts": 1.0, "entries": entries, "seen": []}), encoding="utf-8")
    return path


def test_without_a_state_file_no_microphone_is_touched(tmp_path):
    calls = []
    mic_repair.repair_leftover_mute(tmp_path, calls.append)
    assert calls == []


def test_the_microphone_in_the_state_file_is_unmuted_once_and_the_file_deleted(tmp_path, caplog):
    path = _state(tmp_path, f"{MIC_A}|\\Device\\chrome.exe", f"{MIC_A}|\\Device\\teams.exe")
    calls = []
    with caplog.at_level("INFO"):
        mic_repair.repair_leftover_mute(tmp_path, lambda device_id: calls.append(device_id) or True)
    assert calls == [MIC_A]
    assert not path.exists()
    assert "unmuted now" in caplog.text


def test_a_failed_unmute_keeps_the_file_for_the_next_start(tmp_path):
    path = _state(tmp_path, f"{MIC_A}|app", f"{MIC_B}|app")
    calls = []

    def unmute(device_id):
        calls.append(device_id)
        if device_id == MIC_A:
            raise OSError("unplugged")
        return True

    mic_repair.repair_leftover_mute(tmp_path, unmute)
    assert sorted(calls) == [MIC_A, MIC_B]  # one microphone failing does not stop the other
    assert path.exists()

    mic_repair.repair_leftover_mute(tmp_path, lambda device_id: True)
    assert not path.exists()


def test_a_session_id_without_a_device_id_means_the_default_microphone(tmp_path):
    _state(tmp_path, "")
    calls = []
    mic_repair.repair_leftover_mute(tmp_path, lambda device_id: calls.append(device_id) or False)
    assert calls == [""]


@pytest.mark.parametrize("content", [b"not json", b"[]", b'{"entries": [1]}', b"\xff\xfe"])
def test_an_unreadable_file_is_deleted_with_a_hint(tmp_path, caplog, content):
    path = tmp_path / mic_repair.STATE_FILENAME
    path.write_bytes(content)
    calls = []
    mic_repair.repair_leftover_mute(tmp_path, calls.append)
    assert calls == []
    assert not path.exists()
    assert "Windows Sound settings" in caplog.text


class _Volume:
    def __init__(self, muted):
        self.muted = muted
        self.sets = []

    def GetMute(self):
        return self.muted

    def SetMute(self, muted, context):
        self.sets.append(muted)


class _Device:
    def __init__(self, volume):
        self.volume = volume

    def Activate(self, *args):
        return self

    def QueryInterface(self, interface):
        return self.volume


@pytest.mark.parametrize(("muted", "sets"), [(1, [0]), (0, [])])
def test_only_a_muted_microphone_is_written_to(monkeypatch, muted, sets):
    pycaw = pytest.importorskip("pycaw.pycaw")
    volume = _Volume(muted)
    asked = []

    class _Enumerator:
        def GetDevice(self, device_id):
            asked.append(device_id)
            return _Device(volume)

        def GetDefaultAudioEndpoint(self, flow, role):
            asked.append("default")
            return _Device(volume)

    monkeypatch.setattr(pycaw.AudioUtilities, "GetDeviceEnumerator", staticmethod(_Enumerator))
    monkeypatch.setattr(mic_repair, "ensure_com", lambda: None)
    assert mic_repair._unmute_microphone(MIC_A) is bool(muted)
    assert mic_repair._unmute_microphone("") is bool(muted)
    assert asked == [MIC_A, "default"]
    assert volume.sets == sets * 2
