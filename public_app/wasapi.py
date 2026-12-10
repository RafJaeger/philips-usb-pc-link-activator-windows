"""Minimal WASAPI (Windows Core Audio) streams through comtypes.

Only what the home theater needs: list the active outputs, capture what an
output is playing (loopback) and play float32 stereo on an output, in shared
mode. pycaw already defines IMMDevice and IAudioClient; the render/capture
clients are declared here.
"""

from __future__ import annotations

from i18n import tr

import ctypes
import re
from ctypes import POINTER, Structure, Union, byref, c_float, cast
from ctypes.wintypes import BYTE, DWORD, WORD
from dataclasses import dataclass

import comtypes
import numpy as np
from comtypes import COMMETHOD, GUID, HRESULT, IUnknown
from ctypes.wintypes import UINT

from pycaw.api.audioclient import IAudioClient
from pycaw.api.audioclient.depend import WAVEFORMATEX as _PycawWaveFormat
from pycaw.pycaw import AudioUtilities

AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY = 0x08000000
AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM = 0x80000000
AUDCLNT_BUFFERFLAGS_SILENT = 0x2
WAVE_FORMAT_PCM = 1
WAVE_FORMAT_IEEE_FLOAT = 3
WAVE_FORMAT_EXTENSIBLE = 0xFFFE
KSDATAFORMAT_SUBTYPE_IEEE_FLOAT = GUID("{00000003-0000-0010-8000-00aa00389b71}")
KSDATAFORMAT_SUBTYPE_PCM = GUID("{00000001-0000-0010-8000-00aa00389b71}")
REFTIMES_PER_MS = 10_000


class WAVEFORMATEX(Structure):
    # mmreg.h declares it with 1-byte packing (18 bytes); pycaw's copy is not.
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", WORD),
        ("nChannels", WORD),
        ("nSamplesPerSec", DWORD),
        ("nAvgBytesPerSec", DWORD),
        ("nBlockAlign", WORD),
        ("wBitsPerSample", WORD),
        ("cbSize", WORD),
    ]


class _Samples(Union):
    _fields_ = [("wValidBitsPerSample", WORD), ("wSamplesPerBlock", WORD), ("wReserved", WORD)]


class WAVEFORMATEXTENSIBLE(Structure):
    _pack_ = 1
    _fields_ = [
        ("Format", WAVEFORMATEX),
        ("Samples", _Samples),
        ("dwChannelMask", DWORD),
        ("SubFormat", GUID),
    ]


class IAudioRenderClient(IUnknown):
    _iid_ = GUID("{F294ACFC-3146-4483-A7BF-ADDCA7C260E2}")
    _methods_ = (
        COMMETHOD([], HRESULT, "GetBuffer", (["in"], UINT, "NumFramesRequested"), (["out"], POINTER(POINTER(BYTE)), "ppData")),
        COMMETHOD([], HRESULT, "ReleaseBuffer", (["in"], UINT, "NumFramesWritten"), (["in"], DWORD, "dwFlags")),
    )


class IAudioCaptureClient(IUnknown):
    _iid_ = GUID("{C8ADBD64-E71E-48a0-A4DE-185C395CD317}")
    _methods_ = (
        COMMETHOD(
            [],
            HRESULT,
            "GetBuffer",
            (["out"], POINTER(POINTER(BYTE)), "ppData"),
            (["out"], POINTER(UINT), "pNumFramesToRead"),
            (["out"], POINTER(DWORD), "pdwFlags"),
            (["out"], POINTER(ctypes.c_uint64), "pu64DevicePosition"),
            (["out"], POINTER(ctypes.c_uint64), "pu64QPCPosition"),
        ),
        COMMETHOD([], HRESULT, "ReleaseBuffer", (["in"], UINT, "NumFramesRead")),
        COMMETHOD([], HRESULT, "GetNextPacketSize", (["out"], POINTER(UINT), "pNumFramesInNextPacket")),
    )


_ole32 = ctypes.windll.ole32
_ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]

