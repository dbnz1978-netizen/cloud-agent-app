from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import threading
import time
from ctypes import wintypes
from typing import Any


class _JobObjectBasicLimitInformation(ctypes.Structure):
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


class _IoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _JobObjectExtendedLimitInformation(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JobObjectBasicLimitInformation),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _ProcessEntry32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


class ChildProcessSupervisor:
    """Own every sandbox service process and its descendants.

    On Windows a Job Object with KILL_ON_JOB_CLOSE provides crash-safe cleanup:
    if the GUI process exits unexpectedly, Windows closes the final Job handle and
    terminates the service plus all descendants (workers, browsers and drivers).
    On POSIX, a private process group provides best-effort equivalent cleanup for
    development and tests.
    """

    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _PROCESS_TERMINATE = 0x0001
    _PROCESS_SET_QUOTA = 0x0100
    _SYNCHRONIZE = 0x00100000
    _TH32CS_SNAPPROCESS = 0x00000002
    _WAIT_OBJECT_0 = 0x00000000
    _WAIT_TIMEOUT = 0x00000102

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._closed = False
        self._processes: dict[int, subprocess.Popen] = {}
        self._attached_pids: set[int] = set()
        # Handles opened for externally discovered PIDs are retained until shutdown
        # so the supervisor can wait for them to exit before releasing ownership.
        self._external_handles: dict[int, Any] = {}
        self._job = None
        self._kernel32 = None
        if os.name == "nt":
            self._create_windows_job()

    @property
    def available(self) -> bool:
        return os.name != "nt" or self._job is not None

    def _create_windows_job(self) -> None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
        kernel32.Process32FirstW.restype = wintypes.BOOL
        kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
        kernel32.Process32NextW.restype = wintypes.BOOL

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            raise self._win_error("CreateJobObjectW")
        info = _JobObjectExtendedLimitInformation()
        info.BasicLimitInformation.LimitFlags = self._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            job,
            self._JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            error = self._win_error("SetInformationJobObject(KILL_ON_JOB_CLOSE)")
            kernel32.CloseHandle(job)
            raise error
        self._kernel32 = kernel32
        self._job = job

    @staticmethod
    def _win_error(operation: str) -> OSError:
        code = ctypes.get_last_error()
        return OSError(code, f"{operation}: {ctypes.FormatError(code).strip()}")

    def _assign_windows_handle(self, process_handle: Any, pid: int) -> None:
        if os.name != "nt":
            return
        with self._lock:
            if self._closed or not self._job or not self._kernel32:
                raise RuntimeError("Контейнер процессов Cloud Agent уже закрыт.")
            if not self._kernel32.AssignProcessToJobObject(self._job, process_handle):
                raise self._win_error(f"AssignProcessToJobObject(pid={pid})")

    def _descendant_pids(self, root_pid: int) -> list[int]:
        """Return current descendants of a service PID from a Toolhelp snapshot."""
        if os.name != "nt" or not self._kernel32:
            return []
        snapshot = self._kernel32.CreateToolhelp32Snapshot(self._TH32CS_SNAPPROCESS, 0)
        invalid = ctypes.c_void_p(-1).value
        if not snapshot or int(snapshot) == invalid:
            raise self._win_error("CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS)")
        try:
            entry = _ProcessEntry32W()
            entry.dwSize = ctypes.sizeof(_ProcessEntry32W)
            parent_by_pid: dict[int, int] = {}
            if self._kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
                while True:
                    pid = int(entry.th32ProcessID)
                    parent_by_pid[pid] = int(entry.th32ParentProcessID)
                    entry.dwSize = ctypes.sizeof(_ProcessEntry32W)
                    if not self._kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                        break
            descendants: list[int] = []
            seen = {int(root_pid)}
            frontier = [int(root_pid)]
            while frontier:
                parent = frontier.pop(0)
                children = [pid for pid, parent_pid in parent_by_pid.items() if parent_pid == parent and pid not in seen]
                for child in children:
                    seen.add(child)
                    descendants.append(child)
                    frontier.append(child)
            return descendants
        finally:
            self._kernel32.CloseHandle(snapshot)

    def _reap_completed_locked(self) -> None:
        for pid, process in list(self._processes.items()):
            try:
                completed = process.poll() is not None
            except Exception:
                completed = False
            if completed:
                self._processes.pop(pid, None)
                self._attached_pids.discard(pid)

    def _capture_current_descendant_handles_locked(self) -> None:
        """Hold wait handles for every currently running descendant before termination."""
        if os.name != "nt" or not self._kernel32:
            return
        self._reap_completed_locked()
        roots = set(self._processes) | set(self._external_handles)
        existing = set(self._processes) | set(self._external_handles)
        for root_pid in tuple(roots):
            try:
                descendants = self._descendant_pids(root_pid)
            except Exception:
                # TerminateJobObject remains authoritative even if snapshotting fails.
                continue
            for child_pid in descendants:
                if child_pid in existing:
                    continue
                handle = self._kernel32.OpenProcess(self._SYNCHRONIZE, False, child_pid)
                if handle:
                    self._external_handles[child_pid] = handle
                    existing.add(child_pid)

    def attach_subprocess(self, process: subprocess.Popen) -> None:
        """Attach a newly spawned service process before it receives any jobs."""
        pid = int(process.pid)
        if os.name == "nt":
            handle = getattr(process, "_handle", None)
            if handle is None:
                raise RuntimeError("Windows не предоставила дескриптор процесса песочницы.")
            self._assign_windows_handle(wintypes.HANDLE(int(handle)), pid)
        else:
            # The process must be started in its own session (start_new_session=True).
            pass
        with self._lock:
            self._reap_completed_locked()
            self._processes[pid] = process
            self._attached_pids.add(pid)

    def attach_pid(self, pid: int) -> None:
        """Adopt a pre-existing sandbox service discovered through its /health PID."""
        if pid <= 0:
            raise ValueError("Некорректный PID процесса песочницы.")
        if os.name == "nt":
            with self._lock:
                if self._closed or not self._job or not self._kernel32:
                    raise RuntimeError("Контейнер процессов Cloud Agent уже закрыт.")
                if pid in self._attached_pids:
                    return
                handle = self._kernel32.OpenProcess(
                    self._PROCESS_TERMINATE | self._PROCESS_SET_QUOTA | self._SYNCHRONIZE,
                    False, int(pid)
                )
                if not handle:
                    raise self._win_error(f"OpenProcess(pid={pid})")
                try:
                    if not self._kernel32.AssignProcessToJobObject(self._job, handle):
                        raise self._win_error(f"AssignProcessToJobObject(pid={pid})")
                except Exception:
                    self._kernel32.CloseHandle(handle)
                    raise
                self._external_handles[pid] = handle
                self._attached_pids.add(pid)
                # The service may have been started by an earlier app session.
                # Its already-running workers are not retroactively added to a Job
                # Object when only the parent PID is assigned, so adopt the current
                # descendants too. New descendants inherit the job from this point.
                for child_pid in self._descendant_pids(pid):
                    if child_pid in self._attached_pids:
                        continue
                    child_handle = self._kernel32.OpenProcess(
                        self._PROCESS_TERMINATE | self._PROCESS_SET_QUOTA | self._SYNCHRONIZE,
                        False, child_pid
                    )
                    if not child_handle:
                        error_code = ctypes.get_last_error()
                        # A process may exit between the snapshot and OpenProcess.
                        if error_code in (6, 87, 1168):
                            continue
                        raise self._win_error(f"OpenProcess(descendant pid={child_pid})")
                    try:
                        if not self._kernel32.AssignProcessToJobObject(self._job, child_handle):
                            raise self._win_error(f"AssignProcessToJobObject(descendant pid={child_pid})")
                    except Exception:
                        self._kernel32.CloseHandle(child_handle)
                        raise
                    self._external_handles[child_pid] = child_handle
                    self._attached_pids.add(child_pid)
        # Windows Job Objects also include descendants created after assignment.
        # On POSIX we only manage children that this process itself started.

    def terminate_all(self, *, recreate: bool = True, exit_code: int = 1) -> None:
        """Terminate the owned process tree; optionally prepare a fresh Job for restart."""
        with self._lock:
            if os.name == "nt":
                job = self._job
                kernel32 = self._kernel32
                self._capture_current_descendant_handles_locked()
                self._job = None
                if job and kernel32:
                    # Explicitly terminate the whole job and wait for every process
                    # we own/adopted before closing handles. Descendants are covered
                    # by the Job Object even when they were started by the service.
                    if not kernel32.TerminateJobObject(job, int(exit_code)):
                        # KILL_ON_JOB_CLOSE remains a final safety net.
                        pass
                    # A Windows Job Object itself is waitable. Waiting on the Job,
                    # rather than only on a snapshot of PIDs, also covers descendants
                    # spawned in the short interval between enumeration and termination.
                    wait_deadline = time.monotonic() + 8.0
                    try:
                        remaining_ms = max(0, int((wait_deadline - time.monotonic()) * 1000))
                        kernel32.WaitForSingleObject(job, remaining_ms)
                    except Exception:
                        pass
                    wait_handles: list[Any] = []
                    for process in self._processes.values():
                        handle = getattr(process, "_handle", None)
                        if handle is not None:
                            wait_handles.append(wintypes.HANDLE(int(handle)))
                    wait_handles.extend(self._external_handles.values())
                    for handle in wait_handles:
                        try:
                            remaining_ms = max(0, int((wait_deadline - time.monotonic()) * 1000))
                            kernel32.WaitForSingleObject(handle, remaining_ms)
                        except Exception:
                            pass
                    for handle in self._external_handles.values():
                        try:
                            kernel32.CloseHandle(handle)
                        except Exception:
                            pass
                    self._external_handles.clear()
                    for process in self._processes.values():
                        try:
                            process.poll()  # reap completed child handles in Popen
                        except Exception:
                            pass
                    kernel32.CloseHandle(job)
            else:
                processes = list(self._processes.values())
                for process in processes:
                    if process.poll() is None:
                        try:
                            os.killpg(process.pid, signal.SIGTERM)
                        except (OSError, ProcessLookupError):
                            try:
                                process.terminate()
                            except OSError:
                                pass
                for process in processes:
                    try:
                        process.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except (OSError, ProcessLookupError):
                            try:
                                process.kill()
                            except OSError:
                                pass
            self._processes.clear()
            self._attached_pids.clear()
            # Defensive cleanup if the Job Object could not be created/terminated.
            if os.name == "nt" and self._kernel32:
                for handle in self._external_handles.values():
                    try:
                        self._kernel32.CloseHandle(handle)
                    except Exception:
                        pass
                self._external_handles.clear()
            self._closed = not recreate
            if recreate and os.name == "nt":
                self._create_windows_job()

    def close(self) -> None:
        self.terminate_all(recreate=False)


def create_process_supervisor() -> ChildProcessSupervisor:
    """Factory kept separate to make startup failure explicit to the UI."""
    return ChildProcessSupervisor()
