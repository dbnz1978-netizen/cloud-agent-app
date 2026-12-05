"""Execute one Python task and collect bounded diagnostics/artifacts.

On Windows, the managed DeepSeekChat service can require a fresh, offline AppContainer
per task. Compatibility mode and non-Windows development mode retain process/time/output
guards only and are NOT a security boundary. AppContainer failure never falls back to the
current user's token when isolation_mode is required.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse

BASE = pathlib.Path(__file__).resolve().parent
MAX_STREAM = 256 * 1024        # bytes per stdout/stderr stream; app shows only a short excerpt
MAX_OUTPUT_FILE_BYTES = 50 * 1024 * 1024
MAX_OUTPUT_TOTAL_BYTES = 100 * 1024 * 1024
MAX_OUTPUT_FILES = 250
PIPE_CHUNK_SIZE = 64 * 1024


def _is_windows() -> bool:
    """Centralize platform detection so Windows-only branches are easy to test."""
    return os.name == "nt"


def _secrets(config_path: pathlib.Path | None = None) -> list[str]:
    """Values to redact from returned text, including the current chat's key."""
    values: list[str] = []
    for path in (BASE / "sbx_config.json", config_path):
        if path is None:
            continue
        try:
            cfg = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        key = cfg.get("api_key") if isinstance(cfg, dict) else None
        if isinstance(key, str) and len(key) >= 8 and key not in values:
            values.append(key)
    return values


def _write_handler_config(work: pathlib.Path, handler_config: dict | None,
                          handler_config_error: str = "") -> pathlib.Path | None:
    """Create an ephemeral per-job config file; never modify the shared global config."""
    if not handler_config and not handler_config_error:
        return None
    payload = dict(handler_config or {})
    if handler_config_error:
        payload = {"error": str(handler_config_error)[:500]}
    fd, raw_path = tempfile.mkstemp(prefix="deepseekchat_handler_", suffix=".json", dir=str(work.parent))
    path = pathlib.Path(raw_path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return path


def _redact(text: str, secrets: list[str]) -> str:
    for value in secrets:
        text = text.replace(value, "***")
    return text


class _BoundedCapture:
    """Drain a pipe continuously while keeping at most `limit` bytes in memory."""
    def __init__(self, limit: int) -> None:
        self.limit = max(1024, int(limit))
        self.total = 0
        self._data: bytearray | None = bytearray()
        self._head: bytearray | None = None
        self._tail: bytearray | None = None

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        self.total += len(chunk)
        if self._data is not None and len(self._data) + len(chunk) <= self.limit:
            self._data.extend(chunk)
            return
        half = self.limit // 2
        if self._data is not None:
            combined = self._data + chunk
            self._head = bytearray(combined[:half])
            self._tail = bytearray(combined[-half:])
            self._data = None
            return
        assert self._tail is not None
        self._tail.extend(chunk)
        if len(self._tail) > half:
            del self._tail[:len(self._tail) - half]

    def text(self) -> str:
        if self._data is not None:
            return self._data.decode("utf-8", "replace")
        assert self._head is not None and self._tail is not None
        marker = f"\n...[ОГРАНИЧЕНИЕ ВЫВОДА: всего {self.total} байт; средняя часть пропущена]...\n"
        return self._head.decode("utf-8", "replace") + marker + self._tail.decode("utf-8", "replace")


def _drain_pipe(pipe, capture: _BoundedCapture) -> None:
    try:
        while True:
            chunk = pipe.read(PIPE_CHUNK_SIZE)
            if not chunk:
                break
            capture.feed(chunk)
    except (OSError, ValueError):
        # During timeout cleanup the pipe may be closed by the parent.
        pass
    finally:
        try:
            pipe.close()
        except Exception:
            pass


def _windows_task_creation_flags() -> int:
    """Create the task suspended until it is safely assigned to a Job Object."""
    new_group = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    no_window = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    suspended = int(getattr(subprocess, "CREATE_SUSPENDED", 0x00000004))
    # A CPU-heavy user script should yield to the desktop/UI when Windows schedules work.
    # This is a scheduling preference, not a hard CPU or memory quota.
    below_normal = int(getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000))
    return new_group | no_window | suspended | below_normal


