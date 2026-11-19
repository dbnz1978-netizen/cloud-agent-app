"""Windows per-job AppContainer launcher for DeepSeekChat.

The worker has no network capabilities. Stage 12F2-C routes public read-only GET/HEAD
requests through the per-task broker. Stage 12F2-D routes the fixed, authenticated HTTPS
handler.php operation through the same broker; PHP credentials remain host-side.
"""
from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from ctypes import wintypes
from pathlib import Path
from typing import Callable, Iterable

# Resolve the companion helper beside this runner in both source and managed-service
# layouts. The controller installs the managed copy under the deepseekchat_* name.
_RUNNER_DIR = str(Path(__file__).resolve().parent)
if _RUNNER_DIR not in sys.path:
    sys.path.insert(0, _RUNNER_DIR)

try:
    from deepseekchat_appcontainer_broker import (
        BrokerOperationDisabled, BrokerOperationFailed,
        PerJobNamedPipeBroker, current_user_sid, make_pipe_name,
    )
    from deepseekchat_appcontainer_network_gateway import (
        NetworkGateway, NetworkGatewayError, NetworkPolicyError,
    )
except ImportError:
    from appcontainer_broker import (
        BrokerOperationDisabled, BrokerOperationFailed,
        PerJobNamedPipeBroker, current_user_sid, make_pipe_name,
    )
    from network_gateway import NetworkGateway, NetworkGatewayError, NetworkPolicyError


class AppContainerError(RuntimeError):
    """An AppContainer launch or cleanup operation failed."""


# Win32 constants used by this module.
_ERROR_INSUFFICIENT_BUFFER = 122
_ERROR_BROKEN_PIPE = 109
_ERROR_NO_DATA = 232
_ERROR_PIPE_NOT_CONNECTED = 233
_CREATE_SUSPENDED = 0x00000004
_CREATE_NO_WINDOW = 0x08000000
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_STARTF_USESTDHANDLES = 0x00000100
_HANDLE_FLAG_INHERIT = 0x00000001
_PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
_PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_WAIT_OBJECT_0 = 0x00000000
_WAIT_TIMEOUT = 0x00000102
_STILL_ACTIVE = 259
_MAX_RUNTIME_BYTES = 1024 * 1024 * 1024
_MAX_RUNTIME_FILES = 50_000


class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", wintypes.LPVOID),
        ("bInheritHandle", wintypes.BOOL),
    ]


class _SECURITY_CAPABILITIES(ctypes.Structure):
    _fields_ = [
        ("AppContainerSid", wintypes.LPVOID),
        ("Capabilities", wintypes.LPVOID),
        ("CapabilityCount", wintypes.DWORD),
        ("Reserved", wintypes.DWORD),
    ]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", wintypes.LPVOID),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [
        ("StartupInfo", _STARTUPINFOW),
        ("lpAttributeList", wintypes.LPVOID),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulonglong) for name in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
    )]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _winerror(api: str) -> AppContainerError:
    code = ctypes.get_last_error()
    try:
        detail = ctypes.FormatError(code).strip()
    except Exception:
        detail = "Windows API error"
    return AppContainerError(f"{api} failed: Win32 {code}: {detail}")