_FRIENDLY_NAME_KEY = ("{a45c254e-df1c-4efd-8020-67d146a850e0}", 14)


@dataclass(frozen=True)
class Endpoint:
    id: str
    name: str
    channels: int
    rate: int
    channel_mask: int

    @property
    def is_philips(self) -> bool:
        from profiles import is_philips_output_name

        return is_philips_output_name(self.name)

    @property
    def is_virtual_cable(self) -> bool:
        return "cable input" in self.name.lower()


@dataclass(frozen=True)
class MixFormat:
    channels: int
    rate: int
    bits: int
    is_float: bool
    channel_mask: int


def _friendly_name(device) -> str:
    from pycaw.api.mmdeviceapi.depend.structures import PROPERTYKEY

    store = device.OpenPropertyStore(0)
    key = PROPERTYKEY()
    key.fmtid = GUID(_FRIENDLY_NAME_KEY[0])
    key.pid = _FRIENDLY_NAME_KEY[1]
    value = store.GetValue(key)
    try:
        return str(value.GetValue() or "")
    finally:
        value.clear()


def _activate(device) -> IAudioClient:
    unknown = device.Activate(IAudioClient._iid_, comtypes.CLSCTX_ALL, None)
    return unknown.QueryInterface(IAudioClient)


def _mix_format(client) -> tuple[MixFormat, ctypes.Array]:
    """Device mix format, plus a private copy of the raw structure."""
    pointer = client.GetMixFormat()
    try:
        base = pointer.contents
        size = ctypes.sizeof(WAVEFORMATEX) + base.cbSize
        raw = (ctypes.c_byte * size)()
        ctypes.memmove(raw, pointer, size)
    finally:
        _ole32.CoTaskMemFree(cast(pointer, ctypes.c_void_p))
    fmt = cast(raw, POINTER(WAVEFORMATEX)).contents
    mask = 0
    is_float = fmt.wFormatTag == WAVE_FORMAT_IEEE_FLOAT
    if fmt.wFormatTag == WAVE_FORMAT_EXTENSIBLE and fmt.cbSize >= 22:
        ext = cast(raw, POINTER(WAVEFORMATEXTENSIBLE)).contents
        mask = int(ext.dwChannelMask)
        is_float = str(ext.SubFormat).lower() == str(KSDATAFORMAT_SUBTYPE_IEEE_FLOAT).lower()
    info = MixFormat(int(fmt.nChannels), int(fmt.nSamplesPerSec), int(fmt.wBitsPerSample), is_float, mask)
    return info, raw


def list_outputs() -> list[Endpoint]:
    """Active playback devices (needs COM initialised on this thread)."""
    comtypes.CoInitialize()
    enumerator = AudioUtilities.GetDeviceEnumerator()
    collection = enumerator.EnumAudioEndpoints(0, 1)  # eRender, DEVICE_STATE_ACTIVE
    out: list[Endpoint] = []
    for index in range(collection.GetCount()):
        device = collection.Item(index)
        try:
            name = _friendly_name(device)
            info, _raw = _mix_format(_activate(device))
            out.append(Endpoint(device.GetId(), name, info.channels, info.rate, info.channel_mask))
        except Exception:  # noqa: BLE001 - a device can vanish while listing
            continue
    return out


def _device(endpoint_id: str):
    enumerator = AudioUtilities.GetDeviceEnumerator()
    return enumerator.GetDevice(endpoint_id)


def default_output_id() -> str | None:
    try:
        comtypes.CoInitialize()
        enumerator = AudioUtilities.GetDeviceEnumerator()
        return enumerator.GetDefaultAudioEndpoint(0, 1).GetId()  # eRender, eMultimedia
    except Exception:  # noqa: BLE001
        return None


def set_default_output(endpoint_id: str) -> None:
    from pycaw.constants import ERole

    AudioUtilities.SetDefaultDevice(endpoint_id, [ERole.eConsole, ERole.eMultimedia])