def _assign_windows_job(proc: subprocess.Popen):
    """Assign a Windows task to a kill-on-close Job Object so browser children cannot leak."""
    if not _is_windows():
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _BasicLimitInformation(ctypes.Structure):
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
            _fields_ = [(name, ctypes.c_ulonglong) for name in
                        ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                         "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class _ExtendedLimitInformation(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BasicLimitInformation),
                ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                      ctypes.c_void_p, wintypes.DWORD]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        information = _ExtendedLimitInformation()
        # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE ensures all descendants are terminated
        # when this handler drops the job handle after the Python task finishes.
        information.BasicLimitInformation.LimitFlags = 0x2000
        if not kernel32.SetInformationJobObject(job, 9, ctypes.byref(information), ctypes.sizeof(information)):
            kernel32.CloseHandle(job)
            return None
        process_handle = kernel32.OpenProcess(0x0101, False, int(proc.pid))  # SET_QUOTA | TERMINATE
        if not process_handle:
            kernel32.CloseHandle(job)
            return None
        try:
            if not kernel32.AssignProcessToJobObject(job, process_handle):
                kernel32.CloseHandle(job)
                return None
        finally:
            kernel32.CloseHandle(process_handle)
        return job
    except Exception:
        # The caller must fail closed while the primary process is still suspended.
        return None


def _resume_windows_process(proc: subprocess.Popen) -> bool:
    """Resume the suspended primary thread only after Job Object assignment succeeds."""
    if not _is_windows():
        return True
    try:
        import ctypes
        from ctypes import wintypes

        class _ThreadEntry32(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ThreadID", wintypes.DWORD),
                ("th32OwnerProcessID", wintypes.DWORD),
                ("tpBasePri", wintypes.LONG),
                ("tpDeltaPri", wintypes.LONG),
                ("dwFlags", wintypes.DWORD),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel32.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ThreadEntry32)]
        kernel32.Thread32First.restype = wintypes.BOOL
        kernel32.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ThreadEntry32)]
        kernel32.Thread32Next.restype = wintypes.BOOL
        kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenThread.restype = wintypes.HANDLE
        kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
        kernel32.ResumeThread.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        snapshot = kernel32.CreateToolhelp32Snapshot(0x00000004, 0)  # TH32CS_SNAPTHREAD
        invalid_handle = ctypes.c_void_p(-1).value
        if not snapshot or snapshot == invalid_handle:
            return False
        try:
            entry = _ThreadEntry32()
            entry.dwSize = ctypes.sizeof(_ThreadEntry32)
            has_entry = bool(kernel32.Thread32First(snapshot, ctypes.byref(entry)))
            while has_entry:
                if int(entry.th32OwnerProcessID) == int(proc.pid):
                    thread = kernel32.OpenThread(0x0002, False, int(entry.th32ThreadID))  # THREAD_SUSPEND_RESUME
                    if thread:
                        try:
                            previous_count = int(kernel32.ResumeThread(thread))
                            return 0 < previous_count < 0xFFFFFFFF
                        finally:
                            kernel32.CloseHandle(thread)
                has_entry = bool(kernel32.Thread32Next(snapshot, ctypes.byref(entry)))
            return False
        finally:
            kernel32.CloseHandle(snapshot)
    except Exception:
        return False


def _discard_unstarted_windows_process(proc: subprocess.Popen, job_handle=None) -> None:
    """Kill a still-suspended process and close handles when safe launch fails."""
    if job_handle:
        _close_windows_job(job_handle)
    try:
        if proc.poll() is None:
            # The primary thread has not been resumed, so it cannot have spawned children.
            proc.kill()
    except Exception:
        pass
    try:
        proc.wait(timeout=2)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    for pipe in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
        try:
            if pipe and not pipe.closed:
                pipe.close()
        except Exception:
            pass


def _close_windows_job(handle) -> None:
    if not _is_windows() or not handle:
        return
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle(handle)
    except Exception:
        pass


def _kill_process_tree(proc: subprocess.Popen) -> None:
    """Terminate a task process tree, including descendants after the main task exits."""
    if _is_windows():
        # Job Object cleanup handles normal task completion. taskkill is the fallback
        # for timeout/cancel cases where Job Object assignment was unavailable.
        if proc.poll() is None:
            flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=5, check=False, creationflags=flags,
                )
            except Exception:
                pass
        return

    # The task runs in a new session. The process group can outlive its leader, so
    # clean it even if proc.poll() already reports the Python task as completed.
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except Exception:
        if proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
    try:
        time.sleep(0.15)
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except Exception:
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
    try:
        proc.wait(timeout=1)
    except Exception:
        pass


