"""Download and install VB-CABLE (VB-Audio Software) for Surround Link.

VB-CABLE is donationware by VB-Audio (www.vb-cable.com). The app does not
ship it: on the user's click it downloads the official driver pack from
vb-audio.com, checks that the setup program is signed by VB-Audio and runs
it (Windows asks for permission, and asks again for the driver).
"""

from __future__ import annotations

from i18n import tr

import ctypes
import os
import platform
import shutil
import tempfile
import time
import urllib.request
import zipfile
from ctypes import wintypes
from pathlib import Path
from typing import Callable

PACK_URLS = (
    "https://download.vb-audio.com/Download_CABLE/VBCABLE_Driver_Pack46.zip",
    "https://download.vb-audio.com/Download_CABLE/VBCABLE_Driver_Pack45.zip",
    "https://download.vb-audio.com/Download_CABLE/VBCABLE_Driver_Pack43.zip",
)
SITE_URL = "https://vb-audio.com/Cable/"
MAX_PACK_BYTES = 30 * 1024 * 1024
# Names the signing certificate of VB-Audio's programs carries.
SIGNERS = ("vb-audio", "burel")


class InstallError(RuntimeError):
    pass


# ----------------------------------------------------------------- download


def download_pack(folder: Path, progress: Callable[[str], None] = lambda _t: None,
                  urls: tuple[str, ...] = PACK_URLS, opener=urllib.request.urlopen) -> Path:
    """Fetch the driver pack into folder. Tries the newest pack first."""
    errors = []
    for url in urls:
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with opener(request, timeout=30) as response:
                data = response.read(MAX_PACK_BYTES + 1)
        except Exception as exc:  # noqa: BLE001 - try the next pack
            errors.append(f"{url.rsplit('/', 1)[-1]}: {exc}")
            continue
        if len(data) > MAX_PACK_BYTES or not data.startswith(b"PK"):
            errors.append(tr("{0}: arquivo estranho").format(url.rsplit('/', 1)[-1]))
            continue
        path = folder / url.rsplit("/", 1)[-1]
        path.write_bytes(data)
        progress(tr("Baixado {0} ({1} KB).").format(path.name, len(data) // 1024))
        return path
    raise InstallError(tr("Nao consegui baixar o VB-CABLE (") + "; ".join(errors) + ").")


def setup_name() -> str:
    machine = platform.machine().lower()
    if machine in ("arm64", "aarch64"):
        return "VBCABLE_Setup_ARM64.exe"
    if machine.endswith("64"):
        return "VBCABLE_Setup_x64.exe"
    return "VBCABLE_Setup.exe"


def extract_pack(zip_path: Path, folder: Path) -> Path:
    """Unpack the pack (safe names only) and return its setup program."""
    with zipfile.ZipFile(zip_path) as pack:
        for member in pack.infolist():
            name = member.filename.replace("\\", "/")
            if member.is_dir():
                continue
            if name.startswith("/") or ".." in name.split("/") or ":" in name:
                raise InstallError(tr("O pacote tem um nome de arquivo estranho: {0}").format(member.filename))
            target = folder / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with pack.open(member) as source:
                target.write_bytes(source.read())
    wanted = setup_name().lower()
    for path in folder.rglob("*.exe"):
        if path.name.lower() == wanted:
            return path
    raise InstallError(tr("O pacote nao tem o {0}.").format(setup_name()))


# ---------------------------------------------------------------- signature


class _WinTrustFileInfo(ctypes.Structure):
    _fields_ = [
        ("cbStruct", wintypes.DWORD),
        ("pcwszFilePath", wintypes.LPCWSTR),
        ("hFile", wintypes.HANDLE),
        ("pgKnownSubject", ctypes.c_void_p),
    ]


class _WinTrustData(ctypes.Structure):
    _fields_ = [
        ("cbStruct", wintypes.DWORD),
        ("pPolicyCallbackData", ctypes.c_void_p),
        ("pSIPClientData", ctypes.c_void_p),
        ("dwUIChoice", wintypes.DWORD),
        ("fdwRevocationChecks", wintypes.DWORD),
        ("dwUnionChoice", wintypes.DWORD),
        ("pFile", ctypes.POINTER(_WinTrustFileInfo)),
        ("dwStateAction", wintypes.DWORD),
        ("hWVTStateData", wintypes.HANDLE),
        ("pwszURLReference", wintypes.LPCWSTR),
        ("dwProvFlags", wintypes.DWORD),
        ("dwUIContext", wintypes.DWORD),
        ("pSignatureSettings", ctypes.c_void_p),
    ]


class _Guid(ctypes.Structure):
    _fields_ = [("a", wintypes.DWORD), ("b", wintypes.WORD), ("c", wintypes.WORD), ("d", ctypes.c_ubyte * 8)]


_WINTRUST_ACTION_GENERIC_VERIFY_V2 = _Guid(
    0x00AAC56B, 0xCD44, 0x11D0, (ctypes.c_ubyte * 8)(0x8C, 0xC2, 0x00, 0xC0, 0x4F, 0xC2, 0x95, 0xEE)
)


def signature_ok(path: Path) -> bool:
    """Windows trusts the file's digital signature (WinVerifyTrust)."""
    info = _WinTrustFileInfo(ctypes.sizeof(_WinTrustFileInfo), str(path), None, None)
    data = _WinTrustData()
    data.cbStruct = ctypes.sizeof(_WinTrustData)
    data.dwUIChoice = 2  # WTD_UI_NONE
    data.fdwRevocationChecks = 0
    data.dwUnionChoice = 1  # WTD_CHOICE_FILE
    data.pFile = ctypes.pointer(info)
    data.dwStateAction = 1  # WTD_STATEACTION_VERIFY
    wintrust = ctypes.WinDLL("wintrust")
    action = _WINTRUST_ACTION_GENERIC_VERIFY_V2
    result = wintrust.WinVerifyTrust(None, ctypes.byref(action), ctypes.byref(data))
    data.dwStateAction = 2  # WTD_STATEACTION_CLOSE
    wintrust.WinVerifyTrust(None, ctypes.byref(action), ctypes.byref(data))
    return result == 0


def signer_name(path: Path) -> str:
    """Name on the certificate that actually signed the file ('' if unsigned)."""
    crypt32 = ctypes.WinDLL("crypt32")
    crypt32.CryptQueryObject.argtypes = [
        wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
    ]
    crypt32.CryptMsgGetParam.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD),
    ]
    crypt32.CertFindCertificateInStore.restype = ctypes.c_void_p
    crypt32.CertFindCertificateInStore.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p,
    ]
    crypt32.CertGetNameStringW.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.LPWSTR, wintypes.DWORD,
    ]
    crypt32.CertFreeCertificateContext.argtypes = [ctypes.c_void_p]
    crypt32.CertCloseStore.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    crypt32.CryptMsgClose.argtypes = [ctypes.c_void_p]
    store, message = ctypes.c_void_p(), ctypes.c_void_p()
    encoding, content, fmt = wintypes.DWORD(), wintypes.DWORD(), wintypes.DWORD()
    ok = crypt32.CryptQueryObject(
        1,  # CERT_QUERY_OBJECT_FILE
        ctypes.c_wchar_p(str(path)),
        1 << 10,  # CERT_QUERY_CONTENT_FLAG_PKCS7_SIGNED_EMBED
        1 << 1,  # CERT_QUERY_FORMAT_FLAG_BINARY
        0, ctypes.byref(encoding), ctypes.byref(content), ctypes.byref(fmt),
        ctypes.byref(store), ctypes.byref(message), None,
    )
    if not ok:
        return ""
    try:
        # CMSG_SIGNER_CERT_INFO_PARAM: issuer and serial of the signer, which
        # picks its certificate out of the ones the file carries.
        size = wintypes.DWORD()
        if not crypt32.CryptMsgGetParam(message, 7, 0, None, ctypes.byref(size)):
            return ""
        info = ctypes.create_string_buffer(size.value)
        if not crypt32.CryptMsgGetParam(message, 7, 0, info, ctypes.byref(size)):
            return ""
        cert = crypt32.CertFindCertificateInStore(
            store, 0x00010001, 0, 0x000B0000, info, None  # X509|PKCS7 encoding, CERT_FIND_SUBJECT_CERT
        )
        if not cert:
            return ""
        try:
            buffer = ctypes.create_unicode_buffer(256)
            crypt32.CertGetNameStringW(cert, 4, 0, None, buffer, 256)  # CERT_NAME_SIMPLE_DISPLAY_TYPE
            return buffer.value
        finally:
            crypt32.CertFreeCertificateContext(cert)
    finally:
        crypt32.CertCloseStore(store, 0)
        crypt32.CryptMsgClose(message)


