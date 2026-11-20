"""Per-task Windows Named Pipe broker for DeepSeekChat AppContainer workers.

Stage 12F2-A/B implements transport and client authentication. Production dispatch is
provided by the trusted NetworkGateway: read-only public HTTP(S) and the fixed, authenticated
HTTPS PHP handler endpoint are enabled by Stages 12F2-C/D. Browser operations remain disabled.

Security properties:
- one unpredictable local pipe per AppContainer task;
- pipe DACL includes SYSTEM, the host user SID, and only this task's Package SID;
- remote clients are rejected;
- the server checks the pipe client's PID against the just-created worker PID;
- the server impersonates the client and verifies TokenIsAppContainer + exact SID;
- overlapped connect/read/write have bounded deadlines and can be cancelled;
- length-prefixed UTF-8 JSON frames are size-limited and strictly validated.
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import struct
import threading
import time
import uuid
from ctypes import wintypes
from typing import Any, Callable

BROKER_VERSION = 1
MAX_FRAME_BYTES = 2 * 1024 * 1024
MAX_REQUESTS_PER_JOB = 4096
MAX_REJECTED_CONNECTIONS = 3
PIPE_PREFIX = r"\\.\pipe\DeepSeekChat_Broker_"
_PIPE_NAME_RE = re.compile(r"^\\\\\.\\pipe\\DeepSeekChat_Broker_[a-f0-9]{32}$")
_REQUEST_ID_RE = re.compile(r"^[a-f0-9]{32}$")
_ALLOWED_OPERATIONS = frozenset({"ping", "site", "php", "http", "fs"})

ERROR_IO_PENDING = 997
ERROR_PIPE_CONNECTED = 535
ERROR_BROKEN_PIPE = 109
ERROR_NO_DATA = 232
ERROR_PIPE_NOT_CONNECTED = 233
ERROR_OPERATION_ABORTED = 995
ERROR_INSUFFICIENT_BUFFER = 122
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 0x102
WAIT_FAILED = 0xFFFFFFFF

PIPE_ACCESS_DUPLEX = 0x00000003
FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
FILE_FLAG_OVERLAPPED = 0x40000000
PIPE_TYPE_BYTE = 0x00000000
PIPE_READMODE_BYTE = 0x00000000
PIPE_WAIT = 0x00000000
PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
TOKEN_QUERY = 0x0008
TOKEN_USER = 1
TOKEN_IS_APP_CONTAINER = 29
TOKEN_APP_CONTAINER_SID = 31
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
SECURITY_SQOS_PRESENT = 0x00100000
SECURITY_IMPERSONATION = 0x00020000


class BrokerServerError(RuntimeError):
    """A local broker setup, I/O, or identity-verification error."""


class BrokerRequestRejected(BrokerServerError):
    """A well-formed request was rejected by protocol policy with a safe request ID."""

    def __init__(self, request_id: str, code: str, message: str):
        super().__init__(message)
        self.request_id = request_id
        self.code = code
        self.message = message


class BrokerOperationDisabled(RuntimeError):
    """An operation is intentionally not implemented or denied by policy."""


class BrokerOperationFailed(RuntimeError):
    """A bounded external operation failed without exposing internal details."""


class _ClientDisconnected(ConnectionError):
    """The authenticated worker closed its pipe; this is a normal session end."""


_DISCONNECTED_WIN32_ERRORS = frozenset({ERROR_BROKEN_PIPE, ERROR_NO_DATA, ERROR_PIPE_NOT_CONNECTED})


def _raise_overlapped_completion_error(code: int, *, stopping: bool) -> None:
    """Map expected pipe EOF/cancellation to lifecycle events, not broker faults."""
    code = int(code)
    if code in _DISCONNECTED_WIN32_ERRORS:
        raise _ClientDisconnected(f"Named pipe client disconnected: Win32 {code}")
    if code == ERROR_OPERATION_ABORTED and stopping:
        raise InterruptedError("broker_stopping")
    raise BrokerServerError(f"GetOverlappedResult failed: Win32 {code}")


class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", wintypes.LPVOID),
        ("bInheritHandle", wintypes.BOOL),
    ]


class _OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_size_t),
        ("InternalHigh", ctypes.c_size_t),
        ("Offset", wintypes.DWORD),
        ("OffsetHigh", wintypes.DWORD),
        ("hEvent", wintypes.HANDLE),
    ]


def make_pipe_name() -> str:
    """Return a cryptographically unpredictable, per-task local pipe name."""
    return PIPE_PREFIX + uuid.uuid4().hex


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_json_constant(value: str):
    raise ValueError(f"non-standard JSON constant: {value}")


def parse_request_body(body: bytes) -> dict:
    """Strictly parse and validate a Stage 12F2 request frame body."""
    if not isinstance(body, bytes) or not body or len(body) > MAX_FRAME_BYTES:
        raise BrokerServerError("invalid_frame_size")
    try:
        request = json.loads(
            body.decode("utf-8", "strict"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError, MemoryError) as exc:
        raise BrokerServerError("invalid_json") from exc
    if not isinstance(request, dict) or set(request) != {"version", "id", "operation", "payload"}:
        raise BrokerServerError("invalid_envelope")
    if type(request["version"]) is not int or request["version"] != BROKER_VERSION:
        raise BrokerServerError("unsupported_version")
    request_id = request["id"]
    operation = request["operation"]
    payload = request["payload"]
    if not isinstance(request_id, str) or not _REQUEST_ID_RE.fullmatch(request_id):
        raise BrokerServerError("invalid_request_id")
    if not isinstance(operation, str) or operation not in _ALLOWED_OPERATIONS:
        raise BrokerServerError("operation_not_allowed")
    if not isinstance(payload, dict):
        raise BrokerServerError("invalid_payload")
    if operation == "ping" and payload:
        raise BrokerServerError("ping_payload_must_be_empty")
    # No request may smuggle credentials or secret material into the worker/host
    # protocol. Future operations must introduce narrowly defined non-secret fields.
    forbidden = {
        "api_key", "apikey", "secret", "password", "token", "authorization",
        "service_token", "cookie", "set-cookie", "proxy-authorization", "x-api-key",
        "x-auth-token", "client_secret", "access_token", "refresh_token",
    }
    stack = [payload]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, value in item.items():
                if str(key).casefold() in forbidden:
                    # The envelope and request ID have already been validated. Carry the
                    # request ID with this policy rejection so the client receives a
                    # correlated error instead of a misleading response-ID mismatch.
                    raise BrokerRequestRejected(
                        request_id,
                        "credential_field_rejected",
                        "Credential fields are forbidden in broker requests.",
                    )
                if isinstance(value, (dict, list)):
                    stack.append(value)
        elif isinstance(item, list):
            stack.extend(value for value in item if isinstance(value, (dict, list)))
    return request


def build_response(request_id: str, *, result: dict | None = None,
                   error_code: str | None = None, message: str | None = None) -> bytes:
    """Build a bounded response body without serializing exception internals."""
    if error_code:
        envelope = {
            "version": BROKER_VERSION,
            "id": request_id,
            "ok": False,
            "error": {"code": str(error_code)[:64], "message": str(message or error_code)[:256]},
        }
    else:
        if not isinstance(result, dict):
            raise BrokerServerError("broker_handler_must_return_object")
        envelope = {"version": BROKER_VERSION, "id": request_id, "ok": True, "result": result}
    body = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if not body or len(body) > MAX_FRAME_BYTES:
        raise BrokerServerError("response_too_large")
    return struct.pack("<I", len(body)) + body


def _sid_string_from_token(token, advapi, kernel32) -> str:
    required = wintypes.DWORD(0)
    advapi.GetTokenInformation(token, TOKEN_USER, None, 0, ctypes.byref(required))
    code = ctypes.get_last_error()
    if required.value <= 0 or code != ERROR_INSUFFICIENT_BUFFER:
        raise BrokerServerError(f"GetTokenInformation(TokenUser) failed: Win32 {code}")
    buffer = ctypes.create_string_buffer(required.value)
    if not advapi.GetTokenInformation(token, TOKEN_USER, buffer, required, ctypes.byref(required)):
        raise BrokerServerError(f"GetTokenInformation(TokenUser) failed: Win32 {ctypes.get_last_error()}")
    sid = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0]
    text = wintypes.LPWSTR()
    if not advapi.ConvertSidToStringSidW(sid, ctypes.byref(text)):
        raise BrokerServerError(f"ConvertSidToStringSidW failed: Win32 {ctypes.get_last_error()}")
    try:
        return str(text.value or "")
    finally:
        kernel32.LocalFree(text)


def current_user_sid() -> str:
    """Return the current service process's user SID for the pipe DACL."""
    if os.name != "nt":
        raise BrokerServerError("Windows named-pipe broker is only available on Windows.")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HANDLE]
    kernel32.LocalFree.restype = wintypes.HANDLE
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi.OpenProcessToken.restype = wintypes.BOOL
    advapi.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                                            wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    advapi.GetTokenInformation.restype = wintypes.BOOL
    advapi.ConvertSidToStringSidW.argtypes = [wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR)]
    advapi.ConvertSidToStringSidW.restype = wintypes.BOOL
    token = wintypes.HANDLE()
    if not advapi.OpenProcessToken(kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
        raise BrokerServerError(f"OpenProcessToken failed: Win32 {ctypes.get_last_error()}")
    try:
        sid = _sid_string_from_token(token, advapi, kernel32)
        if not sid.startswith("S-1-5-"):
            raise BrokerServerError("Current service token did not return a Windows user SID.")
        return sid
    finally:
        kernel32.CloseHandle(token)


class PerJobNamedPipeBroker:
    """Single AppContainer task pipe with PID + token identity verification.

    Production callers inject a narrow dispatcher. Protocol operations still pass
    through the strict allow-list and credential-field rejection.
    """

    def __init__(self, *, pipe_name: str, user_sid: str, appcontainer_sid: str,
                 expected_pid: int, task_id: str, dispatcher: Callable[[str, dict, dict], dict] | None = None,
                 lifetime_seconds: float = 60.0, io_timeout_ms: int = 3000):
        if os.name != "nt":
            raise BrokerServerError("Windows named-pipe broker is only available on Windows.")
        if not _PIPE_NAME_RE.fullmatch(str(pipe_name or "")):
            raise BrokerServerError("Invalid per-task broker pipe name.")
        if not str(user_sid).startswith("S-1-5-") or not str(appcontainer_sid).startswith("S-1-15-2-"):
            raise BrokerServerError("Invalid broker security SID.")
        if int(expected_pid) <= 0:
            raise BrokerServerError("Invalid expected worker PID.")
        self.pipe_name = str(pipe_name)
        self.user_sid = str(user_sid)
        self.appcontainer_sid = str(appcontainer_sid)
        self.expected_pid = int(expected_pid)
        self.task_id = str(task_id)[:64]
        self.dispatcher = dispatcher or self._default_dispatch
        self.lifetime_seconds = max(2.0, min(86400.0, float(lifetime_seconds)))
        self.io_timeout_ms = max(250, min(10_000, int(io_timeout_ms)))
        self.ready = threading.Event()
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.server_error: str | None = None
        self.identity_verified = False
        self.verified_client_pid: int | None = None
        self.verified_appcontainer_sid: str | None = None
        self.requests_handled = 0
        self.rejected_connections = 0
        self.client_disconnects = 0
        self._active_pipe = None
        self._active_lock = threading.Lock()
        self._kernel32 = None
        self._advapi32 = None

    @staticmethod
    def _default_dispatch(operation: str, payload: dict, context: dict) -> dict:
        if operation == "ping":
            return {
                "authenticated": True,
                "protocol_version": BROKER_VERSION,
                "task_id": context["task_id"],
                "client_pid": context["client_pid"],
                "appcontainer_sid": context["appcontainer_sid"],
                "enabled_operations": ["ping"],
            }
        raise BrokerOperationDisabled(
            f"Операция {operation} не включена в конфигурации брокера."
        )

    def _api(self):
        if self._kernel32 is not None:
            return self._kernel32, self._advapi32
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        k32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        k32.CreateEventW.restype = wintypes.HANDLE
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.CreateNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                         wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                         wintypes.DWORD, ctypes.POINTER(_SECURITY_ATTRIBUTES)]
        k32.CreateNamedPipeW.restype = wintypes.HANDLE
        k32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.POINTER(_OVERLAPPED)]
        k32.ConnectNamedPipe.restype = wintypes.BOOL
        k32.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                                 ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(_OVERLAPPED)]
        k32.ReadFile.restype = wintypes.BOOL
        k32.WriteFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                                  ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(_OVERLAPPED)]
        k32.WriteFile.restype = wintypes.BOOL
        k32.GetOverlappedResult.argtypes = [wintypes.HANDLE, ctypes.POINTER(_OVERLAPPED),
                                            ctypes.POINTER(wintypes.DWORD), wintypes.BOOL]
        k32.GetOverlappedResult.restype = wintypes.BOOL
        k32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(_OVERLAPPED)]
        k32.CancelIoEx.restype = wintypes.BOOL
        k32.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
        k32.DisconnectNamedPipe.restype = wintypes.BOOL
        k32.GetNamedPipeClientProcessId.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG)]
        k32.GetNamedPipeClientProcessId.restype = wintypes.BOOL
        k32.GetCurrentThread.argtypes = []
        k32.GetCurrentThread.restype = wintypes.HANDLE
        k32.LocalFree.argtypes = [wintypes.HANDLE]
        k32.LocalFree.restype = wintypes.HANDLE
        advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [wintypes.LPCWSTR,
            wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID), ctypes.POINTER(wintypes.DWORD)]
        advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
        advapi.ImpersonateNamedPipeClient.argtypes = [wintypes.HANDLE]
        advapi.ImpersonateNamedPipeClient.restype = wintypes.BOOL
        advapi.RevertToSelf.argtypes = []
        advapi.RevertToSelf.restype = wintypes.BOOL
        advapi.OpenThreadToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL,
                                           ctypes.POINTER(wintypes.HANDLE)]
        advapi.OpenThreadToken.restype = wintypes.BOOL
        advapi.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                                               wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        advapi.GetTokenInformation.restype = wintypes.BOOL
        advapi.ConvertSidToStringSidW.argtypes = [wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR)]
        advapi.ConvertSidToStringSidW.restype = wintypes.BOOL
        self._kernel32, self._advapi32 = k32, advapi
        return k32, advapi

    def start(self, ready_timeout: float = 5.0) -> None:
        if self.thread is not None:
            raise BrokerServerError("Broker has already been started.")
        self.thread = threading.Thread(target=self._serve_guarded, name=f"DscBroker-{self.task_id[:12]}", daemon=True)
        self.thread.start()
        if not self.ready.wait(max(0.1, float(ready_timeout))):
            self.stop()
            self.join(2.0)
            raise BrokerServerError("Named pipe broker did not become ready.")
        if self.server_error:
            raise BrokerServerError(self.server_error)

    def _serve_guarded(self) -> None:
        try:
            self._serve()
        except InterruptedError as exc:
            # Cancellation initiated by the owning runner is an expected lifecycle
            # event, not a broker failure. Do not turn an offline Python task into an
            # AppContainerError merely because it never called the broker.
            if not self.stop_event.is_set():
                self.server_error = f"{type(exc).__name__}: {exc}"
        except _ClientDisconnected:
            # The worker closed its client handle after completing its last request.
            # This is a normal end-of-session and must not fail the completed task.
            self.client_disconnects += 1
        except Exception as exc:
            self.server_error = f"{type(exc).__name__}: {exc}"
        finally:
            self.ready.set()
            with self._active_lock:
                self._active_pipe = None

    def _create_pipe(self, first_instance: bool):
        k32, advapi = self._api()
        sddl = f"D:P(A;;GA;;;SY)(A;;GRGW;;;{self.user_sid})(A;;GRGW;;;{self.appcontainer_sid})"
        descriptor = wintypes.LPVOID()
        descriptor_size = wintypes.DWORD(0)
        if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, ctypes.byref(descriptor), ctypes.byref(descriptor_size)
        ):
            raise BrokerServerError(f"Pipe DACL creation failed: Win32 {ctypes.get_last_error()}")
        try:
            attrs = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), descriptor, False)
            mode = PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS
            flags = PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED | (FILE_FLAG_FIRST_PIPE_INSTANCE if first_instance else 0)
            handle = k32.CreateNamedPipeW(self.pipe_name, flags, mode, 1, 65536, 65536, 0, ctypes.byref(attrs))
            invalid = ctypes.c_void_p(-1).value
            if not handle or int(handle) == invalid:
                raise BrokerServerError(f"CreateNamedPipeW failed: Win32 {ctypes.get_last_error()}")
            return handle
        finally:
            k32.LocalFree(descriptor)

    def _new_overlapped(self):
        k32, _ = self._api()
        event = k32.CreateEventW(None, True, False, None)
        if not event:
            raise BrokerServerError(f"CreateEventW failed: Win32 {ctypes.get_last_error()}")
        return event, _OVERLAPPED(0, 0, 0, 0, event)

    def _await_io(self, pipe, event, overlapped, deadline: float) -> int:
        k32, _ = self._api()
        transferred = wintypes.DWORD(0)
        while True:
            if self.stop_event.is_set():
                # Shutdown may race a completed I/O or a peer disconnect. Cancel the
                # pending operation and reap its OVERLAPPED result before its event,
                # buffer, or pipe handle can be released. Both ERROR_OPERATION_ABORTED
                # and broken-pipe results are expected during teardown.
                k32.CancelIoEx(pipe, ctypes.byref(overlapped))
                if not k32.GetOverlappedResult(pipe, ctypes.byref(overlapped), ctypes.byref(transferred), True):
                    code = ctypes.get_last_error()
                    if code not in ({ERROR_OPERATION_ABORTED} | _DISCONNECTED_WIN32_ERRORS):
                        raise BrokerServerError(f"GetOverlappedResult during shutdown failed: Win32 {code}")
                raise InterruptedError("broker_stopping")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                k32.CancelIoEx(pipe, ctypes.byref(overlapped))
                k32.GetOverlappedResult(pipe, ctypes.byref(overlapped), ctypes.byref(transferred), True)
                raise TimeoutError("broker_io_timeout")
            wait_ms = min(100, max(1, int(remaining * 1000)))
            wait_result = int(k32.WaitForSingleObject(event, wait_ms))
            if wait_result == WAIT_OBJECT_0:
                if not k32.GetOverlappedResult(pipe, ctypes.byref(overlapped), ctypes.byref(transferred), False):
                    code = ctypes.get_last_error()
                    # A worker normally closes its pipe when its Python task exits.
                    # With overlapped I/O Windows reports that EOF asynchronously
                    # through GetOverlappedResult, not necessarily ReadFile itself.
                    _raise_overlapped_completion_error(code, stopping=self.stop_event.is_set())
                return int(transferred.value)
            if wait_result == WAIT_FAILED:
                raise BrokerServerError(f"WaitForSingleObject failed: Win32 {ctypes.get_last_error()}")

    def _connect(self, pipe, deadline: float) -> None:
        k32, _ = self._api()
        event, ov = self._new_overlapped()
        try:
            connected = bool(k32.ConnectNamedPipe(pipe, ctypes.byref(ov)))
            if connected:
                return
            code = ctypes.get_last_error()
            if code == ERROR_PIPE_CONNECTED:
                return
            if code != ERROR_IO_PENDING:
                raise BrokerServerError(f"ConnectNamedPipe failed: Win32 {code}")
            self._await_io(pipe, event, ov, deadline)
        finally:
            k32.CloseHandle(event)

    def _io(self, pipe, data_or_size, *, write: bool, deadline: float) -> bytes | int:
        k32, _ = self._api()
        event, ov = self._new_overlapped()
        try:
            if write:
                data = bytes(data_or_size)
                if not data:
                    return 0
                buffer = ctypes.create_string_buffer(data, len(data))
                transferred = wintypes.DWORD(0)
                ok = bool(k32.WriteFile(pipe, ctypes.cast(buffer, wintypes.LPVOID), len(data),
                                        ctypes.byref(transferred), ctypes.byref(ov)))
            else:
                size = max(1, min(65536, int(data_or_size)))
                buffer = ctypes.create_string_buffer(size)
                transferred = wintypes.DWORD(0)
                ok = bool(k32.ReadFile(pipe, ctypes.cast(buffer, wintypes.LPVOID), size,
                                       ctypes.byref(transferred), ctypes.byref(ov)))
            if not ok:
                code = ctypes.get_last_error()
                if code in _DISCONNECTED_WIN32_ERRORS:
                    raise _ClientDisconnected(f"Named pipe client disconnected: Win32 {code}")
                if code != ERROR_IO_PENDING:
                    raise BrokerServerError(f"{'WriteFile' if write else 'ReadFile'} failed: Win32 {code}")
                count = self._await_io(pipe, event, ov, deadline)
            else:
                count = int(transferred.value)
            if write:
                return count
            return buffer.raw[:count]
        finally:
            k32.CloseHandle(event)

    def _read_exact(self, pipe, size: int, *, allow_idle: bool = False) -> bytes | None:
        deadline = time.monotonic() + self.io_timeout_ms / 1000.0
        parts = bytearray()
        while len(parts) < size:
            try:
                chunk = self._io(pipe, min(65536, size - len(parts)), write=False, deadline=deadline)
            except TimeoutError:
                if allow_idle and not parts:
                    return None
                raise BrokerServerError("truncated_or_idle_frame")
            except _ClientDisconnected:
                # EOF before a new frame is normal; EOF in a partially received frame
                # ends this client session but does not poison the broker thread.
                raise _ClientDisconnected("Named pipe client disconnected during frame read")
            if not chunk:
                if not parts:
                    return b""
                raise _ClientDisconnected("Named pipe client closed during frame read")
            parts.extend(chunk)
        return bytes(parts)

    def _write_all(self, pipe, data: bytes) -> None:
        deadline = time.monotonic() + self.io_timeout_ms / 1000.0
        offset = 0
        while offset < len(data):
            try:
                written = self._io(pipe, data[offset:offset + 65536], write=True, deadline=deadline)
            except _ClientDisconnected:
                raise _ClientDisconnected("Named pipe client disconnected during response write")
            if not written:
                raise _ClientDisconnected("Named pipe client closed during response write")
            offset += int(written)

    def _verify_identity(self, pipe) -> tuple[bool, int, str]:
        k32, advapi = self._api()
        pid = wintypes.ULONG(0)
        if not k32.GetNamedPipeClientProcessId(pipe, ctypes.byref(pid)):
            raise BrokerServerError(f"GetNamedPipeClientProcessId failed: Win32 {ctypes.get_last_error()}")
        client_pid = int(pid.value)
        if client_pid != self.expected_pid:
            return False, client_pid, ""
        impersonated = False
        token = wintypes.HANDLE()
        try:
            if not advapi.ImpersonateNamedPipeClient(pipe):
                raise BrokerServerError(f"ImpersonateNamedPipeClient failed: Win32 {ctypes.get_last_error()}")
            impersonated = True
            if not advapi.OpenThreadToken(k32.GetCurrentThread(), TOKEN_QUERY, True, ctypes.byref(token)):
                raise BrokerServerError(f"OpenThreadToken failed: Win32 {ctypes.get_last_error()}")
            flag = wintypes.DWORD(0)
            returned = wintypes.DWORD(0)
            if not advapi.GetTokenInformation(token, TOKEN_IS_APP_CONTAINER, ctypes.byref(flag),
                                              ctypes.sizeof(flag), ctypes.byref(returned)):
                raise BrokerServerError(f"TokenIsAppContainer query failed: Win32 {ctypes.get_last_error()}")
            if flag.value != 1:
                return False, client_pid, ""
            required = wintypes.DWORD(0)
            advapi.GetTokenInformation(token, TOKEN_APP_CONTAINER_SID, None, 0, ctypes.byref(required))
            code = ctypes.get_last_error()
            if required.value <= 0 or code != ERROR_INSUFFICIENT_BUFFER:
                raise BrokerServerError(f"TokenAppContainerSid size query failed: Win32 {code}")
            buffer = ctypes.create_string_buffer(required.value)
            if not advapi.GetTokenInformation(token, TOKEN_APP_CONTAINER_SID, buffer, required,
                                              ctypes.byref(required)):
                raise BrokerServerError(f"TokenAppContainerSid query failed: Win32 {ctypes.get_last_error()}")
            sid_ptr = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0]
            sid_text = wintypes.LPWSTR()
            if not sid_ptr or not advapi.ConvertSidToStringSidW(sid_ptr, ctypes.byref(sid_text)):
                raise BrokerServerError(f"ConvertSidToStringSidW failed: Win32 {ctypes.get_last_error()}")
            try:
                sid = str(sid_text.value or "")
            finally:
                k32.LocalFree(sid_text)
            return sid.casefold() == self.appcontainer_sid.casefold(), client_pid, sid
        finally:
            if token:
                k32.CloseHandle(token)
            if impersonated and not advapi.RevertToSelf():
                raise BrokerServerError(f"RevertToSelf failed: Win32 {ctypes.get_last_error()}")

    def _send_error(self, pipe, request_id: str, code: str, message: str) -> None:
        self._write_all(pipe, build_response(request_id, error_code=code, message=message))

    def _process_body(self, pipe, body: bytes, context: dict) -> None:
        # Extract ID conservatively so malformed requests never receive untrusted text
        # as an unbounded response field.
        request_id = "0" * 32
        try:
            request = parse_request_body(body)
            request_id = request["id"]
            operation = request["operation"]
            try:
                result = self.dispatcher(operation, request["payload"], context)
                response = build_response(request_id, result=result)
            except BrokerOperationDisabled as exc:
                response = build_response(request_id, error_code="operation_not_enabled", message=str(exc))
            except BrokerOperationFailed as exc:
                response = build_response(request_id, error_code="operation_failed", message=str(exc))
            except Exception:
                response = build_response(request_id, error_code="operation_failed", message="Broker operation failed.")
        except BrokerRequestRejected as exc:
            request_id = exc.request_id
            response = build_response(
                request_id, error_code=exc.code, message=exc.message
            )
        except BrokerServerError as exc:
            # Malformed envelopes have no trusted request ID; use the fixed sentinel.
            response = build_response(request_id, error_code="protocol_rejected", message=str(exc))
        self._write_all(pipe, response)

    def _serve(self) -> None:
        k32, _ = self._api()
        deadline = time.monotonic() + self.lifetime_seconds
        first_instance = True
        while not self.stop_event.is_set() and time.monotonic() < deadline:
            pipe = self._create_pipe(first_instance)
            first_instance = False
            with self._active_lock:
                self._active_pipe = pipe
            self.ready.set()
            connected = False
            try:
                try:
                    self._connect(pipe, min(deadline, time.monotonic() + self.io_timeout_ms / 1000.0))
                    connected = True
                except TimeoutError:
                    continue
                if self.stop_event.is_set():
                    return
                valid, client_pid, observed_sid = self._verify_identity(pipe)
                if not valid:
                    self.rejected_connections += 1
                    try:
                        self._send_error(pipe, "0" * 32, "client_identity_rejected", "Named pipe client identity rejected.")
                    except Exception:
                        pass
                    if self.rejected_connections >= MAX_REJECTED_CONNECTIONS:
                        raise BrokerServerError("Too many rejected named-pipe clients.")
                    continue
                self.identity_verified = True
                self.verified_client_pid = client_pid
                self.verified_appcontainer_sid = observed_sid
                context = {
                    "task_id": self.task_id,
                    "client_pid": client_pid,
                    "appcontainer_sid": observed_sid,
                }
                for _ in range(MAX_REQUESTS_PER_JOB):
                    header = self._read_exact(pipe, 4, allow_idle=True)
                    if header is None:
                        continue
                    if not header:
                        return
                    length = struct.unpack("<I", header)[0]
                    if length <= 0 or length > MAX_FRAME_BYTES:
                        self._send_error(pipe, "0" * 32, "invalid_frame_size", "Broker frame size is invalid.")
                        return
                    body = self._read_exact(pipe, length)
                    if len(body) != length:
                        self._send_error(pipe, "0" * 32, "truncated_frame", "Broker frame was truncated.")
                        return
                    self._process_body(pipe, body, context)
                    self.requests_handled += 1
                self._send_error(pipe, "0" * 32, "request_limit_reached", "Per-task broker request limit reached.")
                return
            finally:
                self.ready.set()
                with self._active_lock:
                    self._active_pipe = None
                if connected:
                    try:
                        k32.DisconnectNamedPipe(pipe)
                    except Exception:
                        pass
                k32.CloseHandle(pipe)
        if not self.stop_event.is_set() and time.monotonic() >= deadline:
            # No broker operation is mandatory for offline Python tasks; a worker
            # that never requests broker access is a valid completed job.
            return

    def stop(self) -> None:
        self.stop_event.set()
        k32 = self._kernel32
        if k32 is None:
            return
        with self._active_lock:
            active = self._active_pipe
        if active:
            try:
                k32.CancelIoEx(active, None)
            except Exception:
                pass

    def join(self, timeout: float | None = 5.0) -> bool:
        if self.thread is None:
            return True
        self.thread.join(timeout=max(0.0, float(timeout or 0.0)))
        return not self.thread.is_alive()

    def snapshot(self) -> dict:
        return {
            "enabled": True,
            "identity_verified": bool(self.identity_verified),
            "verified_client_pid": self.verified_client_pid,
            "verified_appcontainer_sid": self.verified_appcontainer_sid,
            "requests_handled": int(self.requests_handled),
            "rejected_connections": int(self.rejected_connections),
            "client_disconnects": int(self.client_disconnects),
            "server_error": self.server_error,
        }