def _project_folder_name(project_domain: str | None) -> str:
    """Validate a domain before using it as a Desktop folder name."""
    raw = str(project_domain or "").strip()
    if not raw:
        return "Без_домена"
    try:
        parsed = urllib.parse.urlsplit(raw if "://" in raw else "https://" + raw)
        if parsed.username or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            return "Без_домена"
        host = (parsed.hostname or "").rstrip(".").encode("idna").decode("ascii").lower()
    except (UnicodeError, ValueError):
        return "Без_домена"
    labels = host.split(".") if host else []
    if not host or len(host) > 253 or any(not label or len(label) > 63 for label in labels):
        return "Без_домена"
    if not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels):
        return "Без_домена"
    return host


def _desktop_output_dir(project_domain: str | None = None) -> pathlib.Path | None:
    """Resolve Desktop/Chat_Результаты/<domain>, including OneDrive redirection.

    The folder is not created here. It is created only when a result is actually saved.
    """
    desktop: pathlib.Path | None = None
    if _is_windows():
        try:
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                raw, _kind = winreg.QueryValueEx(key, "Desktop")
            desktop = pathlib.Path(os.path.expandvars(str(raw))).expanduser()
        except Exception:
            candidates = (
                pathlib.Path.home() / "Desktop",
                pathlib.Path.home() / "Рабочий стол",
                pathlib.Path.home() / "OneDrive" / "Рабочий стол",
                pathlib.Path.home() / "OneDrive" / "Desktop",
            )
            desktop = next((item for item in candidates if item.is_dir()), None)
    else:
        try:
            xdg_file = pathlib.Path(os.environ.get("XDG_CONFIG_HOME", pathlib.Path.home() / ".config")) / "user-dirs.dirs"
            if xdg_file.is_file():
                for line in xdg_file.read_text(encoding="utf-8", errors="replace").splitlines():
                    match = re.match(r"\s*XDG_DESKTOP_DIR\s*=\s*(.+?)\s*$", line)
                    if match:
                        raw = match.group(1).strip().strip('"').replace("$HOME", str(pathlib.Path.home()))
                        desktop = pathlib.Path(os.path.expandvars(raw)).expanduser()
                        break
        except OSError:
            desktop = None
        if desktop is None:
            candidates = (pathlib.Path.home() / "Desktop", pathlib.Path.home() / "Рабочий стол")
            desktop = next((item for item in candidates if item.is_dir()), candidates[0])

    if desktop is None:
        return None

    base = desktop / "Chat_Результаты"
    candidate = base / _project_folder_name(project_domain)
    try:
        for path in (base, candidate):
            if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
                return None
        destination = candidate.resolve(strict=False)
        resolved_base = base.resolve(strict=False)
        if destination.parent != resolved_base:
            return None
        sandbox_root = BASE.resolve(strict=False)
        if (destination == sandbox_root or sandbox_root in destination.parents
                or resolved_base == sandbox_root or sandbox_root in resolved_base.parents):
            return None
        return destination
    except OSError:
        return None


def _prepare_desktop_output_dir(output_dir: pathlib.Path | None) -> pathlib.Path | None:
    """Create Chat_Результаты/<domain> safely before the worker starts."""
    if output_dir is None:
        return None
    try:
        base = output_dir.parent
        for path in (base, output_dir):
            if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
                return None
        base.mkdir(parents=True, exist_ok=True)
        if base.is_symlink() or getattr(base, "is_junction", lambda: False)():
            return None
        output_dir.mkdir(exist_ok=True)
        if output_dir.is_symlink() or getattr(output_dir, "is_junction", lambda: False)():
            return None
        return output_dir.resolve()
    except OSError:
        return None


