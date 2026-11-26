from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Callable

from app.core.paths import APP_ROOT
from app.core.process_lifecycle import ChildProcessSupervisor
from app.sandbox.shared_service import (
    SERVICE_DIRNAME, SERVICE_VERSION, load_or_create_token, read_settings, health_check, cleanup_service_logs,
    stop_service as request_stop_service,
)

_LOG = logging.getLogger(__name__)


def _is_link_or_junction(path: Path) -> bool:
    """Detect symbolic links and Windows junctions before replacing helper files."""
    try:
        return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())
    except OSError:
        return True


def _find_bundled_sandbox_file(filename: str) -> Path | None:
    """Find a bundled sandbox helper in source, PyInstaller data, or beside the EXE.

    PyInstaller 6+ places collected data in ``_internal`` by default, while the
    build script also copies compatibility helpers beside the executable. Search
    both locations so frozen builds work regardless of which layout they use.
    """
    candidates: list[Path] = []

    # Source layout and the standard PyInstaller ``_internal/sandbox`` location.
    try:
        candidates.append(Path(__file__).resolve().parents[2] / "sandbox" / filename)
    except (OSError, IndexError):
        pass

    # Explicit PyInstaller bundle root is more reliable than inferring from __file__.
    bundle_root = getattr(sys, "_MEIPASS", None)
    if bundle_root:
        candidates.append(Path(bundle_root) / "sandbox" / filename)

    # Legacy/helper files copied by build.bat beside the EXE.
    if getattr(sys, "frozen", False):
        try:
            candidates.append(Path(sys.executable).resolve().parent / "sandbox" / filename)
        except OSError:
            pass

    seen: set[str] = set()
    for candidate in candidates:
        key = os.path.normcase(str(candidate))
        if key in seen:
            continue
        seen.add(key)
        if candidate.is_file():
            return candidate
    return None


def resolve_sandbox_path(config, *, app_root: Path | None = None) -> Path:
    """Resolve a sandbox path that follows the project when the project is moved.

    Project-managed paths are recalculated from the current app root. A manually selected
    external path is stored as ``path_mode=custom`` and remains authoritative even when
    temporarily missing. Legacy configs are migrated conservatively: a missing old
    ``.../sandbox`` path is treated as a moved project sandbox when the current sibling
    sandbox exists; an existing path outside the project is preserved as custom.
    """
    sandbox_cfg = config.snapshot().get("sandbox", {})
    raw = str(sandbox_cfg.get("path") or "").strip()
    mode = str(sandbox_cfg.get("path_mode") or "").strip().lower()
    active_app_root = Path(app_root or APP_ROOT).expanduser().resolve()
    project_root = (active_app_root / "sandbox").resolve()

    if mode == "custom" and raw:
        resolved = Path(raw).expanduser().resolve()
        target_mode = "custom"
    elif mode == "project":
        resolved = project_root
        target_mode = "project"
    elif not raw:
        # Empty means no sandbox has been selected yet. Return the conventional location
        # without marking it configured; bootstrap still performs its full-runtime scan.
        return project_root
    else:
        legacy_path = Path(raw).expanduser()
        try:
            legacy_resolved = legacy_path.resolve()
            same_as_current_project = (
                os.path.normcase(str(legacy_resolved)) == os.path.normcase(str(project_root))
            )
            # Renaming/moving the project makes its previous absolute path disappear.
            # When the current project contains its own sandbox, migrate to that sibling.
            missing_old_project_sandbox = (
                not legacy_path.exists()
                and legacy_path.name.casefold() == "sandbox"
                and project_root.exists()
            )
        except OSError:
            legacy_resolved = project_root
            same_as_current_project = False
            missing_old_project_sandbox = False
        if same_as_current_project or missing_old_project_sandbox:
            resolved = project_root
            target_mode = "project"
        else:
            # Existing legacy paths outside the project are presumed to be user-selected.
            resolved = legacy_resolved
            target_mode = "custom"

    normalized = str(resolved)
    if raw != normalized or mode != target_mode:
        try:
            config.save({"sandbox": {"path": normalized, "path_mode": target_mode}})
        except Exception:
            _LOG.debug("Could not persist the resolved sandbox path", exc_info=True)
    return resolved


def validate_sandbox_path(path: Path, require_runtime: bool = False) -> tuple[bool, str]:
    """Validate the shared runtime directory without touching any shared queues."""
    try:
        root = path.resolve()
        if not root.is_dir():
            return False, "Папка песочницы не найдена."
        for required in ("handler.py", "sbx.py"):
            if not (root / required).is_file():
                return False, f"В папке песочницы нет обязательного файла {required}."
        if require_runtime and not (root / "python" / "python.exe").is_file():
            return False, "Для собранного EXE нужен sandbox\\python\\python.exe из полной старой песочницы."
        if (root / SERVICE_DIRNAME).is_symlink() or getattr((root / SERVICE_DIRNAME), "is_junction", lambda: False)():
            return False, "Каталог состояния общего сервиса является ссылкой/junction; запуск отменён."
        return True, "Папка песочницы готова."
    except OSError as exc:
        return False, f"Не удалось проверить папку песочницы: {exc}"


