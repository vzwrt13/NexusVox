"""Tests for the remember/restore logic of the mic guard, with a faked session list."""

from __future__ import annotations

import json
import threading

import pytest

from nexusvox.audio import mic_guard
from nexusvox.audio.mic_guard import STATE_FILENAME, MicGuard, SessionList

INACTIVE, ACTIVE, EXPIRED = 0, 1, 2


class FakeSession:
    def __init__(
        self, pid: int, muted: bool = False, *, app: str = "app", state: int = ACTIVE, device: str = "headset"
    ):
        self.pid = pid
        self.app = app
        self.device = self.device_id = device
        self.state = state
        self.session_id = f"{device}|{app}|sid"
        self.instance_id = f"{device}|{app}|sid|{pid}"
        self.muted = muted
        self.set_calls: list[bool] = []

    def get_mute(self) -> bool:
        return self.muted

    def set_mute(self, muted: bool) -> None:
        self.set_calls.append(muted)
        self.muted = muted


def _guard(sessions, **kw) -> MicGuard:
    kw.setdefault("own_pids", {999})
    kw.setdefault("watchdog_s", 0)
    kw.setdefault("retry_s", 0)
    return MicGuard(lambda: list(sessions), **kw)


def test_hold_mutes_foreign_unmuted_sessions_only():
    discord = FakeSession(1, app="discord")
    already_muted = FakeSession(2, muted=True, app="teams")
    own = FakeSession(999, app="nexusvox")
    system = FakeSession(0, app="system")
    g = _guard([discord, already_muted, own, system])

    muted = g.hold()

    assert [e.pid for e in muted] == [1]
    assert discord.muted is True
    assert already_muted.set_calls == []
    assert own.set_calls == []
    assert system.set_calls == []
    assert g.active


def test_release_restores_only_what_hold_muted():
    discord = FakeSession(1, app="discord")
    purposely_muted = FakeSession(2, muted=True, app="teams")
    g = _guard([discord, purposely_muted])

    g.hold()
    assert g.release() == 1

    assert discord.muted is False
    assert purposely_muted.muted is True  # never touched
    assert not g.active


def test_release_is_idempotent_and_hold_does_not_stack():
    s = FakeSession(1)
    g = _guard([s])

    g.hold()
    g.hold()  # second hold while active is a no-op
    assert s.set_calls == [True]
    assert g.release() == 1
    assert g.release() == 0
    assert s.set_calls == [True, False]


def test_release_matches_by_instance_id_not_object_identity():
    # Sessions are re-enumerated on release; a fresh wrapper for the same session must match.
    first = FakeSession(1)
    second = FakeSession(1)
    current = [first]
    g = _guard(current)

    g.hold()
    current[0] = second
    assert g.release() == 1
    assert second.muted is False


def test_release_survives_vanished_session():
    s = FakeSession(1)
    current = [s]
    g = _guard(current)

    g.hold()
    current.clear()
    assert g.release() == 0
    assert not g.active


def test_enumeration_failure_mutes_nothing():
    def boom():
        raise RuntimeError("no default capture device")

    g = MicGuard(boom, own_pids=set(), watchdog_s=0)
    assert g.hold() == []
    assert not g.active


def test_release_keeps_state_when_enumeration_fails(tmp_path):
    s = FakeSession(1, app="discord")
    path = tmp_path / STATE_FILENAME
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("default capture device changed")
        return [s]

    g = MicGuard(flaky, own_pids=set(), watchdog_s=0, retry_s=0, state_path=path)
    g.hold()

    # The failed release touches nothing and forgets nothing, so the next one can retry.
    assert g.release() == 0
    assert g.active
    assert s.muted is True
    assert path.exists()

    assert g.release() == 1
    assert not g.active
    assert s.muted is False
    assert not path.exists()


def test_set_mute_failure_is_not_remembered():
    good = FakeSession(1)
    bad = FakeSession(2)

    def fail(_muted):
        raise OSError("session gone")

    bad.set_mute = fail
    g = _guard([good, bad])

    assert [e.pid for e in g.hold()] == [1]
    assert g.release() == 1


