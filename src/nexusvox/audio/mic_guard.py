"""Mute every other app's microphone while push-to-talk is held.

While the hotkey is down, every WASAPI capture session on every active microphone that
does not belong to NexusVox (Teams, a browser call, ...) is muted per session, never at
the device level. All capture devices count, not only the default one: an app records
from whichever device it picked, and a second microphone in the room hears the same
voice. On key-up each session goes back to the mute state it had before, so a session
the user muted on purpose stays muted.

Nothing may stay muted after NexusVox lets go of the key, exits, or dies:

- `release()` is idempotent and is called on key-up, in the `finally` of the recording
  cycle, from `atexit`, and from a watchdog timer that fires if key-up is never seen;
- a muted session on a device that cannot be read at release stays on record, and the
  next release tries again;
- while a hold is active the affected sessions are written to a small state file, and
  `restore_leftovers()` unmutes them on the next start if the previous process was killed;
  when that file cannot be written, nothing is muted;
- an app that re-creates its capture session during the hold (Discord rejoining a call)
  gets a new instance identifier, and Windows carries the mute over to it under the stable
  session identifier. So for each muted session that vanished, `release()` (and
  `restore_leftovers()`) unmutes one stand-in: a muted session with the same stable
  identifier that did not exist at the hold and is not NexusVox's own. Sessions that
  existed at the hold and were left alone (muted by the user) are never touched; the
  instance identifiers seen at the hold are in the state file for the crash case.

The WASAPI access lives in `WasapiCaptureSessions`; `MicGuard` only sees objects that
satisfy `CaptureSession`, so the remember/restore logic is testable with fakes.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from ..system.com import ensure_com

logger = logging.getLogger("nexusvox.mic_guard")


def _log_enumeration_failure(outcome: str) -> None:
    """One warning line for a failed session enumeration (no microphone); call it in an `except`."""
    logger.warning("Mic guard: enumerating capture sessions failed, %s (%r)", outcome, sys.exc_info()[1])
    logger.debug("Mic guard: enumeration failure", exc_info=True)


STATE_FILENAME = "mic_guard_state.json"

# AudioSessionState values from audiosessiontypes.h
_SESSION_INACTIVE = 0
_SESSION_ACTIVE = 1
_SESSION_EXPIRED = 2


class CaptureSession(Protocol):
    """The subset of a WASAPI capture session the guard needs."""

    pid: int
    instance_id: str  # unique per live session (IAudioSessionControl2.GetSessionInstanceIdentifier)
    session_id: str  # stable per app across restarts (IAudioSessionControl2.GetSessionIdentifier)
    state: int  # AudioSessionState: inactive, active or expired
    app: str  # process name, for the log
    device: str  # name of the capture device, for the log
    device_id: str

    def get_mute(self) -> bool: ...

    def set_mute(self, muted: bool) -> None: ...


class SessionList(list):
    """The sessions of one enumeration, and the ids of the capture devices that could not be read."""

    def __init__(self, sessions: Iterable[CaptureSession] = (), unreadable: Iterable[str] = ()) -> None:
        super().__init__(sessions)
        self.unreadable: set[str] = set(unreadable)


@dataclass(frozen=True)
class MutedEntry:
    """One session the guard muted; only sessions that were unmuted before are recorded."""

    pid: int
    instance_id: str
    session_id: str
    device_id: str = ""  # empty in a state file an older version wrote


class MicGuard:
    """Remember-mute-restore over a list of capture sessions.

    `enumerate` returns the current sessions; it is called on every hold and release so
    no COM object is ever shared across threads (release may run on the asyncio thread,
    a timer thread, or at exit).

    `hold_async()` / `release_async()` queue the work on one worker thread and return at
    once. `ISimpleAudioVolume.SetMute` costs ~40 ms per session, and pynput calls the
    hotkey callbacks inside the low-level keyboard hook, which must return quickly. The
    single worker keeps the order hold -> release even for a very short tap.
    """

    def __init__(
        self,
        enumerate: Callable[[], list[CaptureSession]],
        *,
        own_pids: set[int] | None = None,
        state_path: Path | None = None,
        watchdog_s: float = 30.0,
        still_held: Callable[[], bool] | None = None,
    ) -> None:
        self._enumerate = enumerate
        self._still_held = still_held
        self._own_pids = set(own_pids) if own_pids is not None else {os.getpid()}
        self._state_path = state_path
        self._watchdog_s = watchdog_s
        self._lock = threading.Lock()
        self._muted: list[MutedEntry] = []
        # Instance ids of every session that existed at the hold: a stand-in for a vanished muted session is
        # never one of them, so a session the user muted before the hold is never unmuted.
        self._seen: set[str] = set()
        self._watchdog: threading.Timer | None = None
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mic-guard")

    @property
    def active(self) -> bool:
        return bool(self._muted)

    @property
    def muted_entries(self) -> list[MutedEntry]:
        return list(self._muted)

    # -- hold / release ---------------------------------------------------------------

    def hold_async(self) -> None:
        """Queue `hold()` on the worker thread; safe to call from the keyboard hook."""
        self._worker.submit(self._logged, self.hold)

    def release_async(self) -> None:
        """Queue `release()` on the worker thread, after any pending `hold()`."""
        self._worker.submit(self._logged, self.release)

    @staticmethod
    def _logged(fn: Callable[[], object]) -> None:
        try:
            fn()
        except Exception:
            logger.exception("Mic guard: %s failed", fn.__name__)

    def hold(self) -> list[MutedEntry]:
        """Mute every foreign session that is not already muted. Returns what was muted."""
        with self._lock:
            if self._muted:
                return list(self._muted)
            try:
                sessions = self._enumerate()
            except Exception:
                _log_enumeration_failure("nothing muted")
                return []

            targets: list[tuple[CaptureSession, MutedEntry]] = []
            outcomes: list[tuple[CaptureSession, str]] = []
            seen = {s.instance_id for s in sessions}
            for s in sessions:
                if s.pid == 0:
                    continue  # system sounds, not an app
                if s.pid in self._own_pids:
                    outcomes.append((s, "skipped (own)"))
                    continue
                if s.state == _SESSION_EXPIRED:
                    outcomes.append((s, "skipped (expired)"))
                    continue
                try:
                    if s.get_mute():
                        # Muted on purpose by the user; leave it alone.
                        outcomes.append((s, "already muted" if s.state == _SESSION_ACTIVE else "skipped (inactive)"))
                        continue
                except Exception:
                    logger.warning("Mic guard: cannot read mute state of pid %d, skipping", s.pid)
                    outcomes.append((s, "skipped (mute state unreadable)"))
                    continue
                targets.append((s, MutedEntry(s.pid, s.instance_id, s.session_id, s.device_id)))
            # SetMute takes a while per session: the ones that are recording now go first.
            targets.sort(key=lambda target: target[0].state != _SESSION_ACTIVE)

            # Persist before muting: if we die between the two, the next start unmutes
            # sessions that were unmuted anyway, which is harmless. Without the file a crash
            # during the hold would leave them muted for good, so then nothing is muted.
            entries = [e for _, e in targets]
            if not self._write_state(entries, seen):
                logger.error("Mic guard: cannot record the sessions to restore after a crash, nothing muted")
                return []
            self._seen = seen

            muted: list[MutedEntry] = []
            for s, entry in targets:
                try:
                    s.set_mute(True)
                except Exception:
                    logger.warning("Mic guard: muting pid %d failed", s.pid)
                    outcomes.append((s, "skipped (muting failed)"))
                else:
                    muted.append(entry)
                    outcomes.append((s, "muted"))
            self._muted = muted
            if not muted:
                self._clear_state()
            elif self._watchdog_s > 0:
                self._arm_watchdog()
            logger.info(
                "Mic guard: muted %d capture session(s), %d already muted%s",
                len(muted),
                sum(1 for _, outcome in outcomes if outcome == "already muted"),
                "".join(f"; {s.app} (pid {s.pid}) on {s.device}: {outcome}" for s, outcome in outcomes),
            )
            return list(muted)

    def release(self) -> int:
        """Restore every session muted by `hold()`. Idempotent. Returns how many were restored."""
        with self._lock:
            if self._watchdog is not None:
                self._watchdog.cancel()
                self._watchdog = None
            if not self._muted:
                return 0
            result = self._restore(self._muted, self._seen)
            if result is None:
                # Nothing was touched: keep the list and the state file so the next
                # release (or the next start) retries instead of leaving them muted.
                logger.error("Mic guard: %d session(s) still muted, will retry on the next release", len(self._muted))
                return 0
            restored, missing, unread = result
            if missing:
                logger.warning("Mic guard: %d muted session(s) vanished before restore", missing)
            self._keep(unread, self._seen)
            logger.info("Mic guard: restored %d capture session(s)", restored)
            return restored

    def _keep(self, unread: list[MutedEntry], seen: set[str]) -> None:
        """After a restore: forget everything but the sessions on devices that could not be read."""
        self._muted = unread
        self._seen = seen if unread else set()
        if not unread:
            self._clear_state()
            return
        logger.error("Mic guard: %d session(s) on an unreadable device, will retry on the next release", len(unread))
        self._write_state(unread, seen)

    def _arm_watchdog(self) -> None:
        self._watchdog = threading.Timer(self._watchdog_s, self._on_watchdog)
        self._watchdog.daemon = True
        self._watchdog.start()

    def _on_watchdog(self) -> None:
        if not self.active:
            return
        if self._still_held is not None and self._safe_still_held():
            # A long dictation, not a lost key-up: check again later.
            with self._lock:
                if self.active:
                    self._arm_watchdog()
            return
        logger.warning("Mic guard: no key-up within %.0f s, restoring microphones", self._watchdog_s)
        self.release()

    def _safe_still_held(self) -> bool:
        try:
            return bool(self._still_held())
        except Exception:
            return False

    def warm_up(self) -> None:
        """Enumerate once so the first real hold does not pay comtypes' wrapper generation."""
        try:
            self._enumerate()
        except Exception:
            _log_enumeration_failure("warm-up skipped")

    # -- crash recovery ---------------------------------------------------------------

    def restore_leftovers(self) -> int:
        """Unmute sessions a previous, killed NexusVox left muted. Call once at startup."""
        entries, seen = self._read_state()
        if not entries:
            return 0
        with self._lock:
            # Windows persists per-app mute under the session identifier, so a session that
            # was restarted since the crash is still muted: its stand-in is restored too.
            result = self._restore(entries, seen)
            if result is None:
                return 0  # state file kept, the next start tries again
            restored, _missing, unread = result
            self._keep(unread, seen)
        logger.info("Mic guard: restored %d microphone session(s) left muted by a previous run", restored)
        return restored

    def _restore(self, entries: list[MutedEntry], seen: set[str]) -> tuple[int, int, list[MutedEntry]] | None:
        """Unmute the muted sessions, and one stand-in for each that vanished or expired.

        A stand-in has that session's stable identifier, did not exist at the hold (`seen`), is muted now
        (Windows carried the mute over) and is neither NexusVox's own nor the system's. An expired session is
        unmuted as well. Returns (restored, missing, unread): the sessions unmuted, the number of vanished ones
        without a stand-in, and the entries on a device that could not be read. None when enumeration failed and
        nothing was touched.
        """
        try:
            sessions = self._enumerate()
        except Exception:
            _log_enumeration_failure("nothing restored")
            return None
        unreadable = getattr(sessions, "unreadable", set())
        present = {s.instance_id for s in sessions}
        live = {s.instance_id for s in sessions if s.state != _SESSION_EXPIRED}
        wanted = {e.instance_id for e in entries}
        ended = Counter(e.session_id for e in entries if e.instance_id not in live and e.session_id)
        restored = 0
        # Live sessions first, so an expired one never takes the place of the stand-in that is in use.
        for s in sorted(sessions, key=lambda s: s.state == _SESSION_EXPIRED):
            if s.instance_id in wanted:
                restored += self._unmute(s)
            elif ended[s.session_id] > 0 and self._is_stand_in(s, seen):
                ended[s.session_id] -= 1
                restored += self._unmute(s)
        lost = [e for e in entries if e.instance_id not in present]
        unread = [e for e in lost if e.device_id in unreadable]
        gone = Counter(e.session_id for e in lost if e not in unread and e.session_id)
        return restored, sum((gone & ended).values()), unread  # `ended` now counts those without a stand-in

    def _is_stand_in(self, s: CaptureSession, seen: set[str]) -> bool:
        if s.instance_id in seen or s.pid == 0 or s.pid in self._own_pids:
            return False
        try:
            return bool(s.get_mute())
        except Exception:
            return False

    @staticmethod
    def _unmute(s: CaptureSession) -> int:
        """1 when the session was unmuted, 0 when that failed (logged)."""
        try:
            s.set_mute(False)
        except Exception:
            logger.warning("Mic guard: unmuting pid %d failed", s.pid)
            return 0
        return 1

    # -- state file -------------------------------------------------------------------

    def _write_state(self, entries: list[MutedEntry], seen: set[str]) -> bool:
        """Record the sessions about to be muted and every session seen at the hold; False when the file could
        not be written."""
        if self._state_path is None or not entries:
            return True
        try:
            payload = {"ts": time.time(), "entries": [e.__dict__ for e in entries], "seen": sorted(seen)}
            tmp = self._state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, self._state_path)
        except OSError:
            logger.warning("Mic guard: cannot write state file %s", self._state_path)
            return False
        return True

    def _clear_state(self) -> None:
        if self._state_path is None:
            return
        try:
            self._state_path.unlink(missing_ok=True)
        except OSError:
            logger.warning("Mic guard: cannot remove state file %s", self._state_path)

    def _read_state(self) -> tuple[list[MutedEntry], set[str]]:
        """The muted sessions and the instance ids seen at the hold (empty in a file an older version wrote)."""
        if self._state_path is None or not self._state_path.exists():
            return [], set()
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            entries = [
                MutedEntry(int(e["pid"]), str(e["instance_id"]), str(e["session_id"]), str(e.get("device_id", "")))
                for e in data["entries"]
            ]
            return entries, {str(i) for i in data.get("seen", [])}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            logger.warning("Mic guard: state file %s is unreadable, ignoring", self._state_path)
            return [], set()


