from __future__ import annotations

"""Shared localhost sandbox service for multiple DeepSeekChat/other clients.

This is a job broker, not an OS security sandbox. Code executes with the current
Windows user's permissions. Bind only to loopback unless you add a real auth/TLS layer.
"""

import argparse
import base64
import hmac
import importlib.util
import json
import logging
import os
import queue
import re
import secrets
import shutil
import stat
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    from app.core.logging_utils import configure_rotating_file_logging
except ModuleNotFoundError:
    # The controller also installs this module as a standalone script into an arbitrary
    # sandbox directory. Keep logging bounded even when the full app package is absent.
    from logging.handlers import RotatingFileHandler

    def configure_rotating_file_logging(path, *, level=logging.INFO, max_bytes=2 * 1024 * 1024,
                                        backup_count=3, log_format="%(asctime)s %(levelname)s %(message)s"):
        log_path = Path(path)
        if log_path.is_symlink():
            raise RuntimeError(f"Журнал является символической ссылкой; запись отменена: {log_path}")
        log_path.parent.mkdir(parents=True, exist_ok=True)
        max_bytes = max(1, int(max_bytes))
        backup_count = max(0, min(20, int(backup_count)))
        # Trim an oversized pre-fix log before RotatingFileHandler could rename it into
        # a backup that remains oversized forever.
        paths = [log_path, *(Path(f"{log_path}.{index}") for index in range(1, backup_count + 1))]
        for candidate in paths:
            if candidate.is_symlink():
                if candidate != log_path:
                    try:
                        candidate.unlink(missing_ok=True)
                    except OSError:
                        pass
                continue
            if not candidate.is_file() or candidate.stat().st_size <= max_bytes:
                continue
            temp = candidate.with_name(f".{candidate.name}.{uuid.uuid4().hex}.trim.tmp")
            try:
                with candidate.open("rb") as source:
                    source.seek(max(0, candidate.stat().st_size - max_bytes))
                    tail = source.read(max_bytes)
                temp.write_bytes(tail)
                os.replace(temp, candidate)
            except OSError:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass
        for candidate in log_path.parent.glob(f"{log_path.name}.*"):
            suffix = candidate.name[len(log_path.name) + 1 :]
            if suffix.isdigit() and int(suffix) > backup_count:
                try:
                    candidate.unlink(missing_ok=True)
                except OSError:
                    pass
        handler = RotatingFileHandler(log_path, maxBytes=max_bytes, backupCount=backup_count,
                                      encoding="utf-8", delay=True)
        handler.setFormatter(logging.Formatter(log_format))
        logging.basicConfig(level=level, handlers=[handler], force=True)
        return logging.getLogger()
from typing import Any


def _is_link_or_junction(path: Path) -> bool:
    """Detect symbolic links and Windows junctions before reading or removing paths."""
    try:
        return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())
    except OSError:
        return True

def _find_app_project_root(script_path: Path) -> Path | None:
    """Find an ancestor containing the app package when this script is copied into sandbox/."""
    try:
        candidates = Path(script_path).resolve().parents
    except (OSError, RuntimeError):
        return None
    for candidate in candidates:
        if (candidate / "app" / "core" / "load_manager.py").is_file():
            return candidate
    return None


class _StandaloneResourceMonitor:
    """Fallback when the shared sandbox is outside the application project.

    Keep the service usable as a portable shared broker. The worker count remains bounded
    by the service configuration; adaptive CPU/RAM throttling is only available when the
    application package can be imported.
    """
    def __init__(self, max_concurrency: int, interval: float = 3.0,
                 on_change=None, name: str = "SandboxResourceMonitor"):
        self.max_concurrency = max(1, int(max_concurrency))
        self._closed = False

    @property
    def recommended_slots(self) -> int:
        return self.max_concurrency

    @property
    def snapshot(self) -> dict[str, Any]:
        return {"under_pressure": False, "recommended_slots": self.max_concurrency,
                "sampling": "unavailable", "reason": "application package not found"}

    def close(self, timeout: float = 0.5) -> None:
        self._closed = True


def _load_resource_monitor():
    """Import the project monitor when possible, otherwise use a standalone fallback.

    The shared service is copied into the selected sandbox folder and may execute from a
    different directory than the application. In that case it must not fail to start just
    because ``app`` is not an importable package from the sandbox runtime.
    """
    try:
        from app.core.load_manager import SystemResourceMonitor as monitor_cls
        return monitor_cls
    except ModuleNotFoundError:
        project_root = _find_app_project_root(Path(__file__))
        if project_root is not None and str(project_root) not in sys.path:
            sys.path.insert(0, str(project_root))
        try:
            from app.core.load_manager import SystemResourceMonitor as monitor_cls
            return monitor_cls
        except ModuleNotFoundError:
            return _StandaloneResourceMonitor


SystemResourceMonitor = _load_resource_monitor()

SERVICE_DIRNAME = ".deepseekchat_service"
TOKEN_NAME = ".deepseekchat_service_token"
SETTINGS_NAME = ".deepseekchat_service.json"
SERVICE_VERSION = 20
MAX_RETAINED_JOBS = 2000
_CLEAN_SERVICE_STOP_ROOT: Path | None = None
MAX_BODY = 1_100_000
JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{8,80}$")
CLIENT_SESSION_RE = re.compile(r"^[0-9a-f]{32}$")
# A crashed client is removed after its lease expires. A normal client refreshes
# the lease every 5 seconds; after the last client detaches, we wait briefly so
# a second app can attach without racing service shutdown.
CLIENT_LEASE_SECONDS = 25.0
AUTO_SHUTDOWN_GRACE_SECONDS = 20.0  # crash fallback; normal Cloud Agent shutdown is explicit
DESKTOP_ORPHAN_JOB_RETENTION_SECONDS = 3600.0  # fail-safe cleanup for unacknowledged DeepSeekChat jobs
JOB_CLEANUP_INTERVAL_SECONDS = 300.0  # sweep orphaned temporary jobs every five minutes


class ServiceDrainingError(RuntimeError):
    """Raised when a new request arrives after idle shutdown has been claimed."""