def test_state_file_written_during_hold_and_removed_on_release(tmp_path):
    s = FakeSession(1, app="discord")
    path = tmp_path / STATE_FILENAME
    g = _guard([s], state_path=path)

    g.hold()
    data = json.loads(path.read_text())
    assert data["entries"][0]["instance_id"] == s.instance_id

    g.release()
    assert not path.exists()


def test_restore_leftovers_unmutes_by_instance_or_stable_id(tmp_path):
    path = tmp_path / STATE_FILENAME
    path.write_text(
        json.dumps(
            {
                "ts": 0,
                "entries": [
                    {"pid": 1, "instance_id": "headset|discord|sid|1", "session_id": "headset|discord|sid"},
                ],
            }
        )
    )
    restarted_discord = FakeSession(42, muted=True, app="discord")  # new PID, same stable id
    unrelated = FakeSession(7, muted=True, app="obs")
    g = _guard([restarted_discord, unrelated], state_path=path)

    assert g.restore_leftovers() == 1
    assert restarted_discord.muted is False
    assert unrelated.muted is True
    assert not path.exists()


def test_restore_leftovers_without_state_file_is_noop(tmp_path):
    s = FakeSession(1, muted=True)
    g = _guard([s], state_path=tmp_path / STATE_FILENAME)
    assert g.restore_leftovers() == 0
    assert s.muted is True


def test_watchdog_releases_when_keys_are_up():
    s = FakeSession(1)
    g = _guard([s], watchdog_s=0.05, still_held=lambda: False)

    g.hold()
    for _ in range(100):
        if not g.active:
            break
        threading.Event().wait(0.02)
    assert not g.active
    assert s.muted is False


def test_watchdog_rearms_while_keys_are_held():
    s = FakeSession(1)
    g = _guard([s], watchdog_s=0.02, still_held=lambda: True)

    g.hold()
    threading.Event().wait(0.1)  # several watchdog periods
    assert s.muted is True
    assert g.active
    g.release()
    assert s.muted is False


def test_async_hold_then_release_keeps_order_on_quick_tap():
    s = FakeSession(1)
    g = _guard([s])

    g.hold_async()
    g.release_async()
    g._worker.shutdown(wait=True)

    assert s.set_calls == [True, False]
    assert not g.active


def test_release_restores_a_session_the_app_recreated_during_the_hold():
    # Discord rejoining a call creates a new session (new instance id); Windows carries the mute over to it
    # under the stable session identifier, so the release must find it by that identifier.
    discord = FakeSession(1, app="discord")
    current = [discord]
    g = _guard(current)

    g.hold()
    rejoined = FakeSession(1, muted=True, app="discord")
    rejoined.instance_id = "discord|sid|rejoined"
    current[0] = rejoined

    assert g.release() == 1
    assert rejoined.muted is False
    assert not g.active


def test_restoring_by_session_id_leaves_a_sibling_the_user_muted_alone():
    discord = FakeSession(1, app="discord")
    user_muted = FakeSession(5, muted=True, app="discord")  # same app, same stable id, muted on purpose
    g = _guard([discord, user_muted])

    g.hold()
    assert g.release() == 1
    assert discord.muted is False
    assert user_muted.muted is True
    assert user_muted.set_calls == []


def test_hold_mutes_nothing_when_the_state_file_cannot_be_written(tmp_path, caplog):
    s = FakeSession(1, app="discord")
    g = _guard([s], state_path=tmp_path / "missing-dir" / STATE_FILENAME)

    assert g.hold() == []
    assert s.set_calls == []
    assert s.muted is False
    assert not g.active


def test_a_session_the_user_starts_and_mutes_during_the_hold_stays_muted():
    discord = FakeSession(1, app="discord")
    current = [discord]
    g = _guard(current)

    g.hold()
    second = FakeSession(5, muted=True, app="discord")  # started during the hold, muted on purpose
    current.append(second)

    assert g.release() == 1
    assert discord.muted is False
    assert second.muted is True  # the muted session is still there: nothing to stand in for
    assert second.set_calls == []


