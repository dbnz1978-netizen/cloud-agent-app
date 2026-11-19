from __future__ import annotations

import hashlib
import json
import logging
import logging.handlers
import os
import re
import shutil
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Callable

from app.cloud_agent import APP_REPOSITORY, DEFAULT_BRANCH
from app.cloud_agent.github_client import GitHubClient, GitHubError
from app.core.config import ConfigStore, normalize_poll_seconds
from app.core.paths import APP_ROOT, CONTROL_PATH, JOBS_ROOT, LOG_PATH
from app.core.statistics import AgentStatistics
from app.core.process_lifecycle import ChildProcessSupervisor
from app.core.secret_store import unprotect_secret
from app.core.speech import SpeechNotifier
from app.sandbox.controller import SandboxController

LOG = logging.getLogger("cloud_agent")
JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
MAX_JOB_BYTES = 900_000
MAX_RESULT_BYTES = 900_000
MAX_INPUT_FILE_BYTES = 50 * 1024 * 1024
MAX_INPUT_TOTAL_BYTES = 100 * 1024 * 1024
MAX_OUTPUT_FILE_BYTES = 50 * 1024 * 1024
MAX_OUTPUT_TOTAL_BYTES = 100 * 1024 * 1024
MAX_OUTPUT_FILES = 250


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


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


