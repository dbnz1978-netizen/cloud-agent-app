from __future__ import annotations

import base64
import logging
import os
import queue
import shutil
import subprocess
import threading
from typing import Any

LOG = logging.getLogger("cloud_agent.speech")


class SpeechNotifier:
    """Non-blocking Windows SAPI voice notifications using the built-in .NET speech engine."""

    DEFAULT_EVENTS = {
        "receive": True,
        "send": True,
        "receive_error": True,
        "send_error": True,
        "processing_error": True,
        "connection_error": True,
        "connection_restored": True,
    }

    def __init__(self, config: Any, process_supervisor=None):
        self.config = config
        self.process_supervisor = process_supervisor
        self._queue: queue.Queue[tuple[str, int, int] | None] = queue.Queue(maxsize=32)
        self._lock = threading.RLock()
        self._closed = False
        self._active_process: subprocess.Popen | None = None
        self._worker = threading.Thread(target=self._run, name="CloudAgentSpeech", daemon=True)
        self._worker.start()

    def _settings(self) -> dict:
        try:
            value = self.config.snapshot().get("speech", {})
            return value if isinstance(value, dict) else {}
        except Exception:
            LOG.debug("Could not read speech preferences", exc_info=True)
            return {}

    def notify(
        self,
        event: str,
        message: str,
        *,
        force: bool = False,
        volume_override: int | None = None,
        rate_override: int | None = None,
    ) -> None:
        if not message:
            return
        settings = self._settings()
        if not force:
            if not settings.get("enabled", True):
                return
            if not settings.get(event, self.DEFAULT_EVENTS.get(event, False)):
                return
        try:
            volume_source = settings.get("volume", 85) if volume_override is None else volume_override
            volume = max(0, min(100, int(volume_source)))
        except (TypeError, ValueError):
            volume = 85
        try:
            rate_source = settings.get("rate", 0) if rate_override is None else rate_override
            # Windows System.Speech accepts speech rates from -10 (slowest) to +10 (fastest).
            rate = max(-10, min(10, int(rate_source)))
        except (TypeError, ValueError):
            rate = 0
        with self._lock:
            if self._closed:
                return
            try:
                self._queue.put_nowait((str(message)[:500], volume, rate))
            except queue.Full:
                LOG.warning("Speech queue is full; notification was skipped: %s", event)

    def test(self, *, volume: int | None = None, rate: int | None = None) -> None:
        self.notify(
            "test",
            "Голосовые уведомления Cloud Agent работают.",
            force=True,
            volume_override=volume,
            rate_override=rate,
        )

    @staticmethod
    def _powershell_path() -> str | None:
        found = shutil.which("powershell.exe") or shutil.which("powershell")
        if found:
            return found
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        candidate = os.path.join(system_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
        return candidate if os.path.isfile(candidate) else None

    def _speak(self, message: str, volume: int, rate: int) -> None:
        if os.name != "nt":
            LOG.info("Voice notification skipped because Windows SAPI is unavailable: %s", message)
            return
        powershell = self._powershell_path()
        if not powershell:
            LOG.error("Windows PowerShell was not found; cannot use System.Speech.")
            return

        encoded_text = base64.b64encode(message.encode("utf-8")).decode("ascii")
        script = (
            "$ErrorActionPreference = 'Stop'; "
            "Add-Type -AssemblyName System.Speech; "
            "$voice = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            "try { "
            f"$voice.Volume = {volume}; $voice.Rate = {rate}; "
            f"$text = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{encoded_text}')); "
            "$voice.Speak($text); "
            "} finally { $voice.Dispose(); }"
        )
        encoded_script = base64.b64encode(script.encode("utf-16le")).decode("ascii")
        flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
        process: subprocess.Popen | None = None
        try:
            process = subprocess.Popen(
                [powershell, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded_script],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", creationflags=flags,
                start_new_session=(os.name != "nt"),
            )
            if self.process_supervisor is not None:
                self.process_supervisor.attach_subprocess(process)
            with self._lock:
                if self._closed:
                    process.terminate()
                    return
                self._active_process = process
            _stdout, stderr = process.communicate(timeout=25)
            if process.returncode:
                LOG.warning("Windows speech synthesis failed (%s): %s", process.returncode, (stderr or "").strip()[-1200:])
        except subprocess.TimeoutExpired:
            LOG.warning("Windows speech synthesis timed out; terminating the speech process.")
            if process is not None:
                try:
                    process.kill()
                    process.wait(timeout=2)
                except Exception:
                    LOG.debug("Could not terminate timed-out speech process", exc_info=True)
        except Exception:
            if process is not None and process.poll() is None:
                try:
                    process.terminate()
                    process.wait(timeout=2)
                except Exception:
                    try:
                        process.kill()
                    except Exception:
                        pass
            LOG.exception("Could not play Windows speech notification")
        finally:
            with self._lock:
                if self._active_process is process:
                    self._active_process = None

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                message, volume, rate = item
                self._speak(message, volume, rate)
            finally:
                self._queue.task_done()

    def close(self, timeout: float = 3.0) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            process = self._active_process
            if process is not None and process.poll() is None:
                try:
                    process.terminate()
                except OSError:
                    pass
            while True:
                try:
                    self._queue.get_nowait()
                    self._queue.task_done()
                except queue.Empty:
                    break
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass
        self._worker.join(timeout=max(0.0, timeout))