def _kernel32():
    if os.name != "nt":
        raise AppContainerError("AppContainer execution is available only on Windows.")
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.CreatePipe.argtypes = [ctypes.POINTER(wintypes.HANDLE), ctypes.POINTER(wintypes.HANDLE),
                               ctypes.POINTER(_SECURITY_ATTRIBUTES), wintypes.DWORD]
    k32.CreatePipe.restype = wintypes.BOOL
    k32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
    k32.SetHandleInformation.restype = wintypes.BOOL
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                ctypes.POINTER(_SECURITY_ATTRIBUTES), wintypes.DWORD,
                                wintypes.DWORD, wintypes.HANDLE]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.InitializeProcThreadAttributeList.argtypes = [wintypes.LPVOID, ctypes.c_int,
                                                       wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t)]
    k32.InitializeProcThreadAttributeList.restype = wintypes.BOOL
    k32.UpdateProcThreadAttribute.argtypes = [wintypes.LPVOID, wintypes.DWORD, ctypes.c_size_t,
                                               wintypes.LPVOID, ctypes.c_size_t,
                                               wintypes.LPVOID, ctypes.POINTER(ctypes.c_size_t)]
    k32.UpdateProcThreadAttribute.restype = wintypes.BOOL
    k32.DeleteProcThreadAttributeList.argtypes = [wintypes.LPVOID]
    k32.DeleteProcThreadAttributeList.restype = None
    k32.CreateProcessW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.LPVOID,
                                   wintypes.LPVOID, wintypes.BOOL, wintypes.DWORD,
                                   wintypes.LPVOID, wintypes.LPCWSTR,
                                   ctypes.POINTER(_STARTUPINFOEXW),
                                   ctypes.POINTER(_PROCESS_INFORMATION)]
    k32.CreateProcessW.restype = wintypes.BOOL
    k32.ResumeThread.argtypes = [wintypes.HANDLE]
    k32.ResumeThread.restype = wintypes.DWORD
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.TerminateProcess.restype = wintypes.BOOL
    k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.TerminateJobObject.restype = wintypes.BOOL
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                           wintypes.LPVOID, wintypes.DWORD]
    k32.SetInformationJobObject.restype = wintypes.BOOL
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.AssignProcessToJobObject.restype = wintypes.BOOL
    k32.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                             ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    k32.ReadFile.restype = wintypes.BOOL
    return k32


def _userenv():
    lib = ctypes.WinDLL("userenv", use_last_error=True)
    lib.CreateAppContainerProfile.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR,
                                              wintypes.LPCWSTR, wintypes.LPVOID,
                                              wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID)]
    lib.CreateAppContainerProfile.restype = ctypes.c_long
    lib.DeleteAppContainerProfile.argtypes = [wintypes.LPCWSTR]
    lib.DeleteAppContainerProfile.restype = ctypes.c_long
    lib.GetAppContainerFolderPath.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.LPWSTR)]
    lib.GetAppContainerFolderPath.restype = ctypes.c_long
    return lib


def _advapi32():
    lib = ctypes.WinDLL("advapi32", use_last_error=True)
    lib.ConvertSidToStringSidW.argtypes = [wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR)]
    lib.ConvertSidToStringSidW.restype = wintypes.BOOL
    lib.FreeSid.argtypes = [wintypes.LPVOID]
    lib.FreeSid.restype = wintypes.LPVOID
    return lib


def _local_free(pointer) -> None:
    if pointer:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.LocalFree.argtypes = [wintypes.HANDLE]
        kernel32.LocalFree.restype = wintypes.HANDLE
        kernel32.LocalFree(pointer)


def _copy_safe_tree(source: Path, destination: Path, stats: dict) -> None:
    """Copy runtime files without traversing symlinks/junctions/reparse points."""
    source = Path(source)
    destination = Path(destination)
    try:
        source_info = source.stat(follow_symlinks=False)
    except OSError as exc:
        raise AppContainerError(f"Required runtime directory is unavailable: {source}: {exc}") from exc
    source_attributes = getattr(source_info, "st_file_attributes", 0)
    if (not source.is_dir() or source.is_symlink() or
            (source_attributes & 0x400)):
        raise AppContainerError(f"Required runtime directory is unavailable or is a reparse point: {source}")
    destination.mkdir(parents=True, exist_ok=True)
    for item in source.iterdir():
        try:
            info = item.stat(follow_symlinks=False)
        except OSError as exc:
            raise AppContainerError(f"Cannot inspect runtime entry {item.name}: {exc}") from exc
        attributes = getattr(info, "st_file_attributes", 0)
        if item.is_symlink() or (attributes & 0x400):  # FILE_ATTRIBUTE_REPARSE_POINT
            raise AppContainerError(f"Runtime reparse point refused: {item}")
        if item.is_dir():
            if item.name == "__pycache__":
                continue
            _copy_safe_tree(item, destination / item.name, stats)
            continue
        if not item.is_file() or item.suffix.lower() == ".pyc":
            continue
        stats["files"] += 1
        stats["bytes"] += int(info.st_size)
        if stats["files"] > _MAX_RUNTIME_FILES or stats["bytes"] > _MAX_RUNTIME_BYTES:
            raise AppContainerError("Private Python runtime exceeds the configured copy limits.")
        (destination / item.name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, destination / item.name, follow_symlinks=False)