def _guarded_runner_source(task_script: pathlib.Path, sandbox_root: pathlib.Path | str | None = None) -> str:
    """Build a runner that blocks normal Python file mutations inside SANDBOX_DIR.

    This is defense in depth, not an OS security boundary. Native APIs and external
    processes can bypass Python audit hooks; the model prompt also forbids such work.
    """
    sandbox_root = str(pathlib.Path(sandbox_root or BASE).resolve(strict=False))
    task_path = str(task_script.resolve(strict=False))
    return f'''import os as _os
import pathlib as _pathlib
import runpy as _runpy
import sys as _sys

_SANDBOX_ROOT = _pathlib.Path({sandbox_root!r}).resolve(strict=False)

def _inside_sandbox(_value):
    if not isinstance(_value, (str, bytes, _os.PathLike)):
        return False
    try:
        _raw = _pathlib.Path(_os.fsdecode(_value))
        _absolute = _pathlib.Path(_os.path.abspath(_raw))
        try:
            _resolved = _absolute.resolve(strict=False)
        except Exception:
            _resolved = _absolute
        return any(_path == _SANDBOX_ROOT or _SANDBOX_ROOT in _path.parents
                   for _path in (_absolute, _resolved))
    except Exception:
        return False

def _deny_sandbox_mutations(_event, _args):
    _paths = ()
    if _event == "open":
        _path = _args[0] if _args else None
        _mode = _args[1] if len(_args) > 1 else None
        _flags = _args[2] if len(_args) > 2 else 0
        _writes = isinstance(_mode, str) and any(_char in _mode for _char in "wax+")
        if isinstance(_flags, int):
            _write_flags = (_os.O_WRONLY | _os.O_RDWR | _os.O_CREAT |
                            _os.O_TRUNC | _os.O_APPEND)
            _writes = _writes or bool(_flags & _write_flags)
        if _writes and _inside_sandbox(_path):
            raise PermissionError("Запись в SANDBOX_DIR запрещена. Используй DEEPSEEKCHAT_OUTPUT_DIR на Рабочем столе.")
        return
    if _event in ("os.rename", "os.replace", "os.link", "os.symlink"):
        _paths = _args[:2]
    elif _event in ("os.mkdir", "os.remove", "os.rmdir", "os.chmod", "os.chown", "os.truncate", "os.utime"):
        _paths = _args[:1]
    elif _event.startswith("shutil."):
        _paths = _args[:2]
    if any(_inside_sandbox(_value) for _value in _paths):
        raise PermissionError("Изменение SANDBOX_DIR запрещено. Используй DEEPSEEKCHAT_OUTPUT_DIR на Рабочем столе.")

_sys.addaudithook(_deny_sandbox_mutations)
_runpy.run_path({task_path!r}, run_name="__main__")
'''


def _copy_outputs_to_desktop(work: pathlib.Path, output_dir: pathlib.Path | None) -> tuple[list[str], list[str]]:
    """Move task-created artifacts to Desktop results, never to sandbox job artifacts."""
    saved: list[str] = []
    warnings: list[str] = []
    try:
        candidates = sorted(work.iterdir(), key=lambda p: p.name.casefold())
    except OSError as exc:
        return saved, [f"не удалось перечислить временные результаты: {type(exc).__name__}: {exc}"]

    candidates = [p for p in candidates if p.name not in {"task.py", "runner.py"}]
    if not candidates:
        return saved, warnings
    if output_dir is None:
        return saved, [
            f"{p.name}: не сохранён; DEEPSEEKCHAT_OUTPUT_DIR недоступен. Временный файл будет удалён."
            for p in candidates[:MAX_OUTPUT_FILES]
        ]

    try:
        if output_dir.is_symlink() or getattr(output_dir, "is_junction", lambda: False)():
            return saved, ["папка Chat_Результаты/<домен> является ссылкой/junction; сохранение отменено"]
        output_dir.mkdir(parents=True, exist_ok=True)
        if not output_dir.is_dir():
            return saved, ["папка результатов не существует или не является каталогом"]
    except OSError as exc:
        return saved, [f"не удалось подготовить папку результатов: {type(exc).__name__}: {exc}"]

    total_bytes = 0
    for item in candidates:
        if len(saved) >= MAX_OUTPUT_FILES:
            warnings.append(f"достигнут лимит {MAX_OUTPUT_FILES} файлов; остальные временные результаты будут удалены")
            break
        try:
            info = item.lstat()
            if not stat.S_ISREG(info.st_mode):
                warnings.append(f"{item.name}: пропущен (не обычный файл или ссылка)")
                continue
            size = info.st_size
            if size > MAX_OUTPUT_FILE_BYTES:
                warnings.append(f"{item.name}: превышен лимит одного файла 50 МиБ; временный файл будет удалён")
                continue
            if total_bytes + size > MAX_OUTPUT_TOTAL_BYTES:
                warnings.append(f"{item.name}: превышен суммарный лимит результатов 100 МиБ; временный файл будет удалён")
                continue

            target = output_dir / item.name
            if target.exists() or target.is_symlink():
                stem, suffix = item.stem, item.suffix
                for number in range(2, 10000):
                    alternative = output_dir / f"{stem}_{number}{suffix}"
                    if not alternative.exists() and not alternative.is_symlink():
                        target = alternative
                        break
                else:
                    warnings.append(f"{item.name}: не удалось подобрать свободное имя")
                    continue
            shutil.copy2(item, target, follow_symlinks=False)
            saved.append(str(target))
            total_bytes += size
        except OSError as exc:
            warnings.append(f"{item.name}: ошибка сохранения {type(exc).__name__}: {exc}")
    return saved, warnings