def _same_path(a: str | Path, b: str | Path) -> bool:
    try:
        return os.path.normcase(str(Path(a).resolve())) == os.path.normcase(str(Path(b).resolve()))
    except OSError:
        return str(a).casefold() == str(b).casefold()


def _read_json_response(response) -> dict:
    try:
        value = json.loads(response.read(4 * 1024 * 1024).decode("utf-8"))
        return value if isinstance(value, dict) else {}
    except Exception as exc:
        raise RuntimeError(f"Общий сервис вернул некорректный ответ: {exc}") from exc


def _windows_service_creation_flags() -> int:
    """Launch the background service without creating or inheriting a console window.

    The service redirects stdout/stderr to its own log file, so it never needs an
    interactive console. In particular, do not combine CREATE_NO_WINDOW with
    DETACHED_PROCESS: Windows ignores CREATE_NO_WINDOW for that combination.
    """
    return int(
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )


class SandboxController:
    """Client for one shared loopback sandbox service.

    Each running application instance registers a leased client session. Closing one
    client never stops a service still used by other apps; an idle service exits only
    after all client leases are gone and all queued/running jobs have finished.
    Jobs and artifacts are isolated by UUID under .deepseekchat_service/jobs/<id>.
    This service is a job broker, not an OS-level security boundary.
    """

    def __init__(self, config, on_log: Callable[[str], None] | None = None,
                 process_supervisor: ChildProcessSupervisor | None = None):
        self.config = config
        self.on_log = on_log or (lambda _message: None)
        self.root = resolve_sandbox_path(config)
        self._lock = threading.RLock()
        self._closed = False
        self._preserve_jobs_on_close = False
        self._active_jobs: set[str] = set()
        self._service_proc: subprocess.Popen | None = None
        self.process_supervisor = process_supervisor
        sandbox_cfg = config.snapshot().get("sandbox", {})
        self.client_id = str(sandbox_cfg.get("client_id") or uuid.uuid4().hex)
        # client_id is the logical client identity used to authorize jobs. session_id
        # is unique for each live application process, so two copies of an app never
        # overwrite each other's presence information.
        self.session_id = uuid.uuid4().hex
        self._heartbeat_stop = threading.Event()
        self._heartbeat_thread: threading.Thread | None = None
        self._session_registered = False

    def _log(self, text: str) -> None:
        _LOG.info("[sandbox-service] %s", text)
        try:
            self.on_log(text)
        except Exception:
            pass

    def _settings(self) -> dict:
        self.root = resolve_sandbox_path(self.config)
        settings = read_settings(self.root)
        cloud_cfg = self.config.snapshot().get("cloud_agent", {})
        try:
            requested_workers = max(1, min(8, int(cloud_cfg.get("max_concurrent_jobs", 2))))
        except (TypeError, ValueError, OverflowError):
            requested_workers = 2
        # Keep the sandbox service pool at least as large as Cloud Agent's
        # dispatcher limit. Never lower a manually configured larger pool.
        desired_workers = max(int(settings.get("max_workers", 4)), requested_workers)
        if desired_workers != int(settings.get("max_workers", 4)):
            settings["max_workers"] = desired_workers
            path = self.root / ".deepseekchat_service.json"
            if _is_link_or_junction(path):
                raise RuntimeError("Файл настроек общего сервиса является ссылкой; изменение числа исполнителей отменено.")
            temporary = path.with_name(path.name + f".{uuid.uuid4().hex}.tmp")
            try:
                temporary.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(temporary, path)
            except OSError as exc:
                temporary.unlink(missing_ok=True)
                raise RuntimeError(f"Не удалось сохранить число исполнителей песочницы: {exc}") from exc
        return settings

    def _health(self, timeout: float = 0.7) -> dict | None:
        settings = self._settings()
        return health_check("127.0.0.1", int(settings["port"]), timeout=timeout)

    def status(self) -> dict:
        configured_path = str(self.config.snapshot().get("sandbox", {}).get("path") or "").strip()
        self.root = resolve_sandbox_path(self.config)
        if not configured_path:
            return {"path": str(self.root), "configured": False, "ready": False,
                    "service_running": False, "message": "Папка общей песочницы не выбрана. Укажи её в настройках."}
        ok, reason = validate_sandbox_path(self.root, require_runtime=bool(getattr(sys, "frozen", False)))
        if not ok:
            return {"path": str(self.root), "configured": False, "ready": False,
                    "service_running": False, "message": reason}
        settings = self._settings()
        health = health_check("127.0.0.1", int(settings["port"]))
        if not health:
            return {"path": str(self.root), "configured": True, "ready": False,
                    "service_running": False, "service_url": f"http://127.0.0.1:{settings['port']}",
                    "port": settings["port"], "max_workers": settings["max_workers"],
                    "message": f"Общий сервис не запущен на порту {settings['port']}. Он запустится автоматически при первом запросе к песочнице."}
        if not _same_path(health.get("root", ""), self.root):
            return {"path": str(self.root), "configured": True, "ready": False,
                    "service_running": True, "service_url": f"http://127.0.0.1:{settings['port']}",
                    "message": "На этом порту уже работает общий сервис для другой папки sandbox. Укажи ту же общую папку или измени порт в .deepseekchat_service.json."}
        try:
            running_version = int(health.get("version", 1))
        except (TypeError, ValueError):
            running_version = 1
        if running_version < SERVICE_VERSION:
            active = int(health.get("active", 0) or 0)
            queued = int(health.get("queued", 0) or 0)
            return {"path": str(self.root), "configured": True, "ready": False,
                    "service_running": True, "service_url": f"http://127.0.0.1:{settings['port']}",
                    "port": int(health.get("port", settings["port"])),
                    "active_jobs": active, "queued_jobs": queued,
                    "message": "Работает устаревшая версия общего сервиса, которая может использовать ранее загруженный обработчик заданий. "
                               f"Заданий в работе: {active}, в очереди: {queued}. Закрой все приложения, использующие песочницу, "
                               "останови старый сервис и повтори первый запрос."}
        return {"path": str(self.root), "configured": True, "ready": True,
                "service_running": True, "service_url": f"http://127.0.0.1:{settings['port']}",
                "port": int(health.get("port", settings["port"])),
                "max_workers": int(health.get("workers", settings["max_workers"])),
                "active_clients": int(health.get("clients", 0)),
                "active_jobs": int(health.get("active", 0)), "queued_jobs": int(health.get("queued", 0)),
                "message": f"Общий сервис работает: клиентов {health.get('clients', 0)}, исполнителей {health.get('workers', settings['max_workers'])}; в работе {health.get('active', 0)}, в очереди {health.get('queued', 0)}."}

    def _runtime(self) -> Path:
        embedded = self.root / "python" / "python.exe"
        if embedded.is_file():
            return embedded.resolve()
        if getattr(sys, "frozen", False):
            raise RuntimeError("Для EXE нужен sandbox\\python\\python.exe из полной старой песочницы.")
        return Path(sys.executable).resolve()

    def _service_script(self) -> Path:
        target = self.root / ".deepseekchat_shared_service.py"
        candidates = [Path(__file__).with_name("shared_service.py")]

        # In PyInstaller builds, data files are extracted under _MEIPASS/_internal.
        # Use the explicit bundle path if the module's __file__ is not materialized.
        bundle_root = getattr(sys, "_MEIPASS", None)
        if bundle_root:
            candidates.append(Path(bundle_root) / "app" / "sandbox" / "shared_service.py")
        candidates.append(Path(APP_ROOT) / "app" / "sandbox" / "shared_service.py")

        source = None
        for candidate in candidates:
            try:
                if candidate.is_file():
                    source = candidate
                    break
            except OSError:
                continue

        if source is None:
            searched = "; ".join(str(candidate) for candidate in candidates)
            _LOG.error(
                "Bundled shared_service.py is missing; module_file=%s; bundle_root=%s; searched=%s",
                __file__, bundle_root, searched,
            )
            raise RuntimeError(
                "В приложении не найден обязательный файл shared_service.py. "
                f"Проверены пути: {searched}. "
                "Пакет приложения неполный; переустанови последнюю полную сборку."
            )

        # Refresh the on-disk entry point atomically. If an older process is already loaded,
        # start() detects its version, waits for it to become idle, and stops it before relaunch.
        tmp = None
        try:
            if _is_link_or_junction(target):
                raise RuntimeError("Файл общего сервиса является ссылкой/junction; запуск отменён.")
            source_bytes = source.read_bytes()
            if not source_bytes:
                raise RuntimeError(f"Файл общего сервиса пуст: {source}")
            if target.is_file() and target.read_bytes() == source_bytes:
                return target
            tmp = target.with_name(target.name + f".{uuid.uuid4().hex}.tmp")
            tmp.write_bytes(source_bytes)
            os.replace(tmp, target)
            tmp = None
        except RuntimeError:
            raise
        except OSError as exc:
            raise RuntimeError(
                f"Не удалось подготовить общий сервис в папке sandbox из {source}: {exc}"
            ) from exc
        finally:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    _LOG.debug("Could not remove temporary shared-service file %s", tmp, exc_info=True)
        return target

    def _install_shared_client(self) -> None:
        """Place the tiny, stdlib-only client helper in the shared sandbox root for other apps."""
        target = self.root / "deepseekchat_shared_client.py"
        source = _find_bundled_sandbox_file("shared_client.py")
        if source is None:
            raise RuntimeError("В приложении отсутствует sandbox/shared_client.py для внешних клиентов. Пересобери приложение из полного проекта.")
        try:
            if target.is_file() and target.read_bytes() == source.read_bytes():
                return
            tmp = target.with_name(target.name + f".{uuid.uuid4().hex}.tmp")
            shutil.copy2(source, tmp)
            os.replace(tmp, target)
        except OSError as exc:
            raise RuntimeError(f"Не удалось установить библиотеку общего сервиса в sandbox: {exc}") from exc

    def _install_service_handler(self) -> None:
        """Install the app-managed task runner without overwriting a user's legacy handler.py."""
        target = self.root / "deepseekchat_service_handler.py"
        source = _find_bundled_sandbox_file("handler.py")
        if source is None:
            raise RuntimeError(
                "В сборке не найден встроенный обработчик sandbox/handler.py. "
                "Пересобери приложение обновлённым build.bat или скопируй handler.py "
                r"в dist\Chat\_internal\sandbox\handler.py."
            )
        try:
            if target.is_file() and not _is_link_or_junction(target) and target.read_bytes() == source.read_bytes():
                return
            if _is_link_or_junction(target):
                raise RuntimeError("Файл deepseekchat_service_handler.py является ссылкой/junction; обновление отменено.")
            tmp = target.with_name(target.name + f".{uuid.uuid4().hex}.tmp")
            shutil.copy2(source, tmp)
            os.replace(tmp, target)
        except RuntimeError:
            raise
        except OSError as exc:
            raise RuntimeError(f"Не удалось установить актуальный обработчик заданий в sandbox: {exc}") from exc


    def _install_task_dispatcher(self) -> None:
        """Install the allow-listed JSON dispatcher without touching legacy user files."""
        target = self.root / "deepseekchat_task_dispatcher.py"
        source = _find_bundled_sandbox_file("task_dispatcher.py")
        if source is None:
            raise RuntimeError(
                "В сборке отсутствует встроенный JSON-диспетчер sandbox/task_dispatcher.py. "
                "Переустанови обновлённую версию Cloud Agent."
            )
        try:
            if target.is_file() and not _is_link_or_junction(target) and target.read_bytes() == source.read_bytes():
                return
            if _is_link_or_junction(target):
                raise RuntimeError("Файл deepseekchat_task_dispatcher.py является ссылкой/junction; обновление отменено.")
            temporary = target.with_name(target.name + f".{uuid.uuid4().hex}.tmp")
            shutil.copy2(source, temporary)
            os.replace(temporary, target)
        except RuntimeError:
            raise
        except OSError as exc:
            raise RuntimeError(f"Не удалось установить JSON-диспетчер в sandbox: {exc}") from exc

    def _install_appcontainer_helpers(self) -> None:
        """Install private, app-managed isolation helpers without replacing legacy sbx files."""
        helpers = {
            "appcontainer_runner.py": "deepseekchat_appcontainer_runner.py",
            "sbx.py": "deepseekchat_appcontainer_sbx.py",
            "sbx_ipc.py": "deepseekchat_appcontainer_sbx_ipc.py",
            "appcontainer_broker.py": "deepseekchat_appcontainer_broker.py",
            "network_gateway.py": "deepseekchat_appcontainer_network_gateway.py",
        }
        for source_name, target_name in helpers.items():
            source = _find_bundled_sandbox_file(source_name)
            if source is None:
                raise RuntimeError(
                    f"В сборке отсутствует sandbox/{source_name}. Пересобери приложение обновлённым build.bat."
                )
            target = self.root / target_name
            try:
                if target.is_file() and not _is_link_or_junction(target) and target.read_bytes() == source.read_bytes():
                    continue
                if _is_link_or_junction(target):
                    raise RuntimeError(f"Файл {target_name} является ссылкой/junction; обновление отменено.")
                temp = target.with_name(target.name + f".{uuid.uuid4().hex}.tmp")
                shutil.copy2(source, temp)
                os.replace(temp, target)
            except RuntimeError:
                raise
            except OSError as exc:
                raise RuntimeError(f"Не удалось установить компонент изоляции {target_name}: {exc}") from exc

    def _request(self, method: str, path: str, payload: dict | None = None, timeout: float = 3.0) -> dict:
        settings = self._settings()
        token = load_or_create_token(self.root)
        raw = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {"Authorization": f"Bearer {token}", "X-Client-ID": self.client_id}
        # Closing clients may keep polling an already-submitted job until the
        # service finishes it, but those polls must not re-register the session.
        if not self._closed or path.endswith("/unregister"):
            headers["X-Client-Session-ID"] = self.session_id
        if raw is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(f"http://127.0.0.1:{settings['port']}{path}", data=raw,
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return _read_json_response(response)
        except urllib.error.HTTPError as exc:
            body = _read_json_response(exc)
            raise RuntimeError(str(body.get("error") or f"Общий сервис вернул HTTP {exc.code}")) from exc
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            raise RuntimeError(f"Не удалось связаться с общим сервисом: {type(exc).__name__}: {exc}") from exc

    def _heartbeat_loop(self) -> None:
        while not self._heartbeat_stop.wait(5.0):
            try:
                self._request("POST", "/v1/clients/heartbeat", {}, timeout=2.0)
                self._session_registered = True
            except Exception as exc:
                # Temporary service restarts/network errors are recoverable; a later
                # heartbeat re-registers the same session automatically.
                _LOG.debug("Sandbox session heartbeat failed: %s", exc)

    def _ensure_client_session(self) -> None:
        # The immediate heartbeat confirms the server has accepted this session
        # before start() returns. The background heartbeat keeps idle clients alive.
        self._heartbeat_stop.clear()
        self._request("POST", "/v1/clients/heartbeat", {}, timeout=3.0)
        self._session_registered = True
        with self._lock:
            if self._heartbeat_thread is None or not self._heartbeat_thread.is_alive():
                self._heartbeat_thread = threading.Thread(
                    target=self._heartbeat_loop,
                    name=f"SandboxClientHeartbeat-{self.session_id[:8]}",
                    daemon=True,
                )
                self._heartbeat_thread.start()

    def start(self) -> None:
        with self._lock:
            if self._closed:
                self._closed = False
                self._preserve_jobs_on_close = False
            self.root = resolve_sandbox_path(self.config)
            ok, reason = validate_sandbox_path(self.root, require_runtime=bool(getattr(sys, "frozen", False)))
            if not ok:
                raise RuntimeError(reason)
            settings = self._settings()
            # Install/update the lightweight connector even when another client already started
            # the service. This makes the selected runtime ready for third-party local apps too.
            self._install_shared_client()
            self._install_service_handler()
            self._install_task_dispatcher()
            self._install_appcontainer_helpers()
            # Update the on-disk service entry point even when an older service is still running.
            # The new lifecycle protocol must be explicitly activated after closing all older
            # clients: an old service cannot report idle connected clients reliably.
            script = self._service_script()
            health = health_check("127.0.0.1", int(settings["port"]))
            if health:
                if not _same_path(health.get("root", ""), self.root):
                    raise RuntimeError("Порт общего сервиса уже занят сервисом другой папки sandbox. Все приложения должны использовать одну общую папку.")

                # Parallel Cloud Agent jobs share one service process and its worker pool.
                # Reuse only the process launched and supervised by this controller; a
                # service started by another application is still stopped below so its
                # child processes remain inside this app's crash-safe Job Object.
                own_process = self._service_proc
                if own_process is not None and own_process.poll() is None:
                    try:
                        running_version = int(health.get("version", 1))
                        running_workers = int(health.get("workers", 0) or 0)
                    except (TypeError, ValueError):
                        running_version = 1
                        running_workers = 0
                    if running_version >= SERVICE_VERSION and running_workers >= int(settings["max_workers"]):
                        try:
                            self._ensure_client_session()
                            self._log(
                                f"Используется общий сервис песочницы: http://127.0.0.1:{settings['port']}; "
                                f"исполнителей: {running_workers}"
                            )
                            return
                        except Exception:
                            _LOG.debug("Existing sandbox service is draining; restart it safely", exc_info=True)
                    elif running_version >= SERVICE_VERSION:
                        _LOG.info(
                            "Restarting shared sandbox to apply worker pool size: %s -> %s",
                            running_workers, settings["max_workers"],
                        )

                # Cloud Agent owns this dedicated portable sandbox. Never attach to a
                # pre-existing service: its already-running children would not be added
                # retroactively to our Job Object. Stop it first, then launch a fresh
                # service under this application's crash-safe process supervisor.
                old_pid = health.get("pid")
                request_stop_service(self.root)
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    if health_check("127.0.0.1", int(settings["port"]), timeout=0.25) is None:
                        health = None
                        break
                    time.sleep(0.15)

                if health is not None and old_pid and self.process_supervisor is not None:
                    # Last resort for a stuck, authenticated old service. Assigning the
                    # service PID then closing the Job guarantees that the service is
                    # killed; its task handlers hold their own kill-on-close Jobs.
                    try:
                        self.process_supervisor.attach_pid(int(old_pid))
                        self.process_supervisor.terminate_all(recreate=True, exit_code=125)
                    except Exception as exc:
                        raise RuntimeError(
                            "Старый сервис песочницы не остановился, а Windows не позволила "
                            "принудительно завершить его через Job Object. Второй сервис не запущен."
                        ) from exc
                    deadline = time.monotonic() + 6.0
                    while time.monotonic() < deadline:
                        if health_check("127.0.0.1", int(settings["port"]), timeout=0.25) is None:
                            health = None
                            break
                        time.sleep(0.15)

                if health is not None:
                    version = health.get("version", "unknown")
                    raise RuntimeError(
                        f"Сервис песочницы версии {version} не завершился. "
                        "Чтобы не оставить бесконтрольные процессы и не запустить второй сервис, "
                        "Cloud Agent остановил запуск. Проверь .deepseekchat_service/service.log."
                    )

            # A token is created before starting the child so simultaneous client startups share it.
            load_or_create_token(self.root)
            interpreter = self._runtime()
            service_state = self.root / SERVICE_DIRNAME
            service_state.mkdir(parents=True, exist_ok=True)
            # Console diagnostics are separate from the rotating service log.
            # Truncate this small startup/traceback log for each fresh service launch.
            log_path = service_state / "service.console.log"
            env = os.environ.copy()
            env["SANDBOX_DIR"] = str(self.root)
            if os.name == "nt":
                # The service default is full_access for compatibility. Individual jobs
                # carry an explicit mode, so an AppContainer job never falls back to user token.
                mode = str(self.config.snapshot().get("sandbox", {}).get("execution_mode") or "full_access").strip().lower()
                env["DEEPSEEKCHAT_EXECUTION_MODE"] = mode if mode in {"full_access", "appcontainer"} else "full_access"
                env["DEEPSEEKCHAT_APP_CONTAINER_MODE"] = "required" if mode == "appcontainer" else "off"
            env["PYTHONPATH"] = os.pathsep.join(
                part for part in (str(self.root), str(self.root / "libs"), env.get("PYTHONPATH", "")) if part
            )
            env["PYTHONUNBUFFERED"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            creationflags = _windows_service_creation_flags() if os.name == "nt" else 0
            with log_path.open("w", encoding="utf-8", errors="replace") as log_stream:
                self._service_proc = subprocess.Popen(
                    [str(interpreter), "-u", str(script), "--root", str(self.root)],
                    cwd=str(self.root), env=env, stdin=subprocess.DEVNULL,
                    stdout=log_stream, stderr=subprocess.STDOUT,
                    creationflags=creationflags, close_fds=(os.name != "nt"),
                    start_new_session=(os.name != "nt"),
                )
            if self.process_supervisor is not None:
                try:
                    self.process_supervisor.attach_subprocess(self._service_proc)
                except Exception:
                    try:
                        self._service_proc.terminate()
                        self._service_proc.wait(timeout=2.0)
                    except Exception:
                        try:
                            self._service_proc.kill()
                        except Exception:
                            pass
                    self._service_proc = None
                    raise
            deadline = time.monotonic() + 12.0
            last_health = None
            own_process_exit_seen = None
            while time.monotonic() < deadline:
                last_health = health_check("127.0.0.1", int(settings["port"]), timeout=0.5)
                if last_health:
                    if not _same_path(last_health.get("root", ""), self.root):
                        raise RuntimeError("Порт занял другой общий сервис для другой папки sandbox.")
                    try:
                        self._ensure_client_session()
                    except Exception:
                        # The server can be briefly alive but already draining. Treat
                        # that exactly like a failed startup and report its log below.
                        time.sleep(0.2)
                        continue
                    self._log(f"Общий сервис доступен: http://127.0.0.1:{settings['port']}; параллельных исполнителей: {last_health.get('workers', settings['max_workers'])}")
                    return
                if self._service_proc and self._service_proc.poll() is not None:
                    if own_process_exit_seen is None:
                        own_process_exit_seen = time.monotonic()
                    # Another client may have won the bind race. Give its server time to listen.
                    if time.monotonic() - own_process_exit_seen > 2.0:
                        break
                time.sleep(0.2)
            diagnostic_lines: list[str] = []
            for diagnostic_path in (log_path, service_state / "service.log"):
                try:
                    lines = diagnostic_path.read_text(encoding="utf-8", errors="replace").splitlines()
                    if lines:
                        diagnostic_lines.extend([f"[{diagnostic_path.name}]", *lines[-8:]])
                except OSError:
                    pass
            tail = "\n".join(diagnostic_lines)
            raise RuntimeError("Общий сервис не запустился. Проверь папку sandbox, порт и журналы в .deepseekchat_service. " + tail[-2400:])

    def run_code(self, code: str, filename: str = "task.py", stop_event: threading.Event | None = None, project_domain: str | None = None, handler_config: dict | None = None, handler_config_error: str = "", chat_id: int | None = None, timeout_seconds: int | None = None, output_policy: str = "desktop", on_state: Callable[[dict], None] | None = None) -> tuple[dict, str]:
        self.start()
        settings = self._settings()
        configured_timeout = self.config.snapshot().get("sandbox", {}).get("timeout_seconds", 180)
        timeout = max(10, min(86400, int(timeout_seconds if timeout_seconds is not None else configured_timeout)))
        sandbox_cfg = self.config.snapshot().get("sandbox", {})
        execution_mode = str(sandbox_cfg.get("execution_mode") or "full_access").strip().lower()
        if execution_mode not in {"full_access", "appcontainer"}:
            execution_mode = "full_access"
        payload = {"code": code, "filename": Path(filename).name, "timeout_seconds": timeout,
                   "client_id": self.client_id, "execution_mode": execution_mode,
                   "output_policy": str(output_policy or "desktop").strip().lower(), "project_domain": str(project_domain or "")[:253],
                   "chat_id": int(chat_id or 0),
                   # Credentials are resolved by the desktop host for the originating chat.
                   # They travel only to the authenticated loopback service and are kept
                   # in memory for this job; shared_service excludes them from job metadata.
                   "handler_config": dict(handler_config or {}),
                   "handler_config_error": str(handler_config_error or "")[:500]}
        result = self._request("POST", "/v1/jobs", payload, timeout=5)
        job = str((result.get("job") or {}).get("id") or "")
        if not job:
            raise RuntimeError("Общий сервис не вернул ID задания.")
        with self._lock:
            self._active_jobs.add(job)
        deadline = time.monotonic() + timeout + 45
        handed_off = False
        last_state_callback = 0.0
        try:
            while time.monotonic() < deadline:
                task_cancelled = bool(
                    stop_event is not None
                    and getattr(stop_event, "is_task_cancelled", lambda: False)()
                )
                shutdown_requested = bool(stop_event and stop_event.is_set())
                should_cancel = task_cancelled or (
                    shutdown_requested and not self._preserve_jobs_on_close
                )
                if should_cancel:
                    try:
                        self._request("DELETE", f"/v1/jobs/{job}", timeout=2)
                    except Exception:
                        _LOG.debug("Failed to cancel sandbox job %s", job, exc_info=True)
                    raise InterruptedError("Выполнение в песочнице остановлено пользователем.")
                state_response = self._request("GET", f"/v1/jobs/{job}", timeout=3)
                state = state_response.get("job") or {}
                status = state.get("status")
                now = time.monotonic()
                if on_state is not None and now - last_state_callback >= 5.0:
                    last_state_callback = now
                    try:
                        on_state({
                            "local_job_id": job, "status": str(status or "running"),
                            "updated_at": state.get("updated_at"),
                        })
                    except Exception:
                        _LOG.debug("Sandbox state callback failed for %s", job, exc_info=True)
                if status in ("completed", "failed", "cancelled"):
                    report = state.get("report")
                    if isinstance(report, dict):
                        handed_off = True
                        return report, job
                    if status == "cancelled":
                        raise InterruptedError("Задание отменено в общем сервисе песочницы.")
                    raise RuntimeError(str(state.get("error") or "Общий сервис завершил задачу без отчёта."))
                if status == "interrupted":
                    raise RuntimeError(str(state.get("error") or "Общий сервис перезапустился до завершения задания."))
                time.sleep(0.25)
            try:
                self._request("DELETE", f"/v1/jobs/{job}", timeout=2)
            except Exception:
                pass
            raise TimeoutError(f"Общий сервис не вернул отчёт за {timeout + 45} секунд.")
        finally:
            with self._lock:
                self._active_jobs.discard(job)
            # If the caller never received a report (timeout, cancellation, or service
            # error), clean it immediately when it is terminal. An active process may
            # still be winding down; the service's orphan sweeper handles that case.
            if not handed_off:
                self._cancel_and_cleanup_job(job)

    def _cancel_and_cleanup_job(self, job: str, wait_seconds: float = 8.0) -> bool:
        """Cancel an unconsumed job and wait briefly for its process tree to stop."""
        if not job or not re_safe_job(job):
            return False
        try:
            self._request("DELETE", f"/v1/jobs/{job}", timeout=2.0)
        except Exception:
            # It may already be gone or the service may be restarting. The orphan
            # retention sweep is the final fallback if the service cannot be reached.
            pass
        deadline = time.monotonic() + max(0.0, float(wait_seconds))
        terminal = {"completed", "failed", "cancelled", "interrupted"}
        while time.monotonic() < deadline:
            try:
                response = self._request("GET", f"/v1/jobs/{job}", timeout=1.0)
                state = response.get("job") or {}
                if state.get("status") in terminal:
                    return self.cleanup_job(job)
            except Exception:
                # A 404 indicates an already-cleaned job; connection failures may be
                # temporary, so allow the small grace period to elapse.
                pass
            time.sleep(0.15)
        return self.cleanup_job(job)

    def cleanup_job(self, job: str) -> bool:
        """Acknowledge a consumed report and remove its temporary sandbox job folder."""
        if not job or not re_safe_job(job):
            return False
        try:
            response = self._request("POST", f"/v1/jobs/{job}/ack", {}, timeout=3.0)
            return bool(response.get("ok") and response.get("cleaned"))
        except Exception as exc:
            _LOG.debug("Could not clean temporary sandbox job %s immediately: %s", job, exc)
            return False

    def result_dir(self, job: str) -> Path | None:
        if not job or not re_safe_job(job):
            return None
        return self.root / SERVICE_DIRNAME / "jobs" / job / "artifacts"

    def stop_service(self) -> tuple[bool, str]:
        """Stop the shared service for all clients, then clean logs only after it is gone."""
        settings = self._settings()
        health = health_check("127.0.0.1", int(settings["port"]), timeout=0.5)
        if health and not _same_path(health.get("root", ""), self.root):
            return False, "Порт общего сервиса занят другой папкой sandbox; остановка и очистка отменены."
        try:
            result = self._request("POST", "/v1/admin/shutdown", {}, timeout=3)
            message = str(result.get("message") or "Запрос остановки отправлен.")
            if not bool(result.get("ok")):
                return False, message

            process = self._service_proc
            deadline = time.monotonic() + 10.0
            absent_since: float | None = None
            stopped = False
            while time.monotonic() < deadline:
                health = health_check("127.0.0.1", int(settings["port"]), timeout=0.25)
                if health is not None:
                    absent_since = None
                    if not _same_path(health.get("root", ""), self.root):
                        return True, message + " На порту появился другой сервис; журналы не очищены."
                else:
                    if absent_since is None:
                        absent_since = time.monotonic()
                    if process is not None:
                        if process.poll() is not None:
                            try:
                                process.wait(timeout=0)
                            except subprocess.TimeoutExpired:
                                pass
                            else:
                                self._service_proc = None
                                stopped = True
                                break
                    elif time.monotonic() - absent_since >= 4.0:
                        # When this client attached to a service started by another app,
                        # no Popen handle is available. Require a sustained health-check
                        # failure before considering the explicit stop complete.
                        stopped = True
                        break
                time.sleep(0.2)

            if not stopped:
                return True, message + " Сервис ещё завершает работу; журналы оставлены для безопасности."

            failures = cleanup_service_logs(self.root / SERVICE_DIRNAME, include_console=True)
            if failures:
                names = ", ".join(item.name for item in failures)
                message += f" Сервис остановлен; часть журналов заблокирована и оставлена: {names}."
            else:
                message += " Сервис остановлен, его журналы очищены; результаты заданий сохранены."
            return True, message
        except Exception as exc:
            return False, str(exc)

    def reconfigure(self, path: str | Path) -> None:
        """Point this client at another sandbox root and release the previous session lease."""
        heartbeat_thread = None
        was_registered = False
        with self._lock:
            if self._active_jobs:
                raise RuntimeError("Нельзя менять общую песочницу, пока у клиента выполняются задания.")
            self._heartbeat_stop.set()
            heartbeat_thread = self._heartbeat_thread
            was_registered = self._session_registered
        if heartbeat_thread and heartbeat_thread.is_alive() and heartbeat_thread is not threading.current_thread():
            heartbeat_thread.join(timeout=2.5)
        if was_registered:
            try:
                self._request("POST", "/v1/clients/unregister", {}, timeout=1.5)
            except Exception:
                # The old service will expire this lease if it is already unreachable.
                pass
        with self._lock:
            self._session_registered = False
            self._heartbeat_thread = None
            self.root = Path(path).expanduser().resolve()
            self.session_id = uuid.uuid4().hex
            self._closed = False
            self._preserve_jobs_on_close = False

    def close(self, cleanup: bool = True) -> None:
        """Close this Cloud Agent's sandbox session and, by default, its service tree.

        Cloud Agent owns a dedicated portable sandbox directory. It must not leave the
        shared-service broker, workers, browser or driver running after the GUI closes.
        """
        with self._lock:
            self._closed = True
            self._preserve_jobs_on_close = not cleanup
            self._heartbeat_stop.set()
            heartbeat_thread = self._heartbeat_thread
            was_registered = self._session_registered
            self._session_registered = False
            active_jobs = list(self._active_jobs) if cleanup else []
            should_stop_service = bool(cleanup and (was_registered or self._service_proc is not None))
        if heartbeat_thread and heartbeat_thread.is_alive() and heartbeat_thread is not threading.current_thread():
            heartbeat_thread.join(timeout=2.5)
        if cleanup:
            for job in active_jobs:
                try:
                    self._request("DELETE", f"/v1/jobs/{job}", timeout=1.5)
                except Exception:
                    _LOG.debug("Could not cancel sandbox job %s during shutdown", job, exc_info=True)
        if was_registered:
            try:
                self._request("POST", "/v1/clients/unregister", {}, timeout=1.5)
            except Exception:
                _LOG.debug("Could not unregister sandbox session during shutdown", exc_info=True)
        if should_stop_service:
            ok, message = self.stop_service()
            self._log(message)
            if not ok:
                _LOG.warning("Sandbox service did not confirm shutdown: %s", message)


def re_safe_job(job: str) -> bool:
    return len(job) == 32 and all(ch in "0123456789abcdef" for ch in job)