class LoopbackCapture:
    """What an output is playing, as float32 frames x channels."""

    def __init__(self, endpoint_id: str, buffer_ms: int = 200) -> None:
        self.client = _activate(_device(endpoint_id))
        self.format, raw = _mix_format(self.client)
        self.client.Initialize(
            AUDCLNT_SHAREMODE_SHARED,
            AUDCLNT_STREAMFLAGS_LOOPBACK,
            buffer_ms * REFTIMES_PER_MS,
            0,
            cast(raw, POINTER(_PycawWaveFormat)),
            None,
        )
        self._raw = raw
        unknown = self.client.GetService(byref(IAudioCaptureClient._iid_))
        self.capture = unknown.QueryInterface(IAudioCaptureClient)
        self.client.Start()

    def read(self) -> np.ndarray:
        """All frames available now (may be empty when nothing plays)."""
        channels = self.format.channels
        chunks = []
        while True:
            if self.capture.GetNextPacketSize() == 0:
                break
            data, frames, flags, _pos, _qpc = self.capture.GetBuffer()
            if frames:
                if flags & AUDCLNT_BUFFERFLAGS_SILENT:
                    chunk = np.zeros((frames, channels), dtype=np.float32)
                elif self.format.is_float and self.format.bits == 32:
                    chunk = np.ctypeslib.as_array(cast(data, POINTER(c_float)), shape=(frames * channels,)).copy()
                    chunk = chunk.reshape(frames, channels)
                elif self.format.bits == 16:
                    buf = np.ctypeslib.as_array(cast(data, POINTER(ctypes.c_int16)), shape=(frames * channels,)).copy()
                    chunk = (buf.astype(np.float32) / 32768.0).reshape(frames, channels)
                else:  # 24/32-bit integer containers
                    buf = np.ctypeslib.as_array(cast(data, POINTER(ctypes.c_int32)), shape=(frames * channels,)).copy()
                    chunk = (buf.astype(np.float32) / 2147483648.0).reshape(frames, channels)
                chunks.append(chunk)
            self.capture.ReleaseBuffer(frames)
        if not chunks:
            return np.zeros((0, channels), dtype=np.float32)
        return np.concatenate(chunks, axis=0)

    def close(self) -> None:
        try:
            self.client.Stop()
        except Exception:  # noqa: BLE001
            pass


DEFAULT_CHANNEL_MASKS = {1: 0x4, 2: 0x3, 4: 0x33, 6: 0x3F, 8: 0x63F}


class StereoOnlyOutput(OSError):
    """The output is set to fewer channels than the chosen connector needs."""


