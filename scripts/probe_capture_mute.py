"""Does muting one capture session mute that app only, and does it silence anything? Run by hand (#485).

Opens two shared-mode capture streams on one microphone, each under a new session GUID, so no saved state can
exist for them: "other app" and "dictation". It then mutes the session of the first, the way the mic guard does,
and prints after every step what both sessions and the device report and what both streams capture. Only levels
are computed, no audio is kept. Make some noise while it runs, so silence and signal are easy to tell apart.

It changes the mute of the device for a few seconds when Windows ties the two together, and puts every value
back. It does nothing while another app is recording from that microphone.

    python scripts/probe_capture_mute.py              # the default microphone
    python scripts/probe_capture_mute.py webcam       # the first microphone with "webcam" in its name
"""

from __future__ import annotations

import ctypes
import math
import os
import sys
import time
from array import array
from ctypes import HRESULT, POINTER, c_ubyte, c_uint32, c_uint64

from comtypes import CLSCTX_ALL, COMMETHOD, GUID, IUnknown
from pycaw.constants import DEVICE_STATE, EDataFlow, ERole
from pycaw.pycaw import (
    AudioUtilities,
    IAudioClient,
    IAudioEndpointVolume,
    IAudioSessionControl2,
    IAudioSessionManager2,
    ISimpleAudioVolume,
)

_SILENT_FLAG = 2  # AUDCLNT_BUFFERFLAGS_SILENT
_ACTIVE = 1


class IAudioCaptureClient(IUnknown):
    _iid_ = GUID("{C8ADBD64-E71E-48a0-A4DE-185C395CD317}")
    _methods_ = (
        COMMETHOD(
            [],
            HRESULT,
            "GetBuffer",
            (["out"], POINTER(POINTER(c_ubyte)), "ppData"),
            (["out"], POINTER(c_uint32), "pNumFramesToRead"),
            (["out"], POINTER(c_uint32), "pdwFlags"),
            (["out"], POINTER(c_uint64), "pu64DevicePosition"),
            (["out"], POINTER(c_uint64), "pu64QPCPosition"),
        ),
        COMMETHOD([], HRESULT, "ReleaseBuffer", (["in"], c_uint32, "NumFramesRead")),
        COMMETHOD([], HRESULT, "GetNextPacketSize", (["out"], POINTER(c_uint32), "pNumFramesInNextPacket")),
    )


def find_device(wanted: str):
    enumerator = AudioUtilities.GetDeviceEnumerator()
    if not wanted:
        return enumerator.GetDefaultAudioEndpoint(EDataFlow.eCapture.value, ERole.eConsole.value)
    devices = enumerator.EnumAudioEndpoints(EDataFlow.eCapture.value, DEVICE_STATE.ACTIVE.value)
    for i in range(devices.GetCount()):
        device = devices.Item(i)
        if wanted.lower() in AudioUtilities.CreateDevice(device).FriendlyName.lower():
            return device
    sys.exit(f"no active microphone has {wanted!r} in its name")


