from __future__ import annotations

"""Small secret-at-rest helper for Cloud Agent credentials.

On Windows, secrets are protected with the current user's DPAPI. The portable
fallback exists for automated tests and developer platforms; it is base64
encoded (not cryptographically protected) and should not be used to store real
production secrets outside Windows.
"""

import base64
import ctypes
import os
from ctypes import wintypes


_PREFIX_DPAPI = "dpapi:v1:"
_PREFIX_PORTABLE = "portable-test:v1:"


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _dpapi_transform(raw: bytes, *, decrypt: bool) -> bytes:
    if os.name != "nt":
        raise RuntimeError("Windows DPAPI is available only on Windows.")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    blob_ptr = ctypes.POINTER(_DataBlob)
    crypt32.CryptProtectData.argtypes = [blob_ptr, wintypes.LPCWSTR, blob_ptr, ctypes.c_void_p,
                                        ctypes.c_void_p, wintypes.DWORD, blob_ptr]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    crypt32.CryptUnprotectData.argtypes = [blob_ptr, ctypes.POINTER(wintypes.LPWSTR), blob_ptr,
                                          ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, blob_ptr]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    source_buffer = ctypes.create_string_buffer(raw, len(raw))
    source = _DataBlob(len(raw), ctypes.cast(source_buffer, ctypes.POINTER(ctypes.c_ubyte)))
    destination = _DataBlob()
    if decrypt:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(source), None, None, None, None, 0x1, ctypes.byref(destination)
        )
    else:
        description = ctypes.c_wchar_p("Cloud Agent GitHub token")
        ok = crypt32.CryptProtectData(
            ctypes.byref(source), description, None, None, None, 0x1, ctypes.byref(destination)
        )
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(destination.pbData, destination.cbData)
    finally:
        if destination.pbData:
            kernel32.LocalFree(destination.pbData)


def protect_secret(value: str) -> str:
    raw = str(value or "").encode("utf-8")
    if not raw:
        return ""
    if os.name == "nt":
        return _PREFIX_DPAPI + base64.b64encode(_dpapi_transform(raw, decrypt=False)).decode("ascii")
    return _PREFIX_PORTABLE + base64.b64encode(raw).decode("ascii")


def unprotect_secret(value: str) -> str:
    stored = str(value or "")
    if not stored:
        return ""
    if stored.startswith(_PREFIX_DPAPI):
        payload = base64.b64decode(stored[len(_PREFIX_DPAPI):], validate=True)
        return _dpapi_transform(payload, decrypt=True).decode("utf-8")
    if stored.startswith(_PREFIX_PORTABLE):
        payload = base64.b64decode(stored[len(_PREFIX_PORTABLE):], validate=True)
        return payload.decode("utf-8")
    # Backward-compatible for early development builds that may have saved a raw value.
    return stored