def _copy_outputs(work: pathlib.Path, files_dir) -> tuple[list[str], list[str]]:
    """Legacy shared-client mode: copy bounded regular files to the per-job artifacts folder."""
    files: list[str] = []
    warnings: list[str] = []
    if not files_dir:
        return files, warnings

    destination = pathlib.Path(files_dir)
    try:
        if destination.is_symlink() or getattr(destination, "is_junction", lambda: False)():
            return files, ["каталог результатов является ссылкой/junction; экспорт отменён"]
        destination.mkdir(parents=True, exist_ok=True)
        if not destination.is_dir():
            return files, ["каталог результатов не является папкой; экспорт отменён"]
    except OSError as exc:
        return files, [f"не удалось создать папку результатов: {type(exc).__name__}: {exc}"]

    total_bytes = 0
    for item in sorted(work.iterdir(), key=lambda p: p.name.casefold()):
        if item.name in {"task.py", "runner.py"}:
            continue
        if len(files) >= MAX_OUTPUT_FILES:
            warnings.append(f"достигнут лимит {MAX_OUTPUT_FILES} файлов; остальные пропущены")
            break
        try:
            info = item.lstat()
            if not stat.S_ISREG(info.st_mode):
                warnings.append(f"{item.name}: пропущен (не обычный файл или ссылка)")
                continue
            size = info.st_size
            if size > MAX_OUTPUT_FILE_BYTES:
                warnings.append(f"{item.name}: {size} байт, превышен лимит одного файла 50 МиБ")
                continue
            if total_bytes + size > MAX_OUTPUT_TOTAL_BYTES:
                warnings.append(f"{item.name}: превышен суммарный лимит результатов 100 МиБ")
                continue
            target = destination / item.name
            if target.is_symlink() or target.exists():
                warnings.append(f"{item.name}: пропущен (имя результата уже занято)")
                continue
            shutil.copy2(item, target, follow_symlinks=False)
            files.append(item.name)
            total_bytes += size
        except OSError as exc:
            warnings.append(f"{item.name}: ошибка копирования {type(exc).__name__}: {exc}")
    return files, warnings


_TASK_ENV_ALLOWLIST = frozenset({
    "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "SYSTEMDRIVE",
    "HOMEDRIVE", "HOMEPATH", "USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA",
    "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "TEMP", "TMP", "TMPDIR",
    "LANG", "LC_ALL", "LC_CTYPE", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
})


def _portable_toolchain_paths() -> tuple[list[str], pathlib.Path | None, pathlib.Path | None]:
    """Return local tool directories without changing the Windows user's environment."""
    paths: list[str] = []
    node_dir = BASE / "node"
    node_exe = node_dir / "node.exe"
    npm_cli = node_dir / "node_modules" / "npm" / "bin" / "npm-cli.js"
    node_path = None
    if (node_exe.is_file() and npm_cli.is_file()
            and not node_exe.is_symlink() and not npm_cli.is_symlink()):
        node_path = node_dir
        paths.append(str(node_dir))

    git_root = BASE / "git"
    git_executable = None
    for relative in ("cmd/git.exe", "mingw64/bin/git.exe"):
        candidate = git_root / pathlib.Path(relative)
        if (candidate.is_file() and not candidate.is_symlink()
                and not bool(getattr(candidate, "is_junction", lambda: False)())):
            git_executable = candidate
            break
    npm_global = BASE / "npm-global"
    if node_path is not None and npm_global.is_dir():
        paths.append(str(npm_global))
    if git_executable is not None:
        for relative in ("cmd", "mingw64/bin", "usr/bin"):
            directory = git_root / pathlib.Path(relative)
            if (directory.is_dir() and not directory.is_symlink()
                    and not bool(getattr(directory, "is_junction", lambda: False)())):
                paths.append(str(directory))
    return paths, node_path, git_executable