def test_one_stand_in_per_vanished_session_and_the_rest_is_reported_missing(caplog):
    a1 = FakeSession(1, app="discord")
    a2 = FakeSession(2, app="discord")
    current = [a1, a2]
    g = _guard(current)

    g.hold()
    current.remove(a1)
    current.remove(a2)
    stand_in = FakeSession(3, muted=True, app="discord")
    current.append(stand_in)

    with caplog.at_level("WARNING", logger="nexusvox.mic_guard"):
        assert g.release() == 1
    assert stand_in.muted is False
    assert any("1 muted session(s) vanished" in r.getMessage() for r in caplog.records)


def test_nexusvox_own_session_is_never_a_stand_in():
    other = FakeSession(1, app="python")  # another app on the same interpreter shares the stable id
    current = [other]
    g = _guard(current, own_pids={999})

    g.hold()
    current.clear()
    own = FakeSession(999, muted=True, app="python")  # NexusVox's own session, muted by the user
    current.append(own)

    assert g.release() == 0
    assert own.muted is True
    assert own.set_calls == []


def _killed_during_hold(path, sessions):
    """A hold whose process dies: the state file stays, nothing is released."""
    _guard(sessions, state_path=path).hold()


def test_restore_after_a_crash_leaves_a_sibling_the_user_muted_alone(tmp_path):
    path = tmp_path / STATE_FILENAME
    muted_by_guard = FakeSession(1, app="discord")
    user_muted = FakeSession(5, muted=True, app="discord")  # same stable id, muted by the user before the hold
    _killed_during_hold(path, [muted_by_guard, user_muted])

    assert _guard([muted_by_guard, user_muted], state_path=path).restore_leftovers() == 1
    assert muted_by_guard.muted is False
    assert user_muted.muted is True
    assert user_muted.set_calls == []


def test_restore_after_a_crash_unmutes_a_restarted_session_but_not_the_user_muted_sibling(tmp_path):
    path = tmp_path / STATE_FILENAME
    muted_by_guard = FakeSession(1, app="discord")
    user_muted = FakeSession(5, muted=True, app="discord")
    _killed_during_hold(path, [muted_by_guard, user_muted])

    restarted = FakeSession(42, muted=True, app="discord")  # the muted one restarted and inherited the mute
    assert _guard([restarted, user_muted], state_path=path).restore_leftovers() == 1
    assert restarted.muted is False
    assert user_muted.muted is True


def test_restored_count_is_not_inflated_by_extra_same_app_sessions():
    a1 = FakeSession(1, app="discord")
    a2 = FakeSession(2, app="discord")
    current = [a1, a2]
    g = _guard(current)

    g.hold()
    current.remove(a2)
    new_one, new_two = FakeSession(3, muted=True, app="discord"), FakeSession(4, muted=True, app="discord")
    current += [new_one, new_two]

    assert g.release() == 2  # a1 and one stand-in for a2
    assert a1.muted is False
    assert [new_one.muted, new_two.muted].count(False) == 1


def test_a_failing_enumeration_logs_one_warning_and_no_traceback(caplog):
    import logging

    def no_microphone():
        raise OSError("COMError: no capture device")

    guard = MicGuard(no_microphone, own_pids=set(), watchdog_s=0)
    with caplog.at_level(logging.DEBUG):
        assert guard.hold() == []
    above_debug = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(above_debug) == 1 and not above_debug[0].exc_info


def test_hold_line_names_every_session_with_its_device_and_outcome(caplog):
    sessions = [
        FakeSession(1, app="chrome.exe", device="webcam"),
        FakeSession(2, muted=True, app="teams.exe"),
        FakeSession(3, muted=True, app="steam.exe", state=INACTIVE),
        FakeSession(4, app="old.exe", state=EXPIRED),
        FakeSession(999, app="nexusvox.exe"),
        FakeSession(0, app="system"),
    ]
    g = _guard(sessions)

    with caplog.at_level("INFO", logger="nexusvox.mic_guard"):
        g.hold()

    (line,) = [r.getMessage() for r in caplog.records]
    assert line == (
        "Mic guard: muted 1 capture session(s), 1 already muted"
        "; teams.exe (pid 2) on headset: already muted"
        "; steam.exe (pid 3) on headset: skipped (inactive)"
        "; old.exe (pid 4) on headset: skipped (expired)"
        "; nexusvox.exe (pid 999) on headset: skipped (own)"
        "; chrome.exe (pid 1) on webcam: muted"
    )