class CloudAgent:
    """Long-running GitHub queue consumer which executes Python in the local sandbox."""

    def __init__(self, config: ConfigStore | None = None, stop_event: threading.Event | None = None,
                 on_status: Callable[[str], None] | None = None,
                 process_supervisor: ChildProcessSupervisor | None = None,
                 speech: SpeechNotifier | None = None):
        self.config = config or ConfigStore()
        self.stop_event = stop_event or threading.Event()
        self.on_status = on_status or (lambda _message: None)
        cloud_cfg = self.config.snapshot().get("cloud_agent", {})
        self.repository = str(cloud_cfg.get("repository") or APP_REPOSITORY).strip()
        self.branch = str(cloud_cfg.get("branch") or DEFAULT_BRANCH).strip() or DEFAULT_BRANCH
        token = unprotect_secret(str(cloud_cfg.get("token_enc") or ""))
        if not token:
            raise RuntimeError("Не задан GitHub Token. Открой настройки Cloud Agent.")
        self.github = GitHubClient(token, self.repository, self.branch)
        self.process_supervisor = process_supervisor
        self.speech = speech
        self.sandbox = SandboxController(
            self.config, on_log=lambda msg: LOG.info("Песочница: %s", msg),
            process_supervisor=process_supervisor,
        )
        self.poll_seconds = normalize_poll_seconds(cloud_cfg.get("poll_seconds", 15))
        self.statistics = AgentStatistics()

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

    def _ensure_layout(self) -> None:
        for folder in ("inbox", "running", "completed", "results", "uploads", "artifacts"):
            marker = f"{folder}/.gitkeep"
            try:
                self.github.read_text(marker)
            except GitHubError as exc:
                if "not found" not in str(exc).lower():
                    raise
                self.github.write_text(marker, "Cloud Agent managed directory.\n", f"Initialize {folder} directory")

    def _publish(self, path: str, data: dict) -> None:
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
        try:
            self.github.write_text(path, payload, f"Cloud Agent result: {Path(path).name}")
        except GitHubError:
            old_text, sha = self.github.read_text(path)
            self.github.write_text(path, payload, f"Cloud Agent update: {Path(path).name}", sha=sha)

    def _read_input_files(self, job_id: str, declarations: object, input_dir: Path) -> list[dict]:
        if declarations is None:
            return []
        if not isinstance(declarations, list) or len(declarations) > MAX_OUTPUT_FILES:
            raise ValueError("input_files must be a list with at most 250 entries")
        input_dir.mkdir(parents=True, exist_ok=True)
        total = 0
        saved: list[dict] = []
        used_names: set[str] = set()
        for item in declarations:
            if not isinstance(item, dict):
                raise ValueError("Each input_files entry must be an object")
            repo_path = _safe_input_path(item.get("path"), job_id)
            name = _safe_filename(item.get("name") or PurePosixPath(repo_path).name)
            if name.casefold() in used_names:
                raise ValueError(f"Duplicate input file name: {name}")
            used_names.add(name.casefold())
            data = self.github.read_bytes(repo_path, max_bytes=MAX_INPUT_FILE_BYTES)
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
        return saved

    @staticmethod
    def _add_job_environment(code: str, job_id: str, input_dir: Path, output_dir: Path) -> str:
        env = {
            "CLOUD_AGENT_JOB_ID": job_id,
            "CLOUD_AGENT_INPUT_DIR": str(input_dir.resolve()),
            "CLOUD_AGENT_OUTPUT_DIR": str(output_dir.resolve()),
        }
        lines = ["import os as _cloud_agent_os"]
        for key, value in env.items():
            lines.append(f"_cloud_agent_os.environ[{key!r}] = {value!r}")
        lines.append("del _cloud_agent_os")
        lines.append("")
        lines.append(str(code))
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

    def _collect_and_upload_outputs(self, job_id: str, output_dir: Path) -> tuple[list[dict], list[str]]:
        candidates, skipped = _safe_output_files(output_dir)
        blobs: dict[str, bytes] = {}
        metadata: list[dict] = []
        for relative, local_path, size in candidates:
            try:
                data = local_path.read_bytes()
            except OSError as exc:
                skipped.append(f"{relative}: чтение не удалось: {type(exc).__name__}: {exc}")
                continue
            repo_path = f"artifacts/{job_id}/{relative}"
            blobs[repo_path] = data
            metadata.append({
                "name": relative,
                "path": repo_path,
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            })
        if blobs:
            self.github.write_files(blobs, f"Cloud Agent artifacts for {job_id}")
        return metadata, skipped

    def _reject_inbox_job(self, filename: str, error: Exception) -> None:
        """Publish a terminal failure for jobs rejected before normal processing starts."""
        if not filename.endswith(".json"):
            return
        self._speak("receive_error", "Не удалось принять задание из облака. Проверьте журнал Cloud Agent.")
        raw_job_id = filename[:-5]
        if not JOB_ID_RE.fullmatch(raw_job_id):
            return
        # A rejected Windows-reserved name may still be used in a repository path
        # to publish the failure record; it is never used for a local filesystem path.
        job_id = raw_job_id
        finished_at = _utc_now()
        result = {
            "schema": "chat-cloud-result/v2",
            "job_id": job_id,
            "status": "failed",
            "error": f"{type(error).__name__}: {error}",
            "finished_at": finished_at,
            "output_files": [],
        }
        # Publish both records before deleting queue markers. If GitHub is unavailable,
        # leave the marker so a later polling cycle can retry rather than lose the job.
        self._publish(f"results/{job_id}.json", result)
        self._publish(f"completed/{job_id}.json", {
            "job_id": job_id,
            "status": "failed",
            "result_path": f"results/{job_id}.json",
            "output_files": 0,
            "finished_at": finished_at,
        })
        self.statistics.increment(sent=1, errors=1)
        for folder in ("running", "inbox"):
            path = f"{folder}/{filename}"
            try:
                _raw, sha = self.github.read_text(path)
                self.github.delete(path, sha, f"Reject Cloud Agent job {job_id}")
            except GitHubError as exc:
                if "not found" not in str(exc).lower():
                    LOG.warning("Could not remove rejected job marker %s", path, exc_info=True)
            except Exception:
                LOG.warning("Could not remove rejected job marker %s", path, exc_info=True)
        self._status(f"Задание {job_id}: failed; файлов результата: 0")

    def _process_job(self, entry: dict) -> None:
        filename = str(entry.get("name") or "")
        if not filename.endswith(".json"):
            return
        job_id = _safe_job_id(filename[:-5])
        source_path = f"inbox/{filename}"
        raw, source_sha = self.github.read_text(source_path)
        if len(raw.encode("utf-8")) > MAX_JOB_BYTES:
            raise ValueError("Job JSON is larger than 900 KB")
        job = json.loads(raw)
        if not isinstance(job, dict) or job.get("schema") not in {"chat-cloud-job/v1", "chat-cloud-job/v2"}:
            raise ValueError("Unsupported schema; expected chat-cloud-job/v1 or chat-cloud-job/v2")
        if str(job.get("job_id") or "") != job_id:
            raise ValueError("job_id in JSON must match its filename")
        if str(job.get("operation") or "") != "python":
            raise ValueError("Only operation='python' is supported")
        code = job.get("python_code")
        if not isinstance(code, str) or not code.strip():
            raise ValueError("python_code is required")
        if not self.config.snapshot().get("sandbox", {}).get("risk_acknowledged", False):
            raise RuntimeError("Execution risk has not been acknowledged in Cloud Agent settings")

        timeout = max(10, min(86400, int(job.get("timeout_seconds", 1800))))
        running_path = f"running/{filename}"
        self.github.write_text(running_path, json.dumps({
            "job_id": job_id, "status": "running", "started_at": _utc_now(),
            "source_repository": self.repository, "source_sha": source_sha,
        }, ensure_ascii=False, indent=2), f"Claim Cloud Agent job {job_id}")
        self.github.delete(source_path, source_sha, f"Move Cloud Agent job {job_id} to running")
        self.statistics.increment(accepted=1)

        workspace = JOBS_ROOT / job_id
        if workspace.exists():
            shutil.rmtree(workspace, ignore_errors=True)
        input_dir = workspace / "input"
        output_dir = workspace / "output"
        input_dir.mkdir(parents=True, exist_ok=True)
        output_dir.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        local_sandbox_job_id: str | None = None
        phase = "receive"
        self._status(f"Выполняется задание: {job_id} — получение входных файлов…")
        try:
            input_files = self._read_input_files(job_id, job.get("input_files", []), input_dir)
            if input_files:
                self._speak("receive", f"Получено новое задание. Входных файлов: {len(input_files)}. Начинаю обработку.")
            else:
                self._speak("receive", "Получено новое задание из облака. Начинаю обработку.")
            phase = "processing"
            self._status(f"Выполняется задание: {job_id} — запуск Python в локальной песочнице…")
            wrapped_code = self._add_job_environment(code, job_id, input_dir, output_dir)
            report, local_job_id = self.sandbox.run_code(
                wrapped_code,
                filename=str(job.get("filename") or f"{job_id}.py"),
                timeout_seconds=timeout,
                output_policy="artifacts",
                stop_event=self.stop_event,
            )
            local_sandbox_job_id = local_job_id
            stage_warnings = self._stage_sandbox_artifacts(self.sandbox.result_dir(local_job_id), output_dir)
            phase = "send"
            self._status(f"Выполняется задание: {job_id} — сбор и отправка результатов в GitHub…")
            output_files, output_warnings = self._collect_and_upload_outputs(job_id, output_dir)
            output_warnings = stage_warnings + output_warnings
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
                "status": result_status, "local_sandbox_job_id": local_job_id,
                "duration_seconds": round(time.monotonic() - started, 3),
                "started_at": _utc_now(), "finished_at": _utc_now(),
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
                output_files, output_warnings = self._collect_and_upload_outputs(job_id, output_dir)
            except Exception:
                LOG.exception("Could not upload partial output files for %s", job_id)
            result = {
                "schema": "chat-cloud-result/v2", "job_id": job_id, "status": "failed",
                "error": f"{type(exc).__name__}: {exc}",
                "duration_seconds": round(time.monotonic() - started, 3),
                "finished_at": _utc_now(), "output_files": output_files,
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
            self._publish(f"results/{job_id}.json", result)
            self._publish(f"completed/{job_id}.json", {
                "job_id": job_id, "status": result["status"],
                "result_path": f"results/{job_id}.json",
                "output_files": len(result.get("output_files") or []),
                "finished_at": _utc_now(),
            })
            self.statistics.increment(sent=1, errors=1 if result.get("status") != "completed" else 0)
        except Exception:
            self._speak("send_error", "Не удалось отправить отчёт о выполнении задания в облако.")
            raise
        try:
            _running, running_sha = self.github.read_text(running_path)
            self.github.delete(running_path, running_sha, f"Complete Cloud Agent job {job_id}")
        except Exception:
            LOG.warning("Could not remove running marker for %s", job_id, exc_info=True)
        if result.get("status") == "completed" and not result.get("output_warnings"):
            self._speak("send", "Результаты и отчёт успешно отправлены в облако.")
        else:
            self._speak("send", "Отчёт о выполнении отправлен в облако. Проверьте статус и замечания.")
        self._status(f"Задание {job_id}: {result['status']}; файлов результата: {len(result.get('output_files') or [])}")

    def run_forever(self) -> None:
        identity = self.github.verify()
        if not identity.get("can_write"):
            raise RuntimeError("GitHub Token must have Contents: Read and write permission")
        self._ensure_layout()
        self.sandbox.start()
        self._status(f"Подключено к приватному репозиторию {self.repository}. Ожидаю задания.")
        connection_lost = False
        while not self._is_stopped():
            if self._is_paused():
                self.stop_event.wait(1)
                continue
            try:
                entries = self.github.list_dir("inbox")
                if connection_lost:
                    self._speak("connection_restored", "Соединение с облаком восстановлено.")
                    connection_lost = False
                for entry in sorted(entries, key=lambda item: str(item.get("name") or "").casefold()):
                    if self._is_stopped() or self._is_paused():
                        break
                    try:
                        self._process_job(entry)
                    except Exception as exc:
                        LOG.exception("Could not process inbox item %s", entry.get("name"))
                        name = str(entry.get("name") or "")
                        try:
                            self._reject_inbox_job(name, exc)
                        except Exception:
                            self.statistics.increment(errors=1)
                            LOG.exception("Could not publish terminal failure for inbox item %s", name)
            except Exception:
                LOG.exception("Cloud polling failed; will retry")
                if not connection_lost:
                    self._speak("connection_error", "Потеряно соединение с облаком. Повторяю подключение.")
                    self.statistics.increment(errors=1)
                    connection_lost = True
                self._status("Ошибка соединения с облаком. Повторная попытка после паузы.")
            self.stop_event.wait(self.poll_seconds)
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
        try:
            self.github.close()
        except Exception:
            LOG.debug("Could not close GitHub session", exc_info=True)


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