# -- WASAPI backend -----------------------------------------------------------------------


class WasapiCaptureSession:
    """A session on a capture endpoint, wrapped for `CaptureSession`."""

    def __init__(self, control, device: str, device_id: str) -> None:
        from pycaw.pycaw import IAudioSessionControl2, ISimpleAudioVolume

        ctl2 = control.QueryInterface(IAudioSessionControl2)
        self._volume = control.QueryInterface(ISimpleAudioVolume)
        self.pid: int = ctl2.GetProcessId()
        self.instance_id: str = ctl2.GetSessionInstanceIdentifier() or ""
        self.session_id: str = ctl2.GetSessionIdentifier() or ""
        self.state: int = control.GetState()
        self.app: str = _process_name(self.pid)
        self.device = device
        self.device_id = device_id

    def get_mute(self) -> bool:
        return bool(self._volume.GetMute())

    def set_mute(self, muted: bool) -> None:
        self._volume.SetMute(1 if muted else 0, None)


def _process_name(pid: int) -> str:
    """The executable name for the log; never the path, which holds the user name."""
    try:
        import psutil  # comes with pycaw

        return psutil.Process(pid).name()
    except Exception:
        return "unknown process"


def _device_name(device) -> str:
    from pycaw.pycaw import AudioUtilities

    try:
        return AudioUtilities.CreateDevice(device).FriendlyName or "unnamed device"
    except Exception:
        return "unnamed device"


