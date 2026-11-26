from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
import logging
import logging.handlers
import os
import re
import shutil
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Callable

from app.cloud_agent import APP_REPOSITORY, DEFAULT_BRANCH
from app.cloud_agent.github_client import GitHubClient, GitHubError
from app.cloud_agent.streams import resolve_runtime_streams, route_job_stream
from app.core.config import ConfigStore
from app.cloud_agent.resources import MAX_EXECUTOR_WORKERS, calculate_auto_worker_limit
from app.core.agents import resolve_agent_for_job, normalize_agent_records, validate_agent_public_text
from app.core.agent_workspace import agent_script_path, ensure_agent_workspace, build_agent_runner_code
from app.cloud_agent.agent_catalog import (
    AGENT_CATALOG_PATH, agent_instance_catalog_path, build_agent_catalog,
    build_agent_instance_catalog, is_current_agent_instance_catalog,
    is_managed_agent_catalog, is_managed_agent_instance_catalog,
    serialize_agent_catalog,
)
from app.core.paths import APP_ROOT, AGENTS_ROOT, CONTROL_PATH, JOBS_ROOT, LOG_PATH, SANDBOX_ROOT
from app.core.statistics import AgentStatistics
from app.cloud_agent.repository_locks import repository_write_lock
from app.core.process_lifecycle import ChildProcessSupervisor
from app.core.secret_store import unprotect_secret
from app.core.speech import SpeechNotifier
from app.sandbox.controller import SandboxController
from app.sandbox.bootstrap import read_saved_key

LOG = logging.getLogger("cloud_agent")
JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
MAX_JOB_BYTES = 900_000
MAX_RESULT_BYTES = 900_000
MAX_INPUT_FILE_BYTES = 50 * 1024 * 1024
MAX_INPUT_TOTAL_BYTES = 100 * 1024 * 1024
MAX_OUTPUT_FILE_BYTES = 50 * 1024 * 1024
MAX_OUTPUT_TOTAL_BYTES = 100 * 1024 * 1024
MAX_OUTPUT_FILES = 250


class JobClaimConflict(RuntimeError):
    """The inbox item was claimed elsewhere; this worker must not publish a failure."""


class _CombinedStopSignal:
    """Keep application shutdown and individual task cancellation distinguishable."""

    def __init__(self, global_event=None, *task_events):
        self.global_event = global_event
        self.task_events = tuple(event for event in task_events if event is not None)

    def is_set(self) -> bool:
        return bool(
            (self.global_event is not None and self.global_event.is_set())
            or self.is_task_cancelled()
        )

    def is_task_cancelled(self) -> bool:
        return any(bool(event.is_set()) for event in self.task_events)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")



def _redact_secret_values(value, secret_values: list[str]):
    """Recursively redact local secret values from anything returned to GitHub."""
    if isinstance(value, str):
        result = value
        for secret in secret_values:
            if secret:
                result = result.replace(secret, "[REDACTED]")
        return result
    if isinstance(value, list):
        return [_redact_secret_values(item, secret_values) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_secret_values(item, secret_values) for item in value)
    if isinstance(value, dict):
        return {
            _redact_secret_values(key, secret_values): _redact_secret_values(item, secret_values)
            for key, item in value.items()
        }
    return value



def _safe_job_id(value: object) -> str:
    result = str(value or "").strip()
    reserved = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
    if not JOB_ID_RE.fullmatch(result) or result.upper() in reserved:
        raise ValueError("job_id must be a safe Windows folder name containing letters, digits, dot, underscore or hyphen")
    return result


def _safe_filename(value: object) -> str:
    name = str(value or "").strip()
    invalid = (not name or name in {".", ".."} or "/" in name or "\\" in name
               or any(ch in name for ch in '<>:\"|?*') or any(ord(ch) < 32 for ch in name)
               or name.endswith((" ", ".")))
    reserved = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
    if invalid or name.split(".", 1)[0].upper() in reserved:
        raise ValueError(f"Invalid file name: {name!r}")
    if len(name) > 180:
        raise ValueError("File name is longer than 180 characters")
    return name


def _safe_input_path(value: object, job_id: str) -> str:
    raw = str(value or "").replace("\\", "/")
    parts = PurePosixPath(raw).parts
    prefix = ("uploads", job_id)
    if len(parts) < 3 or parts[:2] != prefix or any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"Input file must be stored below uploads/{job_id}/")
    return "/".join(parts)


def _safe_output_files(root: Path) -> tuple[list[tuple[str, Path, int]], list[str]]:
    files: list[tuple[str, Path, int]] = []
    skipped: list[str] = []
    total = 0
    if not root.exists():
        return files, skipped
    if root.is_symlink() or getattr(root, "is_junction", lambda: False)():
        return files, ["корневая папка результатов является ссылкой/junction"]
    if not root.is_dir():
        return files, ["путь результатов не является папкой"]
    for current, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(current)
        safe_dirs = []
        for name in dirnames:
            folder = base / name
            if folder.is_symlink() or getattr(folder, "is_junction", lambda: False)():
                skipped.append(f"{folder.name}: ссылка или junction пропущены")
            else:
                safe_dirs.append(name)
        dirnames[:] = safe_dirs
        for name in sorted(filenames, key=str.casefold):
            item = base / name
            try:
                info = item.lstat()
                if not item.is_file() or item.is_symlink() or not info:
                    skipped.append(f"{name}: не обычный файл")
                    continue
                relative = item.relative_to(root).as_posix()
                if any(part in {"", ".", ".."} for part in PurePosixPath(relative).parts):
                    skipped.append(f"{name}: недопустимый путь")
                    continue
                if len(files) >= MAX_OUTPUT_FILES:
                    skipped.append(f"Достигнут лимит {MAX_OUTPUT_FILES} файлов")
                    return files, skipped
                size = int(info.st_size)
                if size > MAX_OUTPUT_FILE_BYTES:
                    skipped.append(f"{relative}: превышен лимит 50 МиБ")
                    continue
                if total + size > MAX_OUTPUT_TOTAL_BYTES:
                    skipped.append(f"{relative}: превышен общий лимит 100 МиБ")
                    continue
                total += size
                files.append((relative, item, size))
            except OSError as exc:
                skipped.append(f"{name}: {type(exc).__name__}: {exc}")
    return files, skipped


class _RepositoryWriteGuard:
    """Serialize Git ref mutations from concurrent streams sharing one repo/branch."""
    def __init__(self, client, lock):
        self._client = client
        self._lock = lock

    def __getattr__(self, name):
        return getattr(self._client, name)

    def write_text(self, *args, **kwargs):
        with self._lock:
            return self._client.write_text(*args, **kwargs)

    def write_text_if_absent(self, *args, **kwargs):
        with self._lock:
            return self._client.write_text_if_absent(*args, **kwargs)

    def write_text_upsert(self, *args, **kwargs):
        with self._lock:
            return self._client.write_text_upsert(*args, **kwargs)

    def write_files(self, *args, **kwargs):
        with self._lock:
            return self._client.write_files(*args, **kwargs)

    def delete(self, *args, **kwargs):
        with self._lock:
            return self._client.delete(*args, **kwargs)