class RenderStream:
    """Plays float32 stereo on one output; Windows converts to its format.

    channel_offset: play on one connector of a 5.1/7.1 output only (its two
    channels start there; the others get silence). Several streams on the
    same output are mixed by Windows, so each connector can be its own stereo.
    """

    def __init__(self, endpoint_id: str, buffer_ms: int = 120, channel_offset: int | None = None) -> None:
        self.client = _activate(_device(endpoint_id))
        mix, _raw = _mix_format(self.client)
        self.rate = mix.rate
        if channel_offset is None:
            channels, mask, self.offset = 2, 0x3, 0
        else:
            channels = mix.channels
            mask = mix.channel_mask or DEFAULT_CHANNEL_MASKS.get(channels, 0)
            if channel_offset < 0 or channel_offset + 2 > channels:
                raise StereoOnlyOutput(
                    tr("a saida esta com {0} canais no Windows. Para usar esse conector, deixe ela em 5.1 ou 7.1").format(channels)
                )
            self.offset = channel_offset
        self.channels = channels
        fmt = WAVEFORMATEXTENSIBLE()
        fmt.Format.wFormatTag = WAVE_FORMAT_EXTENSIBLE
        fmt.Format.nChannels = channels
        fmt.Format.nSamplesPerSec = self.rate
        fmt.Format.wBitsPerSample = 32
        fmt.Format.nBlockAlign = 4 * channels
        fmt.Format.nAvgBytesPerSec = self.rate * 4 * channels
        fmt.Format.cbSize = 22
        fmt.Samples.wValidBitsPerSample = 32
        fmt.dwChannelMask = mask
        fmt.SubFormat = KSDATAFORMAT_SUBTYPE_IEEE_FLOAT
        self._fmt = fmt
        self.client.Initialize(
            AUDCLNT_SHAREMODE_SHARED,
            AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY,
            buffer_ms * REFTIMES_PER_MS,
            0,
            cast(ctypes.pointer(fmt), POINTER(_PycawWaveFormat)),
            None,
        )
        self.buffer_frames = int(self.client.GetBufferSize())
        unknown = self.client.GetService(byref(IAudioRenderClient._iid_))
        self.render = unknown.QueryInterface(IAudioRenderClient)
        self._started = False

    def queued(self) -> int:
        return int(self.client.GetCurrentPadding())

    def free(self) -> int:
        return self.buffer_frames - self.queued()

    def write(self, frames: np.ndarray) -> None:
        count = int(frames.shape[0])
        if count <= 0:
            return
        if self.channels == 2:
            data = np.ascontiguousarray(frames[:, :2], dtype=np.float32)
        else:
            data = np.zeros((count, self.channels), dtype=np.float32)
            data[:, self.offset : self.offset + 2] = frames[:, :2]
        pointer = self.render.GetBuffer(count)
        ctypes.memmove(pointer, data.ctypes.data, data.nbytes)
        self.render.ReleaseBuffer(count, 0)
        if not self._started:
            self.client.Start()
            self._started = True

    def close(self) -> None:
        try:
            self.client.Stop()
        except Exception:  # noqa: BLE001
            pass


# ------------------------------------------------------- endpoint volume


def _endpoint_volume(endpoint_id: str):
    from pycaw.pycaw import IAudioEndpointVolume

    unknown = _device(endpoint_id).Activate(IAudioEndpointVolume._iid_, comtypes.CLSCTX_ALL, None)
    return unknown.QueryInterface(IAudioEndpointVolume)


def output_level_db(endpoint_id: str) -> float:
    """The Windows volume of an output, in dB (0 = full)."""
    return float(_endpoint_volume(endpoint_id).GetMasterVolumeLevel())


def is_muted(endpoint_id: str) -> bool:
    return bool(_endpoint_volume(endpoint_id).GetMute())


def set_muted(endpoint_id: str, muted: bool) -> None:
    _endpoint_volume(endpoint_id).SetMute(1 if muted else 0, None)


# ----- which USB port an output is on -----

class _DevPropKey(Structure):
    _fields_ = [("fmtid", GUID), ("pid", DWORD)]


_LOCATION_PATHS = ("{a45c254e-df1c-4efd-8020-67d146a850e0}", 37)  # DEVPKEY_Device_LocationPaths
_USB_DEVICE_ID = re.compile(r"^USB\\VID_([0-9A-F]{4})&PID_([0-9A-F]{4})\\", re.IGNORECASE)
_USB_PORT = re.compile(r"#USB\((\d+)\)")


def usb_location_from(device_id: str, location_path: str) -> str | None:
    """USB device id + its location path -> '0471:0111@3.2'.

    ('USB/VID_0471&PID_0111/...', '...#USBROOT(0)#USB(3)#USB(2)', with
    backslashes in the real id.)
    """
    match = _USB_DEVICE_ID.match(device_id or "")
    ports = _USB_PORT.findall(location_path or "")
    if not match or not ports:
        return None
    return f"{match.group(1).lower()}:{match.group(2).lower()}@{'.'.join(ports)}"