def test_an_expired_session_is_neither_muted_nor_counted_and_blocks_nothing():
    expired = FakeSession(1, muted=True, app="chrome", state=EXPIRED)
    live = FakeSession(2, app="chrome")
    g = _guard([expired, live])

    assert [e.pid for e in g.hold()] == [2]
    assert g.release() == 1
    assert live.muted is False
    assert expired.set_calls == []


def test_an_inactive_unmuted_session_is_muted_too_after_the_active_ones():
    order: list[int] = []
    idle = FakeSession(1, app="teams", state=INACTIVE)
    recording = FakeSession(2, app="chrome")
    for s in (idle, recording):
        s.set_mute = lambda muted, s=s: order.append(s.pid)
    g = _guard([idle, recording])

    g.hold()

    assert order == [2, 1]


def test_a_session_that_expires_during_the_hold_is_still_restored(caplog):
    s = FakeSession(1, app="chrome")
    g = _guard([s])

    g.hold()
    s.state = EXPIRED
    with caplog.at_level("WARNING", logger="nexusvox.mic_guard"):
        assert g.release() == 1
    assert s.muted is False
    assert not caplog.records


def test_an_expired_session_and_the_stand_in_for_it_are_both_restored():
    old = FakeSession(1, app="discord")
    current = [old]
    g = _guard(current)

    g.hold()
    old.state = EXPIRED
    rejoined = FakeSession(1, muted=True, app="discord")
    rejoined.instance_id += "|rejoined"
    current.append(rejoined)

    assert g.release() == 2
    assert (old.muted, rejoined.muted) == (False, False)
    assert not g.active


def test_a_device_that_cannot_be_read_at_release_is_retried(tmp_path):
    headset = FakeSession(1, app="teams")
    webcam = FakeSession(2, app="chrome", device="webcam")
    listing = [SessionList([headset, webcam])]
    path = tmp_path / STATE_FILENAME
    g = MicGuard(lambda: listing[0], own_pids=set(), watchdog_s=0, retry_s=0, state_path=path)

    g.hold()
    listing[0] = SessionList([headset], unreadable={"webcam"})

    assert g.release() == 1
    assert headset.muted is False
    assert webcam.muted is True
    assert [e.pid for e in g.muted_entries] == [2]
    assert [e["pid"] for e in json.loads(path.read_text())["entries"]] == [2]

    listing[0] = SessionList([headset, webcam])
    assert g.release() == 1
    assert webcam.muted is False
    assert not g.active
    assert not path.exists()


def test_restore_after_a_crash_keeps_the_record_of_an_unreadable_device(tmp_path):
    path = tmp_path / STATE_FILENAME
    webcam = FakeSession(2, app="chrome", device="webcam")
    _killed_during_hold(path, [webcam])

    g = _guard(SessionList(), state_path=path)
    g._enumerate = lambda: SessionList(unreadable={"webcam"})
    assert g.restore_leftovers() == 0
    assert path.exists()

    assert _guard([webcam], state_path=path).restore_leftovers() == 1
    assert webcam.muted is False
    assert not path.exists()


# -- WASAPI enumeration, with fake COM objects ------------------------------------------------


class _FakeDevice:
    def __init__(self, device_id: str | None, controls: list | None):
        self.device_id = device_id  # None: GetId fails
        self.controls = controls  # None: the device cannot be activated

    def GetId(self):
        if self.device_id is None:
            raise OSError("device is going away")
        return self.device_id

    def Activate(self, *_args):
        if self.controls is None:
            raise OSError("device is going away")
        sessions = type(
            "Sessions",
            (),
            {"GetCount": lambda _: len(self.controls), "GetSession": lambda _, i: self.controls[i]},
        )()
        manager = type("Manager", (), {"GetSessionEnumerator": lambda _: sessions})()
        return type("Unknown", (), {"QueryInterface": lambda _, __: manager})()