class CloudAgent:
    """Long-running GitHub queue consumer which executes Python in the local sandbox."""

    def __init__(self, config: ConfigStore | None = None, stop_event: threading.Event | None = None,
                 on_status: Callable[[str], None] | None = None,
                 process_supervisor: ChildProcessSupervisor | None = None,
                 speech: SpeechNotifier | None = None,
                 on_progress: Callable[[str, int, int, str], None] | None = None,
                 statistics: AgentStatistics | None = None,
                 on_task_update: Callable[[dict], None] | None = None):
        self.config = config or ConfigStore()
        self.stop_event = stop_event or threading.Event()
        self.on_status = on_status or (lambda _message: None)
        self.on_progress = on_progress or (lambda _phase, _current, _total, _detail: None)
        self.on_task_update = on_task_update or (lambda _event: None)
        self._task_lock = threading.RLock()
        self._task_events: dict[tuple[str, str], threading.Event] = {}
        self._task_metadata: dict[tuple[str, str], dict] = {}
        self._task_context = threading.local()
        self.session_id = uuid.uuid4().hex
        self.session_started_at = _utc_now()
        cloud_cfg = self.config.snapshot().get("cloud_agent", {})
        self.repository = ""
        self.branch = DEFAULT_BRANCH
        self.primary_token = ""
        self.github = None
        self._last_agent_catalog_revisions: dict[str, str] = {}
        self._stream_clients: list[GitHubClient] = []
        self.streams: list[dict] = []
        self.process_supervisor = process_supervisor
        self.speech = speech
        self.sandbox = SandboxController(
            self.config, on_log=lambda msg: LOG.info("Песочница: %s", msg),
            process_supervisor=process_supervisor,
        )
        self.poll_seconds = 5
        self.statistics = statistics or AgentStatistics()

    def _status(self, message: str) -> None:
        LOG.info(message)
        try:
            self.on_status(message)
        except Exception:
            LOG.debug("Status callback failed", exc_info=True)

    def _speak(self, event: str, message: str) -> None:
        notifier = getattr(self, "speech", None)
        if notifier is not None:
            notifier.notify(event, message)

    @staticmethod
    def _is_missing_github_file(error: Exception) -> bool:
        detail = str(error).casefold()
        return "not found" in detail or "http 404" in detail

    def _read_terminal_completion(self, client, job_id: str) -> dict | None:
        try:
            raw, _sha = client.read_text(f"completed/{job_id}.json")
        except GitHubError as exc:
            if self._is_missing_github_file(exc):
                return None
            raise
        try:
            marker = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if (
            isinstance(marker, dict)
            and str(marker.get("job_id") or "") == job_id
            and str(marker.get("status") or "").casefold() in {"completed", "failed", "cancelled"}
        ):
            return marker
        return None

    def _read_terminal_result(self, client, job_id: str) -> dict | None:
        try:
            raw, _sha = client.read_text(f"results/{job_id}.json")
        except GitHubError as exc:
            if self._is_missing_github_file(exc):
                return None
            raise
        try:
            result = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if (
            isinstance(result, dict)
            and str(result.get("job_id") or "") == job_id
            and str(result.get("status") or "").casefold() in {"completed", "failed", "cancelled"}
        ):
            return result
        return None

    def _delete_marker_if_present(
        self, client, path: str, message: str, *, expected_sha: str | None = None
    ) -> bool:
        try:
            _raw, current_sha = client.read_text(path)
        except GitHubError as exc:
            if self._is_missing_github_file(exc):
                return False
            raise
        if expected_sha is not None and current_sha != expected_sha:
            return False
        try:
            client.delete(path, current_sha, message)
        except GitHubError as exc:
            detail = str(exc).casefold()
            if "http 404" in detail or "http 409" in detail or "not found" in detail:
                return False
            raise
        return True

    def _cleanup_completed_job_markers(
        self, client, filename: str, *, inbox_sha: str | None, completed: dict
    ) -> None:
        job_id = filename[:-5] if filename.endswith(".json") else filename
        if inbox_sha:
            self._delete_marker_if_present(
                client, f"inbox/{filename}", f"Discard duplicate Cloud Agent job {job_id}",
                expected_sha=inbox_sha,
            )
        running_path = f"running/{filename}"
        try:
            raw_running, running_sha = client.read_text(running_path)
        except GitHubError as exc:
            if self._is_missing_github_file(exc):
                return
            raise
        try:
            running = json.loads(raw_running)
        except (TypeError, ValueError):
            running = {}
        if isinstance(running, dict) and running.get("job_id") not in (None, "", job_id):
            return
        completed_source = str(completed.get("source_sha") or "")
        running_source = str(running.get("source_sha") or "") if isinstance(running, dict) else ""
        if completed_source and running_source and completed_source != running_source:
            return
        try:
            client.delete(
                running_path, running_sha,
                f"Remove stale running marker for completed Cloud Agent job {job_id}",
            )
        except GitHubError as exc:
            detail = str(exc).casefold()
            if "http 404" in detail or "http 409" in detail or "not found" in detail:
                return
            raise

    def _progress(self, phase: str, current: int, total: int, detail: str = "") -> None:
        callback = getattr(self, "on_progress", None)
        if callback is not None:
            try:
                callback(str(phase), max(0, int(current)), max(0, int(total)), str(detail))
            except Exception:
                LOG.debug("Progress callback failed", exc_info=True)
        task_context = getattr(self, "_task_context", None)
        context = getattr(task_context, "data", None) or {}
        if context:
            phase_text = str(phase)
            if "Получение" in phase_text:
                state, direction = "downloading", "download"
            elif "Передача" in phase_text or "отправ" in phase_text.casefold():
                state, direction = "uploading", "upload"
            else:
                state, direction = "running", ""
            self._ensure_task_active()
            self._emit_task_update(
                "progress", stream=context.get("stream"), job_id=context.get("job_id", ""),
                state=state, stage=phase_text, detail=str(detail), direction=direction,
                current_bytes=max(0, int(current)), total_bytes=max(0, int(total)),
                local_active=True,
            )

    def _emit_task_update(self, event: str, *, stream: dict | None = None,
                          job_id: str = "", **fields) -> None:
        payload = {
            "event": str(event), "job_id": str(job_id or ""),
            "updated_at": _utc_now(), "worker_session_id": self.session_id,
        }
        if isinstance(stream, dict):
            payload.update({
                "stream_id": str(stream.get("id") or ""),
                "stream_name": str(stream.get("name") or stream.get("id") or "Рабочий поток"),
                "repository": str(stream.get("repository") or ""),
                "branch": str(stream.get("branch") or DEFAULT_BRANCH),
            })
        payload.update(fields)
        try:
            self.on_task_update(payload)
        except Exception:
            LOG.debug("Task update callback failed", exc_info=True)

    @staticmethod
    def _task_title(job: object, fallback: str) -> str:
        if not isinstance(job, dict):
            return fallback
        for key in ("title", "name", "summary"):
            value = str(job.get(key) or "").strip()
            if value:
                return value[:180]
        task = job.get("task")
        if isinstance(task, dict):
            for key in ("title", "description", "name", "operation"):
                value = str(task.get(key) or "").strip()
                if value:
                    return value[:180]
        tasks = job.get("tasks")
        if isinstance(tasks, list) and tasks and isinstance(tasks[0], dict):
            first = tasks[0]
            value = str(first.get("title") or first.get("description") or first.get("name") or "").strip()
            if value:
                return value[:180]
        description = str(job.get("description") or "").strip()
        if description:
            return description.splitlines()[0][:180]
        operation = str(job.get("operation") or "").strip()
        return operation[:180] if operation else fallback

    def _is_legacy_orphan_marker(self, marker: object) -> bool:
        """Recognize pre-session-ID markers created before this process started."""
        if not isinstance(marker, dict) or str(marker.get("worker_session_id") or "").strip():
            return False
        started_text = str(marker.get("started_at") or "").strip()
        session_text = str(getattr(self, "session_started_at", "") or "").strip()
        if not started_text or not session_text:
            return False
        try:
            started_at = datetime.fromisoformat(started_text.replace("Z", "+00:00"))
            session_started = datetime.fromisoformat(session_text.replace("Z", "+00:00"))
            if started_at.tzinfo is None:
                started_at = started_at.replace(tzinfo=timezone.utc)
            if session_started.tzinfo is None:
                session_started = session_started.replace(tzinfo=timezone.utc)
            return started_at.astimezone(timezone.utc) < (
                session_started.astimezone(timezone.utc) - timedelta(seconds=5)
            )
        except (TypeError, ValueError, OverflowError):
            return False

    @staticmethod
    def _safe_task_cache_key(value: object) -> str:
        text = str(value or "").strip()
        if not JOB_ID_RE.fullmatch(text):
            raise ValueError("Invalid task cache identifier")
        return text

    def _retry_cache_path(self, stream_id: str, job_id: str) -> Path:
        stream_key = self._safe_task_cache_key(stream_id)
        job_key = self._safe_task_cache_key(job_id)
        return JOBS_ROOT / "retry_cache" / stream_key / f"{job_key}.json"

    def _save_retry_cache(self, stream_id: str, job_id: str, job: dict,
                          *, retry_parent: str = "") -> None:
        try:
            path = self._retry_cache_path(stream_id, job_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            data = {
                "schema": "cloud-agent-retry-cache/v1", "stream_id": stream_id,
                "job_id": job_id, "retry_parent": str(retry_parent or ""),
                "saved_at": _utc_now(), "payload": job,
            }
            temporary = path.with_suffix(path.suffix + ".tmp")
            temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temporary, path)
        except Exception:
            LOG.warning("Could not save retry data for %s/%s", stream_id, job_id, exc_info=True)

    def _remove_retry_cache(self, stream_id: str, job_id: str) -> None:
        try:
            self._retry_cache_path(stream_id, job_id).unlink(missing_ok=True)
        except Exception:
            LOG.debug("Could not remove retry cache for %s/%s", stream_id, job_id, exc_info=True)

    def _ensure_task_active(self) -> None:
        task_context = getattr(self, "_task_context", None)
        context = getattr(task_context, "data", None) or {}
        cancel_event = context.get("cancel_event")
        preserve_on_close = bool(getattr(getattr(self, "sandbox", None), "_preserve_jobs_on_close", False))
        global_stop = bool(self.stop_event.is_set() and not preserve_on_close)
        if global_stop or (cancel_event is not None and cancel_event.is_set()):
            raise InterruptedError("Выполнение задания отменено пользователем.")

    def cancel_task(self, stream_id: str, job_id: str) -> bool:
        key = (str(stream_id or ""), str(job_id or ""))
        with self._task_lock:
            event = self._task_events.get(key)
            metadata = dict(self._task_metadata.get(key) or {})
            if event is None:
                return False
            event.set()
        self._emit_task_update(
            "cancel_requested", stream=metadata.get("stream"), job_id=job_id,
            state="cancelling", stage="Остановка задания…", local_active=True,
        )
        return True

    def forget_task(self, stream_id: str, job_id: str) -> bool:
        """Forget local retry metadata only; GitHub queue and result markers are retained."""
        self._remove_retry_cache(stream_id, job_id)
        self._emit_task_update("removed", stream={"id": stream_id}, job_id=job_id)
        return True

    def _find_stream(self, stream_id: str) -> dict:
        for stream in self.streams:
            if str(stream.get("id") or "") == str(stream_id or ""):
                return stream
        raise RuntimeError("Выбранный рабочий поток больше не подключён.")

    def remove_queued_task(self, stream_id: str, job_id: str) -> dict:
        """Remove only inbox JSON after confirming no running/result marker exists."""
        stream = self._find_stream(stream_id)
        safe_id = _safe_job_id(job_id)
        client = GitHubClient(stream["token"], stream["repository"], stream["branch"])
        try:
            with repository_write_lock(stream["repository"], stream["branch"]):
                inbox_path = f"inbox/{safe_id}.json"
                try:
                    raw, inbox_sha = client.read_text(inbox_path)
                except GitHubError as exc:
                    raise RuntimeError("Задание уже забрано из очереди или удалено. Обнови список.") from exc
                for marker in (f"running/{safe_id}.json", f"completed/{safe_id}.json", f"results/{safe_id}.json"):
                    try:
                        client.read_text(marker)
                    except GitHubError as exc:
                        if not self._is_missing_github_file(exc):
                            raise
                    else:
                        raise RuntimeError("У задания уже есть маркер выполнения или результат. Удаление запрещено.")
                payload = json.loads(raw)
                if not isinstance(payload, dict) or str(payload.get("job_id") or "") != safe_id:
                    raise RuntimeError("Идентификатор задания не совпадает с файлом очереди.")
                routed = str(payload.get("stream_id") or "")
                if routed and routed != stream_id:
                    raise RuntimeError("Задание принадлежит другому потоку; удаление запрещено.")
                client.delete(inbox_path, inbox_sha, f"Remove queued Cloud Agent job {safe_id}")
            self._remove_retry_cache(stream_id, safe_id)
            self._emit_task_update("removed", stream=stream, job_id=safe_id)
            return {"removed": True, "job_id": safe_id}
        finally:
            client.close()

    def inspect_task(self, stream_id: str, job_id: str) -> dict:
        """Read remote markers to reconcile a suspicious row without modifying GitHub."""
        stream = self._find_stream(stream_id)
        safe_id = _safe_job_id(job_id)
        client = GitHubClient(stream["token"], stream["repository"], stream["branch"])
        try:
            try:
                raw, _sha = client.read_text(f"completed/{safe_id}.json")
                completed = json.loads(raw)
                status = str(completed.get("status") or "").lower() if isinstance(completed, dict) else ""
                terminal_result = self._read_terminal_result(client, safe_id) if status in {"failed", "cancelled"} else None
                terminal_detail = str((terminal_result or {}).get("error") or "")
                terminal_finished_at = str(
                    (completed.get("finished_at") if isinstance(completed, dict) else "")
                    or (terminal_result or {}).get("finished_at") or ""
                )
                if status == "completed":
                    self._cleanup_completed_job_markers(
                        client, f"{safe_id}.json", inbox_sha=None, completed=completed,
                    )
                    self._emit_task_update("completed", stream=stream, job_id=safe_id, state="completed")
                elif status in {"failed", "cancelled"}:
                    try:
                        client.read_text(f"running/{safe_id}.json")
                    except GitHubError as running_exc:
                        if not self._is_missing_github_file(running_exc):
                            raise
                        self._emit_task_update(
                            status, stream=stream, job_id=safe_id, state=status,
                            stage="Получено подтверждение завершения",
                            detail=terminal_detail, finished_at=terminal_finished_at,
                            retry_available=self._retry_cache_path(stream_id, safe_id).is_file(),
                        )
                    else:
                        # A terminal result makes a matching running marker stale.
                        # Use the existing SHA-checked cleanup; never delete it blindly.
                        self._cleanup_completed_job_markers(
                            client, f"{safe_id}.json", inbox_sha=None, completed=completed,
                        )
                        try:
                            client.read_text(f"running/{safe_id}.json")
                        except GitHubError as running_exc:
                            if not self._is_missing_github_file(running_exc):
                                raise
                            self._emit_task_update(
                                status, stream=stream, job_id=safe_id, state=status,
                                stage="Подтверждение завершения получено, старый маркер очищен",
                                detail=terminal_detail, finished_at=terminal_finished_at,
                                retry_available=self._retry_cache_path(stream_id, safe_id).is_file(),
                            )
                        else:
                            self._emit_task_update(
                                "attention", stream=stream, job_id=safe_id, state="attention",
                                stage="Есть незакрытый running-маркер; повтор пока запрещён",
                                detail="Не удалось безопасно сверить или удалить старый маркер.",
                                retry_available=False, safe_to_retry=False,
                            )
                else:
                    self._emit_task_update("attention", stream=stream, job_id=safe_id,
                                           state="attention", stage="Неизвестный конечный статус")
                return {"status": status or "unknown"}
            except GitHubError as exc:
                if not self._is_missing_github_file(exc):
                    raise
            # A crash can happen after results/<id>.json is committed but before
            # completed/<id>.json. Repair only that missing acknowledgement first.
            existing_result = self._read_terminal_result(client, safe_id)
            if existing_result is not None:
                self._reject_inbox_job(
                    f"{safe_id}.json",
                    RuntimeError("Восстановление подтверждения ранее опубликованного результата."),
                    github=client, stream=stream,
                )
                try:
                    repaired_raw, _repaired_sha = client.read_text(f"completed/{safe_id}.json")
                    repaired = json.loads(repaired_raw)
                    repaired_status = str(repaired.get("status") or "").lower()
                except GitHubError as repaired_exc:
                    if not self._is_missing_github_file(repaired_exc):
                        raise
                    repaired_status = ""
                if repaired_status in {"completed", "failed", "cancelled"}:
                    try:
                        client.read_text(f"running/{safe_id}.json")
                    except GitHubError as running_exc:
                        if not self._is_missing_github_file(running_exc):
                            raise
                        if repaired_status == "completed":
                            self._emit_task_update("completed", stream=stream, job_id=safe_id, state="completed")
                        else:
                            self._emit_task_update(
                                repaired_status, stream=stream, job_id=safe_id, state=repaired_status,
                                stage="Подтверждение завершения восстановлено по результату",
                                detail=str(existing_result.get("error") or ""),
                                finished_at=str(repaired.get("finished_at") or existing_result.get("finished_at") or ""),
                                retry_available=self._retry_cache_path(stream_id, safe_id).is_file(),
                            )
                        return {"status": repaired_status, "recovered": True}
                    else:
                        self._emit_task_update(
                            "attention", stream=stream, job_id=safe_id, state="attention",
                            stage="Результат есть, но running-маркер ещё не очищен",
                            detail="Повтор заблокирован до безопасной очистки маркера.",
                            retry_available=False, safe_to_retry=False,
                        )
                        return {"status": "terminal_with_running_marker", "recovered": True}
            try:
                raw, _sha = client.read_text(f"running/{safe_id}.json")
                marker = json.loads(raw)
                local_active = (str(stream_id), safe_id) in self._task_events
                worker_session_id = str(marker.get("worker_session_id") or "")
                recovery_pending = False
                try:
                    result_raw, _result_sha = client.read_text(f"results/{safe_id}.json")
                    result = json.loads(result_raw)
                    recovery_pending = bool(
                        isinstance(result, dict)
                        and result.get("status") == "cancelled"
                        and str(result.get("error") or "").startswith(
                            "Зависший маркер сброшен пользователем после проверки старой сессии"
                        )
                        and result.get("recovery_id")
                    )
                except GitHubError as result_exc:
                    if not self._is_missing_github_file(result_exc):
                        raise
                can_reset = bool(
                    (
                        (worker_session_id and (worker_session_id != self.session_id or recovery_pending))
                        or self._is_legacy_orphan_marker(marker)
                    )
                    and not local_active
                )
                self._emit_task_update(
                    "attention", stream=stream, job_id=safe_id, state="attention",
                    stage="Остался маркер running; требуется проверить исполнителя",
                    started_at=str(marker.get("started_at") or ""),
                    worker_session_id=worker_session_id,
                    local_active=local_active, can_reset=can_reset,
                    retry_available=False, safe_to_retry=False,
                )
                return {"status": "running_marker", "local_active": local_active, "can_reset": can_reset}
            except GitHubError as exc:
                if not self._is_missing_github_file(exc):
                    raise
            try:
                raw, _sha = client.read_text(f"inbox/{safe_id}.json")
                job = json.loads(raw)
                self._emit_task_update(
                    "queued", stream=stream, job_id=safe_id, state="queued",
                    title=self._task_title(job, safe_id), stage="Задание находится в очереди",
                    queued_at=str(job.get("created_at") or ""),
                )
                return {"status": "queued"}
            except GitHubError as exc:
                if not self._is_missing_github_file(exc):
                    raise
            self._emit_task_update(
                "attention", stream=stream, job_id=safe_id, state="attention",
                stage="Не найдены inbox, running и completed маркеры",
                local_active=False, retry_available=False, safe_to_retry=False,
            )
            return {"status": "missing"}
        finally:
            client.close()

    def reset_orphan_task(self, stream_id: str, job_id: str) -> dict:
        """Explicitly close an orphan marker after a user confirms the old worker is gone.

        This does not kill a process on another computer. The UI requires explicit
        confirmation and the operation is idempotent if GitHub transiently fails.
        """
        stream = self._find_stream(stream_id)
        safe_id = _safe_job_id(job_id)
        if (str(stream_id), safe_id) in self._task_events:
            raise RuntimeError("У этого задания есть локальный исполнитель; используй «Остановить».")
        client = GitHubClient(stream["token"], stream["repository"], stream["branch"])
        try:
            with repository_write_lock(stream["repository"], stream["branch"]):
                try:
                    raw_running, running_sha = client.read_text(f"running/{safe_id}.json")
                except GitHubError as exc:
                    raise RuntimeError("Маркер running уже отсутствует. Сначала нажми «Проверить».") from exc
                marker = json.loads(raw_running)
                old_session = str(marker.get("worker_session_id") or "")
                legacy_orphan = self._is_legacy_orphan_marker(marker)
                if not old_session and not legacy_orphan:
                    raise RuntimeError(
                        "Старый маркер не содержит ID сессии или корректного времени запуска. "
                        "Автоматический сброс запрещён; сначала проверь его вручную."
                    )
                try:
                    client.read_text(f"inbox/{safe_id}.json")
                except GitHubError as exc:
                    if not self._is_missing_github_file(exc):
                        raise
                else:
                    raise RuntimeError("Для этого ID снова найден inbox. Сброс running-маркера запрещён.")

                # Reuse a result created by an earlier interrupted recovery attempt.
                # This makes recovery restartable without ever replacing a real result.
                recovery_id = ""
                try:
                    result_raw, _result_sha = client.read_text(f"results/{safe_id}.json")
                    saved_result = json.loads(result_raw)
                    if (
                        isinstance(saved_result, dict)
                        and saved_result.get("status") == "cancelled"
                        and str(saved_result.get("error") or "").startswith(
                            "Зависший маркер сброшен пользователем после проверки старой сессии"
                        )
                        and str(saved_result.get("recovery_id") or "")
                    ):
                        recovery_id = str(saved_result["recovery_id"])
                    else:
                        raise RuntimeError("Для задания уже существует результат. Он не будет заменён.")
                except GitHubError as exc:
                    if not self._is_missing_github_file(exc):
                        raise

                if old_session == self.session_id and not recovery_id:
                    raise RuntimeError(
                        "Маркер принадлежит текущей сессии и не является незавершённым восстановлением; сброс запрещён."
                    )
                if not old_session and not legacy_orphan and not recovery_id:
                    raise RuntimeError("Нельзя доказать, что старый исполнитель уже завершился; сброс запрещён.")

                finished_at = _utc_now()
                if not recovery_id:
                    recovery_id = uuid.uuid4().hex
                    result = {
                        "schema": "chat-cloud-result/v2", "job_id": safe_id,
                        "stream_id": str(stream_id), "stream_name": str(stream.get("name") or "Рабочий поток"),
                        "repository": str(stream.get("repository") or ""),
                        "branch": str(stream.get("branch") or DEFAULT_BRANCH),
                        "status": "cancelled",
                        "error": "Зависший маркер сброшен пользователем после проверки старой сессии Cloud Agent.",
                        "finished_at": finished_at, "output_files": [],
                        "recovery_id": recovery_id,
                    }
                    client.write_text_if_absent(
                        f"results/{safe_id}.json", json.dumps(result, ensure_ascii=False, indent=2),
                        f"Record manual recovery for Cloud Agent job {safe_id}",
                    )
                    result_raw, _result_sha = client.read_text(f"results/{safe_id}.json")
                    saved_result = json.loads(result_raw)
                    if str(saved_result.get("recovery_id") or "") != recovery_id:
                        raise RuntimeError("Для задания уже появился другой результат; running-маркер оставлен без изменений.")

                try:
                    completed_raw, _completed_sha = client.read_text(f"completed/{safe_id}.json")
                    saved_completed = json.loads(completed_raw)
                    if str(saved_completed.get("recovery_id") or "") != recovery_id:
                        raise RuntimeError("Для задания уже есть другое подтверждение завершения; running-маркер оставлен без изменений.")
                except GitHubError as exc:
                    if not self._is_missing_github_file(exc):
                        raise
                    completed = {
                        "job_id": safe_id, "stream_id": str(stream_id), "status": "cancelled",
                        "result_path": f"results/{safe_id}.json", "output_files": 0,
                        "finished_at": finished_at, "recovery_id": recovery_id,
                        "recovery_reason": "user_confirmed_orphaned_worker_session",
                    }
                    client.write_text_if_absent(
                        f"completed/{safe_id}.json", json.dumps(completed, ensure_ascii=False, indent=2),
                        f"Confirm manual recovery for Cloud Agent job {safe_id}",
                    )
                    completed_raw, _completed_sha = client.read_text(f"completed/{safe_id}.json")
                    saved_completed = json.loads(completed_raw)
                    if str(saved_completed.get("recovery_id") or "") != recovery_id:
                        raise RuntimeError("GitHub подтвердил другой конечный результат; running-маркер не удалён.")

                _verify_raw, verify_sha = client.read_text(f"running/{safe_id}.json")
                if verify_sha != running_sha:
                    raise RuntimeError("Маркер running изменился во время сброса; его удаление отменено.")
                client.delete(
                    f"running/{safe_id}.json", running_sha,
                    f"Remove user-confirmed orphan marker for Cloud Agent job {safe_id}",
                )
            retry_available = self._retry_cache_path(stream_id, safe_id).is_file()
            self._emit_task_update(
                "cancelled", stream=stream, job_id=safe_id, state="cancelled",
                stage="Старый маркер сброшен; задание завершено как остановленное",
                detail="Результаты и история сохранены. Повтор создаст новый ID.",
                local_active=False, retry_available=retry_available,
            )
            return {"status": "cancelled", "job_id": safe_id, "retry_available": retry_available}
        finally:
            client.close()

    def delete_orphan_task(self, stream_id: str, job_id: str) -> dict:
        """Permanently remove one confirmed orphaned or failed job and its scoped files.

        The branch update is one Git tree commit, so the queue cannot be left half-cleaned.
        Successful completions and jobs still in inbox are deliberately protected.
        """
        stream = self._find_stream(stream_id)
        safe_id = _safe_job_id(job_id)
        task_key = (str(stream_id), safe_id)
        client = GitHubClient(stream["token"], stream["repository"], stream["branch"])
        try:
            # Keep the global task lock short; repository_write_lock protects the
            # remote claim/cleanup transaction while other tasks remain responsive.
            with self._task_lock:
                if task_key in self._task_events:
                    raise RuntimeError("У этого задания ещё есть локальный исполнитель. Сначала останови его.")
            with repository_write_lock(stream["repository"], stream["branch"]):
                head_sha, entries = client.get_recursive_tree()
                if not head_sha:
                    raise RuntimeError("Рабочая ветка пуста; удалять нечего.")

                inbox_path = f"inbox/{safe_id}.json"
                if inbox_path in entries:
                    raise RuntimeError("Для этого ID снова найдено задание в inbox. Удаление запрещено.")

                running_path = f"running/{safe_id}.json"
                running_entry = entries.get(running_path)
                running_present = bool(running_entry and running_entry.get("type") == "blob")
                completed_path = f"completed/{safe_id}.json"
                completed_entry = entries.get(completed_path)
                completed_status = ""

                # A terminal marker may already exist because the executor finished
                # with a failure/cancellation before the Overview row was refreshed.
                # Reconcile the actual terminal status instead of rejecting every
                # completed marker as if it represented a successful result.
                if completed_entry:
                    raw_completed, completed_sha = client.read_text(completed_path)
                    if str(completed_entry.get("sha") or "") != completed_sha:
                        raise RuntimeError("Маркер completed изменился во время проверки. Обнови список и повтори.")
                    try:
                        completed = json.loads(raw_completed)
                    except (TypeError, ValueError) as exc:
                        raise RuntimeError("Маркер completed повреждён; безопасно определить статус не удалось.") from exc
                    if not isinstance(completed, dict):
                        raise RuntimeError("Содержимое completed-маркера имеет неверный формат.")
                    completed_job_id = str(completed.get("job_id") or "").strip()
                    if completed_job_id and completed_job_id != safe_id:
                        raise RuntimeError("ID внутри completed-маркера не совпадает с выбранным заданием.")
                    completed_stream_id = str(completed.get("stream_id") or "").strip()
                    if completed_stream_id and completed_stream_id != str(stream_id):
                        raise RuntimeError("completed-маркер принадлежит другому рабочему потоку.")
                    completed_status = str(completed.get("status") or "").strip().lower()
                    if completed_status == "completed":
                        raise RuntimeError(
                            "Задание уже успешно завершено. Нажми значок «i» в колонке «Действия», "
                            "чтобы обновить список. Успешный результат удалять нельзя."
                        )
                    if completed_status not in {"failed", "cancelled"}:
                        raise RuntimeError(
                            "У задания есть completed-маркер с неподдерживаемым конечным статусом. "
                            "Сначала нажми значок «i», чтобы сверить его состояние."
                        )

                if running_present:
                    raw_running, running_sha = client.read_text(running_path)
                    if str(running_entry.get("sha") or "") != running_sha:
                        raise RuntimeError("Маркер running изменился во время проверки. Обнови список и повтори.")
                    try:
                        marker = json.loads(raw_running)
                    except (TypeError, ValueError) as exc:
                        raise RuntimeError("Маркер running повреждён; безопасно определить задание не удалось.") from exc
                    if not isinstance(marker, dict):
                        raise RuntimeError("Содержимое running-маркера имеет неверный формат.")
                    marker_job_id = str(marker.get("job_id") or "").strip()
                    if marker_job_id and marker_job_id != safe_id:
                        raise RuntimeError("ID внутри running-маркера не совпадает с выбранным заданием.")
                    marker_stream_id = str(marker.get("stream_id") or "").strip()
                    if marker_stream_id and marker_stream_id != str(stream_id):
                        raise RuntimeError("Маркер принадлежит другому рабочему потоку; удаление запрещено.")

                    old_session = str(marker.get("worker_session_id") or "").strip()
                    legacy_orphan = self._is_legacy_orphan_marker(marker)
                    if old_session == self.session_id:
                        raise RuntimeError("Маркер принадлежит текущей сессии Cloud Agent. Удаление запрещено.")
                    if not old_session and not legacy_orphan and completed_status not in {"failed", "cancelled"}:
                        raise RuntimeError(
                            "Не удалось подтвердить, что маркер остался от старой сессии. "
                            "Без подтверждённого старого маркера удаление запрещено."
                        )
                elif completed_status not in {"failed", "cancelled"}:
                    raise RuntimeError(
                        "Не найден подтверждённый зависший или неуспешно завершённый маркер. "
                        "Нажми значок «i» в колонке «Действия», чтобы проверить задание."
                    )

                exact_paths = {
                    inbox_path, running_path,
                    f"results/{safe_id}.json", completed_path,
                }
                upload_prefix = f"uploads/{safe_id}/"
                artifact_prefix = f"artifacts/{safe_id}/"
                delete_paths = sorted(
                    path for path, entry in entries.items()
                    if entry.get("type") == "blob" and (
                        path in exact_paths
                        or path.startswith(upload_prefix)
                        or path.startswith(artifact_prefix)
                    )
                )
                if not delete_paths:
                    raise RuntimeError("У задания не найдено файлов для удаления; строка не была скрыта.")
                if not running_present and completed_path not in delete_paths:
                    raise RuntimeError("Не удалось включить конечный маркер в план удаления.")

                commit_result = client.commit_tree_changes(
                    {}, delete_paths,
                    f"Permanently delete orphaned or failed Cloud Agent job {safe_id}",
                    expected_head_sha=head_sha,
                )
                _verified_head, verified_entries = client.get_recursive_tree()
                remaining = [path for path in delete_paths if path in verified_entries]
                if remaining:
                    raise RuntimeError(
                        "GitHub не подтвердил полное удаление файлов задания. "
                        "Запись не будет скрыта; нажми значок «i» и повтори диагностику."
                    )

            self._remove_retry_cache(stream_id, safe_id)
            self._emit_task_update("removed", stream=stream, job_id=safe_id)
            return {
                "removed": True,
                "job_id": safe_id,
                "deleted_count": len(delete_paths),
                "commit": str(commit_result.get("commit") or ""),
            }
        finally:
            client.close()

    def retry_task(self, stream_id: str, job_id: str) -> dict:
        """Requeue a failed/cancelled job with a new ID and verified copies of input files."""
        stream = self._find_stream(stream_id)
        old_id = _safe_job_id(job_id)
        cache_path = self._retry_cache_path(stream_id, old_id)
        if not cache_path.is_file():
            raise RuntimeError("Локальная копия задания для повтора отсутствует. Без неё повтор небезопасен.")
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        if not isinstance(cache, dict) or not isinstance(cache.get("payload"), dict):
            raise RuntimeError("Локальная копия задания повреждена.")
        original_job = dict(cache["payload"])
        if str(original_job.get("job_id") or "") != old_id:
            raise RuntimeError("Идентификатор локальной копии задания не совпадает.")
        client = GitHubClient(stream["token"], stream["repository"], stream["branch"])
        try:
            try:
                raw, _sha = client.read_text(f"completed/{old_id}.json")
                completed = json.loads(raw)
            except GitHubError as exc:
                if self._is_missing_github_file(exc):
                    raise RuntimeError("GitHub ещё не подтвердил завершение предыдущей попытки; повтор запрещён.") from exc
                raise
            terminal_status = str(completed.get("status") or "").lower() if isinstance(completed, dict) else ""
            if terminal_status not in {"failed", "cancelled"}:
                raise RuntimeError("Повтор разрешён только после подтверждённой ошибки или отмены.")
            try:
                client.read_text(f"running/{old_id}.json")
            except GitHubError as exc:
                if not self._is_missing_github_file(exc):
                    raise
            else:
                raise RuntimeError("У предыдущей попытки всё ещё есть маркер running. Сначала проверь её состояние.")
            new_id = uuid.uuid4().hex
            retry_job = dict(original_job)
            retry_job["job_id"] = new_id
            retry_job["created_at"] = _utc_now()
            blobs: dict[str, bytes] = {}
            rewritten_inputs: list[dict] = []
            input_files = retry_job.get("input_files") or []
            if not isinstance(input_files, list) or len(input_files) > MAX_OUTPUT_FILES:
                raise RuntimeError("Список входных файлов не прошёл проверку.")
            for item in input_files:
                if not isinstance(item, dict):
                    raise RuntimeError("Описание входного файла повреждено.")
                old_path = _safe_input_path(item.get("path"), old_id)
                data = client.read_bytes(old_path, max_bytes=MAX_INPUT_FILE_BYTES)
                name = _safe_filename(item.get("name") or PurePosixPath(old_path).name)
                new_path = f"uploads/{new_id}/{name}"
                metadata = dict(item)
                metadata.update({
                    "name": name, "path": new_path, "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                })
                rewritten_inputs.append(metadata)
                blobs[new_path] = data
            retry_job["input_files"] = rewritten_inputs
            if blobs:
                client.write_files(blobs, f"Upload retry attachments for {new_id}")
            with repository_write_lock(stream["repository"], stream["branch"]):
                for marker in (f"inbox/{new_id}.json", f"running/{new_id}.json", f"completed/{new_id}.json"):
                    try:
                        client.read_text(marker)
                    except GitHubError as exc:
                        if not self._is_missing_github_file(exc):
                            raise
                    else:
                        raise RuntimeError("Коллизия ID нового задания; повтори действие.")
                client.write_text_if_absent(
                    f"inbox/{new_id}.json",
                    json.dumps(retry_job, ensure_ascii=False, indent=2),
                    f"Retry Cloud Agent job {old_id} as {new_id}",
                )
            self._save_retry_cache(stream_id, new_id, retry_job, retry_parent=old_id)
            self._emit_task_update(
                "queued", stream=stream, job_id=new_id, state="queued",
                title=self._task_title(retry_job, new_id), stage=f"Повтор задания {old_id}",
                retry_parent=old_id, attempt_of=old_id,
                queued_at=str(retry_job.get("created_at") or _utc_now()),
            )
            return {"queued": True, "job_id": new_id, "retry_of": old_id}
        finally:
            client.close()

    def _control(self) -> dict:
        try:
            data = json.loads(CONTROL_PATH.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _is_paused(self) -> bool:
        return bool(self._control().get("paused", False))

    def _is_stopped(self) -> bool:
        return self.stop_event.is_set() or bool(self._control().get("stop", False))

    def _ensure_layout(self, github: GitHubClient | None = None) -> None:
        client = github or self.github
        if client is None:
            raise RuntimeError("Для служебной операции не выбран GitHub-репозиторий потока.")
        for folder in ("inbox", "running", "completed", "results", "uploads", "artifacts"):
            marker = f"{folder}/.gitkeep"
            try:
                client.read_text(marker)
            except GitHubError as exc:
                if "not found" not in str(exc).lower():
                    raise
                client.write_text_if_absent(marker, "Cloud Agent managed directory.\n", f"Initialize {folder} directory")

    def _publish(self, path: str, data: dict, github: GitHubClient | None = None) -> None:
        client = github or self.github
        if client is None:
            raise RuntimeError("Для публикации результата не выбран GitHub-репозиторий потока.")
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        if len(payload.encode("utf-8")) > MAX_RESULT_BYTES:
            report = data.get("report") if isinstance(data.get("report"), dict) else {}
            report = dict(report)
            report["stdout"] = str(report.get("stdout") or "")[:80_000]
            report["stderr"] = str(report.get("stderr") or "")[:80_000]
            compact = dict(data)
            compact["report"] = report
            compact["result_truncated"] = True
            payload = json.dumps(compact, ensure_ascii=False, indent=2)
        client.write_text_upsert(path, payload, f"Cloud Agent result: {Path(path).name}")

    def _read_input_files(self, job_id: str, declarations: object, input_dir: Path, github: GitHubClient | None = None) -> list[dict]:
        client = github or self.github
        if client is None:
            raise RuntimeError("Для загрузки файлов не выбран GitHub-репозиторий потока.")
        if declarations is None:
            return []
        if not isinstance(declarations, list) or len(declarations) > MAX_OUTPUT_FILES:
            raise ValueError("input_files must be a list with at most 250 entries")
        input_dir.mkdir(parents=True, exist_ok=True)
        total = 0
        saved: list[dict] = []
        used_names: set[str] = set()
        declared_sizes: list[int | None] = []
        for item in declarations:
            if not isinstance(item, dict):
                raise ValueError("Each input_files entry must be an object")
            raw_size = item.get("size")
            declared_sizes.append(raw_size if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0 else None)
        all_sizes_known = all(size is not None for size in declared_sizes)
        expected_total = sum(size or 0 for size in declared_sizes) if all_sizes_known else 0
        completed_declared_bytes = 0
        if declarations:
            self._progress("Получение входных файлов", 0, expected_total, f"Файлов: 0/{len(declarations)}")

        for index, item in enumerate(declarations):
            if not isinstance(item, dict):
                raise ValueError("Each input_files entry must be an object")
            repo_path = _safe_input_path(item.get("path"), job_id)
            name = _safe_filename(item.get("name") or PurePosixPath(repo_path).name)
            if name.casefold() in used_names:
                raise ValueError(f"Duplicate input file name: {name}")
            used_names.add(name.casefold())
            declared_size = declared_sizes[index]
            detail = f"Файл {index + 1}/{len(declarations)} · {name}"

            def report_read_progress(received: int, response_total: int) -> None:
                if all_sizes_known:
                    self._progress("Получение входных файлов", completed_declared_bytes + received, expected_total, detail)
                elif response_total > 0:
                    self._progress("Получение входного файла", total + received, 0, detail)
                else:
                    self._progress("Получение входных файлов", total + received, 0, detail)

            data = client.read_bytes(
                repo_path, max_bytes=MAX_INPUT_FILE_BYTES, progress=report_read_progress
            )
            if declared_size is not None and len(data) != declared_size:
                raise ValueError(f"Input file size mismatch for {name}: expected {declared_size}, received {len(data)}")
            total += len(data)
            if total > MAX_INPUT_TOTAL_BYTES:
                raise ValueError("Total input files exceed 100 MiB")
            expected = str(item.get("sha256") or "").strip().lower()
            actual = hashlib.sha256(data).hexdigest()
            if expected and expected != actual:
                raise ValueError(f"SHA-256 mismatch for input file {name}")
            target = input_dir / name
            target.write_bytes(data)
            saved.append({"name": name, "size": len(data), "sha256": actual, "repository_path": repo_path})
            completed_declared_bytes += len(data)
            if all_sizes_known:
                self._progress("Получение входных файлов", completed_declared_bytes, expected_total, f"Файл {index + 1}/{len(declarations)} получен")
            else:
                self._progress("Получение входных файлов", total, 0, f"Файлов: {index + 1}/{len(declarations)}")
        return saved

    @staticmethod
    def _add_job_environment(code: str, job_id: str, input_dir: Path, output_dir: Path, stream: dict | None = None) -> str:
        active_stream = stream or {}
        env = {
            "CLOUD_AGENT_JOB_ID": job_id,
            "CLOUD_AGENT_INPUT_DIR": str(input_dir.resolve()),
            "CLOUD_AGENT_OUTPUT_DIR": str(output_dir.resolve()),
            "CLOUD_AGENT_STREAM_ID": str(active_stream.get("id") or "unknown"),
            "CLOUD_AGENT_STREAM_NAME": str(active_stream.get("name") or "Рабочий поток"),
            "CLOUD_AGENT_AGENT_ID": str(active_stream.get("agent_id") or ""),
            "CLOUD_AGENT_AGENT_NAME": str(active_stream.get("agent_name") or ""),
            "CLOUD_AGENT_AGENT_ROLE": str(active_stream.get("agent_role") or ""),
            "CLOUD_AGENT_REPOSITORY": str(active_stream.get("repository") or ""),
            "CLOUD_AGENT_BRANCH": str(active_stream.get("branch") or ""),
            "CLOUD_AGENT_BROWSER_PROFILE_DIR": str(active_stream.get("browser_profile_dir") or ""),
            "CLOUD_AGENT_SITE_URL": str(active_stream.get("site_url") or ""),
            "CLOUD_AGENT_PROJECT_DOMAIN": str(active_stream.get("project_domain") or ""),
            "CLOUD_AGENT_BROWSER_DOWNLOAD_DIR": str((output_dir / "downloads").resolve()),
        }
        lines = ["import os as _cloud_agent_os"]
        for key, value in env.items():
            lines.append(f"_cloud_agent_os.environ[{key!r}] = {value!r}")
        lines.append("del _cloud_agent_os")
        lines.append("")
        lines.append(str(code))
        return "\n".join(lines)


    @staticmethod
    def _build_json_task_runner_code(task_spec: dict) -> str:
        """Build the standard dispatcher launcher, without per-agent allowlists."""
        serialized = json.dumps(task_spec, ensure_ascii=False, separators=(",", ":"))
        literal = repr(serialized)
        lines = [
            "import json as _cloud_agent_json",
            "import os as _cloud_agent_os",
            "from pathlib import Path as _CloudAgentPath",
            "from deepseekchat_task_dispatcher import dispatch_many as _cloud_agent_dispatch",
            f"_cloud_agent_spec = _cloud_agent_json.loads({literal})",
            "_cloud_agent_result = _cloud_agent_dispatch(",
            "    _cloud_agent_spec,",
            "    input_root=_CloudAgentPath(_cloud_agent_os.environ['CLOUD_AGENT_INPUT_DIR']),",
            "    output_root=_CloudAgentPath(_cloud_agent_os.environ['CLOUD_AGENT_OUTPUT_DIR']),",
            ")",
            "print(_cloud_agent_json.dumps(_cloud_agent_result, ensure_ascii=False, separators=(',', ':')))",
            "if _cloud_agent_result.get('status') != 'completed':",
            "    raise SystemExit(2)",
        ]
        return "\n".join(lines)

    @staticmethod
    def _stage_sandbox_artifacts(source_dir: Path | None, output_dir: Path) -> list[str]:
        """Copy the sandbox service's per-job artifacts into this cloud job workspace."""
        if source_dir is None or not source_dir.exists():
            return []
        _files, warnings = _safe_output_files(source_dir)
        for relative, source, _size in _files:
            destination = output_dir / Path(*PurePosixPath(relative).parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists() or destination.is_symlink():
                warnings.append(f"{relative}: имя результата уже существует в рабочей папке")
                continue
            try:
                shutil.copy2(source, destination, follow_symlinks=False)
            except OSError as exc:
                warnings.append(f"{relative}: перенос из песочницы не удался: {type(exc).__name__}: {exc}")
        return warnings

    def _collect_and_upload_outputs(self, job_id: str, output_dir: Path, github: GitHubClient | None = None, secret_values: list[str] | None = None) -> tuple[list[dict], list[str]]:
        client = github or self.github
        if client is None:
            raise RuntimeError("Для передачи результатов не выбран GitHub-репозиторий потока.")
        candidates, skipped = _safe_output_files(output_dir)
        blobs: dict[str, bytes] = {}
        metadata: list[dict] = []
        hidden_values = [str(value) for value in (secret_values or []) if str(value)]
        for relative, local_path, size in candidates:
            try:
                data = local_path.read_bytes()
            except OSError as exc:
                skipped.append(f"{relative}: чтение не удалось: {type(exc).__name__}: {exc}")
                continue
            if any(value.encode("utf-8") in data for value in hidden_values):
                try:
                    sanitized = data.decode("utf-8")
                except UnicodeDecodeError:
                    skipped.append(f"{relative}: файл содержит секрет и не был отправлен (бинарный формат).")
                    continue
                for value in hidden_values:
                    sanitized = sanitized.replace(value, "[REDACTED]")
                data = sanitized.encode("utf-8")
                skipped.append(f"{relative}: секреты замаскированы перед отправкой файла.")
            repo_path = f"artifacts/{job_id}/{relative}"
            blobs[repo_path] = data
            metadata.append({
                "name": relative,
                "path": repo_path,
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            })
        if blobs:
            total_bytes = sum(len(data) for data in blobs.values())
            self._progress("Передача результатов в хранилище", 0, total_bytes, f"Файлов: {len(blobs)}")
            client.write_files(
                blobs,
                f"Cloud Agent artifacts for {job_id}",
                progress=lambda current, total, detail: self._progress(
                    "Передача результатов в хранилище", current, total,
                    f"{detail} · {len(blobs)} файл(ов)",
                ),
            )
        return metadata, skipped

    def _reject_inbox_job(self, filename: str, error: Exception, github: GitHubClient | None = None, stream: dict | None = None) -> None:
        """Publish a terminal failure for jobs rejected before normal processing starts."""
        client = github or self.github
        if client is None:
            raise RuntimeError("Для отклонения задания не выбран GitHub-репозиторий потока.")
        active_stream = stream or {
            "id": "legacy", "name": "Рабочий поток",
            "repository": getattr(client, "repository", ""),
            "branch": getattr(client, "branch", DEFAULT_BRANCH),
        }
        if not filename.endswith(".json"):
            return
        raw_job_id = filename[:-5]
        if not JOB_ID_RE.fullmatch(raw_job_id):
            return
        # A rejected Windows-reserved name may still be used in a repository path
        # to publish the failure record; it is never used for a local filesystem path.
        job_id = raw_job_id
        try:
            _inbox_raw, inbox_sha = client.read_text(f"inbox/{filename}")
        except GitHubError as exc:
            if self._is_missing_github_file(exc):
                inbox_sha = None
            else:
                raise
        terminal_marker = self._read_terminal_completion(client, job_id)
        if terminal_marker is not None:
            self._cleanup_completed_job_markers(
                client, filename, inbox_sha=inbox_sha, completed=terminal_marker,
            )
            self._status(
                f"Повторная обработка {job_id} остановлена: конечный результат уже опубликован."
            )
            return
        # The result can be committed just before a transient failure prevents
        # writing completed/<id>.json. Repair that acknowledgement instead of
        # replacing a successful result with a synthetic failure.
        existing_result = self._read_terminal_result(client, job_id)
        if existing_result is not None:
            completed_record = {
                "job_id": job_id,
                "status": existing_result["status"],
                "result_path": f"results/{job_id}.json",
                "output_files": len(existing_result.get("output_files") or []),
                "finished_at": existing_result.get("finished_at") or _utc_now(),
                "stream_id": str(existing_result.get("stream_id") or active_stream.get("id") or "unknown"),
                "source_sha": existing_result.get("source_sha") or inbox_sha,
            }
            self._publish(f"completed/{job_id}.json", completed_record, github=client)
            self._cleanup_completed_job_markers(
                client, filename, inbox_sha=inbox_sha, completed=completed_record,
            )
            self._status(
                f"Подтверждение завершения задания {job_id} восстановлено по ранее опубликованному результату."
            )
            return
        if not inbox_sha:
            self._status(
                f"Задание {job_id} уже отсутствует в inbox и не имеет конечного результата; "
                "другой исполнитель мог его забрать. Повторная публикация ошибки пропущена."
            )
            return
        self._speak("receive_error", "Не удалось принять задание из облака. Проверьте журнал Cloud Agent.")
        source_sha = inbox_sha
        finished_at = _utc_now()
        result = {
            "schema": "chat-cloud-result/v2",
            "job_id": job_id,
            "stream_id": str(active_stream.get("id") or "unknown"),
            "stream_name": str(active_stream.get("name") or "Рабочий поток"),
            "repository": str(active_stream.get("repository") or getattr(self, "repository", APP_REPOSITORY)),
            "branch": str(active_stream.get("branch") or getattr(self, "branch", DEFAULT_BRANCH)),
            "status": "failed",
            "error": f"{type(error).__name__}: {error}",
            "finished_at": finished_at,
            "source_sha": source_sha,
            "output_files": [],
        }
        # Publish both records before deleting queue markers. Safe upserts make
        # retries idempotent and preserve the current blob SHA on the Contents API.
        self._publish(f"results/{job_id}.json", result, github=client)
        completed_record = {
            "job_id": job_id,
            "status": "failed",
            "result_path": f"results/{job_id}.json",
            "output_files": 0,
            "finished_at": finished_at,
            "stream_id": str(active_stream.get("id") or "unknown"),
            "source_sha": source_sha,
        }
        self._publish(f"completed/{job_id}.json", completed_record, github=client)
        self.statistics.increment(sent=1, errors=1)
        self._cleanup_completed_job_markers(
            client, filename, inbox_sha=inbox_sha, completed=completed_record,
        )
        self._status(f"Задание {job_id}: failed; файлов результата: 0")

    def _process_job(self, entry: dict, stream: dict | None = None, github: GitHubClient | None = None) -> None:
        active_stream = stream or {
            "id": "legacy", "name": "Рабочий поток",
            "repository": getattr(github or self.github, "repository", ""),
            "branch": getattr(github or self.github, "branch", DEFAULT_BRANCH),
            "project_domain": "", "handler_config": {},
        }
        client = github or self.github
        if client is None:
            raise RuntimeError("Для выполнения задания не выбран GitHub-репозиторий потока.")
        filename = str(entry.get("name") or "")
        if not filename.endswith(".json"):
            return
        job_id = _safe_job_id(filename[:-5])
        source_path = f"inbox/{filename}"
        try:
            raw, source_sha = client.read_text(source_path)
        except GitHubError as exc:
            if self._is_missing_github_file(exc):
                raise JobClaimConflict(
                    f"Задание {job_id} уже забрано другим исполнителем; запуск пропущен."
                ) from exc
            raise
        terminal_marker = self._read_terminal_completion(client, job_id)
        if terminal_marker is not None:
            self._cleanup_completed_job_markers(
                client, filename, inbox_sha=source_sha, completed=terminal_marker,
            )
            self._status(
                f"Повторное задание {job_id} пропущено: для этого ID уже есть конечный результат."
            )
            return
        existing_result = self._read_terminal_result(client, job_id)
        if existing_result is not None:
            completed_record = {
                "job_id": job_id,
                "status": existing_result["status"],
                "result_path": f"results/{job_id}.json",
                "output_files": len(existing_result.get("output_files") or []),
                "finished_at": existing_result.get("finished_at") or _utc_now(),
                "stream_id": str(existing_result.get("stream_id") or active_stream.get("id") or "unknown"),
                "source_sha": existing_result.get("source_sha") or source_sha,
            }
            self._publish(f"completed/{job_id}.json", completed_record, github=client)
            self._cleanup_completed_job_markers(
                client, filename, inbox_sha=source_sha, completed=completed_record,
            )
            self._status(
                f"Подтверждение завершения задания {job_id} восстановлено; повторный запуск не требуется."
            )
            return
        if len(raw.encode("utf-8")) > MAX_JOB_BYTES:
            raise ValueError("Job JSON is larger than 900 KB")
        job = json.loads(raw)
        requested_stream_id = str(job.get("stream_id") or "").strip() if isinstance(job, dict) else ""
        active_stream_id = str(active_stream.get("id") or "unknown")
        legacy_aliases = {str(value) for value in (active_stream.get("legacy_ids") or [])}
        if requested_stream_id and requested_stream_id not in ({active_stream_id} | legacy_aliases):
            raise ValueError("stream_id в задании не совпадает с выбранным потоком.")
        if not isinstance(job, dict) or job.get("schema") not in {
            "chat-cloud-job/v1", "chat-cloud-job/v2", "chat-cloud-job/v3", "chat-cloud-job/v4"
        }:
            raise ValueError("Unsupported schema; expected chat-cloud-job/v1, v2, v3 or v4")
        if str(job.get("job_id") or "") != job_id:
            raise ValueError("job_id in JSON must match its filename")

        job_schema = str(job.get("schema") or "")
        operation = str(job.get("operation") or "")
        json_task_mode = job_schema == "chat-cloud-job/v3" and operation == "task"
        local_agent_mode = job_schema == "chat-cloud-job/v4" and operation == "agent"
        if local_agent_mode:
            cloud_config = self.config.snapshot().get("cloud_agent", {})
            local_installation_id = str(cloud_config.get("installation_id") or "").strip().lower()
            target_installation_id = str(job.get("installation_id") or "").strip().lower()
            if not re.fullmatch(r"[0-9a-f]{32}", target_installation_id):
                raise ValueError("Задание chat-cloud-job/v4 должно содержать installation_id из каталога выбранной установки.")
            if target_installation_id != local_installation_id:
                raise ValueError("Задание адресовано другой установке Cloud Agent; оно не может быть выполнено на этом компьютере.")
        secret_values: list[str] = []
        agent_profile = resolve_agent_for_job(
            self.config.snapshot().get("cloud_agent", {}),
            job.get("agent_id"),
            active_stream.get("id"),
            operation,
        )
        agent_metadata = ({
            "agent_id": agent_profile["id"],
            "agent_name": agent_profile["name"],
            "agent_role": agent_profile["role"],
        } if agent_profile else {})
        if json_task_mode:
            if "python_code" in job:
                raise ValueError("chat-cloud-job/v3 must not contain python_code; send task data only.")
            if ("task" in job) == ("tasks" in job):
                raise ValueError("JSON task job must contain exactly one of 'task' or 'tasks'.")
            task_spec = {"task": job["task"]} if "task" in job else {"tasks": job["tasks"]}
            if not isinstance(task_spec.get("task", task_spec.get("tasks")), (dict, list)):
                raise ValueError("task/tasks must be a JSON object or array.")
            configured_mode = str(self.config.snapshot().get("sandbox", {}).get("execution_mode") or "full_access").strip().lower()
            if configured_mode == "appcontainer":
                raise ValueError(
                    "JSON filesystem tasks currently require sandbox execution_mode='full_access'. "
                    "AppContainer does not expose arbitrary host paths to the task dispatcher."
                )
            code = self._build_json_task_runner_code(task_spec)
            task_filename = f"{job_id}_json_task.py"
        elif local_agent_mode:
            forbidden = {"python_code", "task", "tasks", "filename"} & set(job)
            if forbidden:
                raise ValueError("chat-cloud-job/v4 accepts agent_id and JSON parameters only; it never accepts Python source code.")
            parameters = job.get("parameters", {})
            if not isinstance(parameters, dict):
                raise ValueError("parameters for chat-cloud-job/v4 must be a JSON object.")
            if agent_profile is None:
                raise ValueError("chat-cloud-job/v4 requires a configured agent_id.")
            script_path = agent_script_path(agent_profile["id"])
            if script_path.is_symlink() or not script_path.is_file():
                raise FileNotFoundError(
                    f"Не найден локальный модуль агента {agent_profile['id']}: agents/{agent_profile['id']}/agent.py"
                )
            agent_secrets: dict[str, str] = {}
            for secret in agent_profile.get("secrets", []):
                secret_name = str(secret.get("name") or "")
                try:
                    secret_value = unprotect_secret(str(secret.get("reference") or ""))
                except Exception as exc:
                    raise RuntimeError(f"Не удалось получить локальный секрет {secret_name}.") from exc
                agent_secrets[secret_name] = secret_value
            secret_values = list(agent_secrets.values())
            serialized_parameters = json.dumps(parameters, ensure_ascii=False, sort_keys=True)
            if any(value and value in serialized_parameters for value in secret_values):
                raise ValueError(
                    "Параметры задания не должны содержать значения локальных секретов. "
                    "Передавай только имя секрета и обычные параметры запроса."
                )
            stream_id_for_paths = str(active_stream.get("id") or "unknown")
            local_workspace = JOBS_ROOT / "streams" / stream_id_for_paths / job_id
            safe_agent_stream = {
                key: active_stream.get(key)
                for key in ("id", "name", "repository", "branch", "site_url", "project_domain")
            }
            safe_agent_stream.update(agent_metadata)
            code = build_agent_runner_code(
                agent_profile["id"], parameters, agent_secrets,
                job_id=job_id,
                input_dir=str(local_workspace / "input"),
                output_dir=str(local_workspace / "output"),
                stream=safe_agent_stream,
            )
            task_filename = f"{job_id}_agent.py"
        else:
            if job_schema in {"chat-cloud-job/v3", "chat-cloud-job/v4"} or operation != "python":
                raise ValueError("Use schema v3/task for structured operations, v4/agent for a local agent, or v1/v2/python for legacy Python jobs.")
            code = job.get("python_code")
            if not isinstance(code, str) or not code.strip():
                raise ValueError("python_code is required for operation='python'")
            task_filename = str(job.get("filename") or f"{job_id}.py")
        if not self.config.snapshot().get("sandbox", {}).get("risk_acknowledged", False):
            raise RuntimeError("Execution risk has not been acknowledged in Cloud Agent settings")

        # Execution time is governed by the job request and the global
        # sandbox maximum, not by a redundant per-agent timeout setting.
        timeout = max(10, min(86400, int(job.get("timeout_seconds", 1800))))
        stream_id = str(active_stream.get("id") or "unknown")
        running_path = f"running/{filename}"
        claim_id = uuid.uuid4().hex
        running_payload = json.dumps({
            "job_id": job_id, "status": "running", "started_at": _utc_now(),
            "source_repository": str(active_stream.get("repository") or getattr(self, "repository", APP_REPOSITORY)),
            "source_branch": str(active_stream.get("branch") or getattr(self, "branch", DEFAULT_BRANCH)),
            "source_sha": source_sha, "stream_id": stream_id,
            "worker_session_id": self.session_id, "claim_id": claim_id,
            **agent_metadata,
        }, ensure_ascii=False, indent=2)
        # Re-read and claim under the same branch lock used by queue maintenance.
        # The create-only marker prevents an executor from overwriting an existing claim.
        with repository_write_lock(
            str(active_stream.get("repository") or getattr(self, "repository", APP_REPOSITORY)),
            str(active_stream.get("branch") or getattr(self, "branch", DEFAULT_BRANCH)),
        ):
            try:
                _fresh_raw, fresh_sha = client.read_text(source_path)
            except GitHubError as exc:
                raise JobClaimConflict(f"Задание {job_id} уже забрано из очереди.") from exc
            if fresh_sha != source_sha:
                raise JobClaimConflict(f"Задание {job_id} изменилось во время запуска; повторный захват запрещён.")
            try:
                client.read_text(running_path)
            except GitHubError as exc:
                if not self._is_missing_github_file(exc):
                    raise
            else:
                raise JobClaimConflict(f"У задания {job_id} уже есть маркер running; второй запуск запрещён.")
            client.write_text_if_absent(
                running_path, running_payload, f"Claim Cloud Agent job {job_id}",
            )
            marker_raw, marker_sha = client.read_text(running_path)
            marker = json.loads(marker_raw)
            if str(marker.get("claim_id") or "") != claim_id:
                raise JobClaimConflict(f"Задание {job_id} уже захвачено другим исполнителем.")
            try:
                client.delete(source_path, fresh_sha, f"Move Cloud Agent job {job_id} to running")
            except GitHubError as exc:
                try:
                    client.delete(running_path, marker_sha, f"Rollback incomplete claim for {job_id}")
                except Exception:
                    LOG.warning("Could not roll back incomplete running marker for %s", job_id, exc_info=True)
                detail = str(exc).casefold()
                if "http 404" in detail or "http 409" in detail or "not found" in detail:
                    raise JobClaimConflict(
                        f"Задание {job_id} уже забрал другой исполнитель; повторный запуск отменён."
                    ) from exc
                raise
        self.statistics.increment(accepted=1)
        cancel_event = threading.Event()
        task_key = (stream_id, job_id)
        with self._task_lock:
            self._task_events[task_key] = cancel_event
            self._task_metadata[task_key] = {"stream": active_stream, "title": self._task_title(job, job_id)}
        retry_parent = ""
        try:
            retry_cache = self._retry_cache_path(stream_id, job_id)
            if retry_cache.is_file():
                cached = json.loads(retry_cache.read_text(encoding="utf-8"))
                retry_parent = str(cached.get("retry_parent") or "") if isinstance(cached, dict) else ""
        except Exception:
            retry_parent = ""
        self._save_retry_cache(stream_id, job_id, job, retry_parent=retry_parent)
        self._task_context.data = {
            "stream": active_stream, "job_id": job_id,
            "cancel_event": cancel_event, "retry_parent": retry_parent,
        }
        self._emit_task_update(
            "started", stream=active_stream, job_id=job_id, state="running",
            title=self._task_title(job, job_id), stage="Получение входных файлов",
            started_at=_utc_now(), local_active=True,
        )
        workspace = JOBS_ROOT / "streams" / stream_id / job_id
        input_dir = workspace / "input"
        output_dir = workspace / "output"
        started = time.monotonic()
        local_sandbox_job_id: str | None = None
        phase = "receive"
        self._status(f"Выполняется задание: {job_id} — получение входных файлов…")
        try:
            if workspace.exists():
                shutil.rmtree(workspace, ignore_errors=True)
            input_dir.mkdir(parents=True, exist_ok=True)
            output_dir.mkdir(parents=True, exist_ok=True)
            sandbox_root = Path(getattr(self.sandbox, "root", JOBS_ROOT.parent / "sandbox"))
            profile_dir = sandbox_root / "browser_profiles" / stream_id
            profile_dir.mkdir(parents=True, exist_ok=True)
            active_stream["browser_profile_dir"] = str(profile_dir.resolve())
            (output_dir / "downloads").mkdir(parents=True, exist_ok=True)
            input_files = self._read_input_files(job_id, job.get("input_files", []), input_dir, github=client)
            self._ensure_task_active()
            if input_files:
                self._speak("receive", f"Получено новое задание. Входных файлов: {len(input_files)}. Начинаю обработку.")
            else:
                self._speak("receive", "Получено новое задание из облака. Начинаю обработку.")
            phase = "processing"
            if json_task_mode:
                phase_text = "запуск JSON-диспетчера в локальной песочнице…"
            elif local_agent_mode:
                phase_text = f"запуск локального модуля агента «{agent_profile['name']}»…"
            else:
                phase_text = "запуск локального сценария…"
            self._status(f"Выполняется задание: {job_id} — {phase_text}")
            execution_stream = dict(active_stream)
            execution_stream.update(agent_metadata)
            wrapped_code = self._add_job_environment(code, job_id, input_dir, output_dir, execution_stream)
            report, local_job_id = self.sandbox.run_code(
                wrapped_code,
                filename=task_filename,
                timeout_seconds=timeout,
                output_policy="artifacts",
                stop_event=_CombinedStopSignal(self.stop_event, cancel_event),
                project_domain=str(active_stream.get("project_domain") or ""),
                handler_config=dict(active_stream.get("handler_config") or {}),
                handler_config_error=str(active_stream.get("handler_config_error") or ""),
                on_state=lambda state: self._emit_task_update(
                    "heartbeat", stream=active_stream, job_id=job_id,
                    state="running", stage="Выполнение локального сценария",
                    detail=str(state.get("status") or "running") if isinstance(state, dict) else "",
                    local_active=True,
                ),
            )
            local_sandbox_job_id = local_job_id
            stage_warnings = self._stage_sandbox_artifacts(self.sandbox.result_dir(local_job_id), output_dir)
            phase = "send"
            self._status(f"Выполняется задание: {job_id} — сбор и передача результатов в хранилище…")
            output_files, output_warnings = self._collect_and_upload_outputs(
                job_id, output_dir, github=client, secret_values=secret_values
            )
            output_warnings = stage_warnings + output_warnings
            report = _redact_secret_values(report, secret_values)
            if isinstance(report, dict) and output_warnings:
                report_skipped = report.get("files_skipped")
                if not isinstance(report_skipped, list):
                    report_skipped = []
                    report["files_skipped"] = report_skipped
                report_skipped.extend(output_warnings)
            result_status = "completed" if report.get("status") == "ok" and report.get("exit_code") == 0 else "failed"
            if result_status == "failed":
                self._speak("processing_error", "Задание завершилось с ошибкой в песочнице.")
            result = {
                "schema": "chat-cloud-result/v2", "job_id": job_id,
                "stream_id": stream_id, "stream_name": str(active_stream.get("name") or "Рабочий поток"),
                **agent_metadata,
                "repository": str(active_stream.get("repository") or getattr(self, "repository", APP_REPOSITORY)), "branch": str(active_stream.get("branch") or getattr(self, "branch", DEFAULT_BRANCH)),
                "status": result_status, "local_sandbox_job_id": local_job_id,
                "duration_seconds": round(time.monotonic() - started, 3),
                "started_at": _utc_now(), "finished_at": _utc_now(),
                "source_sha": source_sha,
                "input_files": input_files, "output_files": output_files,
                "output_warnings": output_warnings,
                "report": report,
            }
        except Exception as exc:
            LOG.exception("Job %s failed during %s", job_id, phase)
            if phase == "receive":
                self._speak("receive_error", "Ошибка получения задания или входных файлов из облака.")
            elif phase == "send":
                self._speak("send_error", "Ошибка отправки файлов или отчёта в облако.")
            else:
                self._speak("processing_error", "Ошибка выполнения задания в локальной песочнице.")
            output_files: list[dict] = []
            output_warnings: list[str] = []
            try:
                output_files, output_warnings = self._collect_and_upload_outputs(
                    job_id, output_dir, github=client, secret_values=secret_values
                )
            except Exception:
                LOG.exception("Could not upload partial output files for %s", job_id)
            result = {
                "schema": "chat-cloud-result/v2", "job_id": job_id, "stream_id": stream_id,
                "stream_name": str(active_stream.get("name") or "Рабочий поток"),
                **agent_metadata,
                "repository": str(active_stream.get("repository") or getattr(self, "repository", APP_REPOSITORY)), "branch": str(active_stream.get("branch") or getattr(self, "branch", DEFAULT_BRANCH)),
                "status": "cancelled" if isinstance(exc, InterruptedError) else "failed",
                "error": _redact_secret_values(f"{type(exc).__name__}: {exc}", secret_values),
                "duration_seconds": round(time.monotonic() - started, 3),
                "finished_at": _utc_now(), "source_sha": source_sha,
                "output_files": output_files,
                "output_warnings": output_warnings,
            }
        finally:
            # The result directory belongs to the sandbox service; acknowledge only after
            # its files have been copied into the cloud workspace.
            if local_sandbox_job_id:
                try:
                    self.sandbox.cleanup_job(local_sandbox_job_id)
                except Exception:
                    LOG.warning("Could not acknowledge local sandbox job %s", local_sandbox_job_id, exc_info=True)
            # All files are uploaded (or recorded as failed) before removing local staging.
            shutil.rmtree(workspace, ignore_errors=True)

        try:
            self._status(f"Выполняется задание: {job_id} — публикация отчёта и подтверждения завершения…")
            self._publish(f"results/{job_id}.json", result, github=client)
            finished_at = _utc_now()
            self._publish(f"completed/{job_id}.json", {
                "job_id": job_id, "stream_id": stream_id, "status": result["status"],
                "source_sha": source_sha,
                **agent_metadata,
                "result_path": f"results/{job_id}.json",
                "output_files": len(result.get("output_files") or []),
                "finished_at": finished_at,
            }, github=client)
            self.statistics.increment(sent=1, errors=1 if result.get("status") != "completed" else 0)
        except Exception:
            self._speak("send_error", "Не удалось отправить отчёт о выполнении задания в облако.")
            raise
        try:
            self._cleanup_completed_job_markers(
                client, filename, inbox_sha=None,
                completed={"job_id": job_id, "source_sha": source_sha},
            )
        except Exception:
            LOG.warning("Could not remove running marker for %s", job_id, exc_info=True)
        if result.get("status") == "completed":
            self._remove_retry_cache(stream_id, job_id)
            retry_parent = str((getattr(self._task_context, "data", None) or {}).get("retry_parent") or "")
            if retry_parent:
                self._remove_retry_cache(stream_id, retry_parent)
            terminal_event = "completed"
        elif result.get("status") == "cancelled":
            terminal_event = "cancelled"
        else:
            terminal_event = "failed"
        self._emit_task_update(
            terminal_event, stream=active_stream, job_id=job_id,
            state=result.get("status"), title=self._task_title(job, job_id),
            stage=("Задание завершено" if terminal_event == "completed" else
                   "Задание остановлено" if terminal_event == "cancelled" else "Задание завершилось с ошибкой"),
            detail=str(result.get("error") or ""), local_active=False,
            finished_at=finished_at,
            retry_available=terminal_event in {"failed", "cancelled"},
        )
        if result.get("status") == "completed" and not result.get("output_warnings"):
            self._speak("send", "Результаты и отчёт успешно отправлены в облако.")
        else:
            self._speak("send", "Отчёт о выполнении отправлен в облако. Проверьте статус и замечания.")
        self._status(f"Задание {job_id}: {result['status']}; файлов результата: {len(result.get('output_files') or [])}")

    def _prepare_streams(self) -> list[dict]:
        cloud_cfg = self.config.snapshot().get("cloud_agent", {})
        main_handler = read_saved_key(SANDBOX_ROOT / "sbx_config.json")
        runtime_streams = resolve_runtime_streams(cloud_cfg, "", main_handler)
        available: list[dict] = []
        for stream in runtime_streams:
            client = None
            try:
                if stream.get("credential_error"):
                    raise RuntimeError(str(stream["credential_error"]))
                if not str(stream.get("token") or "").strip():
                    raise RuntimeError("Для этого потока не задан GitHub Token.")
                if not str(stream.get("repository") or "").strip():
                    raise RuntimeError("Для этого потока не задан GitHub-репозиторий.")
                client = GitHubClient(
                    stream["token"], stream["repository"],
                    str(stream.get("branch") or DEFAULT_BRANCH),
                )
                identity = client.verify()
                if not identity.get("private"):
                    raise RuntimeError("Репозиторий потока должен быть приватным.")
                if not identity.get("can_write"):
                    raise RuntimeError("Токен потока должен иметь Contents: Read and write.")
                if not stream.get("branch"):
                    stream["branch"] = str(identity.get("default_branch") or DEFAULT_BRANCH)
                    client.close()
                    client = GitHubClient(stream["token"], stream["repository"], stream["branch"])
                    identity = client.verify()
                    configured_streams = list(cloud_cfg.get("streams") or [])
                    updated_streams = []
                    for configured in configured_streams:
                        item = dict(configured)
                        if str(item.get("id") or "") == str(stream["id"]) and not str(item.get("branch") or "").strip():
                            item["branch"] = stream["branch"]
                        updated_streams.append(item)
                    if updated_streams != configured_streams:
                        self.config.save({"cloud_agent": {"streams": updated_streams}})
                        cloud_cfg["streams"] = updated_streams
                client.get_branch_head()
                self._ensure_layout(client)
                stream["client"] = client
                stream["identity"] = identity
                available.append(stream)
                self._stream_clients.append(client)
                client = None
                self._status(
                    f"Поток «{stream['name']}» подключён: "
                    f"{stream['repository']} / {stream['branch']}."
                )
            except Exception as exc:
                if client is not None:
                    try:
                        client.close()
                    except Exception:
                        pass
                LOG.exception("Stream %s could not connect", stream.get("id"))
                self._status(
                    f"Поток «{stream.get('name') or stream.get('id')}» недоступен: "
                    f"{type(exc).__name__}: {exc}"
                )
        if not available:
            raise RuntimeError("Нет ни одного доступного рабочего потока. Добавь поток с приватным GitHub-репозиторием и индивидуальным Token.")
        self.streams = available
        self._emit_task_update(
            "connections", connected=len(available),
            total=sum(1 for item in (cloud_cfg.get("streams") or []) if isinstance(item, dict) and item.get("enabled", True)),
        )
        self._restore_retry_cache()
        return available


    def _restore_retry_cache(self) -> None:
        """Restore unresolved task attempts from the local cache after an app restart."""
        for stream in self.streams:
            stream_id = str(stream.get("id") or "")
            try:
                folder = JOBS_ROOT / "retry_cache" / self._safe_task_cache_key(stream_id)
                for path in (sorted(folder.glob("*.json"))[:100] if folder.is_dir() else []):
                    try:
                        cached = json.loads(path.read_text(encoding="utf-8"))
                        job = cached.get("payload") if isinstance(cached, dict) else None
                        job_id = _safe_job_id(cached.get("job_id") or path.stem)
                        if not isinstance(job, dict) or str(job.get("job_id") or "") != job_id:
                            continue
                        try:
                            raw, _sha = stream["client"].read_text(f"completed/{job_id}.json")
                            completed = json.loads(raw)
                            status = str(completed.get("status") or "").lower()
                        except GitHubError as exc:
                            if not self._is_missing_github_file(exc):
                                raise
                            status = ""
                        if not status:
                            existing_result = self._read_terminal_result(stream["client"], job_id)
                            if existing_result is not None:
                                self._reject_inbox_job(
                                    f"{job_id}.json",
                                    RuntimeError("Восстановление подтверждения ранее опубликованного результата."),
                                    github=stream["client"], stream=stream,
                                )
                                try:
                                    repaired_raw, _repaired_sha = stream["client"].read_text(f"completed/{job_id}.json")
                                    repaired = json.loads(repaired_raw)
                                    status = str(repaired.get("status") or "").lower()
                                    completed = repaired
                                except GitHubError as repaired_exc:
                                    if not self._is_missing_github_file(repaired_exc):
                                        raise
                        if status == "completed":
                            self._cleanup_completed_job_markers(
                                stream["client"], f"{job_id}.json", inbox_sha=None, completed=completed,
                            )
                            self._remove_retry_cache(stream_id, job_id)
                            parent = str(cached.get("retry_parent") or "")
                            if parent:
                                self._remove_retry_cache(stream_id, parent)
                            continue
                        if status in {"failed", "cancelled"}:
                            try:
                                stream["client"].read_text(f"running/{job_id}.json")
                            except GitHubError as running_exc:
                                if not self._is_missing_github_file(running_exc):
                                    raise
                                event, stage, retryable, can_reset = (
                                    status, "Предыдущая попытка завершилась; можно повторить", True, False
                                )
                            else:
                                self._cleanup_completed_job_markers(
                                    stream["client"], f"{job_id}.json",
                                    inbox_sha=None, completed=completed,
                                )
                                try:
                                    stream["client"].read_text(f"running/{job_id}.json")
                                except GitHubError as running_exc:
                                    if not self._is_missing_github_file(running_exc):
                                        raise
                                    event, stage, retryable, can_reset = (
                                        status, "Старый маркер очищен; можно повторить", True, False
                                    )
                                else:
                                    event, stage, retryable, can_reset = (
                                        "attention", "Незакрытый running-маркер; повтор пока запрещён", False, False
                                    )
                        else:
                            event, stage, retryable, can_reset = (
                                "attention", "Предыдущая попытка не подтвердила завершение; сначала проверь состояние", False, False
                            )
                            try:
                                running_raw, _running_sha = stream["client"].read_text(f"running/{job_id}.json")
                                running = json.loads(running_raw)
                                old_session = str(running.get("worker_session_id") or "")
                                can_reset = bool(
                                    (old_session and old_session != self.session_id)
                                    or self._is_legacy_orphan_marker(running)
                                )
                                stage = (
                                    "Маркер running остался от предыдущей версии Cloud Agent"
                                    if not old_session and can_reset
                                    else "Маркер running остался от предыдущей сессии"
                                )
                            except GitHubError as marker_exc:
                                if not self._is_missing_github_file(marker_exc):
                                    raise
                                try:
                                    inbox_raw, _inbox_sha = stream["client"].read_text(f"inbox/{job_id}.json")
                                    event, stage = "queued", "Повтор ожидает запуска из inbox"
                                except GitHubError as inbox_exc:
                                    if not self._is_missing_github_file(inbox_exc):
                                        raise
                        terminal_result = (
                            self._read_terminal_result(stream["client"], job_id)
                            if status in {"failed", "cancelled"} else None
                        )
                        self._emit_task_update(
                            event, stream=stream, job_id=job_id, state=status or event,
                            title=self._task_title(job, job_id), stage=stage,
                            detail=str((terminal_result or {}).get("error") or "Восстановлено из локального кэша заданий"),
                            finished_at=str(
                                (completed.get("finished_at") if isinstance(completed, dict) else "")
                                or (terminal_result or {}).get("finished_at") or ""
                            ) if status in {"failed", "cancelled"} else "",
                            queued_at=str(job.get("created_at") or "") if event == "queued" else "",
                            retry_available=retryable, safe_to_retry=retryable,
                            can_reset=can_reset, local_active=False,
                            retry_parent=str(cached.get("retry_parent") or ""),
                        )
                    except Exception:
                        LOG.warning("Could not restore retry cache entry %s", path, exc_info=True)
                # Running markers left by older versions may not have a retry cache.
                # Show them as attention items but never clear them automatically.
                try:
                    for item in stream["client"].list_dir("running"):
                        marker_name = str(item.get("name") or "")
                        if not marker_name.endswith(".json"):
                            continue
                        marker_job_id = _safe_job_id(marker_name[:-5])
                        if self._retry_cache_path(stream_id, marker_job_id).is_file():
                            continue
                        marker_raw, _marker_sha = stream["client"].read_text(f"running/{marker_name}")
                        marker = json.loads(marker_raw)
                        terminal_marker = self._read_terminal_completion(stream["client"], marker_job_id)
                        if terminal_marker is not None:
                            self._cleanup_completed_job_markers(
                                stream["client"], marker_name, inbox_sha=None, completed=terminal_marker,
                            )
                            continue
                        old_session = str(marker.get("worker_session_id") or "")
                        self._emit_task_update(
                            "attention", stream=stream, job_id=marker_job_id,
                            state="attention",
                            title=self._task_title(marker, marker_job_id),
                            stage="Найден оставшийся маркер running",
                            detail="Сверь состояние исполнителя перед любым сбросом.",
                            local_active=False,
                            can_reset=bool(
                                (old_session and old_session != self.session_id)
                                or self._is_legacy_orphan_marker(marker)
                            ),
                            retry_available=False,
                        )
                except Exception:
                    LOG.warning("Could not inspect orphan running markers for stream %s", stream_id, exc_info=True)
            except Exception:
                LOG.warning("Could not scan retry cache for stream %s", stream_id, exc_info=True)

    def _sync_agent_catalog(self) -> bool:
        """Publish this installation's registry without overwriting other computers."""
        cloud_config = self.config.snapshot().get("cloud_agent", {})
        installation_id = str(cloud_config.get("installation_id") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{32}", installation_id):
            raise RuntimeError("Не задан уникальный ID установки Cloud Agent.")

        profiles = normalize_agent_records(cloud_config)
        publishable_profiles: list[dict] = []
        blocked_profiles: list[tuple[str, str]] = []
        for profile in profiles:
            try:
                local_values = [
                    unprotect_secret(str(item.get("reference") or ""))
                    for item in profile.get("secrets", [])
                ]
                validate_agent_public_text(profile, local_values)
                ensure_agent_workspace(profile["id"])
            except Exception as exc:
                # A damaged secret or local workspace for one profile must not
                # prevent unrelated, healthy agents from being advertised.
                blocked_profiles.append((
                    profile["id"],
                    f"{type(exc).__name__}: {exc}",
                ))
                continue
            publishable_profiles.append(profile)

        catalog_config = dict(cloud_config)
        catalog_config["agents"] = publishable_profiles
        instance_catalog = build_agent_instance_catalog(
            catalog_config, installation_id, updated_at=_utc_now()
        )
        instance_path = agent_instance_catalog_path(installation_id)

        streams = list(getattr(self, "streams", []) or [])
        seen: set[str] = set()
        changed = False
        published = 0
        current_count = 0
        conflicts = 0
        errors = 0
        confirmed_at = ""
        for stream in streams:
            client = stream.get("client")
            if client is None:
                continue
            repository = str(stream.get("repository") or getattr(client, "repository", ""))
            branch = str(stream.get("branch") or getattr(client, "branch", DEFAULT_BRANCH))
            key = f"{repository.casefold()}@{branch.casefold()}"
            if key in seen:
                continue
            seen.add(key)
            guarded = self._guard_repository_writes(client, {
                "repository": repository,
                "branch": branch,
            })
            try:
                # Each installation owns one stable path. Other computers publish
                # different paths, so concurrent updates cannot erase each other.
                try:
                    current, sha = guarded.read_text(instance_path)
                except GitHubError as exc:
                    if "not found" not in str(exc).lower():
                        raise
                    current, sha = None, None

                if current is not None and not is_managed_agent_instance_catalog(current, installation_id):
                    conflicts += 1
                    self._status(
                        f"Каталог установки {installation_id[:8]} в {repository}/{instance_path} "
                        "не распознан как файл Cloud Agent. Он оставлен без изменений."
                    )
                    continue

                if current is not None and is_current_agent_instance_catalog(current, instance_catalog):
                    current_count += 1
                    confirmed_at = max(
                        confirmed_at,
                        str(json.loads(current).get("updated_at") or ""),
                    )
                else:
                    instance_catalog["updated_at"] = _utc_now()
                    confirmed_at = max(confirmed_at, instance_catalog["updated_at"])
                    payload, _revision = serialize_agent_catalog(instance_catalog)
                    guarded.write_text(
                        instance_path,
                        payload,
                        "Cloud Agent: update installation agent catalog",
                        sha=sha,
                    )
                    changed = True
                    published += 1

                # Retire the former shared catalog. It is only cleared when it is
                # a recognized Cloud Agent file; an unrelated user file is untouched.
                try:
                    legacy_content, legacy_sha = guarded.read_text(AGENT_CATALOG_PATH)
                except GitHubError as exc:
                    if "not found" not in str(exc).lower():
                        raise
                    legacy_content, legacy_sha = None, None
                if legacy_content is not None:
                    if not is_managed_agent_catalog(legacy_content):
                        conflicts += 1
                        self._status(
                            f"Старый файл {repository}/{AGENT_CATALOG_PATH} не распознан как каталог Cloud Agent "
                            "и оставлен без изменений."
                        )
                    else:
                        legacy_document = json.loads(legacy_content)
                        if legacy_document.get("agents"):
                            empty_catalog = build_agent_catalog({"agents": []})
                            empty_payload, _empty_revision = serialize_agent_catalog(empty_catalog)
                            guarded.write_text(
                                AGENT_CATALOG_PATH,
                                empty_payload,
                                "Cloud Agent: retire shared agent catalog",
                                sha=legacy_sha,
                            )
                            changed = True
            except Exception as exc:
                errors += 1
                LOG.exception(
                    "Could not publish agent instance catalog to %s/%s",
                    repository,
                    branch,
                )
                self._status(
                    f"Не удалось синхронизировать агентов в {repository}/{branch}: "
                    f"{type(exc).__name__}: {exc}"
                )

        if changed or conflicts or errors or blocked_profiles:
            message = (
                f"Каталог установки {installation_id[:8]}: опубликовано {published}, "
                f"без изменений {current_count}, конфликтов {conflicts}, ошибок {errors}; "
                f"включено локально: {sum(1 for item in profiles if item['enabled'])}; "
                f"не опубликовано из-за локальной проверки: {len(blocked_profiles)}."
            )
            if blocked_profiles:
                details = "; ".join(
                    f"{agent_id}: {error}"
                    for agent_id, error in blocked_profiles[:5]
                )
                if len(blocked_profiles) > 5:
                    details += f"; и ещё {len(blocked_profiles) - 5}"
                message += " Проблемные профили: " + details
            self._status(message)

        sync_state = "error" if errors or conflicts else ("warning" if blocked_profiles else "synced")
        save_config = getattr(self.config, "save", None)
        if callable(save_config):
            cloud_state = self.config.snapshot().get("cloud_agent", {})
            sync_patch = {
                "agent_catalog_sync_status": sync_state,
                "agent_catalog_sync_message": (
                    "Не удалось синхронизировать каталог" if sync_state == "error"
                    else "Часть профилей не опубликована из-за локальных проверок" if sync_state == "warning"
                    else "Каталог установки синхронизирован"
                ),
            }
            if confirmed_at:
                sync_patch["agent_catalog_sync_at"] = confirmed_at
            if any(cloud_state.get(key) != value for key, value in sync_patch.items()):
                save_config({"cloud_agent": sync_patch})
        return changed

    def _guard_repository_writes(self, client: GitHubClient, stream: dict):
        repository = str(stream.get("repository") or getattr(self, "repository", APP_REPOSITORY))
        branch = str(stream.get("branch") or getattr(self, "branch", DEFAULT_BRANCH))
        return _RepositoryWriteGuard(client, repository_write_lock(repository, branch))

    def _run_stream_job(self, entry: dict, stream: dict) -> None:
        client = None
        filename = str(entry.get("name") or "")
        try:
            client = GitHubClient(stream["token"], stream["repository"], stream["branch"])
            guarded = self._guard_repository_writes(client, stream)
            self._process_job(entry, stream=stream, github=guarded)
        except JobClaimConflict as exc:
            LOG.info("Skipped duplicate queue claim for %s in stream %s: %s", filename, stream.get("id"), exc)
            self._status(str(exc))
        except Exception as exc:
            LOG.exception("Could not process inbox item %s for stream %s", filename, stream.get("id"))
            try:
                if client is None:
                    client = GitHubClient(stream["token"], stream["repository"], stream["branch"])
                guarded = self._guard_repository_writes(client, stream)
                self._reject_inbox_job(filename, exc, github=guarded, stream=stream)
                rejected_id = filename[:-5] if filename.endswith(".json") else filename
                self._emit_task_update(
                    "failed", stream=stream, job_id=rejected_id, state="failed",
                    title=rejected_id, stage="Задание отклонено до запуска",
                    detail=f"{type(exc).__name__}: {exc}", local_active=False,
                    retry_available=False,
                )
            except Exception:
                self.statistics.increment(errors=1)
                LOG.exception("Could not publish terminal failure for inbox item %s", filename)
                failed_id = filename[:-5] if filename.endswith(".json") else filename
                self._emit_task_update(
                    "attention", stream=stream, job_id=failed_id, state="attention",
                    stage="Не удалось опубликовать результат; проверь журнал",
                    detail=f"{type(exc).__name__}: {exc}", local_active=False,
                    retry_available=False,
                )
        finally:
            stream_id = str(stream.get("id") or "")
            job_id = filename[:-5] if filename.endswith(".json") else ""
            if stream_id and job_id:
                with self._task_lock:
                    self._task_events.pop((stream_id, job_id), None)
                    self._task_metadata.pop((stream_id, job_id), None)
            if getattr(self._task_context, "data", None):
                self._task_context.data = {}
            if client is not None:
                client.close()

    def _run_rejected_stream_job(self, entry: dict, error: Exception, stream: dict) -> None:
        client = None
        try:
            client = GitHubClient(stream["token"], stream["repository"], stream["branch"])
            guarded = self._guard_repository_writes(client, stream)
            self._reject_inbox_job(str(entry.get("name") or ""), error, github=guarded, stream=stream)
        except Exception:
            self.statistics.increment(errors=1)
            LOG.exception("Could not reject invalid queue item %s", entry.get("name"))
        finally:
            if client is not None:
                client.close()

    def run_forever(self) -> None:
        self._prepare_streams()
        try:
            self._sync_agent_catalog()
        except Exception as exc:
            LOG.exception("Could not publish the agent catalog on startup")
            self._status(
                "Не удалось обновить каталог агентов при запуске: "
                f"{type(exc).__name__}: {exc}. Очередь заданий продолжает работать."
            )
        self.sandbox.start()
        initial_limit = calculate_auto_worker_limit()
        self._status(
            f"Cloud Agent подключён: потоков {len(self.streams)}, автоматический лимит — до {initial_limit} заданий."
        )
        grouped: dict[tuple[str, str], list[dict]] = {}
        for stream in self.streams:
            grouped.setdefault((stream["repository"], stream["branch"]), []).append(stream)
        source_groups = list(grouped.items())
        source_cursor = 0
        active: dict[object, tuple[str, str, str, str]] = {};
        active_keys: set[tuple[str, str, str]] = set()
        active_stream_ids: set[str] = set()
        connection_lost: set[tuple[str, str]] = set()
        next_catalog_sync = time.monotonic() + 10.0
        executor = ThreadPoolExecutor(
            max_workers=MAX_EXECUTOR_WORKERS, thread_name_prefix="CloudAgentStream"
        )
        try:
            while not self._is_stopped():
                if time.monotonic() >= next_catalog_sync:
                    try:
                        self._sync_agent_catalog()
                    except Exception as exc:
                        LOG.exception("Could not refresh the public agent catalog")
                        self._status(
                            "Не удалось обновить каталог агентов: "
                            f"{type(exc).__name__}: {exc}"
                        )
                    next_catalog_sync = time.monotonic() + 15.0
                for future, key in list(active.items()):
                    if future.done():
                        try:
                            future.result()
                        except Exception:
                            LOG.exception("Stream worker ended unexpectedly: %s", key)
                        active.pop(future, None)
                        active_keys.discard(key[:3])
                        active_stream_ids.discard(key[3])
                if self._is_paused():
                    self.stop_event.wait(1)
                    continue
                worker_limit = calculate_auto_worker_limit()
                ordered_sources = source_groups[source_cursor:] + source_groups[:source_cursor]
                source_limit = max(
                    1, (worker_limit + max(1, len(source_groups)) - 1) // max(1, len(source_groups))
                )
                for source_key, source_streams in ordered_sources:
                    if self._is_stopped() or self._is_paused() or len(active) >= worker_limit:
                        break
                    poll_stream = None
                    entries = None
                    last_error = None
                    for candidate in source_streams:
                        try:
                            entries = candidate["client"].list_dir("inbox")
                            poll_stream = candidate
                            break
                        except Exception as exc:
                            last_error = exc
                    if poll_stream is None:
                        if source_key not in connection_lost:
                            LOG.warning(
                                "Queue connection failed for %s/%s: %s",
                                source_key[0], source_key[1], last_error,
                            )
                            self.statistics.increment(errors=1)
                            connection_lost.add(source_key)
                        self._status(
                            f"Очередь {source_key[0]} / {source_key[1]} временно недоступна."
                        )
                        continue
                    if source_key in connection_lost:
                        self._speak("connection_restored", "Соединение с облаком восстановлено.")
                        connection_lost.discard(source_key)
                    scheduled_from_source = 0
                    for entry in sorted(
                        entries or [], key=lambda item: str(item.get("name") or "").casefold()
                    ):
                        if (scheduled_from_source >= source_limit or len(active) >= worker_limit
                                or self._is_stopped() or self._is_paused()):
                            break
                        filename = str(entry.get("name") or "")
                        if not filename.endswith(".json"):
                            continue
                        key = (source_key[0], source_key[1], filename)
                        if key in active_keys:
                            continue
                        queue_job: object = {}
                        try:
                            raw, _sha = poll_stream["client"].read_text(f"inbox/{filename}")
                        except Exception:
                            LOG.exception(
                                "Could not inspect queue item %s in %s", filename, source_key[0]
                            )
                            continue
                        try:
                            queue_job = json.loads(raw)
                        except Exception as exc:
                            selected_stream = poll_stream
                            route_error = exc
                        else:
                            try:
                                selected_stream = route_job_stream(source_streams, queue_job)
                                route_error = None
                                if (
                                    isinstance(queue_job, dict)
                                    and queue_job.get("schema") == "chat-cloud-job/v4"
                                    and queue_job.get("operation") == "agent"
                                ):
                                    target_installation_id = str(queue_job.get("installation_id") or "").strip().lower()
                                    local_installation_id = str(
                                        self.config.snapshot().get("cloud_agent", {}).get("installation_id") or ""
                                    ).strip().lower()
                                    if not re.fullmatch(r"[0-9a-f]{32}", target_installation_id):
                                        route_error = ValueError(
                                            "Для chat-cloud-job/v4 обязателен корректный installation_id из каталога агента."
                                        )
                                    elif target_installation_id != local_installation_id:
                                        # Another Cloud Agent installation owns this job. Leave it untouched.
                                        continue
                            except ValueError as exc:
                                # Ambiguous or foreign routing is not a terminal failure.
                                # Keep the original inbox file untouched for manual correction.
                                self._status(
                                    f"Задание {filename[:-5]} оставлено в очереди {source_key[0]}: {exc}"
                                )
                                continue
                        stream_id = str(selected_stream["id"])
                        queue_payload = queue_job if isinstance(queue_job, dict) else {}
                        self._emit_task_update(
                            "queued", stream=selected_stream, job_id=filename[:-5],
                            state="queued", title=self._task_title(queue_payload, filename[:-5]),
                            stage="Ожидает свободного исполнителя",
                            queued_at=str(queue_payload.get("created_at") or ""),
                            local_active=False,
                        )
                        if stream_id in active_stream_ids:
                            continue
                        if route_error is not None:
                            future = executor.submit(
                                self._run_rejected_stream_job, entry, route_error, selected_stream
                            )
                        else:
                            future = executor.submit(self._run_stream_job, entry, selected_stream)
                        active[future] = (*key, stream_id)
                        active_keys.add(key)
                        active_stream_ids.add(stream_id)
                        scheduled_from_source += 1
                        self._status(
                            f"Задание {filename[:-5]} поставлено в поток «{selected_stream['name']}» "
                            f"({len(active)}/{worker_limit} активных, автоматический лимит)."
                        )
                        # Additional streams sharing this queue can use separate workers;
                        # active_stream_ids prevents two jobs from sharing one browser profile.
                if source_groups:
                    source_cursor = (source_cursor + 1) % len(source_groups)
                # Poll every configured queue on the same fixed five-second cadence,
                # regardless of whether other stream jobs are still running.
                self.stop_event.wait(self.poll_seconds)
        finally:
            executor.shutdown(wait=True, cancel_futures=True)
        self._status("Cloud Agent остановлен.")

    def close(self) -> None:
        try:
            self.sandbox.close(cleanup=True)
        except Exception:
            LOG.exception("Could not close sandbox service cleanly")
        finally:
            if self.process_supervisor is not None:
                try:
                    # On an agent error this kills any remaining sandbox descendants
                    # immediately, then creates a fresh empty Job Object for a manual restart.
                    self.process_supervisor.terminate_all(recreate=True)
                except Exception:
                    LOG.exception("Could not terminate sandbox process tree")
        for client in list(getattr(self, "_stream_clients", []) or []):
            try:
                client.close()
            except Exception:
                LOG.debug("Could not close GitHub session", exc_info=True)
        self._stream_clients = []


def configure_logging(*, clear_existing: bool = False) -> None:
    APP_ROOT.mkdir(parents=True, exist_ok=True)
    if clear_existing:
        # Start each successful single-instance session with a clean event journal.
        # The separate crash log is deliberately preserved for post-mortem analysis.
        try:
            LOG_PATH.write_text("", encoding="utf-8")
        except FileNotFoundError:
            pass
        for index in range(1, 5):
            rotated = LOG_PATH.with_name(f"{LOG_PATH.name}.{index}")
            try:
                rotated.unlink()
            except FileNotFoundError:
                pass
    handler = logging.handlers.RotatingFileHandler(
        LOG_PATH, maxBytes=4_000_000, backupCount=4, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handlers: list[logging.Handler] = [handler]
    if os.environ.get("CLOUD_AGENT_CONSOLE") == "1":
        console = logging.StreamHandler(sys.stderr)
        console.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        handlers.append(console)
    logging.basicConfig(level=logging.INFO, handlers=handlers, force=True)
