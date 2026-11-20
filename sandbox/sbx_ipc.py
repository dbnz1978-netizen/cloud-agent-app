"""Restricted Windows named-pipe client for the DeepSeekChat sandbox broker.

The AppContainer worker receives only a per-job pipe name. It never receives the
handler API key, shared-service bearer token, or a path to the host configuration.
The host broker authenticates the connecting process by its AppContainer SID.
"""
from __future__ import annotations

import atexit
import ctypes
import json
import os
import re
import struct
import threading
import uuid
from ctypes import wintypes
from typing import Any

BROKER_VERSION = 1
MAX_MESSAGE_BYTES = 2 * 1024 * 1024
SUPPORTED_OPERATIONS = frozenset({"ping", "site", "php", "http", "fs"})
_FORBIDDEN_FIELDS = frozenset({
    "api_key", "apikey", "secret", "password", "token", "authorization",
    "service_token", "cookie", "set-cookie", "proxy-authorization", "x-api-key",
    "x-auth-token", "client_secret", "access_token", "refresh_token",
})
_PIPE_RE = re.compile(r"^\\\\\.\\pipe\\[A-Za-z0-9_.-]{8,180}$")
_LOCK = threading.RLock()
_HANDLE = None
_HANDLE_PIPE = None


class BrokerError(RuntimeError):
    """A broker request failed or its response was invalid."""


def broker_enabled() -> bool:
    return bool(str(os.environ.get("DEEPSEEKCHAT_BROKER_PIPE") or "").strip())


def _close_handle() -> None:
    global _HANDLE, _HANDLE_PIPE
    handle, _HANDLE = _HANDLE, None
    _HANDLE_PIPE = None
    if handle is not None and os.name == "nt":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            kernel32.CloseHandle(handle)
        except Exception:
            pass


def _win32_error(operation: str) -> BrokerError:
    code = ctypes.get_last_error()
    try:
        message = ctypes.FormatError(code).strip()
    except Exception:
        message = "Windows API error"
    return BrokerError(f"{operation}: Win32 {code}: {message}")



def _encode_frame(message: bytes) -> bytes:
    if not isinstance(message, bytes) or not message or len(message) > MAX_MESSAGE_BYTES:
        raise BrokerError("Broker message is empty or exceeds the 2 MB limit.")
    return struct.pack("<I", len(message)) + message


def _decode_frame_header(header: bytes) -> int:
    if not isinstance(header, bytes) or len(header) != 4:
        raise BrokerError("Broker frame header is invalid.")
    size = struct.unpack("<I", header)[0]
    if size <= 0 or size > MAX_MESSAGE_BYTES:
        raise BrokerError("Broker response has an invalid length.")
    return size


def _reject_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError(f"invalid JSON constant: {value}")


def _validate_payload(payload: dict) -> None:
    if not isinstance(payload, dict):
        raise BrokerError("Broker payload must be an object.")
    stack = [payload]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, value in item.items():
                if str(key).casefold() in _FORBIDDEN_FIELDS:
                    raise BrokerError("Credential fields are forbidden in broker requests.")
                if isinstance(value, (dict, list)):
                    stack.append(value)
        elif isinstance(item, list):
            stack.extend(value for value in item if isinstance(value, (dict, list)))


def _get_pipe_handle(pipe_name: str, timeout_ms: int):
    global _HANDLE, _HANDLE_PIPE
    if os.name != "nt":
        raise BrokerError("Named-pipe broker is available only on Windows.")
    if not _PIPE_RE.fullmatch(pipe_name):
        raise BrokerError("Invalid broker pipe name.")
    if _HANDLE is not None and _HANDLE_PIPE == pipe_name:
        return _HANDLE
    _close_handle()

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.WaitNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    kernel32.WaitNamedPipeW.restype = wintypes.BOOL
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE

    if not kernel32.WaitNamedPipeW(pipe_name, max(1, min(30_000, int(timeout_ms)))):
        raise _win32_error("WaitNamedPipeW")

    # Ask the host to impersonate only at SecurityImpersonation level. The host
    # still validates TokenIsAppContainer and the exact per-job Package SID.
    flags = 0x00100000 | 0x00020000  # SECURITY_SQOS_PRESENT | SECURITY_IMPERSONATION
    handle = kernel32.CreateFileW(
        pipe_name, 0xC0000000, 0, None, 3, flags, None,
    )
    invalid_handle = ctypes.c_void_p(-1).value
    if handle == invalid_handle or handle is None:
        raise _win32_error("CreateFileW(named pipe)")
    _HANDLE = handle
    _HANDLE_PIPE = pipe_name
    return handle