def check_setup(path: Path) -> str:
    """Raise unless the setup program is signed by VB-Audio. Returns the signer."""
    if not signature_ok(path):
        raise InstallError(tr("A assinatura digital do instalador nao confere. Nada foi instalado."))
    name = signer_name(path)
    if not any(word in name.lower() for word in SIGNERS):
        raise InstallError(tr("O instalador esta assinado por '{0}', nao pela VB-Audio. Nada foi instalado.").format(name))
    return name


# ------------------------------------------------------------------ install


class _ShellExecuteInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("fMask", ctypes.c_ulong),
        ("hwnd", wintypes.HWND),
        ("lpVerb", wintypes.LPCWSTR),
        ("lpFile", wintypes.LPCWSTR),
        ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR),
        ("nShow", ctypes.c_int),
        ("hInstApp", wintypes.HINSTANCE),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", wintypes.LPCWSTR),
        ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD),
        ("hIconOrMonitor", wintypes.HANDLE),
        ("hProcess", wintypes.HANDLE),
    ]


def run_setup(path: Path, timeout_s: float = 600.0) -> int:
    """Run the setup as administrator (Windows asks) and wait for it."""
    info = _ShellExecuteInfo()
    info.cbSize = ctypes.sizeof(_ShellExecuteInfo)
    info.fMask = 0x40  # SEE_MASK_NOCLOSEPROCESS
    info.lpVerb = "runas"
    info.lpFile = str(path)
    info.lpParameters = "-i -h"
    info.lpDirectory = str(path.parent)
    info.nShow = 1
    shell32 = ctypes.WinDLL("shell32")
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_ShellExecuteInfo)]
    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        error = ctypes.GetLastError()
        if error == 1223:  # ERROR_CANCELLED
            raise InstallError(tr("A instalacao foi cancelada na pergunta do Windows."))
        raise InstallError(tr("Nao consegui abrir o instalador (erro {0}).").format(error))
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    try:
        kernel32.WaitForSingleObject(info.hProcess, int(timeout_s * 1000))
        code = wintypes.DWORD()
        kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code))
        return int(code.value)
    finally:
        kernel32.CloseHandle(info.hProcess)


def install(progress: Callable[[str], None] = lambda _t: None,
            cable_present: Callable[[], bool] = lambda: False) -> str:
    """Download, check and install VB-CABLE. Returns a line for the user."""
    folder = Path(tempfile.mkdtemp(prefix="vbcable_"))
    try:
        progress(tr("Baixando o VB-CABLE do site da VB-Audio..."))
        pack = download_pack(folder, progress)
        setup = extract_pack(pack, folder / "pack")
        check_setup(setup)
        progress(tr("Instalando. Confirme as perguntas do Windows."))
        run_setup(setup)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    for _ in range(20):  # the new output shows up a few seconds later
        if cable_present():
            return tr("VB-CABLE instalado.")
        time.sleep(0.5)
    return tr("Instalacao terminada. Se o VB-CABLE nao aparecer, reinicie o PC.")


def open_site() -> None:
    os.startfile(SITE_URL)  # noqa: S606 - a fixed https address