def enumerate_capture_sessions() -> SessionList:
    """All audio sessions on every active capture device, expired ones included (`MicGuard` sorts them out).

    Not only the default device: apps record from the default communications device or one picked in their
    settings, and pycaw's `AudioUtilities.GetAllSessions()` only looks at the render endpoint.
    """
    from comtypes import CLSCTX_ALL
    from pycaw.constants import DEVICE_STATE, EDataFlow
    from pycaw.pycaw import AudioUtilities, IAudioSessionManager2

    ensure_com()
    enumerator = AudioUtilities.GetDeviceEnumerator()
    devices = enumerator.EnumAudioEndpoints(EDataFlow.eCapture.value, DEVICE_STATE.ACTIVE.value)
    count = devices.GetCount()
    if not count:
        # An error, not an empty list: a release then keeps its record until a microphone is back.
        raise RuntimeError("no active capture device")
    result = SessionList()
    for d in range(count):
        device_id = ""
        try:
            device = devices.Item(d)
            device_id = device.GetId()
            manager = device.Activate(IAudioSessionManager2._iid_, CLSCTX_ALL, None)
            sessions = manager.QueryInterface(IAudioSessionManager2).GetSessionEnumerator()
            session_count = sessions.GetCount()
        except Exception:
            logger.warning("Mic guard: cannot read capture device %d of %d", d + 1, count)
            logger.debug("Mic guard: capture device failure", exc_info=True)
            result.unreadable.add(device_id)
            continue
        name = _device_name(device)
        for i in range(session_count):
            try:
                result.append(WasapiCaptureSession(sessions.GetSession(i), name, device_id))
            except Exception:
                logger.debug("Mic guard: skipping unreadable session %d", i, exc_info=True)
    return result


def create_mic_guard(
    state_dir: Path,
    *,
    watchdog_s: float = 30.0,
    still_held: Callable[[], bool] | None = None,
) -> MicGuard | None:
    """Build the production guard, or None (with a log line) when pycaw is unavailable."""
    try:
        import comtypes  # noqa: F401
        import pycaw  # noqa: F401
    except ImportError:
        logger.warning("pycaw/comtypes are not installed; the mic guard is unavailable")
        return None
    guard = MicGuard(
        enumerate_capture_sessions,
        state_path=Path(state_dir) / STATE_FILENAME,
        watchdog_s=watchdog_s,
        still_held=still_held,
    )
    atexit.register(guard.release)
    return guard