def endpoint_usb_location(endpoint_id: str) -> str | None:
    """USB id and port path of the device behind an output, or None.

    Same format as philips_pc_link_core.usb_location(), which reads it from
    libusb, so an output can be paired with its stereo's control channel.
    """
    try:
        cfg = ctypes.WinDLL("cfgmgr32")
        node = DWORD()
        if cfg.CM_Locate_DevNodeW(byref(node), "SWD\\MMDEVAPI\\" + endpoint_id, 0):
            return None
        key = _DevPropKey()
        key.fmtid = GUID(_LOCATION_PATHS[0])
        key.pid = _LOCATION_PATHS[1]
        for _ in range(4):  # endpoint -> USB audio function -> USB device
            parent = DWORD()
            if cfg.CM_Get_Parent(byref(parent), node.value, 0):
                return None
            node = parent
            name = ctypes.create_unicode_buffer(400)
            if cfg.CM_Get_Device_IDW(node.value, name, 400, 0):
                return None
            if not _USB_DEVICE_ID.match(name.value):
                continue
            kind, size = DWORD(), DWORD(0)
            cfg.CM_Get_DevNode_PropertyW(node.value, byref(key), byref(kind), None, byref(size), 0)
            if not size.value:
                return None
            buffer = ctypes.create_string_buffer(size.value)
            if cfg.CM_Get_DevNode_PropertyW(node.value, byref(key), byref(kind), buffer, byref(size), 0):
                return None
            first_path = buffer.raw.decode("utf-16-le", "ignore").split("\0")[0]
            return usb_location_from(name.value, first_path)
    except Exception:  # noqa: BLE001
        return None
    return None


# ----- speaker setup (what "Configurar > 7.1 Surround" in the sound panel does) -----

class _PropVariantU4(Structure):
    _fields_ = [("vt", WORD), ("r1", WORD), ("r2", WORD), ("r3", WORD), ("value", DWORD), ("pad", DWORD * 3)]


class _PropertyKey(Structure):
    _fields_ = [("fmtid", GUID), ("pid", DWORD)]


class IPolicyConfig(IUnknown):
    """Windows 7+ policy config (not documented, used by the sound panel)."""

    _iid_ = GUID("{f8679f50-850a-41cf-9c72-430f290290c8}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetMixFormat", (["in"], ctypes.c_wchar_p), (["in"], POINTER(ctypes.c_void_p))),
        COMMETHOD([], HRESULT, "GetDeviceFormat", (["in"], ctypes.c_wchar_p), (["in"], ctypes.c_int),
                  (["in"], POINTER(ctypes.c_void_p))),
        COMMETHOD([], HRESULT, "ResetDeviceFormat", (["in"], ctypes.c_wchar_p)),
        COMMETHOD([], HRESULT, "SetDeviceFormat", (["in"], ctypes.c_wchar_p), (["in"], ctypes.c_void_p),
                  (["in"], ctypes.c_void_p)),
        COMMETHOD([], HRESULT, "GetProcessingPeriod", (["in"], ctypes.c_wchar_p), (["in"], ctypes.c_int),
                  (["in"], ctypes.c_void_p), (["in"], ctypes.c_void_p)),
        COMMETHOD([], HRESULT, "SetProcessingPeriod", (["in"], ctypes.c_wchar_p), (["in"], ctypes.c_void_p)),
        COMMETHOD([], HRESULT, "GetShareMode", (["in"], ctypes.c_wchar_p), (["in"], ctypes.c_void_p)),
        COMMETHOD([], HRESULT, "SetShareMode", (["in"], ctypes.c_wchar_p), (["in"], ctypes.c_void_p)),
        COMMETHOD([], HRESULT, "GetPropertyValue", (["in"], ctypes.c_wchar_p), (["in"], ctypes.c_int),
                  (["in"], POINTER(_PropertyKey)), (["in"], POINTER(_PropVariantU4))),
        COMMETHOD([], HRESULT, "SetPropertyValue", (["in"], ctypes.c_wchar_p), (["in"], ctypes.c_int),
                  (["in"], POINTER(_PropertyKey)), (["in"], POINTER(_PropVariantU4))),
    ]


_POLICY_CONFIG_CLIENT = GUID("{870af99c-171d-4f9e-af0d-e63df40c2bc9}")
_PHYSICAL_SPEAKERS = ("{1da5d803-d492-4edd-8c23-e0c0ffee7f0e}", 3)  # PKEY_AudioEndpoint_PhysicalSpeakers
SURROUND_7_1 = 0x63F