def _build_task_environment(*, output_dir: pathlib.Path | None, protect_sandbox: bool,
                            full_access: bool = False,
                            handler_config_path: pathlib.Path | None = None) -> dict[str, str]:
    """Build the task environment.

    Full-access mode intentionally inherits the current Windows user's environment so
    requests/urllib, proxy settings, installed tools, SDKs and user-configured CLIs work.
    AppContainer mode keeps the minimal environment and the OS boundary.
    """
    env = (os.environ.copy() if full_access else
           {key: value for key, value in os.environ.items() if key.upper() in _TASK_ENV_ALLOWLIST})
    if full_access:
        # The compatibility worker is not an AppContainer client: do not accidentally
        # inherit a stale per-job pipe binding from a parent shell/environment.
        env.pop("DEEPSEEKCHAT_BROKER_PIPE", None)
        env.pop("DEEPSEEKCHAT_APPCONTAINER", None)
        env["DEEPSEEKCHAT_APP_CONTAINER_MODE"] = "off"
        env["DEEPSEEKCHAT_EXECUTION_MODE"] = "full_access"
    libs = BASE / "libs"
    python_paths = [str(BASE)]
    if libs.is_dir():
        python_paths.append(str(libs))
    if full_access:
        inherited_pythonpath = str(env.get("PYTHONPATH") or "").strip()
        if inherited_pythonpath:
            python_paths.extend(part for part in inherited_pythonpath.split(os.pathsep) if part)
    env.update({
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
        "PYTHONPATH": os.pathsep.join(python_paths),
        "SANDBOX_DIR": str(BASE),
    })
    if full_access:
        tool_paths, node_dir, git_executable = _portable_toolchain_paths()
        if tool_paths:
            inherited_path = str(env.get("PATH") or "")
            env["PATH"] = os.pathsep.join([*tool_paths, inherited_path])
        if node_dir is not None:
            env["CLOUD_AGENT_NODE_EXECUTABLE"] = str(node_dir / "node.exe")
            env["CLOUD_AGENT_NPM_CLI"] = str(node_dir / "node_modules" / "npm" / "bin" / "npm-cli.js")
            env["NPM_CONFIG_USERCONFIG"] = str(node_dir / "npmrc")
            env["NPM_CONFIG_GLOBALCONFIG"] = str(node_dir / "npm-global.npmrc")
            env["NPM_CONFIG_PREFIX"] = str(BASE / "npm-global")
            env["NPM_CONFIG_CACHE"] = str(BASE / "npm-cache")
        if git_executable is not None:
            env["CLOUD_AGENT_GIT_EXECUTABLE"] = str(git_executable)
            env["GIT_CONFIG_GLOBAL"] = str(BASE / "git-home" / ".gitconfig")
            env["GIT_TERMINAL_PROMPT"] = "0"
    if handler_config_path is not None:
        env["DEEPSEEKCHAT_HANDLER_CONFIG"] = str(handler_config_path)
    if protect_sandbox:
        env["DEEPSEEKCHAT_OUTPUT_DIR"] = str(output_dir) if output_dir is not None else ""
        env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run_in_appcontainer(code: str, timeout: int | float, files_dir, cancel_event, output_policy: str,
                         project_domain: str | None = None, handler_config: dict | None = None,
                         handler_config_error: str = "") -> dict:
    """Run a Windows task in a fresh offline AppContainer; never fall back to user token."""
    started = time.monotonic()
    host_work = pathlib.Path(tempfile.mkdtemp(prefix="sandbox_host_stage_"))
    output_dir = _prepare_desktop_output_dir(_desktop_output_dir(project_domain)) if output_policy == "desktop" else None
    report: dict = {
        "status": "error", "exit_code": None, "stdout": "", "stderr": "",
        "duration_sec": 0.0, "files": [], "files_skipped": [],
        "isolation": "windows_appcontainer",
    }
    try:
        handler_config_path = _write_handler_config(host_work, handler_config, handler_config_error)
        try:
            from deepseekchat_appcontainer_runner import run_appcontainer
        except ImportError:
            from appcontainer_runner import run_appcontainer

        outcome = run_appcontainer(
            code=str(code), timeout=float(timeout), cancel_event=cancel_event,
            runtime_source=BASE / "python", libs_source=BASE / "libs",
            sbx_source=BASE / "deepseekchat_appcontainer_sbx.py",
            ipc_source=BASE / "deepseekchat_appcontainer_sbx_ipc.py",
            site_config_path=handler_config_path or (BASE / "sbx_config.json"),
            runner_source_factory=lambda task, sandbox: _guarded_runner_source(task, sandbox),
            host_staging_dir=host_work, max_stream=MAX_STREAM,
            capture_factory=_BoundedCapture, max_output_files=MAX_OUTPUT_FILES,
            max_output_file_bytes=MAX_OUTPUT_FILE_BYTES,
            max_output_total_bytes=MAX_OUTPUT_TOTAL_BYTES,
        )
        report.update({
            "status": outcome.get("status", "error"),
            "exit_code": outcome.get("exit_code"),
            "stdout": _redact(str(outcome.get("stdout") or ""), _secrets(handler_config_path)),
            "stderr": _redact(str(outcome.get("stderr") or ""), _secrets(handler_config_path)),
            "duration_sec": float(outcome.get("duration_sec") or 0.0),
            "files_skipped": list(outcome.get("files_skipped") or []),
            "isolation": outcome.get("isolation", "windows_appcontainer"),
            "appcontainer_sid": outcome.get("appcontainer_sid"),
            "network_capabilities": outcome.get("network_capabilities", []),
            "job_kill_on_close": bool(outcome.get("job_kill_on_close")),
            "assigned_before_resume": bool(outcome.get("assigned_before_resume")),
            "cleanup_profile": bool(outcome.get("cleanup_profile")),
            "cleanup_package_data": bool(outcome.get("cleanup_package_data")),
            "broker": dict(outcome.get("broker") or {}),
        })
        if outcome.get("status") == "ok" and (not report["cleanup_profile"] or not report["cleanup_package_data"]):
            report["status"] = "error"
            report["stderr"] += "\nПрофиль AppContainer или его данные не удалось полностью удалить."

        if output_policy == "desktop":
            saved_files, warnings = _copy_outputs_to_desktop(host_work, output_dir)
            report["files"] = []
            report["saved_files"] = saved_files
            report["files_skipped"].extend(warnings)
            if saved_files:
                report["stdout"] += "\n[DeepSeekChat] Файлы сохранены в папку проекта Chat_Результаты на Рабочем столе:\n" + "\n".join(saved_files)
            if output_dir is not None:
                report["output_dir"] = str(output_dir)
        else:
            files, warnings = _copy_outputs(host_work, files_dir)
            report["files"] = files
            report["files_skipped"].extend(warnings)
        return report
    except Exception as exc:
        report["status"] = "worker_error"
        report["stderr"] = f"Не удалось безопасно запустить AppContainer worker: {type(exc).__name__}: {exc}"
        return report
    finally:
        report["duration_sec"] = max(float(report.get("duration_sec") or 0.0), round(time.monotonic() - started, 3))
        if "handler_config_path" in locals() and handler_config_path is not None:
            try:
                handler_config_path.unlink(missing_ok=True)
            except OSError:
                pass
        shutil.rmtree(host_work, ignore_errors=True)