class Stream:
    """A capture stream in a session of its own."""

    def __init__(self, device, name: str) -> None:
        self.name = name
        self.guid = GUID.create_new()
        self.client = device.Activate(IAudioClient._iid_, CLSCTX_ALL, None).QueryInterface(IAudioClient)
        fmt = self.client.GetMixFormat()
        if fmt.contents.wBitsPerSample != 32:
            sys.exit("the device's mix format is not 32-bit float")
        self.block, self.rate = fmt.contents.nBlockAlign, fmt.contents.nSamplesPerSec
        self.client.Initialize(0, 0, 20_000_000, 0, fmt, self.guid)
        self.capture = self.client.GetService(IAudioCaptureClient._iid_).QueryInterface(IAudioCaptureClient)
        # The documented way to a stream's own session volume; the guard goes through the session list instead.
        self.own = self.client.GetService(ISimpleAudioVolume._iid_).QueryInterface(ISimpleAudioVolume)

    def drain(self) -> array:
        samples = array("f")
        while self.capture.GetNextPacketSize():
            data, frames, flags, _, _ = self.capture.GetBuffer()
            if flags & _SILENT_FLAG:
                samples.extend([0.0] * (frames * self.block // 4))
            else:
                samples.frombytes(ctypes.string_at(data, frames * self.block))
            self.capture.ReleaseBuffer(frames)
        return samples


def level(samples: array) -> str:
    def db(value: float) -> str:
        return f"{20 * math.log10(value):6.1f} dB" if value > 0 else "  exact 0"

    peak = max((abs(x) for x in samples), default=0.0)
    rms = math.sqrt(sum(x * x for x in samples) / len(samples)) if samples else 0.0
    zeros = sum(1 for x in samples if x == 0.0) / max(1, len(samples))
    return f"rms {db(rms)}, peak {db(peak)}, {zeros:4.0%} zero samples"


def main() -> None:
    device = find_device(" ".join(sys.argv[1:]))
    endpoint = device.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None).QueryInterface(IAudioEndpointVolume)
    manager = device.Activate(IAudioSessionManager2._iid_, CLSCTX_ALL, None).QueryInterface(IAudioSessionManager2)

    def sessions():
        listing = manager.GetSessionEnumerator()
        for i in range(listing.GetCount()):
            control = listing.GetSession(i)
            yield control, control.QueryInterface(IAudioSessionControl2), control.QueryInterface(ISimpleAudioVolume)

    if any(control.GetState() == _ACTIVE for control, _, _ in sessions()):
        sys.exit("another app is recording from this microphone; nothing opened, nothing changed")

    print(f"microphone: {AudioUtilities.CreateDevice(device).FriendlyName}")
    before = (endpoint.GetMute(), endpoint.GetMasterVolumeLevelScalar())
    print(f"device before any stream of ours: mute={before[0]} volume={before[1]:.3f}")
    other, dictation = Stream(device, "other app"), Stream(device, "dictation")

    def listed(stream: Stream):
        """The stream's session as the guard reaches it: found in the session list."""
        wanted = str(stream.guid).lower()
        for _, control, volume in sessions():
            if control.GetProcessId() == os.getpid() and control.GetSessionIdentifier().lower().endswith(wanted):
                return volume
        sys.exit("own session not found in the session list")

    def step(label: str) -> None:
        time.sleep(0.5)  # let a change take effect, then drop what was buffered before it
        for stream in (other, dictation):
            stream.drain()
        got = {other: array("f"), dictation: array("f")}
        end = time.monotonic() + 2.0
        while time.monotonic() < end:
            time.sleep(0.05)
            for stream, samples in got.items():
                samples.extend(stream.drain())
        print(f"\n{label}\n  device: mute={endpoint.GetMute()} volume={endpoint.GetMasterVolumeLevelScalar():.3f}")
        for stream, samples in got.items():
            print(
                f"  {stream.name:9} session: mute={listed(stream).GetMute()} (list) {stream.own.GetMute()} (stream)"
                f" | captured {level(samples)}"
            )

    original = listed(other).GetMute()
    for stream in (other, dictation):
        stream.client.Start()
    try:
        step("A) brand-new sessions, nothing changed")
        listed(other).SetMute(0, None)
        step("B) SetMute(False) on the other app's session")
        listed(other).SetMute(1, None)
        step("C) SetMute(True) on the other app's session, as the guard does")
        listed(other).SetMute(0, None)
        step("D) SetMute(False) again")
    finally:
        listed(other).SetMute(original, None)
        endpoint.SetMute(before[0], None)
        for stream in (other, dictation):
            stream.client.Stop()
        print(f"\nrestored: device mute={endpoint.GetMute()} volume={endpoint.GetMasterVolumeLevelScalar():.3f}")


if __name__ == "__main__":
    main()