def _create_profile(profile_name: str) -> tuple[int, str, Path]:
    userenv = _userenv()
    advapi = _advapi32()
    sid_ptr = wintypes.LPVOID()
    hr = int(userenv.CreateAppContainerProfile(
        profile_name, "DeepSeekChat isolated task", "Per-task offline Python worker",
        None, 0, ctypes.byref(sid_ptr),
    ))
    if hr != 0:
        raise AppContainerError(f"CreateAppContainerProfile failed: HRESULT 0x{(hr & 0xffffffff):08X}")
    sid_text = wintypes.LPWSTR()
    raw_path = wintypes.LPWSTR()
    try:
        if not advapi.ConvertSidToStringSidW(sid_ptr, ctypes.byref(sid_text)):
            raise _winerror("ConvertSidToStringSidW")
        sid = str(sid_text.value or "")
        if not sid:
            raise AppContainerError("Windows returned an empty AppContainer SID.")
        hr = int(userenv.GetAppContainerFolderPath(sid, ctypes.byref(raw_path)))
        if hr != 0:
            raise AppContainerError(f"GetAppContainerFolderPath failed: HRESULT 0x{(hr & 0xffffffff):08X}")
        raw_folder = str(raw_path.value or "").strip()
        if not raw_folder:
            raise AppContainerError("Windows returned an empty AppContainer profile path.")
        folder = Path(raw_folder)
        return sid_ptr, sid, folder
    except Exception:
        # Do not leave a registered profile behind if path discovery fails.
        try:
            userenv.DeleteAppContainerProfile(profile_name)
        except Exception:
            pass
        try:
            advapi.FreeSid(sid_ptr)
        except Exception:
            pass
        raise
    finally:
        if raw_path:
            ole32 = ctypes.WinDLL("ole32", use_last_error=True)
            ole32.CoTaskMemFree.argtypes = [wintypes.LPVOID]
            ole32.CoTaskMemFree.restype = None
            ole32.CoTaskMemFree(raw_path)
        if sid_text:
            _local_free(sid_text)


def _create_job(k32):
    job = k32.CreateJobObjectW(None, None)
    if not job:
        raise _winerror("CreateJobObjectW")
    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not k32.SetInformationJobObject(job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                       ctypes.byref(info), ctypes.sizeof(info)):
        error = _winerror("SetInformationJobObject(KILL_ON_JOB_CLOSE)")
        k32.CloseHandle(job)
        raise error
    return job


def _create_pipe(k32):
    attributes = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), None, True)
    read_handle = wintypes.HANDLE()
    write_handle = wintypes.HANDLE()
    if not k32.CreatePipe(ctypes.byref(read_handle), ctypes.byref(write_handle),
                          ctypes.byref(attributes), 0):
        raise _winerror("CreatePipe")
    if not k32.SetHandleInformation(read_handle, _HANDLE_FLAG_INHERIT, 0):
        k32.CloseHandle(read_handle)
        k32.CloseHandle(write_handle)
        raise _winerror("SetHandleInformation(pipe read handle)")
    return read_handle, write_handle


def _read_pipe(k32, handle, capture) -> None:
    buffer = ctypes.create_string_buffer(64 * 1024)
    read_count = wintypes.DWORD(0)
    while True:
        ok = k32.ReadFile(handle, buffer, len(buffer), ctypes.byref(read_count), None)
        if not ok:
            code = ctypes.get_last_error()
            if code in {_ERROR_BROKEN_PIPE, _ERROR_NO_DATA, _ERROR_PIPE_NOT_CONNECTED}:
                return
            return
        if read_count.value == 0:
            return
        capture.feed(buffer.raw[:read_count.value])