def _policy_config():
    comtypes.CoInitialize()
    return comtypes.CoCreateInstance(_POLICY_CONFIG_CLIENT, IPolicyConfig, comtypes.CLSCTX_ALL)


def _speakers_key() -> _PropertyKey:
    key = _PropertyKey()
    key.fmtid = GUID(_PHYSICAL_SPEAKERS[0])
    key.pid = _PHYSICAL_SPEAKERS[1]
    return key


def device_format(endpoint_id: str) -> MixFormat:
    """The format the device itself runs at (the sound panel's choice)."""
    policy = _policy_config()
    pointer = ctypes.c_void_p()
    policy.GetDeviceFormat(endpoint_id, 0, ctypes.byref(pointer))
    try:
        raw = cast(pointer, POINTER(WAVEFORMATEX)).contents
        mask = 0
        if raw.wFormatTag == WAVE_FORMAT_EXTENSIBLE and raw.cbSize >= 22:
            mask = int(cast(pointer, POINTER(WAVEFORMATEXTENSIBLE)).contents.dwChannelMask)
        return MixFormat(int(raw.nChannels), int(raw.nSamplesPerSec), int(raw.wBitsPerSample),
                         raw.wFormatTag == WAVE_FORMAT_IEEE_FLOAT, mask)
    finally:
        _ole32.CoTaskMemFree(pointer)


def physical_speakers(endpoint_id: str) -> int:
    value = _PropVariantU4()
    _policy_config().GetPropertyValue(endpoint_id, 0, byref(_speakers_key()), byref(value))
    return int(value.value) if value.vt == 19 else 0  # VT_UI4


def set_surround_7_1(endpoint_id: str) -> None:
    """Set an output to 7.1, like Configurar > 7.1 Surround in the sound panel."""
    policy = _policy_config()
    pointer = ctypes.c_void_p()
    policy.GetDeviceFormat(endpoint_id, 0, ctypes.byref(pointer))
    try:
        current = cast(pointer, POINTER(WAVEFORMATEX)).contents
        rate, bits = int(current.nSamplesPerSec), int(current.wBitsPerSample)
        if current.wFormatTag == WAVE_FORMAT_EXTENSIBLE and current.cbSize >= 22:
            ext = cast(pointer, POINTER(WAVEFORMATEXTENSIBLE)).contents
            # A copy: the field points into memory freed below.
            subformat = GUID.from_buffer_copy(bytes(ext.SubFormat))
            valid = int(ext.Samples.wValidBitsPerSample) or bits
        else:
            float_samples = current.wFormatTag == WAVE_FORMAT_IEEE_FLOAT
            subformat = KSDATAFORMAT_SUBTYPE_IEEE_FLOAT if float_samples else KSDATAFORMAT_SUBTYPE_PCM
            valid = bits
    finally:
        _ole32.CoTaskMemFree(pointer)
    fmt = WAVEFORMATEXTENSIBLE()
    fmt.Format.wFormatTag = WAVE_FORMAT_EXTENSIBLE
    fmt.Format.nChannels = 8
    fmt.Format.nSamplesPerSec = rate
    fmt.Format.wBitsPerSample = bits
    fmt.Format.nBlockAlign = 8 * bits // 8
    fmt.Format.nAvgBytesPerSec = rate * fmt.Format.nBlockAlign
    fmt.Format.cbSize = 22
    fmt.Samples.wValidBitsPerSample = valid
    fmt.dwChannelMask = SURROUND_7_1
    fmt.SubFormat = subformat
    speakers = _PropVariantU4()
    speakers.vt = 19  # VT_UI4
    speakers.value = SURROUND_7_1
    policy.SetPropertyValue(endpoint_id, 0, byref(_speakers_key()), byref(speakers))
    policy.SetDeviceFormat(endpoint_id, byref(fmt), byref(fmt))