def run(code: str, timeout: int | float = 30, files_dir=None, cancel_event=None,
        output_policy: str = "artifacts", isolation_mode: str | None = None,
        project_domain: str | None = None, handler_config: dict | None = None,
        handler_config_error: str = "") -> dict:
    """Run code in a temporary working directory and return a bounded JSON-safe report.

    The managed Windows service sets isolation_mode="required" and uses a fresh offline
    AppContainer plus a kill-on-close Job Object. Other platforms retain the compatibility
    subprocess runner. Stage 12F2-C enables read-only site/http via the authenticated
    per-job gateway; only the fixed, authenticated PHP handler endpoint is enabled for PHP.
    """
    output_policy = str(output_policy or "artifacts").strip().lower()
    if output_policy not in {"artifacts", "desktop"}:
        raise ValueError("output_policy must be 'artifacts' or 'desktop'")
    protect_sandbox = output_policy == "desktop"
    mode = str(isolation_mode if isolation_mode is not None else os.environ.get("DEEPSEEKCHAT_APP_CONTAINER_MODE", "off")).strip().lower()
    if mode not in {"off", "required"}:
        raise ValueError("isolation_mode must be 'off' or 'required'")
    if _is_windows() and mode == "required":
        # AppContainer errors are terminal; never retry this code under the user's token.
        return _run_in_appcontainer(code, timeout, files_dir, cancel_event, output_policy,
                                    project_domain, handler_config, handler_config_error)
    work = pathlib.Path(tempfile.mkdtemp(prefix="sandbox_"))
    handler_config_path = _write_handler_config(work, handler_config, handler_config_error)
    secrets = _secrets(handler_config_path)
    start = time.monotonic()
    report: dict = {
        "status": "error", "exit_code": None, "stdout": "", "stderr": "",
        "duration_sec": 0.0, "files": [], "files_skipped": [],
    }
    try:
        script = work / "task.py"
        script.write_text(str(code), encoding="utf-8")
        runner = work / "runner.py"
        output_dir = _prepare_desktop_output_dir(_desktop_output_dir(project_domain)) if protect_sandbox else None
        command_script = script
        if protect_sandbox:
            runner.write_text(_guarded_runner_source(script), encoding="utf-8")
            command_script = runner
        env = _build_task_environment(output_dir=output_dir, protect_sandbox=protect_sandbox,
                                      full_access=(mode == "off"),
                                      handler_config_path=handler_config_path)

        popen_kwargs = {
            "cwd": str(work), "env": env, "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "bufsize": 0,
        }
        if _is_windows():
            # Start suspended so untrusted code cannot spawn descendants before assignment
            # to the kill-on-close Job Object. No console is shown for service tasks.
            popen_kwargs["creationflags"] = _windows_task_creation_flags()
        else:
            popen_kwargs["start_new_session"] = True

        proc = None
        windows_job = None
        try:
            proc = subprocess.Popen([sys.executable, str(command_script)], **popen_kwargs)
            if _is_windows():
                windows_job = _assign_windows_job(proc)
                if not windows_job:
                    _discard_unstarted_windows_process(proc)
                    report["stderr"] = (
                        "Выполнение отменено: не удалось назначить Windows Job Object. "
                        "Python-код не запускался, чтобы не оставлять дочерние процессы без контроля."
                    )
                    return report
                if not _resume_windows_process(proc):
                    _discard_unstarted_windows_process(proc, windows_job)
                    windows_job = None
                    report["stderr"] = (
                        "Выполнение отменено: не удалось безопасно возобновить процесс после "
                        "назначения Windows Job Object."
                    )
                    return report
        except Exception as exc:
            if proc is not None and _is_windows():
                _discard_unstarted_windows_process(proc, windows_job)
                windows_job = None
            report["stderr"] = f"Не удалось безопасно запустить Python-задачу: {type(exc).__name__}: {exc}"
            return report

        stdout_capture = _BoundedCapture(MAX_STREAM)
        stderr_capture = _BoundedCapture(MAX_STREAM)
        readers = [
            threading.Thread(target=_drain_pipe, args=(proc.stdout, stdout_capture), daemon=True, name="SandboxStdout"),
            threading.Thread(target=_drain_pipe, args=(proc.stderr, stderr_capture), daemon=True, name="SandboxStderr"),
        ]
        for reader in readers:
            reader.start()

        timed_out = False
        cancelled = False
        deadline = time.monotonic() + max(0.01, float(timeout))
        try:
            while proc.poll() is None:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    _kill_process_tree(proc)
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    _kill_process_tree(proc)
                    break
                try:
                    proc.wait(timeout=min(0.25, remaining))
                except subprocess.TimeoutExpired:
                    continue
        finally:
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
            if _is_windows():
                _close_windows_job(windows_job)
                windows_job = None
            else:
                _kill_process_tree(proc)
            for reader in readers:
                reader.join(timeout=2)
            # A broken child should not strand reader threads forever.
            for pipe in (proc.stdout, proc.stderr):
                try:
                    if pipe and not pipe.closed:
                        pipe.close()
                except Exception:
                    pass
            for reader in readers:
                reader.join(timeout=0.5)

        report["status"] = "cancelled" if cancelled else ("timeout" if timed_out else ("ok" if proc.returncode == 0 else "error"))
        report["exit_code"] = None if (timed_out or cancelled) else proc.returncode
        report["stdout"] = stdout_capture.text()
        report["stderr"] = stderr_capture.text()
        if timed_out:
            report["stderr"] += f"\nПревышено время {timeout} сек.; дерево процессов задачи остановлено."
        if cancelled:
            report["stderr"] += "\nЗадание отменено клиентом общего сервиса; дерево процессов задачи остановлено."

        for key in ("stdout", "stderr"):
            report[key] = _redact(report[key], secrets)

        if protect_sandbox:
            saved_files, warnings = _copy_outputs_to_desktop(work, output_dir)
            # DeepSeekChat outputs never enter the sandbox job-artifact directory.
            report["files"] = []
            report["saved_files"] = saved_files
            report["files_skipped"] = warnings
            if saved_files:
                report["stdout"] += "\n[DeepSeekChat] Файлы сохранены в папку проекта Chat_Результаты на Рабочем столе:\n" + "\n".join(saved_files)
            if output_dir is not None:
                report["output_dir"] = str(output_dir)
        else:
            files, warnings = _copy_outputs(work, files_dir)
            report["files"] = files
            report["files_skipped"] = warnings
        return report
    finally:
        if "windows_job" in locals() and windows_job:
            _close_windows_job(windows_job)
            windows_job = None
        report["duration_sec"] = round(time.monotonic() - start, 3)
        if "handler_config_path" in locals() and handler_config_path is not None:
            try:
                handler_config_path.unlink(missing_ok=True)
            except OSError:
                pass
        shutil.rmtree(work, ignore_errors=True)