def _stage_outputs(source_roots: Iterable[Path], destination: Path,
                   *, max_files: int, max_file_bytes: int, max_total_bytes: int) -> list[str]:
    """Copy regular top-level output files from the completed container to host staging."""
    destination.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []
    copied = 0
    total = 0
    for root in source_roots:
        try:
            entries = sorted(Path(root).iterdir(), key=lambda path: path.name.casefold())
        except OSError as exc:
            warnings.append(f"Не удалось прочитать изолированный каталог результатов: {type(exc).__name__}: {exc}")
            continue
        for item in entries:
            if item.name in {"task.py", "runner.py"}:
                continue
            if copied >= max_files:
                warnings.append(f"Достигнут лимит {max_files} файлов; остальные результаты пропущены.")
                return warnings
            try:
                info = item.lstat()
            except OSError as exc:
                warnings.append(f"{item.name}: не удалось проверить файл: {exc}")
                continue
            if not item.is_file() or item.is_symlink() or (getattr(info, "st_file_attributes", 0) & 0x400):
                warnings.append(f"{item.name}: пропущен (не обычный файл или ссылка).")
                continue
            size = int(info.st_size)
            if size > max_file_bytes:
                warnings.append(f"{item.name}: превышен лимит одного файла; результат пропущен.")
                continue
            if total + size > max_total_bytes:
                warnings.append(f"{item.name}: превышен суммарный лимит результатов; файл пропущен.")
                continue
            target = destination / item.name
            if target.exists() or target.is_symlink():
                stem, suffix = item.stem, item.suffix
                for index in range(2, 10_000):
                    candidate = destination / f"{stem}_{index}{suffix}"
                    if not candidate.exists() and not candidate.is_symlink():
                        target = candidate
                        break
                else:
                    warnings.append(f"{item.name}: не удалось подобрать уникальное имя.")
                    continue
            try:
                shutil.copyfile(item, target)
                copied += 1
                total += size
            except OSError as exc:
                warnings.append(f"{item.name}: ошибка копирования: {type(exc).__name__}: {exc}")
    return warnings