def read_settings(root: Path) -> dict[str, Any]:
    path = root / SETTINGS_NAME
    defaults: dict[str, Any] = {
        "host": "127.0.0.1", "port": 18765, "max_workers": 4,
        "max_pending": 32, "retention_days": 7, "max_jobs_size_mb": 512,
    }
    if path.is_file() and not path.is_symlink():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                defaults.update(data)
        except Exception:
            pass
    # The service intentionally binds to loopback. LAN exposure is not enabled by this version.
    defaults["host"] = "127.0.0.1"
    try:
        defaults["port"] = max(1024, min(65535, int(defaults["port"])))
    except (TypeError, ValueError):
        defaults["port"] = 18765
    try:
        defaults["max_workers"] = max(1, min(8, int(defaults["max_workers"])))
    except (TypeError, ValueError):
        defaults["max_workers"] = 4
    try:
        defaults["max_pending"] = max(1, min(64, int(defaults["max_pending"])))
    except (TypeError, ValueError):
        defaults["max_pending"] = 32
    try:
        defaults["retention_days"] = max(1, min(30, int(defaults["retention_days"])))
    except (TypeError, ValueError):
        defaults["retention_days"] = 7
    try:
        defaults["max_jobs_size_mb"] = max(1, min(8192, int(defaults["max_jobs_size_mb"])))
    except (TypeError, ValueError):
        defaults["max_jobs_size_mb"] = 512
    if not path.exists():
        try:
            tmp = path.with_name(path.name + f".{uuid.uuid4().hex}.tmp")
            tmp.write_text(json.dumps(defaults, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)
        except OSError:
            pass
    return defaults


def load_or_create_token(root: Path) -> str:
    path = root / TOKEN_NAME
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        raise RuntimeError("Файл токена общего сервиса является ссылкой; запуск отменён.")
    try:
        token = path.read_text(encoding="ascii").strip()
        if len(token) >= 40:
            return token
    except OSError:
        pass
    token = secrets.token_urlsafe(48)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        # Another application instance may have created the file but not finished writing it.
        # Wait briefly for its atomic initialization rather than failing a concurrent startup.
        for _ in range(50):
            try:
                existing = path.read_text(encoding="ascii").strip()
                if len(existing) >= 40:
                    return existing
            except OSError:
                pass
            time.sleep(0.02)
        raise RuntimeError("Не удалось прочитать токен общего сервиса после параллельного запуска.")
    with os.fdopen(fd, "w", encoding="ascii") as stream:
        stream.write(token)
        stream.flush()
        os.fsync(stream.fileno())
    return token


def _atomic_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + f".{uuid.uuid4().hex}.tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)


def _normalise_project_domain(value: object) -> str:
    """Accept only a hostname as project metadata; never accept filesystem paths."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if len(raw) > 512 or any(ch in raw for ch in "\\/?#@\x00"):
        raise ValueError("Некорректный домен проекта.")
    try:
        parsed = urllib.parse.urlsplit(raw if "://" in raw else "https://" + raw)
        if parsed.username or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise ValueError("Некорректный домен проекта.")
        host = (parsed.hostname or "").rstrip(".").encode("idna").decode("ascii").lower()
    except (UnicodeError, ValueError) as exc:
        raise ValueError("Некорректный домен проекта.") from exc
    labels = host.split(".") if host else []
    if (not host or len(host) > 253 or any(not label or len(label) > 63 for label in labels)
            or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)):
        raise ValueError("Некорректный домен проекта.")
    return host


def _normalise_handler_config(value: object) -> dict:
    """Validate one job's per-chat handler config without writing its secret to disk."""
    if value in (None, {}):
        return {}
    if not isinstance(value, dict):
        raise ValueError("handler_config должен быть объектом.")
    key = str(value.get("api_key") or "").strip()
    url = str(value.get("url") or "").strip()
    domain = str(value.get("domain") or "").strip()
    if not key or not url or not domain:
        raise ValueError("Для серверных операций нужны api_key, domain и url.")
    parts = key.split(".")
    if len(parts) != 3:
        raise ValueError("Индивидуальный ключ обработчика имеет неверный формат.")
    payload = parts[1]
    payload += "=" * (-len(payload) % 4)
    try:
        embedded_domain = base64.b64decode(payload, validate=True).decode("utf-8").strip()
    except Exception as exc:
        raise ValueError("Не удалось прочитать домен из индивидуального ключа.") from exc
    try:
        expected_domain = _normalise_project_domain(domain)
        key_domain = _normalise_project_domain(embedded_domain)
        parsed = urllib.parse.urlsplit(url)
    except ValueError as exc:
        raise ValueError("Некорректный домен или адрес обработчика сессии.") from exc
    # v1.17 routes all new hosting credentials through the namespaced
    # handler. Keep the exact legacy root path for older installations, but
    # reject every other path, host, port, scheme, query or fragment.
    allowed_urls = {
        f"https://{expected_domain}/handler.php",
        f"https://{expected_domain}/cloud-agent/handler.php",
    }
    if (
        key_domain != expected_domain
        or url not in allowed_urls
        or parsed.scheme != "https"
        or parsed.hostname != expected_domain
        or parsed.username
        or parsed.password
        or parsed.port not in (None, 443)
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Домен и URL обработчика не совпадают с доменом внутри ключа.")
    return {"api_key": key, "domain": expected_domain, "url": url}


class JobManager:
    def __init__(self, root: Path, max_workers: int = 4, max_pending: int = 64,
                 retention_days: int = 7, max_jobs_size_mb: int = 512):
        self.root = root.resolve()
        self.state_dir = self.root / SERVICE_DIRNAME
        self.jobs_dir = self.state_dir / "jobs"
        # The service state directory is a fixed child of the selected sandbox root.
        # Never silently follow a symlink/junction to an unrelated directory.
        for directory in (self.state_dir, self.jobs_dir):
            if _is_link_or_junction(directory):
                raise RuntimeError(f"Каталог состояния песочницы является ссылкой/junction: {directory}")
            directory.mkdir(parents=True, exist_ok=True)
            if _is_link_or_junction(directory):
                raise RuntimeError(f"Каталог состояния песочницы был заменён ссылкой/junction: {directory}")
        self.max_workers = max(1, min(8, int(max_workers)))
        self.retention_days = max(1, min(30, int(retention_days)))
        self.max_jobs_size_bytes = max(1, min(8192, int(max_jobs_size_mb))) * 1024 * 1024
        self.pending: queue.Queue[str] = queue.Queue(maxsize=max(1, min(64, int(max_pending))))
        self.lock = threading.RLock()
        self._capacity_condition = threading.Condition(self.lock)
        self._running_jobs = 0
        self.jobs: dict[str, dict] = {}
        self.cancel_events: dict[str, threading.Event] = {}
        self.clients: dict[str, dict[str, Any]] = {}
        self.resource_monitor = SystemResourceMonitor(
            self.max_workers, interval=3.0, on_change=self._notify_capacity,
            name="SandboxResourceMonitor",
        )
        self._last_activity_monotonic = time.monotonic()
        self._auto_shutdown_claimed = False
        self.worker_threads: list[threading.Thread] = []
        self.stopping = threading.Event()
        self._load_existing_jobs()
        self._cleanup_old_jobs()
        for index in range(self.max_workers):
            thread = threading.Thread(target=self._worker, name=f"SandboxServiceWorker-{index + 1}", daemon=True)
            thread.start()
            self.worker_threads.append(thread)
        self.maintenance_thread = threading.Thread(
            target=self._maintenance_loop, name="SandboxServiceMaintenance", daemon=True
        )
        self.maintenance_thread.start()

    def _notify_capacity(self) -> None:
        with self._capacity_condition:
            self._capacity_condition.notify_all()

    def _maintenance_loop(self) -> None:
        # Clean completed temporary DeepSeekChat jobs promptly if their client crashed
        # before acknowledging the report. Active jobs are never removed by this sweep.
        last_cleanup = time.monotonic()
        while not self.stopping.wait(1.0):
            try:
                self.prune_expired_clients()
                if time.monotonic() - last_cleanup >= JOB_CLEANUP_INTERVAL_SECONDS:
                    self._cleanup_old_jobs()
                    last_cleanup = time.monotonic()
            except Exception:
                logging.exception("Shared sandbox maintenance failed")

    def heartbeat_client(self, session_id: str, client_id: str) -> int:
        session_id = str(session_id or "")
        client_id = str(client_id or "")
        if not CLIENT_SESSION_RE.fullmatch(session_id):
            raise ValueError("Некорректный идентификатор сеанса клиента.")
        if not CLIENT_ID_RE.fullmatch(client_id):
            raise ValueError("Некорректный client_id.")
        now = time.monotonic()
        with self.lock:
            if self._auto_shutdown_claimed:
                raise ServiceDrainingError("Общий сервис уже завершает работу. Повтори подключение через несколько секунд.")
            previous = self.clients.get(session_id)
            # Session IDs are per running application instance; reusing one for a
            # different logical client is rejected to avoid accidental cross-client
            # ownership when several apps launch at once.
            if previous and previous.get("client_id") != client_id:
                raise ValueError("Идентификатор сеанса уже принадлежит другому клиенту.")
            self.clients[session_id] = {
                "client_id": client_id,
                "last_seen": now,
                "registered_at": previous.get("registered_at", time.time()) if previous else time.time(),
            }
            # Heartbeats keep client leases alive but are not user activity. Otherwise
            # an open, idle application would prevent demand-based shutdown forever.
            return len(self.clients)

    def unregister_client(self, session_id: str, client_id: str) -> int:
        session_id = str(session_id or "")
        client_id = str(client_id or "")
        now = time.monotonic()
        with self.lock:
            previous = self.clients.get(session_id)
            if previous and hmac.compare_digest(str(previous.get("client_id", "")), client_id):
                self.clients.pop(session_id, None)
                # Heartbeats keep client leases alive but are not user activity. Otherwise
            # an open, idle application would prevent demand-based shutdown forever.
            return len(self.clients)

    def prune_expired_clients(self) -> int:
        now = time.monotonic()
        with self.lock:
            expired = [sid for sid, item in self.clients.items()
                       if now - float(item.get("last_seen", 0.0)) > CLIENT_LEASE_SECONDS]
            for sid in expired:
                self.clients.pop(sid, None)
            # Client lease expiry is not work activity; the idle timer is driven
            # by submitted/completed jobs, not by app process lifetime.
            return len(expired)

    def claim_auto_shutdown_if_idle(self, grace_seconds: float = AUTO_SHUTDOWN_GRACE_SECONDS) -> bool:
        """Atomically claim shutdown after the idle grace period when no jobs remain.

        Connected apps may stay open; their next request will restart the service.
        Heartbeats do not reset the idle timer.
        """
        self.prune_expired_clients()
        now = time.monotonic()
        with self.lock:
            if self._auto_shutdown_claimed:
                return False
            active = any(state.get("status") == "running" for state in self.jobs.values())
            queued = any(state.get("status") == "queued" for state in self.jobs.values())
            if active or queued or now - self._last_activity_monotonic < max(0.0, float(grace_seconds)):
                return False
            self._auto_shutdown_claimed = True
            return True

    def _job_dir(self, job_id: str) -> Path:
        if not JOB_ID_RE.fullmatch(job_id):
            raise ValueError("Некорректный ID задания")
        return self.jobs_dir / job_id

    def _metadata_path(self, job_id: str) -> Path:
        return self._job_dir(job_id) / "meta.json"

    def _persist(self, job_id: str, state: dict) -> None:
        # Per-chat credentials stay in memory only. They are never written to job metadata.
        safe = {k: v for k, v in state.items()
                if k not in {"code", "report", "handler_config", "handler_config_error"}}
        _atomic_json(self._metadata_path(job_id), safe)
        if isinstance(state.get("report"), dict):
            _atomic_json(self._job_dir(job_id) / "report.json", state["report"])

    def _load_existing_jobs(self) -> None:
        # Load most recent task metadata first and cap the in-memory index. Old
        # result folders are cache, not chat history, and can be removed safely
        # on startup because no worker from the previous service process survives.
        folders = []
        for folder in self.jobs_dir.iterdir():
            if not folder.is_dir() or _is_link_or_junction(folder) or not JOB_ID_RE.fullmatch(folder.name):
                continue
            try:
                meta_path = folder / "meta.json"
                timestamp = meta_path.stat().st_mtime if meta_path.is_file() and not meta_path.is_symlink() else folder.stat().st_mtime
                folders.append((timestamp, folder))
            except OSError:
                continue
        folders.sort(key=lambda item: item[0], reverse=True)
        for index, (_timestamp, folder) in enumerate(folders):
            if index >= MAX_RETAINED_JOBS:
                self._remove_job_directory(folder)
                continue
            try:
                meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
                # Reports can contain hundreds of KiB of stdout/stderr. Do not load every
                # historical report into RAM at service startup; get() reads a report only
                # when its owner explicitly requests that completed job.
                if meta.get("status") in ("queued", "running"):
                    meta["status"] = "interrupted"
                    meta["updated_at"] = time.time()
                    meta["error"] = "Общий сервис перезапустился до завершения задания. Запусти его повторно."
                    _atomic_json(folder / "meta.json", meta)
                meta.pop("report", None)
                meta["code"] = ""
                self.jobs[folder.name] = meta
            except Exception:
                continue

    @staticmethod
    def _job_directory_size(folder: Path) -> int:
        """Return regular-file bytes without traversing directory symlinks."""
        total = 0
        for current, dirnames, filenames in os.walk(folder, followlinks=False):
            base = Path(current)
            dirnames[:] = [name for name in dirnames
                           if not _is_link_or_junction(base / name)]
            for filename in filenames:
                item = base / filename
                try:
                    info = item.lstat()
                    if _is_link_or_junction(item) or not item.is_file() or not stat.S_ISREG(info.st_mode):
                        continue
                    total += int(info.st_size)
                except OSError:
                    continue
        return total

    def _remove_job_directory(self, folder: Path) -> None:
        # Only remove a direct, UUID-named child of this service's jobs directory.
        # Never traverse or remove a link/junction that may point outside the sandbox.
        try:
            if folder.parent != self.jobs_dir or not JOB_ID_RE.fullmatch(folder.name):
                logging.error("Refusing unsafe sandbox job cleanup path: %s", folder)
                return
            if _is_link_or_junction(folder):
                logging.error("Refusing to clean sandbox job link/junction: %s", folder)
                return
            shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            logging.exception("Could not clean sandbox job directory: %s", folder)
            return
        self.jobs.pop(folder.name, None)
        self.cancel_events.pop(folder.name, None)

    def _cleanup_old_jobs(self, preserve_job_ids: set[str] | None = None) -> None:
        """Enforce age retention and a total cache cap without deleting active jobs.

        Completed task results are a cache, not persistent user history: when the
        cache is over its configured budget, the oldest completed job folders go first.
        """
        cutoff = time.time() - self.retention_days * 86400
        preserve_job_ids = preserve_job_ids or set()
        with self.lock:
            folders: list[Path] = []
            for folder in self.jobs_dir.iterdir():
                if not folder.is_dir() or _is_link_or_junction(folder) or not JOB_ID_RE.fullmatch(folder.name):
                    continue
                try:
                    meta_path = folder / "meta.json"
                    timestamp = meta_path.stat().st_mtime if meta_path.is_file() and not meta_path.is_symlink() else folder.stat().st_mtime
                    state = self.jobs.get(folder.name, {})
                    status = state.get("status")
                    if folder.name in preserve_job_ids or status in ("queued", "running"):
                        folders.append(folder)
                        continue
                    updated = state.get("updated_at") or timestamp
                    try:
                        age_seconds = max(0.0, time.time() - float(updated))
                    except (TypeError, ValueError):
                        age_seconds = max(0.0, time.time() - timestamp)
                    # DeepSeekChat's job directory is temporary transport storage. The
                    # Desktop files are independent and must never be deleted here.
                    if (state.get("output_policy") == "desktop"
                            and status in ("completed", "failed", "cancelled", "interrupted")
                            and age_seconds >= DESKTOP_ORPHAN_JOB_RETENTION_SECONDS):
                        self._remove_job_directory(folder)
                        continue
                    if timestamp < cutoff and status not in ("queued", "running"):
                        self._remove_job_directory(folder)
                        continue
                    folders.append(folder)
                except OSError:
                    continue

            sizes: dict[str, int] = {folder.name: self._job_directory_size(folder) for folder in folders}
            total_size = sum(sizes.values())
            retained_count = len(folders)
            if total_size <= self.max_jobs_size_bytes and retained_count <= MAX_RETAINED_JOBS:
                return

            # Delete oldest eligible finished jobs first. Never interrupt queued/running
            # work or delete the just-completed job before the client can retrieve it.
            candidates: list[tuple[float, Path]] = []
            for folder in folders:
                if folder.name in preserve_job_ids:
                    continue
                state = self.jobs.get(folder.name, {})
                if state.get("status") in ("queued", "running"):
                    continue
                try:
                    order = float(state.get("updated_at") or state.get("created_at") or folder.stat().st_mtime)
                except (OSError, TypeError, ValueError):
                    order = 0.0
                candidates.append((order, folder))
            candidates.sort(key=lambda item: item[0])
            for _order, folder in candidates:
                if total_size <= self.max_jobs_size_bytes and retained_count <= MAX_RETAINED_JOBS:
                    break
                size = sizes.get(folder.name, 0)
                self._remove_job_directory(folder)
                total_size -= size
                retained_count -= 1
            if total_size > self.max_jobs_size_bytes or retained_count > MAX_RETAINED_JOBS:
                logging.warning(
                    "Sandbox job cache exceeds retention caps because active or protected jobs cannot be removed "
                    "(size=%s MiB, jobs=%s)", total_size // (1024 * 1024), retained_count,
                )

    def submit(self, payload: dict) -> dict:
        code = payload.get("code")
        client_id = str(payload.get("client_id") or "")
        if not isinstance(code, str) or not code.strip():
            raise ValueError("Поле code должно содержать непустой Python-код.")
        if len(code.encode("utf-8")) > 1_000_000:
            raise ValueError("Код превышает лимит 1 МБ.")
        if not CLIENT_ID_RE.fullmatch(client_id):
            raise ValueError("Некорректный client_id.")
        try:
            timeout = max(10, min(86400, int(payload.get("timeout_seconds", 180))))
        except (TypeError, ValueError):
            timeout = 180
        filename = Path(str(payload.get("filename") or "task.py")).name[:100] or "task.py"
        output_policy = str(payload.get("output_policy") or "artifacts").strip().lower()
        if output_policy not in {"artifacts", "desktop"}:
            raise ValueError("output_policy должен быть 'artifacts' или 'desktop'.")
        project_domain = _normalise_project_domain(payload.get("project_domain"))
        handler_config = _normalise_handler_config(payload.get("handler_config"))
        handler_config_error = str(payload.get("handler_config_error") or "").strip()[:500]
        try:
            chat_id = max(0, int(payload.get("chat_id") or 0))
        except (TypeError, ValueError):
            chat_id = 0
        execution_mode = str(payload.get("execution_mode") or os.environ.get("DEEPSEEKCHAT_EXECUTION_MODE") or "full_access").strip().lower()
        if execution_mode not in {"full_access", "appcontainer"}:
            raise ValueError("execution_mode должен быть 'full_access' или 'appcontainer'.")
        job_id = uuid.uuid4().hex
        now = time.time()
        job_dir = self._job_dir(job_id)
        artifacts = job_dir / "artifacts"
        artifacts.mkdir(parents=True, exist_ok=False)
        state = {"id": job_id, "client_id": client_id, "filename": filename, "status": "queued",
                 "created_at": now, "updated_at": now, "timeout_seconds": timeout, "output_policy": output_policy,
                 "execution_mode": execution_mode, "project_domain": project_domain,
                 "chat_id": chat_id, "handler_config": handler_config,
                 "handler_config_error": handler_config_error,
                 "code": code, "report": None, "error": ""}
        with self.lock:
            if self._auto_shutdown_claimed:
                self._remove_job_directory(job_dir)
                raise ServiceDrainingError("Общий сервис уже завершает работу. Повтори запрос через несколько секунд.")
            self.jobs[job_id] = state
            self.cancel_events[job_id] = threading.Event()
            try:
                self.pending.put_nowait(job_id)
            except queue.Full:
                self.jobs.pop(job_id, None)
                self.cancel_events.pop(job_id, None)
                self._remove_job_directory(job_dir)
                raise OverflowError("Очередь общего сервиса заполнена. Попробуй позже.")
            self._persist(job_id, state)
            self._last_activity_monotonic = time.monotonic()
        return {"id": job_id, "status": "queued", "created_at": now}

    def _worker(self) -> None:
        # Prefer the app-managed handler installed beside the legacy runtime. The legacy
        # handler.py is intentionally left untouched for other tools, but can be old and
        # launch python.exe with a visible console on every request.
        sys.path.insert(0, str(self.root))
        managed_handler = self.root / "deepseekchat_service_handler.py"
        try:
            if os.name == "nt" and not managed_handler.is_file():
                raise ImportError(
                    "На Windows общий сервис требует app-managed deepseekchat_service_handler.py "
                    "с AppContainer-режимом; запуск legacy handler запрещён."
                )
            if managed_handler.is_file():
                module_name = f"_deepseekchat_managed_handler_{threading.get_ident()}"
                spec = importlib.util.spec_from_file_location(module_name, managed_handler)
                if spec is None or spec.loader is None:
                    raise ImportError(f"Не удалось создать загрузчик для {managed_handler}")
                module = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = module
                try:
                    spec.loader.exec_module(module)
                except Exception:
                    sys.modules.pop(module_name, None)
                    raise
                run_handler = getattr(module, "run")
            else:
                # Compatibility for direct use of the service without the desktop installer.
                # Load the handler by its exact root path rather than ``import handler``:
                # Python's module cache could otherwise reuse a handler from another
                # temporary sandbox root or a previous service instance in this process.
                legacy_handler = self.root / "handler.py"
                if legacy_handler.is_file():
                    module_name = f"_deepseekchat_legacy_handler_{threading.get_ident()}"
                    spec = importlib.util.spec_from_file_location(module_name, legacy_handler)
                    if spec is None or spec.loader is None:
                        raise ImportError(f"Не удалось создать загрузчик для {legacy_handler}")
                    module = importlib.util.module_from_spec(spec)
                    sys.modules[module_name] = module
                    try:
                        spec.loader.exec_module(module)
                        run_handler = getattr(module, "run")
                    except Exception:
                        sys.modules.pop(module_name, None)
                        raise
                else:
                    from handler import run as run_handler
        except Exception as exc:
            logging.exception("Could not import sandbox task handler")
            run_handler = None
            import_error = f"Не удалось импортировать обработчик заданий: {type(exc).__name__}: {exc}"
        else:
            import_error = ""

        while not self.stopping.is_set():
            try:
                job_id = self.pending.get(timeout=0.25)
            except queue.Empty:
                continue
            slot_acquired = False
            try:
                # Pending work stays in status=queued until both a worker and the current
                # system resource budget are available. CPU/RAM pressure dynamically limits
                # concurrent Python executions without interrupting already-running tasks.
                with self._capacity_condition:
                    state = self.jobs.get(job_id)
                    cancel_event = self.cancel_events.get(job_id)
                    while (
                        state is not None
                        and state.get("status") == "queued"
                        and not self.stopping.is_set()
                        and not (cancel_event and cancel_event.is_set())
                        and self._running_jobs >= self.resource_monitor.recommended_slots
                    ):
                        self._capacity_condition.wait(timeout=1.0)
                        state = self.jobs.get(job_id)
                        cancel_event = self.cancel_events.get(job_id)
                    if state is None:
                        continue
                    if (self.stopping.is_set() or state.get("status") == "cancelled"
                            or (cancel_event and cancel_event.is_set())):
                        state["status"] = "cancelled"
                        state["updated_at"] = time.time()
                        state["code"] = ""
                        self._persist(job_id, state)
                        # Keep terminal status and cancellation-event cleanup atomic so
                        # observers never see a finished job retaining an Event.
                        self.cancel_events.pop(job_id, None)
                        continue
                    self._running_jobs += 1
                    slot_acquired = True
                    state["status"] = "running"
                    state["started_at"] = time.time()
                    state["updated_at"] = time.time()
                    self._persist(job_id, state)
                    code = state.get("code", "")
                    timeout = int(state.get("timeout_seconds", 180))
                    output_policy = str(state.get("output_policy") or "artifacts")
                    execution_mode = str(state.get("execution_mode") or "full_access")
                    project_domain = str(state.get("project_domain") or "")
                    handler_config = dict(state.get("handler_config") or {})
                    handler_config_error = str(state.get("handler_config_error") or "")

                if run_handler is None:
                    report = {"status": "worker_error", "exit_code": None, "stdout": "", "stderr": import_error,
                              "duration_sec": 0.0, "files": [], "files_skipped": []}
                else:
                    try:
                        handler_kwargs = {
                            "timeout": timeout,
                            "files_dir": self._job_dir(job_id) / "artifacts",
                            "project_domain": project_domain,
                            "handler_config": handler_config,
                            "handler_config_error": handler_config_error,
                        }
                        if os.name == "nt":
                            # Explicit per-job mode: full_access runs with the current
                            # Windows user's permissions; AppContainer remains an opt-in
                            # isolated mode. The handler still uses a kill-on-close Job.
                            handler_kwargs["isolation_mode"] = ("required" if execution_mode == "appcontainer" else "off")
                        # Keep the standalone shared-service compatibility path working
                        # with older external sandbox folders. Drop only a keyword that the
                        # imported handler explicitly reports as unsupported.
                        call_kwargs = dict(handler_kwargs)
                        call_kwargs["cancel_event"] = cancel_event
                        if output_policy == "desktop":
                            call_kwargs["output_policy"] = "desktop"
                        while True:
                            try:
                                report = run_handler(code, **call_kwargs)
                                break
                            except TypeError as exc:
                                message = str(exc)
                                unsupported = None
                                if "unexpected keyword argument" in message:
                                    for candidate in (
                                        "handler_config", "handler_config_error", "project_domain",
                                        "cancel_event", "output_policy",
                                    ):
                                        if candidate in message and candidate in call_kwargs:
                                            unsupported = candidate
                                            break
                                if unsupported is None:
                                    raise
                                # A handler without desktop-output support cannot safely
                                # satisfy a DeepSeekChat desktop-output job.
                                if unsupported == "output_policy" and output_policy == "desktop":
                                    raise
                                call_kwargs.pop(unsupported, None)
                    except Exception as exc:
                        logging.exception("Shared sandbox task failed: %s", job_id)
                        report = {"status": "worker_error", "exit_code": None, "stdout": "",
                                  "stderr": f"{type(exc).__name__}: {exc}", "duration_sec": 0.0,
                                  "files": [], "files_skipped": []}
                report["job"] = job_id
                with self.lock:
                    state = self.jobs.get(job_id)
                    if state is None:
                        continue
                    state["report"] = report
                    state["code"] = ""  # Do not persist generated source after execution.
                    report_status = str(report.get("status") or "error").strip().lower()
                    if report_status == "cancelled":
                        state["status"] = "cancelled"
                    elif report_status == "ok" and report.get("exit_code") == 0:
                        state["status"] = "completed"
                    else:
                        # A handler timeout/error is terminal but must never be reported
                        # to clients as a successful completion. Detailed status remains
                        # available in report.json (e.g. timeout or worker_error).
                        state["status"] = "failed"
                    state["updated_at"] = time.time()
                    state.pop("error", None)
                    self._persist(job_id, state)
                    # The status transition and Event release share this lock. This keeps
                    # queue metrics and maintenance checks from observing terminal jobs
                    # that still retain cancellation state during the worker's finally block.
                    self.cancel_events.pop(job_id, None)
                    # Keep large stdout/stderr only on disk; get() loads it lazily.
                    state.pop("report", None)
                    self._last_activity_monotonic = time.monotonic()
                self._cleanup_old_jobs(preserve_job_ids={job_id})
            except Exception as exc:
                logging.exception("Shared sandbox worker loop failed for job %s", job_id)
                with self.lock:
                    state = self.jobs.get(job_id)
                    if state is not None and state.get("status") not in ("completed", "cancelled", "interrupted"):
                        state["status"] = "failed"
                        state["updated_at"] = time.time()
                        state["code"] = ""
                        state["error"] = f"{type(exc).__name__}: {exc}"[:2000]
                        try:
                            self._persist(job_id, state)
                        except Exception:
                            logging.exception("Could not persist sandbox failure state")
                        self.cancel_events.pop(job_id, None)
            finally:
                with self._capacity_condition:
                    if slot_acquired:
                        self._running_jobs = max(0, self._running_jobs - 1)
                    state = self.jobs.get(job_id)
                    if state is None or state.get("status") in ("completed", "failed", "cancelled", "interrupted"):
                        self.cancel_events.pop(job_id, None)
                    self._capacity_condition.notify_all()
                self.pending.task_done()

    def get(self, job_id: str, client_id: str) -> dict | None:
        with self.lock:
            state = self.jobs.get(job_id)
            if not state or not hmac.compare_digest(str(state.get("client_id") or ""), str(client_id or "")):
                return None
            result = {k: v for k, v in state.items()
                      if k not in {"code", "client_id", "report", "handler_config", "handler_config_error"}}
            terminal = state.get("status") in ("completed", "failed", "cancelled", "interrupted")
        # Load the potentially large report on demand and release it with the request
        # response. Never follow a replaced symlink into an unrelated file.
        report_path = self._job_dir(job_id) / "report.json"
        if terminal and not report_path.is_symlink() and report_path.is_file():
            try:
                report = json.loads(report_path.read_text(encoding="utf-8"))
                if isinstance(report, dict):
                    result["report"] = report
            except (OSError, ValueError):
                logging.warning("Could not load sandbox report for job %s", job_id, exc_info=True)
        elif "report" in state and isinstance(state.get("report"), dict):
            # Compatibility for in-flight transitional state in older callers.
            result["report"] = state["report"]
        return result

    def acknowledge(self, job_id: str, client_id: str) -> str | None:
        """Remove a terminal job after its report has been consumed by its owner.

        Returns ``"cleaned"`` on removal, ``"not_terminal"`` while the job may still
        be in use, or ``None`` when the job is missing or belongs to another client.
        Only the per-job temporary directory is removed; Desktop output files are
        outside this directory and are intentionally retained for the user.
        """
        if not JOB_ID_RE.fullmatch(str(job_id or "")):
            return None
        with self.lock:
            state = self.jobs.get(job_id)
            if not state or not hmac.compare_digest(str(state.get("client_id") or ""), str(client_id or "")):
                return None
            if state.get("status") not in ("completed", "failed", "cancelled", "interrupted"):
                return "not_terminal"
            folder = self._job_dir(job_id)
            if _is_link_or_junction(folder):
                return None
            self._remove_job_directory(folder)
            return "cleaned"

    def cancel(self, job_id: str, client_id: str) -> bool:
        with self.lock:
            state = self.jobs.get(job_id)
            if not state or not hmac.compare_digest(str(state.get("client_id") or ""), str(client_id or "")):
                return False
            if state.get("status") in ("completed", "failed", "cancelled", "interrupted"):
                return True
            self.cancel_events.setdefault(job_id, threading.Event()).set()
            if state.get("status") == "queued":
                state["status"] = "cancelled"
                state["updated_at"] = time.time()
                state["code"] = ""
                self._persist(job_id, state)
                # A queued task does not need its Event after terminal cancellation.
                self.cancel_events.pop(job_id, None)
            self._capacity_condition.notify_all()
            return True

    def counts(self) -> dict:
        self.prune_expired_clients()
        with self.lock:
            statuses = [state.get("status") for state in self.jobs.values()]
            return {"active": sum(1 for x in statuses if x == "running"),
                    "queued": sum(1 for x in statuses if x == "queued"), "workers": self.max_workers,
                    "clients": len(self.clients)}

    def shutdown(self) -> None:
        self.stopping.set()
        with self._capacity_condition:
            self._capacity_condition.notify_all()
            for job_id, state in self.jobs.items():
                if state.get("status") in ("queued", "running"):
                    self.cancel_events.setdefault(job_id, threading.Event()).set()
                    if state.get("status") == "queued":
                        state["status"] = "cancelled"
                        state["updated_at"] = time.time()
                        state["code"] = ""
                        self._persist(job_id, state)
                        self.cancel_events.pop(job_id, None)
        for thread in self.worker_threads:
            thread.join(timeout=3.0)
        self.maintenance_thread.join(timeout=1.0)
        self.resource_monitor.close(timeout=0.5)


class SandboxHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def create_handler(manager: JobManager, root: Path, token: str, settings: dict):
    class Handler(BaseHTTPRequestHandler):
        server_version = "DeepSeekChatSandbox/1"

        def log_message(self, fmt, *args):
            logging.info("sandbox-service %s - %s", self.address_string(), fmt % args)

        def _json(self, status: int, value: dict) -> None:
            raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _authenticated(self) -> bool:
            received = self.headers.get("Authorization", "")
            return received.startswith("Bearer ") and hmac.compare_digest(received[7:].strip(), token)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length < 1 or length > MAX_BODY:
                raise ValueError("Некорректный размер тела запроса.")
            body = self.rfile.read(length)
            value = json.loads(body.decode("utf-8"))
            if not isinstance(value, dict):
                raise ValueError("Ожидался JSON-объект.")
            return value

        def do_GET(self):
            if self.path == "/health":
                self._json(200, {"ok": True, "service": "Cloud Agent Sandbox", "version": SERVICE_VERSION,
                                 "pid": os.getpid(), "root": str(root), "port": int(settings["port"]), **manager.counts()})
                return
            if not self._authenticated():
                self._json(401, {"error": "Требуется токен общего сервиса."})
                return
            match = re.fullmatch(r"/v1/jobs/([0-9a-f]{32})", self.path)
            if not match:
                self._json(404, {"error": "Маршрут не найден."})
                return
            client_id = self.headers.get("X-Client-ID", "")
            session_id = self.headers.get("X-Client-Session-ID", "")
            if session_id:
                try:
                    manager.heartbeat_client(session_id, client_id)
                except ServiceDrainingError as exc:
                    self._json(503, {"error": str(exc)})
                    return
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                    return
            job = manager.get(match.group(1), client_id)
            if job is None:
                self._json(404, {"error": "Задание не найдено."})
                return
            self._json(200, {"job": job})

        def do_POST(self):
            ack_match = re.fullmatch(r"/v1/jobs/([0-9a-f]{32})/ack", self.path)
            if ack_match:
                if not self._authenticated():
                    self._json(401, {"error": "Требуется токен общего сервиса."})
                    return
                client_id = self.headers.get("X-Client-ID", "")
                session_id = self.headers.get("X-Client-Session-ID", "")
                if session_id:
                    try:
                        manager.heartbeat_client(session_id, client_id)
                    except ServiceDrainingError as exc:
                        self._json(503, {"error": str(exc)})
                        return
                    except ValueError as exc:
                        self._json(400, {"error": str(exc)})
                        return
                outcome = manager.acknowledge(ack_match.group(1), client_id)
                if outcome is None:
                    self._json(404, {"error": "Задание не найдено."})
                elif outcome == "not_terminal":
                    self._json(409, {"error": "Нельзя удалить временные данные до завершения задания."})
                else:
                    self._json(200, {"ok": True, "cleaned": True})
                return

            allowed = {"/v1/jobs", "/v1/admin/shutdown", "/v1/clients/heartbeat", "/v1/clients/unregister"}
            if self.path not in allowed:
                self._json(404, {"error": "Маршрут не найден."})
                return
            if not self._authenticated():
                self._json(401, {"error": "Требуется токен общего сервиса."})
                return
            if self.path == "/v1/admin/shutdown":
                self._json(200, {"ok": True, "message": "Останавливаю общий сервис для всех клиентов."})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            if self.path in ("/v1/clients/heartbeat", "/v1/clients/unregister"):
                client_id = self.headers.get("X-Client-ID", "")
                session_id = self.headers.get("X-Client-Session-ID", "")
                try:
                    if self.path.endswith("/heartbeat"):
                        clients = manager.heartbeat_client(session_id, client_id)
                        self._json(200, {"ok": True, "clients": clients,
                                         "lease_seconds": CLIENT_LEASE_SECONDS})
                    else:
                        clients = manager.unregister_client(session_id, client_id)
                        self._json(200, {"ok": True, "clients": clients})
                except ServiceDrainingError as exc:
                    self._json(503, {"error": str(exc)})
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                return
            try:
                payload = self._read_json()
                header_client_id = self.headers.get("X-Client-ID", "")
                payload_client_id = str(payload.get("client_id") or "")
                if not header_client_id or not hmac.compare_digest(header_client_id, payload_client_id):
                    self._json(403, {"error": "X-Client-ID должен совпадать с client_id задания."})
                    return
                session_id = self.headers.get("X-Client-Session-ID", "")
                if session_id:
                    manager.heartbeat_client(session_id, header_client_id)
                result = manager.submit(payload)
                self._json(202, {"job": result})
            except OverflowError as exc:
                self._json(429, {"error": str(exc)})
            except ServiceDrainingError as exc:
                self._json(503, {"error": str(exc)})
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._json(400, {"error": str(exc)})
            except Exception as exc:
                logging.exception("Cannot enqueue sandbox job")
                self._json(500, {"error": f"Ошибка постановки задачи: {type(exc).__name__}: {exc}"})

        def do_DELETE(self):
            if not self._authenticated():
                self._json(401, {"error": "Требуется токен общего сервиса."})
                return
            match = re.fullmatch(r"/v1/jobs/([0-9a-f]{32})", self.path)
            if not match:
                self._json(404, {"error": "Маршрут не найден."})
                return
            client_id = self.headers.get("X-Client-ID", "")
            session_id = self.headers.get("X-Client-Session-ID", "")
            if session_id:
                try:
                    manager.heartbeat_client(session_id, client_id)
                except ServiceDrainingError as exc:
                    self._json(503, {"error": str(exc)})
                    return
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                    return
            if not manager.cancel(match.group(1), client_id):
                self._json(404, {"error": "Задание не найдено."})
                return
            self._json(200, {"ok": True, "status": "cancellation_requested"})

    return Handler


def health_check(host: str, port: int, timeout: float = 0.8) -> dict | None:
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/health", timeout=timeout) as resp:
            data = json.loads(resp.read(65536).decode("utf-8"))
            return data if isinstance(data, dict) and data.get("ok") is True else None
    except Exception:
        return None


def cleanup_service_logs(state_dir: Path, *, include_console: bool = False) -> list[Path]:
    """Delete generated service logs after a confirmed clean stop only.

    Persistent job metadata and artifacts are deliberately outside this cleanup. Symlinks
    are never followed or removed, so a replaced log path cannot redirect deletion.
    Returns paths that could not be deleted; callers may treat cleanup as best-effort.
    """
    state_dir = Path(state_dir)
    if state_dir.is_symlink() or not state_dir.is_dir():
        return []

    candidates = [state_dir / "service.log"]
    try:
        candidates.extend(
            item for item in state_dir.glob("service.log.*")
            if item.name.removeprefix("service.log.").isdigit()
        )
    except OSError:
        pass
    if include_console:
        candidates.append(state_dir / "service.console.log")

    failures: list[Path] = []
    for candidate in candidates:
        try:
            if candidate.is_symlink():
                continue
            if candidate.is_file():
                candidate.unlink(missing_ok=True)
        except OSError:
            failures.append(candidate)
    return failures


def stop_service(root: Path) -> tuple[bool, str]:
    root = root.resolve()
    settings = read_settings(root)
    token_path = root / TOKEN_NAME
    try:
        token = token_path.read_text(encoding="ascii").strip()
    except OSError:
        return False, "Файл токена не найден; общий сервис, вероятно, не запущен."
    req = urllib.request.Request(
        f"http://127.0.0.1:{settings['port']}/v1/admin/shutdown", data=b"{}", method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=2) as resp:
            data = json.loads(resp.read(65536).decode("utf-8"))
            return bool(data.get("ok")), str(data.get("message") or "Запрос остановки отправлен.")
    except Exception as exc:
        return False, f"Не удалось остановить сервис: {type(exc).__name__}: {exc}"


def serve(root: Path, host: str | None = None, port: int | None = None, workers: int | None = None) -> int:
    root = root.resolve()
    if not root.is_dir():
        raise RuntimeError(f"Папка песочницы не найдена: {root}")
    if not all((root / name).is_file() for name in ("handler.py", "sbx.py")):
        raise RuntimeError("В общей папке песочницы должны быть handler.py и sbx.py.")
    settings = read_settings(root)
    if host and host not in ("127.0.0.1", "localhost", "::1"):
        raise RuntimeError("В этой версии общий сервис разрешено привязывать только к loopback (localhost).")
    host = "127.0.0.1"
    if port is not None:
        settings["port"] = max(1024, min(65535, int(port)))
    if workers is not None:
        settings["max_workers"] = max(1, min(8, int(workers)))
    # Create/update shared settings for all clients if an explicit override was passed.
    try:
        _atomic_json(root / SETTINGS_NAME, settings)
    except OSError:
        pass
    token = load_or_create_token(root)
    state_dir = root / SERVICE_DIRNAME
    state_dir.mkdir(parents=True, exist_ok=True)
    configure_rotating_file_logging(state_dir / "service.log")
    manager = JobManager(root, settings["max_workers"], settings["max_pending"],
                         settings["retention_days"], settings["max_jobs_size_mb"])
    server = SandboxHTTPServer((host, int(settings["port"])), create_handler(manager, root, token, settings))
    logging.info("Shared sandbox service started on %s:%s with %s workers", host, settings["port"], settings["max_workers"])
    print(f"Shared sandbox service ready: http://{host}:{settings['port']} | workers={settings['max_workers']} | root={root}", flush=True)
    monitor_ready = threading.Event()

    def auto_shutdown_monitor() -> None:
        # Wait until serve_forever is about to run; BaseServer.shutdown() must be
        # called from a different thread while serve_forever is active.
        monitor_ready.wait()
        while not manager.stopping.wait(1.0):
            if manager.claim_auto_shutdown_if_idle():
                logging.info("Idle timeout reached with no queued or running jobs; stopping shared sandbox service.")
                threading.Thread(target=server.shutdown, name="SandboxAutoShutdown", daemon=True).start()
                return

    monitor = threading.Thread(target=auto_shutdown_monitor, name="SandboxAutoShutdownMonitor", daemon=True)
    monitor.start()
    clean_shutdown = False
    try:
        monitor_ready.set()
        server.serve_forever(poll_interval=0.2)
        # Reaching this point means shutdown was requested and serve_forever returned
        # normally. Exceptions and forced termination preserve logs for diagnosis.
        clean_shutdown = True
    finally:
        manager.shutdown()
        server.server_close()
        if clean_shutdown:
            logging.info("Shared sandbox service stopped")
            # Close file handles before removing the log files (important on Windows).
            logging.shutdown()
            cleanup_service_logs(state_dir)
            global _CLEAN_SERVICE_STOP_ROOT
            _CLEAN_SERVICE_STOP_ROOT = root
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DeepSeekChat shared local sandbox service")
    parser.add_argument("--root", required=True, help="Путь к общей папке sandbox")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int)
    parser.add_argument("--workers", type=int)
    parser.add_argument("--stop", action="store_true", help="Остановить уже работающий общий сервис")
    args = parser.parse_args(argv)
    root = Path(args.root).expanduser().resolve()
    if args.stop:
        ok, message = stop_service(root)
        print(message)
        return 0 if ok else 1
    try:
        return serve(root, args.host, args.port, args.workers)
    except OSError as exc:
        logging.exception("Could not bind shared sandbox service")
        print(f"Не удалось запустить общий сервис: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        logging.exception("Shared sandbox service startup failed")
        print(f"Ошибка общего сервиса: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


def _finish_clean_standalone_exit(root: Path) -> None:
    """Release redirected console handles, then remove the small console log."""
    streams = []
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and all(stream is not item for item in streams):
            streams.append(stream)
    for stream in streams:
        try:
            stream.flush()
        except Exception:
            pass
    for stream in streams:
        try:
            stream.close()
        except Exception:
            pass
    cleanup_service_logs(root / SERVICE_DIRNAME, include_console=True)


if __name__ == "__main__":
    exit_code = main()
    # Only a normally stopped service sets this marker. A --stop client, startup error,
    # or exception path must not erase logs belonging to a running/failed service.
    if exit_code == 0 and _CLEAN_SERVICE_STOP_ROOT is not None:
        _finish_clean_standalone_exit(_CLEAN_SERVICE_STOP_ROOT)
    raise SystemExit(exit_code)