@pytest.fixture
def capture_devices(monkeypatch):
    """The devices `enumerate_capture_sessions` sees. Nothing of the PC's audio is touched."""
    pytest.importorskip("pycaw")
    from pycaw.pycaw import AudioUtilities

    devices: list[_FakeDevice] = []

    class Collection:
        def GetCount(self):
            return len(devices)

        def Item(self, i):
            return devices[i]

    class Enumerator:
        def EnumAudioEndpoints(self, *_args):
            return Collection()

        def GetDefaultAudioEndpoint(self, *_args):
            return devices[0]  # the console default; the guard must not stop there

    monkeypatch.setattr(mic_guard, "ensure_com", lambda: None)

    def session(control, label, device_id):
        if control == "broken":
            raise OSError("session is going away")
        s = FakeSession(control, device=device_id)
        s.device = label
        return s

    monkeypatch.setattr(mic_guard, "_device_name", lambda device: "Jane's AirPods")
    monkeypatch.setattr(mic_guard, "WasapiCaptureSession", session)
    monkeypatch.setattr(AudioUtilities, "GetDeviceEnumerator", staticmethod(Enumerator))
    return devices


def test_a_session_on_the_communications_device_is_muted_and_restored(capture_devices):
    # The fake controls are PIDs: 1 records from the default device, 2 from the communications one.
    capture_devices += [_FakeDevice("headset", [1]), _FakeDevice("communications", [2])]
    listed = {}

    def enumerate_once():
        sessions = mic_guard.enumerate_capture_sessions()
        for s in sessions:
            listed.setdefault(s.pid, s)
        return SessionList([listed[s.pid] for s in sessions])

    g = MicGuard(enumerate_once, own_pids=set(), watchdog_s=0, retry_s=0)

    assert sorted(e.pid for e in g.hold()) == [1, 2]
    assert listed[2].device_id == "communications" and listed[2].muted
    assert g.release() == 2
    assert not listed[1].muted and not listed[2].muted


def test_a_device_that_cannot_be_read_does_not_hide_the_others(capture_devices):
    capture_devices += [_FakeDevice("gone", None), _FakeDevice("webcam", [3])]

    sessions = mic_guard.enumerate_capture_sessions()

    assert [s.pid for s in sessions] == [3]
    assert sessions.unreadable == {"gone"}


def test_no_capture_device_at_all_is_an_error(capture_devices):
    with pytest.raises(RuntimeError):
        mic_guard.enumerate_capture_sessions()


def test_the_log_names_a_device_by_a_short_id_and_its_friendly_name_only_at_debug(capture_devices, caplog):
    capture_devices.append(_FakeDevice("{0.0.1.00000000}.{1a2b3c4d-0000-1111-2222-333344445555}", [1]))

    with caplog.at_level("DEBUG", logger="nexusvox.mic_guard"):
        _guard(mic_guard.enumerate_capture_sessions()).hold()

    above_debug = " ".join(r.getMessage() for r in caplog.records if r.levelname != "DEBUG")
    assert "on mic 1a2b3c4d: muted" in above_debug
    assert "Jane" not in above_debug
    assert any(r.getMessage() == "Mic guard: mic 1a2b3c4d is Jane's AirPods" for r in caplog.records)


def test_a_device_that_refuses_its_id_is_reported_as_unidentified(capture_devices):
    capture_devices += [_FakeDevice(None, [1]), _FakeDevice("webcam", [3])]

    sessions = mic_guard.enumerate_capture_sessions()

    assert [s.pid for s in sessions] == [3]
    assert sessions.unidentified
    assert sessions.unreadable == set()


def test_a_session_that_cannot_be_read_marks_its_device_unreadable(capture_devices):
    capture_devices.append(_FakeDevice("webcam", ["broken", 3]))

    sessions = mic_guard.enumerate_capture_sessions()

    assert [s.pid for s in sessions] == [3]
    assert sessions.unreadable == {"webcam"}


# -- a release that could not finish ----------------------------------------------------------


def _with_unreadable_webcam(**kw):
    """A guard whose release could not read the webcam, and the list it enumerates (a one-element box)."""
    headset = FakeSession(1, app="teams")
    webcam = FakeSession(2, app="chrome", device="webcam")
    listing = [SessionList([headset, webcam])]
    g = _guard([], **kw)
    g._enumerate = lambda: listing[0]
    g.hold()
    listing[0] = SessionList([headset], unreadable={"webcam"})
    g.release()
    assert (headset.muted, webcam.muted) == (False, True)
    return g, listing, headset, webcam