def run_appcontainer(
    *,
    code: str,
    timeout: float,
    cancel_event,
    runtime_source: Path,
    libs_source: Path,
    sbx_source: Path,
    ipc_source: Path,
    site_config_path: Path,
    runner_source_factory: Callable[[Path, Path], str],
    host_staging_dir: Path,
    max_stream: int,
    capture_factory: Callable[[int], object],
    max_output_files: int,
    max_output_file_bytes: int,
    max_output_total_bytes: int,
) -> dict:
    """Execute one task in a new, capability-free AppContainer and collect outputs.

    `runner_source_factory(task_path, sandbox_path)` must return the guarded runner
    source. The callback is intentionally supplied by handler.py so both execution
    modes share the existing policy and output limits.
    """
    if os.name != "nt":
        raise AppContainerError("AppContainer execution is available only on Windows.")
    started = time.monotonic()
    profile_name = "DeepSeekChatJob_" + uuid.uuid4().hex
    profile_created = False
    sid_ptr = wintypes.LPVOID()
    profile_root: Path | None = None
    job = process = thread = None
    broker = None
    stdin_handle = stdout_read = stdout_write = stderr_read = stderr_write = None
    attribute_list = None
    attributes_initialized = False
    readers = []
    cleanup_errors: list[str] = []
    stdout_capture = capture_factory(max_stream)
    stderr_capture = capture_factory(max_stream)
    result = {
        "status": "error", "exit_code": None, "stdout": "", "stderr": "",
        "duration_sec": 0.0, "files": [], "files_skipped": [],
        "isolation": "windows_appcontainer", "network_capabilities": [],
        "job_kill_on_close": False, "assigned_before_resume": False,
        "appcontainer_sid": None, "cleanup_profile": False,
        "cleanup_package_data": False,
        "broker": {
            "enabled": True, "identity_verified": False, "verified_client_pid": None,
            "verified_appcontainer_sid": None, "requests_handled": 0,
            "rejected_connections": 0, "client_disconnects": 0, "server_error": None,
        },
    }
    k32 = _kernel32()
    userenv = _userenv()
    advapi = _advapi32()
    pi = _PROCESS_INFORMATION()
    process_created = False
    resumed = False
    exit_code = None
    timed_out = False
    cancelled = False
    runner_error_message: str | None = None

    try:
        sid_ptr, sid, profile_root = _create_profile(profile_name)
        profile_created = True
        result["appcontainer_sid"] = sid
        runtime_root = profile_root / "runtime"
        libs_root = profile_root / "libs"
        sandbox_root = profile_root / "python_sandbox"
        work_root = profile_root / "work"
        output_root = profile_root / "output"
        appdata_root = profile_root / "appdata"
        for folder in (runtime_root, libs_root, sandbox_root, work_root, output_root, appdata_root):
            folder.mkdir(parents=True, exist_ok=True)

        stats = {"files": 0, "bytes": 0}
        _copy_safe_tree(Path(runtime_source), runtime_root, stats)
        _copy_safe_tree(Path(libs_source), libs_root, stats)
        shutil.copy2(Path(sbx_source), sandbox_root / "sbx.py")
        shutil.copy2(Path(ipc_source), sandbox_root / "sbx_ipc.py")

        # Replace the inherited embeddable-Python search path. No host sandbox path,
        # current-user site-packages, user profile, or environment PYTHONPATH is used.
        pth_files = list(runtime_root.glob("python*._pth"))
        if len(pth_files) != 1:
            raise AppContainerError("Expected exactly one python*._pth file in the embedded runtime.")
        pth_files[0].write_text(
            f"{pth_files[0].stem}.zip\n.\n..\\python_sandbox\n..\\libs\n",
            encoding="ascii",
        )

        task_path = work_root / "task.py"
        runner_path = work_root / "runner.py"
        task_path.write_text(str(code), encoding="utf-8")
        runner_path.write_text(runner_source_factory(task_path, sandbox_root), encoding="utf-8")
        python_exe = runtime_root / "python.exe"
        if not python_exe.is_file():
            raise AppContainerError("Private AppContainer runtime does not contain python.exe.")

        # Capture stdout/stderr with anonymous pipes. Only the three explicit standard
        # handles are inherited; the service's token/config/db/log handles are not.
        stdout_read, stdout_write = _create_pipe(k32)
        stderr_read, stderr_write = _create_pipe(k32)
        sa = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), None, True)
        stdin_handle = k32.CreateFileW("NUL", 0x80000000, 0x00000003,
                                       ctypes.byref(sa), 3, 0x00000080, None)
        if not stdin_handle or stdin_handle == ctypes.c_void_p(-1).value:
            raise _winerror("CreateFileW(NUL)")

        attribute_size = ctypes.c_size_t(0)
        k32.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(attribute_size))
        size_error = ctypes.get_last_error()
        if attribute_size.value <= 0 or size_error not in (0, _ERROR_INSUFFICIENT_BUFFER):
            raise AppContainerError(f"InitializeProcThreadAttributeList sizing failed: Win32 {size_error}")
        attribute_buffer = ctypes.create_string_buffer(attribute_size.value)
        attribute_list = ctypes.cast(attribute_buffer, wintypes.LPVOID)
        if not k32.InitializeProcThreadAttributeList(attribute_list, 2, 0, ctypes.byref(attribute_size)):
            raise _winerror("InitializeProcThreadAttributeList")
        attributes_initialized = True

        capabilities = _SECURITY_CAPABILITIES(sid_ptr, None, 0, 0)  # no internet/private-network capabilities
        capabilities_buffer = ctypes.create_string_buffer(ctypes.sizeof(capabilities))
        ctypes.memmove(capabilities_buffer, ctypes.byref(capabilities), ctypes.sizeof(capabilities))
        if not k32.UpdateProcThreadAttribute(
            attribute_list, 0, _PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
            ctypes.cast(capabilities_buffer, wintypes.LPVOID), ctypes.sizeof(capabilities), None, None,
        ):
            raise _winerror("UpdateProcThreadAttribute(SECURITY_CAPABILITIES)")

        inherited_handles = (wintypes.HANDLE * 3)(stdin_handle, stdout_write, stderr_write)
        if not k32.UpdateProcThreadAttribute(
            attribute_list, 0, _PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
            ctypes.cast(inherited_handles, wintypes.LPVOID), ctypes.sizeof(inherited_handles), None, None,
        ):
            raise _winerror("UpdateProcThreadAttribute(HANDLE_LIST)")

        startup = _STARTUPINFOEXW()
        startup.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOEXW)
        startup.StartupInfo.dwFlags = _STARTF_USESTDHANDLES
        startup.StartupInfo.hStdInput = stdin_handle
        startup.StartupInfo.hStdOutput = stdout_write
        startup.StartupInfo.hStdError = stderr_write
        startup.lpAttributeList = attribute_list

        broker_pipe_name = make_pipe_name()
        network_gateway = NetworkGateway(site_config_path)

        def broker_dispatch(operation: str, payload: dict, context: dict) -> dict:
            try:
                return network_gateway.dispatch(operation, payload, context)
            except NetworkPolicyError as exc:
                raise BrokerOperationDisabled(str(exc)) from exc
            except NetworkGatewayError as exc:
                raise BrokerOperationFailed(str(exc)) from exc

        env_values = {
            "APPDATA": str(profile_root / "appdata"),
            "HOME": str(profile_root),
            "LOCALAPPDATA": str(profile_root),
            "PATH": str(runtime_root) + os.pathsep + str(Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32"),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
            "SANDBOX_DIR": str(sandbox_root),
            "DEEPSEEKCHAT_OUTPUT_DIR": str(output_root),
            "DEEPSEEKCHAT_APPCONTAINER": "1",
            # This random, per-task endpoint is not a credential. The server also
            # verifies the connecting PID and the exact AppContainer token SID.
            "DEEPSEEKCHAT_BROKER_PIPE": broker_pipe_name,
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows"),
            "TEMP": str(work_root),
            "TMP": str(work_root),
            "USERPROFILE": str(profile_root),
            "WINDIR": os.environ.get("WINDIR", os.environ.get("SYSTEMROOT", r"C:\Windows")),
        }
        environment_text = "\0".join(f"{key}={value}" for key, value in sorted(env_values.items(), key=lambda item: item[0].casefold())) + "\0\0"
        environment_buffer = ctypes.create_unicode_buffer(environment_text)
        # -I ignores PYTHON* environment variables; -X utf8 keeps pipe output stable
        # across Windows locales while still running in isolated mode.
        command_line = subprocess.list2cmdline([str(python_exe), "-I", "-X", "utf8", "-S", "-B", str(runner_path)])
        command_buffer = ctypes.create_unicode_buffer(command_line)

        job = _create_job(k32)
        result["job_kill_on_close"] = True
        if not k32.CreateProcessW(
            str(python_exe), command_buffer, None, None, True,
            _EXTENDED_STARTUPINFO_PRESENT | _CREATE_UNICODE_ENVIRONMENT | _CREATE_NO_WINDOW | _CREATE_SUSPENDED,
            ctypes.cast(environment_buffer, wintypes.LPVOID), str(work_root),
            ctypes.byref(startup), ctypes.byref(pi),
        ):
            raise _winerror("CreateProcessW(AppContainer, CREATE_SUSPENDED)")
        process_created = True
        process, thread = pi.hProcess, pi.hThread

        # Close the parent's copies of child-side handles immediately after creation.
        for handle in (stdout_write, stderr_write, stdin_handle):
            if handle:
                k32.CloseHandle(handle)
        stdout_write = stderr_write = stdin_handle = None

        if not k32.AssignProcessToJobObject(job, process):
            raise _winerror("AssignProcessToJobObject (fail closed; process still suspended)")
        result["assigned_before_resume"] = True

        # Start the per-job pipe only after the worker PID is known and the process
        # is safely assigned to its kill-on-close Job. The primary thread remains
        # suspended until the listener is ready. The broker grants only ping at 12F2-A/B.
        broker = PerJobNamedPipeBroker(
            pipe_name=broker_pipe_name, user_sid=current_user_sid(),
            appcontainer_sid=sid, expected_pid=int(pi.dwProcessId),
            task_id=profile_name, lifetime_seconds=float(timeout) + 10.0,
            io_timeout_ms=3000, dispatcher=broker_dispatch,
        )
        broker.start(ready_timeout=max(2.0, min(10.0, float(timeout))))

        # Reader threads are ready before the worker is allowed to execute, avoiding
        # pipe back-pressure even when the first instruction writes large output.
        import msvcrt
        for read_handle, capture, name in (
            (stdout_read, stdout_capture, "AppContainerStdout"),
            (stderr_read, stderr_capture, "AppContainerStderr"),
        ):
            fd = msvcrt.open_osfhandle(int(read_handle.value), os.O_RDONLY | os.O_BINARY)
            file_obj = os.fdopen(fd, "rb", buffering=0)
            reader = threading.Thread(target=_drain_file, args=(file_obj, capture), daemon=True, name=name)
            readers.append(reader)
            reader.start()
            if name == "AppContainerStdout": stdout_read = None
            else: stderr_read = None

        previous_suspend_count = int(k32.ResumeThread(thread))
        if previous_suspend_count in (0xFFFFFFFF, 0):
            raise _winerror("ResumeThread")
        resumed = True
        k32.CloseHandle(thread)
        thread = None

        deadline = time.monotonic() + max(0.01, float(timeout))
        while True:
            wait_result = int(k32.WaitForSingleObject(process, 200))
            if wait_result == _WAIT_OBJECT_0:
                break
            if wait_result != _WAIT_TIMEOUT:
                raise _winerror("WaitForSingleObject(worker)")
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                if not k32.TerminateJobObject(job, 125):
                    raise _winerror("TerminateJobObject(cancel)")
                break
            if time.monotonic() >= deadline:
                timed_out = True
                if not k32.TerminateJobObject(job, 124):
                    raise _winerror("TerminateJobObject(timeout)")
                break

        k32.WaitForSingleObject(process, 5000)
        exit_value = wintypes.DWORD(_STILL_ACTIVE)
        if not k32.GetExitCodeProcess(process, ctypes.byref(exit_value)):
            raise _winerror("GetExitCodeProcess")
        exit_code = int(exit_value.value)

        # Closing the last job handle is the final descendant cleanup barrier. It also
        # closes inherited pipe writers in descendants so the readers can reach EOF.
        k32.CloseHandle(job)
        job = None
        if broker is not None:
            broker.stop()
            if not broker.join(5.0):
                raise AppContainerError("Named pipe broker did not stop after worker completion.")
            result["broker"] = broker.snapshot()
            if result["broker"].get("server_error"):
                raise AppContainerError("Named pipe broker failed: " + str(result["broker"]["server_error"]))
        # Closing the job triggers descendant termination; wait for the primary worker
        # as well so no process can still mutate profile data during output staging.
        final_wait = int(k32.WaitForSingleObject(process, 5000))
        if final_wait != _WAIT_OBJECT_0:
            raise AppContainerError("Worker process did not exit after Job Object closure.")
        for reader in readers:
            if reader.ident is not None:
                reader.join(timeout=3.0)

        # Copy only bounded regular files after every process in the Job has been killed.
        result["files_skipped"] = _stage_outputs(
            (work_root, output_root), Path(host_staging_dir),
            max_files=max_output_files,
            max_file_bytes=max_output_file_bytes,
            max_total_bytes=max_output_total_bytes,
        )
        result["stdout"] = stdout_capture.text()
        result["stderr"] = stderr_capture.text()
        result["exit_code"] = None if (timed_out or cancelled) else exit_code
        result["status"] = "cancelled" if cancelled else ("timeout" if timed_out else ("ok" if exit_code == 0 else "error"))
        if timed_out:
            result["stderr"] += f"\nПревышено время {timeout} сек.; дерево процессов AppContainer остановлено."
        if cancelled:
            result["stderr"] += "\nЗадание отменено; дерево процессов AppContainer остановлено."

    except Exception as exc:
        result["status"] = "error"
        runner_error_message = f"{type(exc).__name__}: {exc}"
        # A process that failed before ResumeThread must never be allowed to run.
        if process_created and process:
            try:
                if job:
                    k32.TerminateJobObject(job, 127)
                else:
                    k32.TerminateProcess(process, 127)
                k32.WaitForSingleObject(process, 5000)
            except Exception:
                pass
    finally:
        # Job close is deliberately first: all descendants are terminated before pipe
        # handles and package data are removed.
        if job:
            try:
                k32.CloseHandle(job)
                job = None
            except Exception as exc:
                cleanup_errors.append(f"CloseHandle(Job): {exc}")
        if process_created and process:
            try:
                if k32.WaitForSingleObject(process, 0) == _WAIT_TIMEOUT:
                    k32.TerminateProcess(process, 127)
                    k32.WaitForSingleObject(process, 5000)
            except Exception:
                pass
        for reader in readers:
            if reader.ident is not None:
                reader.join(timeout=1.0)
        if result.get("status") == "error":
            # Preserve any worker output even when broker teardown fails. Previously
            # the runner replaced stderr with the infrastructure exception and left
            # stdout empty, hiding evidence that the Python payload had actually run.
            result["stdout"] = stdout_capture.text()
            captured_stderr = stderr_capture.text()
            result["stderr"] = captured_stderr
            if runner_error_message:
                if result["stderr"]:
                    result["stderr"] += "\n"
                result["stderr"] += "RunnerError: " + runner_error_message
        for handle in (thread, process, stdin_handle, stdout_read, stdout_write, stderr_read, stderr_write):
            if handle:
                try:
                    k32.CloseHandle(handle)
                except Exception:
                    pass
        if attribute_list and attributes_initialized:
            try:
                k32.DeleteProcThreadAttributeList(attribute_list)
            except Exception:
                pass
        if profile_created:
            try:
                hr = int(userenv.DeleteAppContainerProfile(profile_name))
                result["cleanup_profile"] = (hr == 0)
                if hr != 0:
                    cleanup_errors.append(f"DeleteAppContainerProfile HRESULT 0x{(hr & 0xffffffff):08X}")
            except Exception as exc:
                cleanup_errors.append(f"DeleteAppContainerProfile: {exc}")
            if profile_root is not None:
                try:
                    shutil.rmtree(profile_root, ignore_errors=False)
                    result["cleanup_package_data"] = not profile_root.exists()
                except FileNotFoundError:
                    result["cleanup_package_data"] = True
                except Exception as exc:
                    cleanup_errors.append(f"package-data cleanup: {type(exc).__name__}: {exc}")
            if sid_ptr:
                try:
                    advapi.FreeSid(sid_ptr)
                except Exception:
                    pass
        else:
            result["cleanup_profile"] = True
            result["cleanup_package_data"] = True
        if broker is not None:
            try:
                broker.stop()
                if not broker.join(5.0):
                    cleanup_errors.append("Named pipe broker thread did not stop.")
                result["broker"] = broker.snapshot()
                if result["broker"].get("server_error"):
                    cleanup_errors.append("Named pipe broker: " + str(result["broker"]["server_error"]))
            except Exception as exc:
                cleanup_errors.append(f"Named pipe broker cleanup: {type(exc).__name__}: {exc}")
        if cleanup_errors:
            result["status"] = "error"
            result["stderr"] += "\nОшибки очистки AppContainer: " + "; ".join(cleanup_errors)
        result["duration_sec"] = round(time.monotonic() - started, 3)
    return result


def _drain_file(file_obj, capture) -> None:
    try:
        while True:
            chunk = file_obj.read(64 * 1024)
            if not chunk:
                break
            capture.feed(chunk)
    except (OSError, ValueError):
        pass
    finally:
        try:
            file_obj.close()
        except Exception:
            pass
