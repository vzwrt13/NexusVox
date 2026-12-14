"""Unmute, once, a microphone that an earlier NexusVox left muted.

Up to 1.0.5 the "mic guard" muted other apps' capture sessions while the hotkey was held (removed in #485).
On a capture device that mute is the microphone's own, so a NexusVox killed during a hold left the whole
microphone muted. During a hold the guard kept `mic_guard_state.json` in the data folder and deleted it on
release: a file that is still there means the mute was never undone.

Delete this module, its test and the pycaw dependency once no install can still upgrade from such a version.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path

from ..system.com import ensure_com

logger = logging.getLogger(__name__)

STATE_FILENAME = "mic_guard_state.json"

_CAPTURE_ID_PREFIX = "{0.0.1."  # every capture endpoint id starts like this


def repair_leftover_mute(data_dir: Path, unmute: Callable[[str], bool] | None = None) -> None:
    """Call once at start-up; never raises.

    `unmute(device_id)` unmutes that microphone ("" is the default one) and returns whether it was muted. When it
    fails the file stays, so the next start tries again.
    """
    path = Path(data_dir) / STATE_FILENAME
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))["entries"]
        # A session identifier is "<device id of its microphone>|<the app>".
        device_ids = {str(entry["session_id"]).split("|", 1)[0] for entry in entries}
    except FileNotFoundError:
        return
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning(
            "Cannot read %s. If your microphone stays silent, unmute it in Windows Sound settings",
            STATE_FILENAME,
            exc_info=True,
        )
        device_ids = set()

    # Without a usable id: the default microphone, the one those versions muted on.
    device_ids = {d if d.startswith(_CAPTURE_ID_PREFIX) else "" for d in device_ids}
    unmute = unmute or _unmute_microphone
    failed = False
    for device_id in device_ids:
        try:
            was_muted = unmute(device_id)
        except Exception:
            failed = True
            logger.warning(
                "An earlier version may have left a microphone muted and it cannot be unmuted now; trying again "
                "at the next start. If it stays silent, unmute it in Windows Sound settings",
                exc_info=True,
            )
        else:
            logger.info(
                "Microphone an earlier version muted: %s", "unmuted now" if was_muted else "not muted, left as is"
            )
    if failed:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning("Cannot delete %s", STATE_FILENAME, exc_info=True)


def _unmute_microphone(device_id: str) -> bool:
    from comtypes import CLSCTX_ALL
    from pycaw.constants import EDataFlow, ERole
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

    ensure_com()
    enumerator = AudioUtilities.GetDeviceEnumerator()
    if device_id:
        device = enumerator.GetDevice(device_id)
    else:
        device = enumerator.GetDefaultAudioEndpoint(EDataFlow.eCapture.value, ERole.eConsole.value)
    volume = device.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None).QueryInterface(IAudioEndpointVolume)
    if not volume.GetMute():
        return False
    volume.SetMute(0, None)
    return True
