"""Small standard-library client for the DeepSeekChat shared sandbox service.

Copy/import this module in another local application. The shared service must already
be running, normally started by DeepSeekChat once. This client only submits and polls jobs;
it never clears shared queues or shuts down the service when the client object is closed.
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

SERVICE_DIRNAME = ".deepseekchat_service"
TOKEN_NAME = ".deepseekchat_service_token"
SETTINGS_NAME = ".deepseekchat_service.json"
_JOB_RE = re.compile(r"^[0-9a-f]{32}$")
_CLIENT_RE = re.compile(r"^[A-Za-z0-9._-]{8,80}$")


class SharedSandboxError(RuntimeError):
    """Raised when the shared service rejects a request or a job fails to report."""


class SharedSandboxClient:
    def __init__(self, sandbox_root: str | Path, client_id: str | None = None):
        self.root = Path(sandbox_root).expanduser().resolve()
        try:
            self.settings = json.loads((self.root / SETTINGS_NAME).read_text(encoding="utf-8"))
            self.token = (self.root / TOKEN_NAME).read_text(encoding="ascii").strip()
        except OSError as exc:
            raise SharedSandboxError(
                "Не найдены настройки/токен общего сервиса. Сначала запусти DeepSeekChat и подключи общую песочницу."
            ) from exc
        self.host = "127.0.0.1"  # never connect to a non-loopback host
        self.port = max(1024, min(65535, int(self.settings.get("port", 18765))))
        self.client_id = client_id or ("client_" + uuid.uuid4().hex)
        if not _CLIENT_RE.fullmatch(self.client_id):
            raise ValueError("client_id должен содержать 8–80 символов: буквы, цифры, точка, подчёркивание или дефис.")
        if len(self.token) < 40:
            raise SharedSandboxError("Токен общего сервиса некорректен.")
        # Each live object owns a distinct leased session. Two apps can safely use
        # the same logical client_id without overwriting each other's presence.
        self.session_id = uuid.uuid4().hex
        self._closed = False
        self._heartbeat_stop = threading.Event()
        self._heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop, name=f"SharedSandboxHeartbeat-{self.session_id[:8]}", daemon=True
        )
        self._heartbeat_thread.start()

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def _request(self, method: str, path: str, payload: dict | None = None, timeout: float = 5) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "X-Client-ID": self.client_id,
            "Accept": "application/json",
        }
        if not self._closed or path.endswith("/unregister"):
            headers["X-Client-Session-ID"] = self.session_id
        if body is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        request = urllib.request.Request(self.base_url + path, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                result = json.loads(response.read(4 * 1024 * 1024).decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                data = json.loads(exc.read(64_000).decode("utf-8"))
            except Exception:
                data = {}
            raise SharedSandboxError(str(data.get("error") or f"Shared sandbox HTTP {exc.code}")) from exc
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise SharedSandboxError(f"Общий сервис недоступен: {type(exc).__name__}: {exc}") from exc
        if not isinstance(result, dict):
            raise SharedSandboxError("Общий сервис вернул некорректный ответ.")
        return result

    def _heartbeat_loop(self) -> None:
        # Retry through service starts/restarts. Lease expiry also covers a hard
        # process crash where close() cannot run.
        while not self._heartbeat_stop.is_set():
            try:
                self._request("POST", "/v1/clients/heartbeat", {}, timeout=2)
            except Exception:
                pass
            if self._heartbeat_stop.wait(5.0):
                return

    def close(self) -> None:
        """Release this client session without stopping the shared service globally."""
        self._closed = True
        self._heartbeat_stop.set()
        if self._heartbeat_thread.is_alive() and self._heartbeat_thread is not threading.current_thread():
            self._heartbeat_thread.join(timeout=2.5)
        try:
            self._request("POST", "/v1/clients/unregister", {}, timeout=2)
        except Exception:
            # Server-side lease expiration is the fallback for an unreachable service.
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def health(self, timeout: float = 2) -> dict[str, Any]:
        try:
            with urllib.request.urlopen(self.base_url + "/health", timeout=timeout) as response:
                data = json.loads(response.read(64_000).decode("utf-8"))
        except Exception as exc:
            raise SharedSandboxError(f"Общий сервис не запущен: {type(exc).__name__}: {exc}") from exc
        if not isinstance(data, dict) or data.get("ok") is not True:
            raise SharedSandboxError("Ответ проверки общего сервиса некорректен.")
        return data

    def submit(self, code: str, filename: str = "task.py", timeout_seconds: int = 180) -> str:
        if not isinstance(code, str) or not code.strip():
            raise ValueError("code должен содержать Python-код.")
        payload = {
            "code": code,
            "filename": Path(filename).name or "task.py",
            "timeout_seconds": max(10, min(1800, int(timeout_seconds))),
            "client_id": self.client_id,
        }
        response = self._request("POST", "/v1/jobs", payload, timeout=5)
        job_id = str((response.get("job") or {}).get("id") or "")
        if not _JOB_RE.fullmatch(job_id):
            raise SharedSandboxError("Сервис не вернул корректный ID задания.")
        return job_id

    def get(self, job_id: str) -> dict[str, Any]:
        self._validate_job(job_id)
        response = self._request("GET", f"/v1/jobs/{job_id}", timeout=5)
        job = response.get("job")
        if not isinstance(job, dict):
            raise SharedSandboxError("Сервис не вернул состояние задания.")
        return job

    def cancel(self, job_id: str) -> bool:
        self._validate_job(job_id)
        response = self._request("DELETE", f"/v1/jobs/{job_id}", timeout=5)
        return bool(response.get("ok"))

    def wait(self, job_id: str, timeout_seconds: int | None = None, poll_interval: float = 0.25) -> dict[str, Any]:
        self._validate_job(job_id)
        deadline = time.monotonic() + (max(10, int(timeout_seconds)) if timeout_seconds else 1860)
        while time.monotonic() < deadline:
            state = self.get(job_id)
            status = state.get("status")
            if status in ("completed", "failed", "cancelled"):
                report = state.get("report")
                if isinstance(report, dict):
                    return report
                raise SharedSandboxError(str(state.get("error") or f"Задание завершилось без отчёта ({status})."))
            if status == "interrupted":
                raise SharedSandboxError(str(state.get("error") or "Задание прервано перезапуском сервиса."))
            time.sleep(max(0.05, min(2.0, float(poll_interval))))
        try:
            self.cancel(job_id)
        except Exception:
            pass
        raise TimeoutError(f"Истекло время ожидания задания {job_id}.")

    def run(self, code: str, filename: str = "task.py", timeout_seconds: int = 180) -> tuple[dict[str, Any], str]:
        job_id = self.submit(code, filename=filename, timeout_seconds=timeout_seconds)
        return self.wait(job_id, timeout_seconds=max(10, int(timeout_seconds) + 45)), job_id

    def result_dir(self, job_id: str) -> Path:
        self._validate_job(job_id)
        return self.root / SERVICE_DIRNAME / "jobs" / job_id / "artifacts"

    @staticmethod
    def _validate_job(job_id: str) -> None:
        if not isinstance(job_id, str) or not _JOB_RE.fullmatch(job_id):
            raise ValueError("Некорректный ID задания.")
