from __future__ import annotations

import ctypes
import os


_GIB = 1024 ** 3
_MEMORY_PER_JOB = 2 * _GIB
MAX_EXECUTOR_WORKERS = 8


def available_memory_bytes() -> int:
    """Return currently available physical memory, with Windows and POSIX support."""
    if os.name == "nt":
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        try:
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return max(0, int(status.ullAvailPhys))
        except Exception:
            pass

    try:
        pages = int(os.sysconf("SC_AVPHYS_PAGES"))
        page_size = int(os.sysconf("SC_PAGE_SIZE"))
        return max(0, pages * page_size)
    except (AttributeError, OSError, ValueError):
        return 4 * _GIB


def calculate_auto_worker_limit(
    cpu_count: int | None = None,
    available_bytes: int | None = None,
) -> int:
    """Conservative dynamic worker cap based on CPU and currently available RAM."""
    try:
        cpus = max(1, int(cpu_count if cpu_count is not None else (os.cpu_count() or 1)))
    except (TypeError, ValueError, OverflowError):
        cpus = 1
    try:
        memory = max(0, int(available_bytes if available_bytes is not None else available_memory_bytes()))
    except (TypeError, ValueError, OverflowError):
        memory = 0
    cpu_limit = max(1, cpus // 2)
    memory_limit = max(1, memory // _MEMORY_PER_JOB)
    return max(1, min(MAX_EXECUTOR_WORKERS, cpu_limit, memory_limit))