def _wait_until(condition) -> None:
    for _ in range(200):
        if condition():
            return
        threading.Event().wait(0.01)
    raise AssertionError("timed out")


def test_the_next_hold_still_mutes_while_a_device_is_unreadable(tmp_path):
    path = tmp_path / STATE_FILENAME
    g, listing, headset, webcam = _with_unreadable_webcam(state_path=path)

    g.hold()

    assert headset.muted is True
    assert sorted(e.pid for e in g.muted_entries) == [1, 2]
    assert sorted(e["pid"] for e in json.loads(path.read_text())["entries"]) == [1, 2]

    listing[0] = SessionList([headset, webcam])
    assert g.release() == 2
    assert (headset.muted, webcam.muted) == (False, False)
    assert not path.exists()


def test_the_next_hold_takes_a_readable_again_session_over_and_restores_it():
    g, listing, headset, webcam = _with_unreadable_webcam()
    listing[0] = SessionList([headset, webcam])

    g.hold()
    assert (headset.muted, webcam.muted) == (True, True)

    assert g.release() == 2
    assert webcam.set_calls == [True, False, True, False]
    assert not g.active


def test_an_unfinished_restore_is_retried_without_another_key_press(tmp_path):
    path = tmp_path / STATE_FILENAME
    g, listing, headset, webcam = _with_unreadable_webcam(retry_s=0.01, state_path=path)

    listing[0] = SessionList([headset, webcam])

    _wait_until(lambda: not path.exists())  # the last thing a restore does
    assert webcam.muted is False
    assert not g.active


def test_a_failed_enumeration_at_release_is_retried():
    s = FakeSession(1)
    fail = [False]

    def enumerate_sessions():
        if fail[0]:
            raise OSError("no capture device")
        return [s]

    g = _guard([], retry_s=0.01)
    g._enumerate = enumerate_sessions
    g.hold()
    fail[0] = True
    assert g.release() == 0
    fail[0] = False

    _wait_until(lambda: not g.active)
    assert s.muted is False


def test_a_retry_never_unmutes_during_a_hold():
    g, listing, headset, webcam = _with_unreadable_webcam()
    listing[0] = SessionList([headset, webcam])
    g.hold()

    g._on_retry()  # a timer that had already fired when the hold took over

    assert (headset.muted, webcam.muted) == (True, True)


def test_entries_stay_on_record_when_a_device_without_an_id_could_not_be_read():
    s = FakeSession(1, app="chrome", device="webcam")
    listing = [SessionList([s])]
    g = _guard([])
    g._enumerate = lambda: listing[0]
    g.hold()

    listing[0] = SessionList(unidentified=True)
    assert g.release() == 0
    assert g.active

    listing[0] = SessionList([s])
    assert g.release() == 1
    assert s.muted is False


def test_an_entry_of_an_older_state_file_is_kept_only_while_something_is_unreadable(tmp_path):
    path = tmp_path / STATE_FILENAME
    old = {"ts": 0, "entries": [{"pid": 1, "instance_id": "gone|1", "session_id": "gone"}]}
    path.write_text(json.dumps(old))
    g = _guard([], state_path=path)
    g._enumerate = lambda: SessionList(unreadable={"webcam"})

    g.restore_leftovers()
    assert path.exists()

    g._enumerate = SessionList
    g.release()
    assert not g.active
    assert not path.exists()


def test_a_hold_whose_enumeration_fails_still_keeps_retries_away():
    g, listing, headset, webcam = _with_unreadable_webcam()

    def boom():
        raise OSError("audio service restarting")

    g._enumerate = boom
    g.hold()
    g._enumerate = lambda: SessionList([headset, webcam])

    g._on_retry()

    assert webcam.muted is True
    assert g.release() == 1
    assert webcam.muted is False


def test_a_late_restore_of_leftovers_does_not_touch_a_hold_in_progress(tmp_path):
    path = tmp_path / STATE_FILENAME
    s = FakeSession(1)
    g = _guard([s], state_path=path)

    g.hold()

    assert g.restore_leftovers() == 0
    assert s.muted is True
    assert path.exists()
    assert g.release() == 1