def _write_all(handle, data: bytes) -> None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.WriteFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                                   ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    kernel32.WriteFile.restype = wintypes.BOOL
    offset = 0
    while offset < len(data):
        chunk = data[offset:offset + 64 * 1024]
        buf = ctypes.create_string_buffer(chunk, len(chunk))
        written = wintypes.DWORD(0)
        if not kernel32.WriteFile(handle, ctypes.cast(buf, wintypes.LPVOID), len(chunk),
                                  ctypes.byref(written), None):
            raise _win32_error("WriteFile(named pipe)")
        if written.value <= 0:
            raise BrokerError("Named pipe closed while writing.")
        offset += int(written.value)


def _read_exact(handle, size: int) -> bytes:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                                  ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    kernel32.ReadFile.restype = wintypes.BOOL
    parts = bytearray()
    while len(parts) < size:
        wanted = min(64 * 1024, size - len(parts))
        buf = ctypes.create_string_buffer(wanted)
        received = wintypes.DWORD(0)
        if not kernel32.ReadFile(handle, buf, wanted, ctypes.byref(received), None):
            raise _win32_error("ReadFile(named pipe)")
        if received.value <= 0:
            raise BrokerError("Named pipe closed before the full response arrived.")
        parts.extend(buf.raw[:received.value])
    return bytes(parts)


def request(operation: str, payload: dict[str, Any] | None = None,
            timeout_ms: int = 10_000) -> dict[str, Any]:
    """Send one bounded JSON request over the per-job named pipe."""
    operation = str(operation or "").strip().lower()
    if operation not in SUPPORTED_OPERATIONS:
        raise BrokerError(f"Operation is not allowed: {operation or '<empty>'}")
    if not broker_enabled():
        raise BrokerError("DEEPSEEKCHAT_BROKER_PIPE is not configured.")
    if payload is None:
        payload = {}
    _validate_payload(payload)
    if operation == "ping" and payload:
        raise BrokerError("Broker ping payload must be empty.")
    try:
        timeout_ms = max(250, min(30_000, int(timeout_ms)))
    except (TypeError, ValueError):
        raise BrokerError("Broker timeout is invalid.")
    request_id = uuid.uuid4().hex
    message = json.dumps({
        "version": BROKER_VERSION,
        "id": request_id,
        "operation": operation,
        "payload": payload,
    }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if not message or len(message) > MAX_MESSAGE_BYTES:
        raise BrokerError("Broker request exceeds the 2 MB message limit.")
    frame = _encode_frame(message)

    with _LOCK:
        try:
            handle = _get_pipe_handle(str(os.environ["DEEPSEEKCHAT_BROKER_PIPE"]), timeout_ms)
            _write_all(handle, frame)
            header = _read_exact(handle, 4)
            response_size = _decode_frame_header(header)
            response = json.loads(
                _read_exact(handle, response_size).decode("utf-8", "strict"),
                object_pairs_hook=_reject_duplicate_keys,
                parse_constant=_reject_constant,
            )
        except BrokerError:
            _close_handle()
            raise
        except Exception as exc:
            _close_handle()
            raise BrokerError(f"Broker IPC failed: {type(exc).__name__}: {exc}") from exc

        if not isinstance(response, dict) or response.get("version") != BROKER_VERSION:
            _close_handle()
            raise BrokerError("Broker response version or envelope is invalid.")
        if response.get("id") != request_id:
            _close_handle()
            raise BrokerError("Broker response ID does not match the request.")
        if response.get("ok") is True:
            if set(response) != {"version", "id", "ok", "result"}:
                _close_handle()
                raise BrokerError("Broker success response contains unexpected fields.")
            result = response.get("result")
            if not isinstance(result, dict):
                _close_handle()
                raise BrokerError("Broker returned a non-object result.")
            return result
        if response.get("ok") is False and set(response) == {"version", "id", "ok", "error"}:
            error = response.get("error")
            if isinstance(error, dict) and set(error) == {"code", "message"}:
                code = str(error.get("code") or "broker_rejected")
                message = str(error.get("message") or code)
                if code not in {"operation_not_enabled", "operation_failed", "credential_field_rejected"}:
                    _close_handle()
                raise BrokerError(message)
        _close_handle()
        raise BrokerError("Broker error response envelope is invalid.")


atexit.register(_close_handle)
