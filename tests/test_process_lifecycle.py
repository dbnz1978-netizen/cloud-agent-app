from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest

from app.core.process_lifecycle import ChildProcessSupervisor


def test_supervisor_terminates_a_managed_process(tmp_path):
    supervisor = ChildProcessSupervisor()
    flags = {}
    if os.name != "nt":
        flags["start_new_session"] = True
    else:
        flags["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **flags,
    )
    try:
        supervisor.attach_subprocess(process)
        supervisor.terminate_all(recreate=True)
        assert process.wait(timeout=5) is not None
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        supervisor.close()


def test_supervisor_can_be_reused_after_agent_restart():
    supervisor = ChildProcessSupervisor()
    supervisor.terminate_all(recreate=True)
    assert supervisor.available
    supervisor.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object integration test")
def test_windows_job_object_kills_service_and_descendant(tmp_path):
    pid_file = tmp_path / "child.pid"
    supervisor = ChildProcessSupervisor()
    child_code = (
        "import subprocess,sys,time,pathlib; "
        "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid)); "
        "time.sleep(60)"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", child_code],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        supervisor.attach_subprocess(process)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not pid_file.exists():
            time.sleep(0.05)
        assert pid_file.exists(), "test child did not start"
        child_pid = int(pid_file.read_text())
        supervisor.close()
        process.wait(timeout=5)
        # A process that was in the same Job Object must have been terminated too.
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
            kernel32.CloseHandle.restype = wintypes.BOOL

            handle = kernel32.OpenProcess(0x1000, False, child_pid)
            if handle:
                try:
                    exit_code = wintypes.DWORD()
                    assert kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                    assert exit_code.value != 259, "descendant process is still active"
                finally:
                    kernel32.CloseHandle(handle)
            else:
                assert ctypes.get_last_error() == 87, "could not verify descendant process state"
        else:
            with pytest.raises(ProcessLookupError):
                os.kill(child_pid, 0)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        supervisor.close()


def test_supervisor_tracks_and_stops_a_speech_like_child_process(tmp_path):
    supervisor = ChildProcessSupervisor()
    flags = {"start_new_session": True} if os.name != "nt" else {
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)
    }
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        **flags,
    )
    try:
        supervisor.attach_subprocess(process)
        supervisor.close()
        assert process.wait(timeout=5) is not None
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def test_external_pid_handles_are_released_when_supervisor_closes():
    supervisor = ChildProcessSupervisor()
    assert hasattr(supervisor, "_external_handles")
    supervisor.close()
    assert supervisor._external_handles == {}


def test_windows_shutdown_waits_on_job_object_not_only_process_snapshot():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "app" / "core" / "process_lifecycle.py").read_text(encoding="utf-8")
    assert "kernel32.WaitForSingleObject(job, remaining_ms)" in source
    assert "also covers descendants" in source
