from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from urllib.parse import quote

from PySide6.QtCore import QIODevice, QLockFile, QSaveFile, QThread, QTimer, Qt, QUrl, Signal, QSize
from PySide6.QtGui import QAction, QCloseEvent, QDesktopServices, QIcon
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QLabel,
    QLineEdit, QMainWindow, QMenu, QMessageBox, QProgressDialog, QProgressBar, QPushButton,
    QSystemTrayIcon, QVBoxLayout, QWidget, QGroupBox, QSlider, QHBoxLayout,
    QFrame, QStackedWidget, QButtonGroup, QTabWidget, QGridLayout, QInputDialog,
    QScrollArea, QFileDialog, QSizePolicy,
)

from app.cloud_agent import APP_REPOSITORY, DEFAULT_BRANCH
from app.cloud_agent.agent import CloudAgent, configure_logging
from app.cloud_agent.github_client import GitHubClient
from app.cloud_agent.instruction_publisher import (
    instruction_retry_delay_ms, publish_instructions_to_streams, select_best_instruction_bundle,
)
from app.cloud_agent.repository_sync import RepositorySynchronizer, is_protected_runtime_repository, sync_workspace_to_streams
from app.cloud_agent.runtime_manager import ensure_runtime
from app.core.config import ConfigStore
from app.core.agent_workspace import install_builtin_agent_modules
from app.core.paths import APP_ROOT, CONTROL_PATH, LOG_PATH, SANDBOX_ROOT, VAULT_PATH
from app.core.statistics import AgentStatistics
from app.core.process_lifecycle import ChildProcessSupervisor, create_process_supervisor
from app.core.secret_store import (
    protect_secret, unprotect_secret, configure_default_vault,
    unlock_automatic_vault, lock_vault,
)
from app.core.speech import SpeechNotifier
from app.ui.theme import THEMES, stylesheet, themed_icon
from app.ui.help import help_icon
from app.ui.streams import StreamsPage, is_instruction_publication_verified
from app.ui.agents import AgentsPage
from app.ui.progress import FadingLabel, ProgressIndicator, SmoothScrollController, TopActivityLine
from app.ui.task_overview import ActiveTasksTable, FadeTextLabel
from app.updater.client import UpdateClient, UpdateError
from app.updater.integrity import verify_installed_integrity
from app.updater.instructions import get_instruction_cache_status, sync_instruction_cache
from app.updater.models import UpdateCheckResult, UpdateManifest
from app.updater.version import get_current_version
from app.updater import settings as updater_settings


def resource_path(*parts: str) -> Path:
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    else:
        base = Path(__file__).resolve().parents[1]
    return base.joinpath(*parts)


def _unlock_portable_vault(config: ConfigStore) -> bool:
    """Open the automatically unlocked vault; no master password is requested."""
    configure_default_vault(VAULT_PATH)
    try:
        unlock_automatic_vault()
    except Exception as exc:
        logging.exception("Could not automatically unlock the portable vault")
        QMessageBox.critical(
            None, "Не удалось открыть хранилище секретов",
            f"{exc}\n\nПроверь файлы data/vault/secrets.vault и data/vault/secrets.vault.key. "
            "Для переноса на другой компьютер нужно копировать оба файла вместе с папкой приложения.",
        )
        return False

    return True


def write_control(*, paused: bool | None = None, stop: bool | None = None) -> None:
    try:
        data = json.loads(CONTROL_PATH.read_text(encoding="utf-8")) if CONTROL_PATH.is_file() else {}
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    if paused is not None:
        data["paused"] = bool(paused)
    if stop is not None:
        data["stop"] = bool(stop)
    temp = CONTROL_PATH.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, CONTROL_PATH)


def resolve_repository_sync_plan(plan, parent=None, *, allow_delete_prompt: bool = True) -> dict:
    """Ask for per-file conflict/deletion decisions on the GUI thread."""
    overview = plan.summary()
    # Local package edits/additions are published automatically. Only unresolved
    # remote-only conflicts and deletions still require a user decision.
    if overview["additions"] or overview["updates"]:
        local_update_note = (
            f"Автоматически подготовлено к публикации: новых файлов — {overview['additions']}, "
            f"локальных обновлений — {overview['updates']}. "
            f"Старые версии файлов, которые будут заменены, предварительно сохраняются локально в bootstrap/sync_backups."
        )
        logging.info("Repository sync plan: %s", local_update_note)

    resolutions: dict[str, str] = {}
    if plan.conflicts:
        manual = [item for item in plan.conflicts if item.get("manual_only")]
        resolvable = [item for item in plan.conflicts if not item.get("manual_only")]
        if manual:
            manual_paths = "\n".join(f"• {item['path']} — {item['reason']}" for item in manual[:20])
            if len(manual) > 20:
                manual_paths += f"\n… и ещё {len(manual) - 20}"
            QMessageBox.warning(
                parent, "Нужна ручная проверка путей",
                "Эти конфликты связаны с файлом/папкой или ссылкой и не могут быть разрешены автоматической заменой. "
                "Переименуй один из конфликтующих путей в локальном комплекте или рабочем хранилище, затем проверь синхронизацию снова.\n\n"
                + manual_paths,
            )
        for index, item in enumerate(resolvable, start=1):
            box = QMessageBox(parent)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle(f"Конфликт синхронизации ({index}/{len(resolvable)})")
            box.setText(f"Файл: {item['path']}")
            box.setInformativeText(
                f"Причина: {item['reason']}\n\n"
                "Выбери решение только для этого файла. Остальные конфликты будут рассмотрены отдельно."
            )
            local_button = box.addButton("Использовать локальную версию", QMessageBox.ButtonRole.DestructiveRole)
            remote_button = box.addButton("Принять версию хранилища", QMessageBox.ButtonRole.AcceptRole)
            keep_button = box.addButton("Оставить хранилище без изменений", QMessageBox.ButtonRole.RejectRole)
            cancel_button = box.addButton("Отменить синхронизацию", QMessageBox.ButtonRole.NoRole)
            box.setDefaultButton(keep_button)
            box.exec()
            clicked = box.clickedButton()
            if clicked == cancel_button:
                return {"cancelled": True}
            if clicked == local_button:
                resolutions[item["path"]] = "take_local"
            elif clicked == remote_button:
                resolutions[item["path"]] = "take_remote"
            else:
                resolutions[item["path"]] = "keep_remote"

    conflict_delete_remote = [
        path for path, action in resolutions.items()
        if action == "take_local" and path not in plan.local_data and path in plan.remote_data
    ]
    conflict_delete_local = [
        path for path, action in resolutions.items()
        if action == "take_remote" and path in plan.local_data and path not in plan.remote_data
    ]
    allow_conflict_deletes = False
    if conflict_delete_remote or conflict_delete_local:
        if allow_delete_prompt:
            all_deletions = conflict_delete_remote + conflict_delete_local
            description = "\n".join(f"• {path}" for path in all_deletions[:20])
            answer = QMessageBox.question(
                parent, "Подтверждение удаления конфликтующих файлов",
                "Выбранное разрешение конфликтов удалит файлы на одной из сторон. "
                "Подтвердить эти удаления?\n\n" + description,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            allow_conflict_deletes = answer == QMessageBox.StandardButton.Yes
        if not allow_conflict_deletes:
            for path in conflict_delete_remote + conflict_delete_local:
                resolutions.pop(path, None)

    allow_deletes = False
    if allow_delete_prompt and plan.pending_deletes:
        paths = "\n".join(f"• {path}" for path in plan.pending_deletes[:20])
        if len(plan.pending_deletes) > 20:
            paths += f"\n… и ещё {len(plan.pending_deletes) - 20}"
        answer = QMessageBox.question(
            parent, "Подтверждение удаления",
            f"Локально удалены {len(plan.pending_deletes)} ранее управляемых файлов. "
            "Удалить эти же файлы из рабочего хранилища?\n\n" + paths,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        allow_deletes = answer == QMessageBox.StandardButton.Yes

    return {
        "cancelled": False,
        "allow_deletes": allow_deletes,
        "allow_conflict_deletes": allow_conflict_deletes,
        "conflict_resolutions": resolutions,
    }


def run_repository_sync(client: GitHubClient, parent=None, *, allow_delete_prompt: bool = True) -> dict:
    """Synchronous setup-time sync. Main-window sync uses background QThreads."""
    package_root = APP_ROOT / "bootstrap" / "package"
    backup_root = APP_ROOT / "bootstrap" / "sync_backups"
    synchronizer = RepositorySynchronizer(client, package_root, backup_root)
    plan = synchronizer.preview()
    decisions = resolve_repository_sync_plan(plan, parent, allow_delete_prompt=allow_delete_prompt)
    if decisions.get("cancelled"):
        return {"cancelled": True}
    return synchronizer.apply(
        plan,
        allow_deletes=decisions["allow_deletes"],
        allow_conflict_deletes=decisions["allow_conflict_deletes"],
        conflict_resolutions=decisions["conflict_resolutions"],
    )


def _scrollable_page(widget: QWidget, parent=None) -> QScrollArea:
    """Give each page a vertical escape path instead of clipping content on short windows."""
    area = QScrollArea(parent)
    area.setObjectName("ScrollablePage")
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    widget.setMinimumWidth(0)
    area.setWidget(widget)
    return area


class AgentThread(QThread):
    status = Signal(str)
    progress = Signal(str, int, int, str)
    task_update = Signal(object)
    error = Signal(str)

    def __init__(self, config: ConfigStore, process_supervisor: ChildProcessSupervisor,
                 speech: SpeechNotifier | None = None, parent=None,
                 statistics: AgentStatistics | None = None):
        super().__init__(parent)
        self.config = config
        self.process_supervisor = process_supervisor
        self.speech = speech
        self.statistics = statistics
        self.stop_event = threading.Event()
        self.agent: CloudAgent | None = None

    def cancel_task(self, stream_id: str, job_id: str) -> bool:
        agent = self.agent
        return bool(agent and agent.cancel_task(stream_id, job_id))

    def run(self) -> None:
        agent = None
        try:
            agent = CloudAgent(
                self.config, stop_event=self.stop_event, on_status=self.status.emit,
                process_supervisor=self.process_supervisor, speech=self.speech,
                on_progress=self.progress.emit, statistics=self.statistics,
                on_task_update=self.task_update.emit,
            )
            self.agent = agent
            agent.run_forever()
        except Exception as exc:
            logging.exception("Cloud Agent stopped with an error")
            self.error.emit(f"{type(exc).__name__}: {exc}")
            if self.speech is not None:
                self.speech.notify("processing_error", "Ошибка запуска Cloud Agent. Проверьте журнал работы.")
        finally:
            if agent is not None:
                agent.close()
            self.agent = None


class TaskActionThread(QThread):
    succeeded = Signal(str, str, object)
    failed = Signal(str, str, str)

    def __init__(self, agent: CloudAgent, action: str, stream_id: str, job_id: str, parent=None):
        super().__init__(parent)
        self.agent = agent
        self.action = str(action)
        self.stream_id = str(stream_id)
        self.job_id = str(job_id)

    def run(self) -> None:
        try:
            if self.action == "remove":
                result = self.agent.remove_queued_task(self.stream_id, self.job_id)
            elif self.action == "retry":
                result = self.agent.retry_task(self.stream_id, self.job_id)
            elif self.action == "inspect":
                result = self.agent.inspect_task(self.stream_id, self.job_id)
            elif self.action == "delete":
                result = self.agent.delete_orphan_task(self.stream_id, self.job_id)
            elif self.action == "forget":
                result = {"removed": self.agent.forget_task(self.stream_id, self.job_id)}
            else:
                raise ValueError("Неизвестное действие с заданием.")
            self.succeeded.emit(self.action, self.job_id, result)
        except Exception as exc:
            self.failed.emit(self.action, self.job_id, f"{type(exc).__name__}: {exc}")


class GitHubVerifyThread(QThread):
    """Validate a GitHub connection without blocking the UI thread."""

    def __init__(self, token: str, repository: str, branch: str, parent=None):
        super().__init__(parent)
        self.token, self.repository, self.branch = token, repository, branch
        self.payload: dict | None = None
        self.error_message = ""

    def run(self) -> None:
        client = None
        try:
            client = GitHubClient(self.token, self.repository, self.branch or DEFAULT_BRANCH)
            identity = client.verify()
            if not identity.get("private"):
                raise RuntimeError("Репозиторий должен быть приватным.")
            if not identity.get("can_write"):
                raise RuntimeError("У токена нет разрешения Contents: Read and write.")
            actual_branch = self.branch or str(identity.get("default_branch") or DEFAULT_BRANCH)
            self.payload = {"identity": identity, "branch": actual_branch}
        except Exception as exc:
            self.error_message = f"{type(exc).__name__}: {exc}"
        finally:
            if client is not None:
                client.close()


class RepositorySyncPreviewThread(QThread):
    """Download and analyze repository contents away from the GUI thread."""

    progress = Signal(str, int, int, str)

    def __init__(self, token: str, repository: str, branch: str, parent=None):
        super().__init__(parent)
        self.token, self.repository, self.branch = token, repository, branch
        self.plan = None
        self.identity: dict | None = None
        self.error_message = ""

    def run(self) -> None:
        client = None
        try:
            client = GitHubClient(self.token, self.repository, self.branch)
            identity = client.verify()
            if not identity.get("private") or not identity.get("can_write"):
                raise RuntimeError("Нужен приватный репозиторий и право Contents: Read and write.")
            synchronizer = RepositorySynchronizer(
                client, APP_ROOT / "bootstrap" / "package", APP_ROOT / "bootstrap" / "sync_backups",
                on_progress=self.progress.emit,
            )
            self.plan = synchronizer.preview()
            self.identity = identity
        except Exception as exc:
            self.error_message = f"{type(exc).__name__}: {exc}"
        finally:
            if client is not None:
                client.close()


class RepositorySyncApplyThread(QThread):
    """Publish an already-approved synchronization plan in the background."""

    progress = Signal(str, int, int, str)

    def __init__(self, token: str, repository: str, branch: str, plan, decisions: dict, parent=None):
        super().__init__(parent)
        self.token, self.repository, self.branch = token, repository, branch
        self.plan, self.decisions = plan, decisions
        self.result: dict | None = None
        self.error_message = ""

    def run(self) -> None:
        client = None
        try:
            client = GitHubClient(self.token, self.repository, self.branch)
            synchronizer = RepositorySynchronizer(
                client, APP_ROOT / "bootstrap" / "package", APP_ROOT / "bootstrap" / "sync_backups",
                on_progress=self.progress.emit,
            )
            self.result = synchronizer.apply(
                self.plan,
                allow_deletes=self.decisions["allow_deletes"],
                allow_conflict_deletes=self.decisions["allow_conflict_deletes"],
                conflict_resolutions=self.decisions["conflict_resolutions"],
            )
        except Exception as exc:
            self.error_message = f"{type(exc).__name__}: {exc}"
        finally:
            if client is not None:
                client.close()


class UpdateCheckThread(QThread):
    checked = Signal(object)
    failed = Signal(str)

    def __init__(self, token: str, parent=None):
        super().__init__(parent)
        self.token = token

    def run(self) -> None:
        client = None
        try:
            client = UpdateClient(token=self.token)
            result = client.check(get_current_version())
            self.checked.emit(result)
        except Exception as exc:
            self.failed.emit(str(exc))
        finally:
            if client is not None:
                client.close()


class InstructionsSyncThread(QThread):
    synced = Signal(object)
    failed = Signal(str)

    def __init__(self, token: str, cache_root: Path, parent=None):
        super().__init__(parent)
        self.token = token
        self.cache_root = Path(cache_root)

    def run(self) -> None:
        try:
            self.synced.emit(sync_instruction_cache(self.token, self.cache_root))
        except Exception as exc:
            self.failed.emit(str(exc))


class InstructionsPublishThread(QThread):
    published = Signal(object)
    failed = Signal(str)

    def __init__(
        self, instruction_dir: Path, cloud_config: dict, backup_root: Path,
        parent=None, stream_ids: list[str] | None = None,
    ):
        super().__init__(parent)
        self.instruction_dir = Path(instruction_dir)
        self.cloud_config = dict(cloud_config or {})
        self.backup_root = Path(backup_root)
        self.stream_ids = None if stream_ids is None else list(stream_ids)

    def run(self) -> None:
        try:
            result = publish_instructions_to_streams(
                self.instruction_dir, self.cloud_config, self.backup_root,
                stream_ids=self.stream_ids,
            )
            self.published.emit(result)
        except Exception as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}")


class WorkspaceSyncThread(QThread):
    synced = Signal(object)
    failed = Signal(str)
    def __init__(self, cloud_config: dict, primary_token: str, parent=None):
        super().__init__(parent)
        self.cloud_config = dict(cloud_config or {})
        self.primary_token = str(primary_token or '')
    def run(self) -> None:
        try:
            result = sync_workspace_to_streams(self.cloud_config, self.primary_token, APP_ROOT / 'bootstrap' / 'package', APP_ROOT / 'bootstrap' / 'sync_backups')
            self.synced.emit(result)
        except Exception as exc:
            self.failed.emit(f'{type(exc).__name__}: {exc}')


class UpdateTokenCheckThread(QThread):
    checked = Signal(str)
    failed = Signal(str)

    def __init__(self, token: str, parent=None):
        super().__init__(parent)
        self.token = token

    def run(self) -> None:
        client = None
        try:
            client = UpdateClient(token=self.token)
            client.validate_access()
            self.checked.emit("Доступ к источнику обновлений подтверждён.")
        except Exception as exc:
            self.failed.emit(str(exc))
        finally:
            if client is not None:
                client.close()


class UpdateDownloadThread(QThread):
    progress = Signal(int, int, str)

    def __init__(self, manifest: UpdateManifest, package_kind: str, token: str, parent=None):
        super().__init__(parent)
        self.manifest = manifest
        self.package_kind = package_kind
        self.token = token
        self.payload: dict | None = None
        self.error_message = ""

    def run(self) -> None:
        client = None
        try:
            client = UpdateClient(token=self.token)
            download_dir = APP_ROOT / "updates" / "downloads"
            package_asset = self.manifest.packages[self.package_kind]
            helper_asset = self.manifest.packages["updater"]
            total_bytes = int(package_asset.size_bytes) + int(helper_asset.size_bytes)
            completed_bytes = 0
            package_path = client.download_asset(
                package_asset.asset_id, package_asset.filename,
                package_asset.size_bytes, package_asset.sha256, download_dir,
                progress=lambda current, _total: self.progress.emit(
                    completed_bytes + current, total_bytes, package_asset.filename,
                ),
            )
            completed_bytes += int(package_asset.size_bytes)
            self.progress.emit(completed_bytes, total_bytes, f"{package_asset.filename} · SHA-256 подтверждён")
            helper_path = client.download_asset(
                helper_asset.asset_id, helper_asset.filename,
                helper_asset.size_bytes, helper_asset.sha256, download_dir,
                progress=lambda current, _total: self.progress.emit(
                    completed_bytes + current, total_bytes, helper_asset.filename,
                ),
            )
            completed_bytes += int(helper_asset.size_bytes)
            self.progress.emit(completed_bytes, total_bytes, "Оба файла загружены и проверены")
            self.payload = {
                "manifest": self.manifest,
                "package_asset": package_asset,
                "package_path": package_path,
                "helper_path": helper_path,
            }
        except Exception as exc:
            self.error_message = str(exc)
        finally:
            if client is not None:
                client.close()


class MainWindow(QMainWindow):
    NAV_ITEMS = [
        ("Обзор", "overview"),
        ("Потоки", "streams"),
        ("Голос", "voice"),
        ("Журналы", "logs"),
        ("Агенты", "agents"),
        ("Обновление", "update"),
    ]

    def __init__(self, config: ConfigStore, process_supervisor: ChildProcessSupervisor,
                 speech: SpeechNotifier | None = None):
        super().__init__()
        self.config = config
        self.process_supervisor = process_supervisor
        self.speech = speech
        self._shutdown_in_progress = False
        self.agent_thread: AgentThread | None = None
        self._allow_real_close = False
        self._paused = False
        self._current_page = 0
        self._sync_busy = False
        self._github_busy = False
        self._agent_job_busy = False
        self._agent_job_message = ""
        self._agent_starting = False
        self._sync_preview_thread: RepositorySyncPreviewThread | None = None
        self._sync_apply_thread: RepositorySyncApplyThread | None = None
        self._github_verify_thread: GitHubVerifyThread | None = None
        self._update_check_thread: UpdateCheckThread | None = None
        self._update_download_thread: UpdateDownloadThread | None = None
        self._update_token_check_thread: UpdateTokenCheckThread | None = None
        self._latest_update_result: UpdateCheckResult | None = None
        self._instructions_sync_busy = False
        self._instructions_sync_thread: InstructionsSyncThread | None = None
        self._instructions_publish_busy = False
        self._instructions_publish_pending = False  # a settings change makes the running result stale
        self._instructions_publish_pending_all = False
        self._instructions_publish_pending_stream_ids: set[str] = set()
        self._instructions_publish_current_stream_ids: list[str] | None = None
        self._instructions_publish_thread: InstructionsPublishThread | None = None
        self._instruction_publish_drain_timer = QTimer(self)
        self._instruction_publish_drain_timer.setSingleShot(True)
        self._instruction_publish_drain_timer.timeout.connect(self._drain_queued_instruction_publication)
        self._failed_instruction_stream_ids: set[str] = set()
        self._instruction_retry_attempt = 0
        self._instruction_retry_timer = QTimer(self)
        self._instruction_retry_timer.setSingleShot(True)
        self._instruction_retry_timer.timeout.connect(self._retry_failed_instruction_publications)
        self._workspace_sync_busy = False
        self._workspace_sync_thread: WorkspaceSyncThread | None = None
        self._streams_maintenance_busy = False
        self._update_token_check_busy = False
        self._update_check_busy = False
        self._update_download_busy = False
        self._restart_poll_timer: QTimer | None = None
        self._restart_poll_attempts = 0
        self.statistics = AgentStatistics()
        self._task_action_threads: set[TaskActionThread] = set()
        self._connected_streams = 0
        self._total_streams = 0
        self.setWindowTitle("Cloud Agent")
        screen = QApplication.primaryScreen()
        area = screen.availableGeometry() if screen is not None else None
        if area is not None:
            minimum_width = max(1, min(1024, area.width()))
            minimum_height = max(1, min(700, area.height()))
            self.setMinimumSize(minimum_width, minimum_height)
            self.resize(
                min(1180, max(minimum_width, int(area.width() * 0.88))),
                min(790, max(minimum_height, int(area.height() * 0.88))),
            )
        else:
            self.setMinimumSize(1024, 700)
            self.resize(1180, 790)
        self.setWindowIcon(QIcon(str(resource_path("sandbox", "sandbox.ico"))))
        self.theme = str(config.snapshot().get("appearance", {}).get("theme") or "light")
        if self.theme not in {"light", "dark"}:
            self.theme = "light"
        QApplication.instance().setStyleSheet(stylesheet(self.theme))

        shell = QWidget(self)
        shell.setObjectName("AppShell")
        shell_layout = QVBoxLayout(shell)
        shell_layout.setContentsMargins(0, 0, 0, 0)
        shell_layout.setSpacing(0)
        self.activity_line = TopActivityLine(self.theme)
        shell_layout.addWidget(self.activity_line)

        content = QWidget(shell)
        content_layout = QHBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)

        sidebar = QWidget()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(226)
        side_layout = QVBoxLayout(sidebar)
        side_layout.setContentsMargins(16, 22, 16, 18)
        side_layout.setSpacing(8)

        brand_row = QHBoxLayout()
        brand_icon = QLabel("☁")
        brand_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        brand_icon.setFixedSize(40, 40)
        brand_icon.setStyleSheet("background: #2563EB; color: white; border-radius: 12px; font-size: 25pt; font-weight: 700;")
        brand_text = QVBoxLayout()
        brand_title = QLabel("Cloud Agent")
        brand_title.setObjectName("BrandTitle")
        brand_subtitle = QLabel("Локальная песочница")
        brand_subtitle.setObjectName("BrandSubtitle")
        brand_text.addWidget(brand_title)
        brand_text.addWidget(brand_subtitle)
        brand_row.addWidget(brand_icon)
        brand_row.addSpacing(9)
        brand_row.addLayout(brand_text, 1)
        side_layout.addLayout(brand_row)
        side_layout.addSpacing(22)

        nav_caption = QLabel("РАБОЧЕЕ ПРОСТРАНСТВО")
        nav_caption.setObjectName("BrandSubtitle")
        nav_caption.setStyleSheet("font-size: 8pt; font-weight: 700; letter-spacing: 1px;")
        side_layout.addWidget(nav_caption)
        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        self.nav_buttons: list[QPushButton] = []
        for index, (label, icon_name) in enumerate(self.NAV_ITEMS):
            button = QPushButton(label)
            icon_path = resource_path("app", "ui", "icons", f"{icon_name}.svg")
            button.setProperty("themeIconPath", str(icon_path))
            button.setProperty("themeIconColorToken", "accent")
            button.setIcon(themed_icon(icon_path, self.theme, color=THEMES[self.theme]["accent"]))
            button.setIconSize(QSize(30, 30))
            button.setProperty("nav", True)
            button.setCheckable(True)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setMinimumHeight(54)
            button.setStyleSheet("font-size: 12pt; padding-left: 12px; text-align: left;")
            self.nav_group.addButton(button, index)
            self.nav_buttons.append(button)
            side_layout.addWidget(button)
        self.nav_buttons[0].setChecked(True)
        self.nav_group.idClicked.connect(self._navigate)
        side_layout.addStretch(1)

        side_status = QFrame()
        side_status.setObjectName("SoftCard")
        side_status_layout = QVBoxLayout(side_status)
        side_status_layout.setContentsMargins(12, 10, 12, 10)
        side_status_layout.setSpacing(4)
        side_status_layout.addWidget(QLabel("СОСТОЯНИЕ АГЕНТА"))
        self.sidebar_status = QLabel("Запуск…")
        self.sidebar_status.setObjectName("StatusValue")
        side_status_layout.addWidget(self.sidebar_status)
        side_layout.addWidget(side_status)

        main_pane = QWidget()
        main_pane.setObjectName("MainPane")
        main_layout = QVBoxLayout(main_pane)
        main_layout.setContentsMargins(30, 24, 30, 24)
        main_layout.setSpacing(18)

        header = QHBoxLayout()
        header.setSpacing(8)
        title_block = QVBoxLayout()
        title_block.setSpacing(3)
        self.page_title = QLabel("Обзор")
        self.page_title.setObjectName("PageTitle")
        self.page_subtitle = QLabel("Состояние подключений и локальной песочницы")
        self.page_subtitle.setObjectName("PageSubtitle")
        title_block.addWidget(self.page_title)
        title_block.addWidget(self.page_subtitle)
        header.addLayout(title_block, 1)

        self.theme_button = QPushButton()
        self.theme_button.setToolTip("Переключить светлую и тёмную тему")
        self.theme_button.setIconSize(QSize(30, 30))
        self.theme_button.clicked.connect(self.toggle_theme)
        header.addWidget(self.theme_button)
        self.theme_button.setMinimumHeight(44)
        self._update_theme_button()
        main_layout.addLayout(header)

        self.pages = QStackedWidget()
        main_layout.addWidget(self.pages, 1)
        self._build_overview_page()
        self._build_streams_page()
        self._build_voice_page()
        self._build_logs_page()
        self._build_agents_page()
        self._build_update_page()

        content_layout.addWidget(sidebar)
        content_layout.addWidget(main_pane, 1)
        shell_layout.addWidget(content, 1)
        self.setCentralWidget(shell)

        self.tray = QSystemTrayIcon(self.windowIcon(), self)
        self.tray.setToolTip("Cloud Agent — локальная песочница")
        menu = QMenu(self)
        show_action = QAction("Открыть Cloud Agent", menu)
        show_action.triggered.connect(self.show_window)
        self.pause_action = QAction("Приостановить получение заданий", menu)
        self.pause_action.triggered.connect(self.toggle_pause)
        self.restart_action = QAction("Запустить агент", menu)
        self.restart_action.triggered.connect(lambda: self._navigate(1))
        self.restart_action.setVisible(False)
        settings_action = QAction("Потоки", menu)
        settings_action.triggered.connect(self.open_settings)
        log_action = QAction("Открыть журнал", menu)
        log_action.triggered.connect(self.open_log)
        exit_action = QAction("Полностью завершить", menu)
        exit_action.triggered.connect(self.exit_application)
        for action in (show_action, self.pause_action, self.restart_action, settings_action, log_action):
            menu.addAction(action)
        menu.addSeparator()
        menu.addAction(exit_action)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._tray_activated)
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()

        self.start_agent()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._refresh_state)
        self.timer.start(1000)
        self.update_auto_timer = QTimer(self)
        self.update_auto_timer.setInterval(updater_settings.UPDATE_CHECK_INTERVAL_MS)
        self.update_auto_timer.timeout.connect(lambda: self.check_for_updates(silent=True))
        self.update_auto_timer.start()
        self.instructions_auto_timer = QTimer(self)
        self.instructions_auto_timer.setInterval(updater_settings.UPDATE_CHECK_INTERVAL_MS)
        self.instructions_auto_timer.timeout.connect(lambda: self.sync_instructions(silent=True))
        self.instructions_auto_timer.start()
        QTimer.singleShot(4300, lambda: self.sync_instructions(silent=True))

    @staticmethod
    def _make_label(text: str, object_name: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName(object_name)
        return label

    def _card(
        self, title: str, value: str, detail: str, glyph: str = "•",
        icon_name: str | None = None, help_text: str = "",
    ) -> QFrame:
        frame = QFrame()
        frame.setObjectName("Card")
        frame.setMinimumHeight(72)
        frame.setMaximumHeight(78)
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(10, 7, 10, 7)
        layout.setSpacing(9)

        icon = QLabel()
        icon.setObjectName("StatusCardIcon")
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon.setFixedSize(32, 32)
        active_theme = getattr(self, "theme", "light")
        if icon_name:
            icon_path = resource_path("app", "ui", "icons", icon_name)
            icon.setProperty("themeIconPath", str(icon_path))
            icon.setProperty("themeIconColorToken", "accent")
            icon.setPixmap(themed_icon(icon_path, active_theme).pixmap(QSize(28, 28)))
        else:
            icon.setText(glyph)
            icon.setProperty("themeGlyphColorToken", "accent")
            icon.setStyleSheet(f"font-size: 19pt; color: {THEMES[active_theme]['accent']}; font-weight: 650;")
        layout.addWidget(icon, 0, Qt.AlignmentFlag.AlignVCenter)

        content = QVBoxLayout()
        content.setContentsMargins(0, 0, 0, 0)
        content.setSpacing(2)

        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(4)
        title_label = FadeTextLabel(title, strong=True)
        title_label.setObjectName("CompactCardTitle")
        title_label.setStyleSheet("font-size: 9pt; font-weight: 650;")
        title_row.addWidget(title_label, 1)
        if help_text:
            info_button = help_icon(help_text, frame)
            title_row.addWidget(info_button, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            frame.help_button = info_button
        content.addLayout(title_row)

        values = QHBoxLayout()
        values.setContentsMargins(0, 0, 0, 0)
        values.setSpacing(7)
        # Numeric counters must remain fully visible; unlike descriptive text, they never fade.
        value_label = QLabel(value)
        value_label.setObjectName("CardValue")
        value_label.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Preferred)
        value_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        value_label.setStyleSheet("font-size: 11pt; font-weight: 700;")
        detail_label = FadeTextLabel(detail)
        detail_label.setObjectName("BrandSubtitle")
        detail_label.setStyleSheet("font-size: 7.5pt;")
        values.addWidget(value_label, 0, Qt.AlignmentFlag.AlignVCenter)
        values.addWidget(detail_label, 1, Qt.AlignmentFlag.AlignVCenter)
        content.addLayout(values)

        layout.addLayout(content, 1)
        frame.value_label = value_label
        frame.detail_label = detail_label
        frame.title_label = title_label
        return frame

    def _build_overview_page(self) -> None:
        page = QWidget()
        page.setMinimumWidth(0)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        hero = QFrame()
        hero.setObjectName("HeroCard")
        hero.setMinimumWidth(0)
        hero_layout = QHBoxLayout(hero)
        hero_layout.setContentsMargins(14, 8, 14, 8)
        hero_layout.setSpacing(12)
        status_column = QVBoxLayout()
        status_column.setSpacing(3)
        eyebrow = QLabel("СОСТОЯНИЕ CLOUD AGENT")
        eyebrow.setObjectName("BrandSubtitle")
        status_column.addWidget(eyebrow)
        self.status_label = FadingLabel("Подготовка к запуску…")
        self.status_label.setObjectName("StatusValue")
        self.status_label.setWordWrap(False)
        self.status_label.setMinimumWidth(0)
        status_column.addWidget(self.status_label)
        self.agent_progress = ProgressIndicator()
        self.agent_progress.setRange(0, 0)
        self.agent_progress.setTextVisible(False)
        self.agent_progress.setFixedHeight(6)
        self.agent_progress.setMinimumWidth(0)
        self.agent_progress.hide()
        status_column.addWidget(self.agent_progress)
        hero_layout.addLayout(status_column, 1)
        layout.addWidget(hero)

        cards = QHBoxLayout()
        cards.setSpacing(8)
        cloud_cfg = self.config.snapshot().get("cloud_agent", {})
        stream_records = [
            item for item in (cloud_cfg.get("streams") or [])
            if isinstance(item, dict) and item.get("enabled", True)
        ]
        self._total_streams = len(stream_records)
        self.github_card = self._card(
            "Подключено потоков", f"0 / {self._total_streams}", "из включённых",
            icon_name="status-active.svg",
            help_text=(
                "Слева показано число подключённых рабочих потоков, справа — общее число включённых. "
                "Поток считается подключённым, когда Cloud Agent подтвердил доступ к его репозиторию."
            ),
        )
        self.queue_card = self._card(
            "В очереди", "0", "ожидают запуска",
            icon_name="status-waiting.svg",
            help_text=(
                "Количество заданий, которые находятся в inbox и ещё не забраны локальным исполнителем. "
                "Ожидающие задания не занимают исполнительный слот."
            ),
        )
        self.sandbox_card = self._card(
            "В работе", "0", "в локальной песочнице",
            icon_name="status-ready.svg",
            help_text=(
                "Количество заданий, которые сейчас выполняются локально: исполняются, получают или "
                "передают файлы либо останавливаются. Задания без свежего heartbeat учитываются отдельно."
            ),
        )
        self.attention_card = self._card(
            "Требуют внимания", "0", "ошибки и зависания", glyph="!",
            help_text=(
                "Здесь показаны задания с ошибкой, отменой, потерянным heartbeat или состоянием, "
                "которое требует ручной проверки. Зависшее задание не удаляется автоматически."
            ),
        )
        for card in (self.github_card, self.queue_card, self.sandbox_card, self.attention_card):
            cards.addWidget(card, 1)
        layout.addLayout(cards)

        self.active_tasks_table = ActiveTasksTable(theme=self.theme)
        self.active_tasks_table.actionRequested.connect(self._request_task_action)
        self.active_tasks_table.countsChanged.connect(self._update_task_summary)
        layout.addWidget(self.active_tasks_table, 1)

        stats_heading = QHBoxLayout()
        stats_heading.setContentsMargins(0, 0, 0, 0)
        stats_title = QLabel("Статистика работы")
        stats_title.setObjectName("CardTitle")
        stats_heading.addWidget(stats_title)
        stats_heading.addStretch(1)
        self.reset_statistics_button = QPushButton("Сбросить статистику")
        self.reset_statistics_button.setObjectName("CompactButton")
        self.reset_statistics_button.setMinimumHeight(28)
        self.reset_statistics_button.setMaximumHeight(30)
        self.reset_statistics_button.setToolTip(
            "Сбросить накопленные счётчики принятых заданий, отправленных отчётов и ошибок."
        )
        self.reset_statistics_button.clicked.connect(self._reset_statistics)
        stats_heading.addWidget(self.reset_statistics_button)
        layout.addLayout(stats_heading)

        stats_row = QHBoxLayout()
        stats_row.setSpacing(8)
        self.accepted_stat_card = self._card(
            "Заданий принято", "0", "всего",
            glyph="✓",
            help_text=(
                "Общее число заданий, которые Cloud Agent принял из рабочих очередей и передал "
                "на локальное выполнение с момента последнего сброса статистики."
            ),
        )
        self.sent_stat_card = self._card(
            "Отчётов отправлено", "0", "успешно",
            glyph="↑",
            help_text=(
                "Количество отчётов о выполнении, которые Cloud Agent успешно опубликовал в GitHub "
                "и подтвердил конечным маркером задания."
            ),
        )
        self.errors_stat_card = self._card(
            "Ошибок", "0", "сбои агента и связи",
            glyph="!",
            help_text=(
                "Количество зарегистрированных ошибок выполнения и подключения. Счётчик не равен "
                "числу заданий, требующих внимания: одна задача может иметь несколько диагностических ошибок."
            ),
        )
        for stat_card in (self.accepted_stat_card, self.sent_stat_card, self.errors_stat_card):
            stats_row.addWidget(stat_card, 1)
        layout.addLayout(stats_row)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.updater_download_button = QPushButton("Скачать обновлятор для хостинга")
        self.updater_download_button.setObjectName("DownloadUpdaterButton")
        self._set_themed_button_icon(self.updater_download_button, "update.svg", "accent", 20)
        self.updater_download_button.setIconSize(QSize(20, 20))
        self.updater_download_button.setToolTip(
            "Сохранить проверенный updater.php для установки или обновления компонента на сайте."
        )
        self.updater_download_button.clicked.connect(self._download_site_updater)

        self.log_button = QPushButton("Открыть журнал")
        self._set_themed_button_icon(self.log_button, "logs.svg", "accent", 22)
        self.log_button.clicked.connect(self.open_log)

        self.settings_button = QPushButton("Управление потоками")
        self._set_themed_button_icon(self.settings_button, "sync.svg", "accent", 22)
        self.settings_button.clicked.connect(lambda: self._navigate(1))

        for button in (self.updater_download_button, self.log_button, self.settings_button):
            button.setMinimumHeight(36)
            actions.addWidget(button)
        layout.addLayout(actions)

        self.pages.addWidget(_scrollable_page(page, self.pages))

    def _update_task_summary(self, _counts: object = None) -> None:
        if not hasattr(self, "active_tasks_table"):
            return
        counts = self.active_tasks_table.counts()
        self.github_card.value_label.setText(f"{self._connected_streams} / {self._total_streams}")
        self.github_card.detail_label.setText(
            "все доступны" if self._connected_streams == self._total_streams and self._total_streams else
            "есть отключённые" if self._connected_streams < self._total_streams else "не настроены"
        )
        self.queue_card.value_label.setText(str(counts["queued"]))
        self.sandbox_card.value_label.setText(str(counts["running"]))
        self.attention_card.value_label.setText(str(counts["attention"]))
        self.attention_card.detail_label.setText(
            "всё в порядке" if counts["attention"] == 0 else "нужна проверка"
        )

    def _on_task_update(self, event: object) -> None:
        if not isinstance(event, dict):
            return
        if event.get("event") == "connections":
            self._connected_streams = max(0, int(event.get("connected") or 0))
            self._total_streams = max(0, int(event.get("total") or 0))
        self.active_tasks_table.apply_event(event)
        self._update_task_summary()

    def _request_task_action(self, action: str, stream_id: str, job_id: str) -> None:
        if action == "open_report":
            worker = self.agent_thread
            agent = worker.agent if worker and worker.isRunning() else None
            if agent is None:
                QMessageBox.warning(self, "Cloud Agent недоступен", "Дождись подключения Cloud Agent и повтори действие.")
                return
            try:
                stream = agent._find_stream(stream_id)
                repository = str(stream.get("repository") or "")
                branch = str(stream.get("branch") or "main")
                if not repository:
                    raise RuntimeError("У рабочего потока не указан GitHub-репозиторий.")
                url = (
                    f"https://github.com/{quote(repository, safe='/')}/blob/"
                    f"{quote(branch, safe='')}/results/{quote(job_id, safe='')}.json"
                )
                if not QDesktopServices.openUrl(QUrl(url)):
                    raise RuntimeError("Windows не смог открыть ссылку в браузере.")
            except Exception as exc:
                QMessageBox.warning(self, "Не удалось открыть отчёт", str(exc))
            return

        if action == "cancel":
            answer = QMessageBox.question(
                self, "Остановить задание?",
                "Будет остановлено только это задание. Cloud Agent дождётся подтверждения остановки "
                "локального процесса, затем опубликует статус «Остановлено».",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            worker = self.agent_thread
            if worker is None or not worker.isRunning() or not worker.cancel_task(stream_id, job_id):
                QMessageBox.warning(
                    self, "Задание не найдено у исполнителя",
                    "Локальный исполнитель уже не подтверждает это задание. Нажми «Проверить», "
                    "чтобы сверить очередь и маркеры GitHub.",
                )
            return

        if action == "remove":
            answer = QMessageBox.question(
                self, "Удалить задание из очереди?",
                "Будет удалён только файл inbox/<job_id>.json. Перед удалением приложение проверит, "
                "что нет маркера running и опубликованного результата. Служебные каталоги и другие задания не затрагиваются.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        elif action == "delete":
            answer = QMessageBox.warning(
                self, "Безвозвратно удалить задание?",
                f"Будут удалены все файлы задания {job_id} из текущего состояния рабочего репозитория: "
                "running-маркер, результаты и все входные/выходные файлы этого задания. "
                "Корзины и архива не будет. Операция выполняется одним Git-коммитом, остальные задания не затрагиваются.\n\n"
                "Важно: удаление не останавливает исполнитель на другом компьютере. Продолжай, только если "
                "старая сессия исполнителя точно завершена. Продолжить?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        elif action == "retry":
            answer = QMessageBox.warning(
                self, "Повторно выполнить задание?",
                "Будет создано новое задание с новым ID. Предыдущий результат и файлы сохранятся. "
                "Если сайт или внешняя система уже частично изменились, повтор может продублировать эти действия. Продолжить?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        elif action == "forget":
            answer = QMessageBox.question(
                self, "Убрать задание из списка?",
                "Будет удалена только локальная копия для повтора. Записи, отчёты и файлы в GitHub останутся.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return

        worker = self.agent_thread
        agent = worker.agent if worker and worker.isRunning() else None
        if agent is None:
            QMessageBox.warning(self, "Cloud Agent недоступен", "Дождись подключения Cloud Agent и повтори действие.")
            return
        action_thread = TaskActionThread(agent, action, stream_id, job_id, self)
        action_thread.succeeded.connect(self._on_task_action_succeeded)
        action_thread.failed.connect(self._on_task_action_failed)
        action_thread.finished.connect(lambda thread=action_thread: self._task_action_finished(thread))
        self._task_action_threads.add(action_thread)
        action_thread.start()

    def _on_task_action_succeeded(self, action: str, job_id: str, result: object) -> None:
        logging.info("Task action %s completed for %s: %s", action, job_id, result)
        if action == "retry" and isinstance(result, dict):
            QMessageBox.information(
                self, "Повтор поставлен в очередь",
                f"Создано новое задание: {result.get('job_id')}. Предыдущая попытка сохранена.",
            )
        elif action == "remove":
            QMessageBox.information(self, "Задание удалено", "Задание удалено из inbox. Остальные записи очереди не изменены.")
        elif action == "delete" and isinstance(result, dict):
            deleted_count = int(result.get("deleted_count") or 0)
            QMessageBox.information(
                self, "Задание удалено",
                f"Удалено файлов из текущего состояния GitHub: {deleted_count}. "
                "Задание и его данные больше не участвуют в очереди.",
            )
        elif action == "inspect" and isinstance(result, dict):
            status = str(result.get("status") or "unknown").lower()
            messages = {
                "completed": "Задание уже успешно завершено. Его строка удалена из списка активных заданий.",
                "failed": "Проверка подтвердила ошибочное завершение. Теперь это задание можно удалить значком корзины.",
                "cancelled": "Проверка подтвердила остановку. Теперь это задание можно удалить значком корзины.",
                "running_marker": "Маркер выполнения всё ещё существует. Удаление возможно только после подтверждения, что старый исполнитель завершён.",
                "terminal_with_running_marker": "Результат уже опубликован, но остался running-маркер. Сверь исполнителя перед удалением.",
                "queued": "Задание всё ещё находится в очереди. Удаление из раздела зависших заданий не выполнялось.",
                "missing": "Не найдено ни одного маркера задания. Запись оставлена для диагностики; автоматическое удаление не выполнялось.",
            }
            QMessageBox.information(self, "Проверка задания", messages.get(status, f"Текущий статус: {status}."))

    def _on_task_action_failed(self, action: str, job_id: str, message: str) -> None:
        logging.warning("Task action %s failed for %s: %s", action, job_id, message)
        QMessageBox.warning(self, "Не удалось выполнить действие", message)

    def _task_action_finished(self, worker: TaskActionThread) -> None:
        self._task_action_threads.discard(worker)
        worker.deleteLater()

    def _build_streams_page(self) -> None:
        self.streams_page = StreamsPage(self.config, self)
        self.streams_page.streamsChanged.connect(self._on_streams_changed)
        self.streams_page.busyChanged.connect(self._on_streams_busy_changed)
        self.streams_page.retryInstructionsRequested.connect(self._retry_instruction_publication)
        self.streams_page.retryAllInstructionsRequested.connect(self._retry_all_instruction_publications)
        self.pages.addWidget(_scrollable_page(self.streams_page, self.pages))

    def _on_streams_busy_changed(self, busy: bool) -> None:
        self._streams_maintenance_busy = bool(busy)
        self._refresh_global_operation()

    def _on_streams_changed(self) -> None:
        if hasattr(self, "streams_page"):
            self.streams_page.set_instruction_publication_pending()
        self._request_agent_restart()
        self.status_label.setText("Настройки потоков сохранены. Перезапускаю обработчик очередей…")
        self._publish_cached_instructions(config_changed=self._instructions_publish_busy)
        if hasattr(self, "streams_page"):
            QTimer.singleShot(1800, lambda: self.streams_page._sync_server_components(silent=True))

    def _retry_instruction_publication(self, stream_id: str) -> None:
        stream_id = str(stream_id or "").strip()
        if not stream_id:
            return
        if hasattr(self, "streams_page"):
            self.streams_page.set_instruction_publication_pending([stream_id])
        self._publish_cached_instructions(stream_ids=[stream_id])

    def _retry_all_instruction_publications(self) -> None:
        if hasattr(self, "streams_page"):
            self.streams_page.set_instruction_publication_pending()
        self._publish_cached_instructions()

    def _build_voice_page(self) -> None:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)
        card = QFrame()
        card.setObjectName("Card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(24, 22, 24, 22)
        card_layout.setSpacing(14)
        voice_heading = QHBoxLayout()
        voice_heading.addWidget(self._make_label("Голосовые уведомления Windows", "CardTitle"))
        voice_heading.addStretch(1)
        voice_heading.addWidget(help_icon("Настройки доступны прямо на этой странице. Изменения применяются после нажатия «Сохранить».", self))
        card_layout.addLayout(voice_heading)

        speech_cfg = self.config.snapshot().get("speech", {})
        self.voice_enabled = QCheckBox("Включить голосовые уведомления")
        self.voice_enabled.setChecked(bool(speech_cfg.get("enabled", True)))
        card_layout.addWidget(self.voice_enabled)

        events_group = QGroupBox("Какие события озвучивать")
        events_layout = QGridLayout(events_group)
        events_layout.setHorizontalSpacing(24)
        events_layout.setVerticalSpacing(8)
        events_layout.setColumnStretch(0, 1)
        events_layout.setColumnStretch(1, 1)
        event_defs = [
            ("receive", "Получение нового задания и файлов"),
            ("send", "Успешная отправка результатов"),
            ("receive_error", "Ошибка получения задания или файлов"),
            ("send_error", "Ошибка отправки результатов"),
            ("processing_error", "Ошибка выполнения задания"),
            ("connection_error", "Потеря соединения с облаком"),
            ("connection_restored", "Восстановление соединения"),
        ]
        self.voice_event_controls: dict[str, QCheckBox] = {}
        for index, (key, label_text) in enumerate(event_defs):
            control = QCheckBox(label_text)
            control.setChecked(bool(speech_cfg.get(key, True)))
            self.voice_event_controls[key] = control
            events_layout.addWidget(control, index if index < 4 else index - 4, 0 if index < 4 else 1)
        card_layout.addWidget(events_group)

        volume_group = QGroupBox("Громкость и скорость")
        volume_layout = QVBoxLayout(volume_group)
        volume_layout.setSpacing(12)
        volume_row = QHBoxLayout()
        volume_row.setContentsMargins(0, 7, 0, 7)
        volume_row.addWidget(QLabel("Громкость"))
        self.voice_volume_slider = QSlider(Qt.Orientation.Horizontal)
        self.voice_volume_slider.setMinimumHeight(42)
        self.voice_volume_slider.setRange(0, 100)
        try:
            volume_value = int(speech_cfg.get("volume", 85))
        except (TypeError, ValueError):
            volume_value = 85
        self.voice_volume_slider.setValue(max(0, min(100, volume_value)))
        self.voice_volume_value = QLabel(f"{self.voice_volume_slider.value()}%")
        self.voice_volume_value.setMinimumWidth(55)
        self.voice_volume_slider.valueChanged.connect(lambda value: self.voice_volume_value.setText(f"{value}%"))
        volume_row.addWidget(self.voice_volume_slider, 1)
        volume_row.addWidget(self.voice_volume_value)
        volume_layout.addLayout(volume_row)

        rate_row = QHBoxLayout()
        rate_row.setContentsMargins(0, 7, 0, 7)
        rate_row.addWidget(QLabel("Скорость речи"))
        self.voice_rate_slider = QSlider(Qt.Orientation.Horizontal)
        self.voice_rate_slider.setMinimumHeight(42)
        self.voice_rate_slider.setRange(-10, 10)
        self.voice_rate_slider.setSingleStep(1)
        self.voice_rate_slider.setPageStep(2)
        self.voice_rate_slider.setTickPosition(QSlider.TickPosition.TicksBelow)
        self.voice_rate_slider.setTickInterval(2)
        try:
            rate_value = int(speech_cfg.get("rate", 0))
        except (TypeError, ValueError):
            rate_value = 0
        self.voice_rate_slider.setValue(max(-10, min(10, rate_value)))
        self.voice_rate_value = QLabel()
        self.voice_rate_value.setMinimumWidth(125)
        self.voice_rate_slider.valueChanged.connect(self._update_voice_rate_label)
        self._update_voice_rate_label(self.voice_rate_slider.value())
        rate_row.addWidget(self.voice_rate_slider, 1)
        rate_row.addWidget(self.voice_rate_value)
        rate_row.addWidget(help_icon("0 — обычная скорость. Отрицательные значения замедляют речь, положительные ускоряют. Используется встроенный голос Windows.", self))
        volume_layout.addLayout(rate_row)
        card_layout.addWidget(volume_group)

        self.voice_enabled.toggled.connect(self._set_voice_controls_enabled)
        self._set_voice_controls_enabled(self.voice_enabled.isChecked())

        action_row = QHBoxLayout()
        self.voice_test_button = QPushButton("Проверить голос")
        self.voice_test_button.clicked.connect(self._test_voice_settings)
        self.voice_save_button = QPushButton("Сохранить настройки голоса")
        self.voice_save_button.setProperty("primary", True)
        self.voice_save_button.clicked.connect(self._save_voice_settings)
        action_row.addWidget(self.voice_test_button)
        action_row.addWidget(self.voice_save_button)
        action_row.addStretch(1)
        card_layout.addLayout(action_row)
        self.voice_status_label = QLabel("Настройки загружены.")
        self.voice_status_label.setObjectName("PageSubtitle")
        card_layout.addWidget(self.voice_status_label)

        layout.addWidget(card)
        layout.addStretch(1)
        self.pages.addWidget(_scrollable_page(page, self.pages))

    def _set_voice_controls_enabled(self, enabled: bool) -> None:
        for control in getattr(self, "voice_event_controls", {}).values():
            control.setEnabled(enabled)
        for name in ("voice_volume_slider", "voice_rate_slider"):
            control = getattr(self, name, None)
            if control is not None:
                control.setEnabled(enabled)

    def _update_voice_rate_label(self, value: int) -> None:
        if not hasattr(self, "voice_rate_value"):
            return
        if value < 0:
            description = "медленнее"
        elif value > 0:
            description = "быстрее"
        else:
            description = "обычная"
        self.voice_rate_value.setText(f"{value:+d} · {description}" if value else "0 · обычная")

    def _test_voice_settings(self) -> None:
        if self.speech is None:
            QMessageBox.information(self, "Проверка голоса", "Синтезатор речи сейчас недоступен.")
            return
        self.speech.test(volume=self.voice_volume_slider.value(), rate=self.voice_rate_slider.value())
        self.voice_status_label.setText("Тестовая фраза отправлена синтезатору речи.")

    def _save_voice_settings(self) -> None:
        values = {key: control.isChecked() for key, control in self.voice_event_controls.items()}
        values.update({
            "enabled": self.voice_enabled.isChecked(),
            "volume": self.voice_volume_slider.value(),
            "rate": self.voice_rate_slider.value(),
        })
        try:
            self.config.save({"speech": values})
            self._refresh_connection_summary()
            self.voice_status_label.setText("Настройки голоса сохранены.")
        except Exception as exc:
            logging.exception("Could not save speech settings")
            QMessageBox.critical(self, "Не удалось сохранить настройки голоса", str(exc))

    def _build_logs_page(self) -> None:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        card = QFrame()
        card.setObjectName("Card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(22, 20, 22, 20)
        card_layout.setSpacing(12)
        card_layout.addWidget(self._make_label("Диагностика и журналы", "CardTitle"))
        log_path = QLabel(str(LOG_PATH))
        log_path.setWordWrap(True)
        log_path.setObjectName("StatusValue")
        card_layout.addWidget(log_path)
        card_layout.addWidget(help_icon("Основной журнал содержит состояние соединения и работу очереди. Отдельный crash-журнал хранит диагностику аварий.", self), 0, Qt.AlignmentFlag.AlignRight)
        open_log_button = QPushButton("Открыть журнал работы")
        open_log_button.setProperty("primary", True)
        open_log_button.clicked.connect(self.open_log)
        card_layout.addWidget(open_log_button, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(card)
        layout.addStretch(1)
        self.pages.addWidget(_scrollable_page(page, self.pages))


    def _build_update_page(self) -> None:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)

        card = QFrame()
        card.setObjectName("Card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(24, 22, 24, 22)
        card_layout.setSpacing(14)
        card_layout.addWidget(self._make_label("Обновление Cloud Agent", "CardTitle"))

        self.update_current_label = QLabel(f"Установленная версия: {get_current_version()}")
        self.update_current_label.setObjectName("StatusValue")
        card_layout.addWidget(self.update_current_label)

        self.update_status_label = QLabel(
            "Автоматическая проверка выполняется при запуске и затем каждые 6 часов."
        )
        self.update_status_label.setObjectName("PageSubtitle")
        self.update_status_label.setWordWrap(True)
        card_layout.addWidget(self.update_status_label)

        self.update_latest_label = QLabel("Последняя доступная версия: пока не проверена")
        self.update_latest_label.setObjectName("StatusValue")
        self.update_latest_label.setWordWrap(True)
        card_layout.addWidget(self.update_latest_label)

        self.update_notes_label = QLabel(
            "При наличии новой версии здесь появится журнал изменений. Обязательные версии устанавливаются до открытия основного окна."
        )
        self.update_notes_label.setObjectName("PageSubtitle")
        self.update_notes_label.setWordWrap(True)
        self.update_notes_label.setMinimumHeight(56)
        card_layout.addWidget(self.update_notes_label)

        self.update_progress = ProgressIndicator()
        self.update_progress.setRange(0, 0)
        self.update_progress.setTextVisible(False)
        self.update_progress.setFixedHeight(7)
        self.update_progress.hide()
        card_layout.addWidget(self.update_progress)

        buttons = QHBoxLayout()
        self.update_check_button = QPushButton("Проверить сейчас")
        self.update_check_button.clicked.connect(lambda: self.check_for_updates(silent=False))
        buttons.addWidget(self.update_check_button)

        self.update_install_button = QPushButton("Скачать и установить")
        self.update_install_button.setProperty("primary", True)
        self.update_install_button.setEnabled(False)
        self.update_install_button.clicked.connect(self.install_available_update)
        buttons.addWidget(self.update_install_button)
        buttons.addStretch(1)
        card_layout.addLayout(buttons)

        note = QLabel(
            "Приложение проверяет обновления при каждом запуске. Если версия обязательная, можно выбрать только "
            "«Обновить» или «Выйти». Перед установкой сверяются размер и SHA-256 пакетов; настройки и локальная среда сохраняются."
        )
        note.setWordWrap(True)
        note.setObjectName("PageSubtitle")
        card_layout.addWidget(note)

        layout.addWidget(card)

        access_card = QFrame()
        access_card.setObjectName("Card")
        access_layout = QVBoxLayout(access_card)
        access_layout.setContentsMargins(24, 20, 24, 20)
        access_layout.setSpacing(12)
        access_layout.addWidget(self._make_label("Доступ к обновлениям", "CardTitle"))

        access_layout.addWidget(help_icon("Добавь отдельный ключ доступа к источнику обновлений с правом только чтения. Он используется только для получения новых версий приложения и проверенного комплекта инструкций. Ключи рабочих хранилищ настраиваются отдельно и сохраняются локально в защищённом виде.", self), 0, Qt.AlignmentFlag.AlignRight)

        self.update_token_input = QLineEdit()
        self.update_token_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.update_token_input.setPlaceholderText("Ключ доступа к обновлениям")
        self.update_token_input.setClearButtonEnabled(True)
        access_layout.addWidget(self.update_token_input)

        token_buttons = QHBoxLayout()
        self.update_token_check_button = QPushButton("Проверить доступ")
        self.update_token_check_button.clicked.connect(self._verify_update_access_token)
        token_buttons.addWidget(self.update_token_check_button)

        self.update_token_save_button = QPushButton("Сохранить токен")
        self.update_token_save_button.setProperty("primary", True)
        self.update_token_save_button.clicked.connect(self._save_update_access_token)
        token_buttons.addWidget(self.update_token_save_button)

        self.update_token_remove_button = QPushButton("Удалить токен")
        self.update_token_remove_button.clicked.connect(self._remove_update_access_token)
        token_buttons.addWidget(self.update_token_remove_button)
        token_buttons.addStretch(1)
        access_layout.addLayout(token_buttons)

        self.update_token_status = QLabel()
        self.update_token_status.setObjectName("PageSubtitle")
        self.update_token_status.setWordWrap(True)
        access_layout.addWidget(self.update_token_status)
        layout.addWidget(access_card)
        self._refresh_update_token_state()

        layout.addStretch(1)
        self.pages.addWidget(_scrollable_page(page, self.pages))

    def _refresh_instruction_cache_status(self, status_message: str | None = None) -> None:
        cache_root = APP_ROOT / "instructions_cache"
        cache_state = get_instruction_cache_status(cache_root)
        detail = "Проверенная копия · SHA-256"
        try:
            selected = select_best_instruction_bundle(
                cache_root, APP_ROOT / "bootstrap" / "package" / "CHATGPT_INSTRUCTIONS"
            )
            manifest = json.loads((selected / "manifest.json").read_text(encoding="utf-8"))
            cache_path = str(selected)
            is_cached = False
            try:
                selected.resolve().relative_to(cache_root.resolve())
                is_cached = True
            except ValueError:
                pass
            if is_cached:
                checked = str((cache_state or {}).get("last_checked_at") or "проверенная локальная копия")
                location = f"Проверенная локальная копия: {cache_path}"
                detail = "Локальный кэш · SHA-256"
            else:
                checked = "встроенный комплект текущей версии приложения"
                location = f"Комплект инструкций в приложении: {cache_path}"
                detail = "Встроенный комплект · SHA-256"
            state = {
                "instruction_version": str(manifest.get("instruction_version") or "неизвестна"),
                "last_checked_at": checked,
                "cache_path": location,
                "documents": list(manifest.get("documents") or []),
            }
        except Exception as exc:
            logging.warning("Could not inspect local instruction bundles for status display: %s", exc)
            state = cache_state

        if state:
            version = str(state.get("instruction_version") or "неизвестна")
            checked = str(state.get("last_checked_at") or "неизвестно")
            cache_path = str(state.get("cache_path") or (APP_ROOT / "instructions_cache"))
            if hasattr(self, "instructions_version_label"):
                self.instructions_version_label.setText(f"Доступная проверенная версия инструкций: {version}")
            if hasattr(self, "instructions_cache_path_label"):
                self.instructions_cache_path_label.setText(cache_path)
            if hasattr(self, "instructions_status_label"):
                self.instructions_status_label.setText(
                    status_message or f"Проверенный комплект: {checked}. Документов: {len(state.get('documents') or [])}."
                )
        else:
            if hasattr(self, "instructions_version_label"):
                self.instructions_version_label.setText("Версия инструкций: недоступна")
            if hasattr(self, "instructions_status_label"):
                self.instructions_status_label.setText(
                    status_message or "Не найден проверенный комплект инструкций ни в локальном кэше, ни в версии приложения."
                )

    def sync_instructions(self, silent: bool = True) -> None:
        if self._instructions_sync_busy:
            return
        try:
            token = self._get_saved_update_access_token()
        except Exception as exc:
            self._refresh_instruction_cache_status(f"Не удалось прочитать токен обновлений: {exc}. Проверяю комплект, встроенный в приложение.")
            self._publish_cached_instructions()
            return
        if not token:
            message = "Не настроен токен источника обновлений. Будет опубликована последняя локально проверенная копия инструкций."
            self._refresh_instruction_cache_status(message)
            self._publish_cached_instructions()
            if not silent:
                QMessageBox.information(self, "Токен обновлений не настроен", message)
            return

        self._instructions_sync_busy = True
        self._refresh_global_operation()
        if hasattr(self, "instructions_check_button"):
            self.instructions_check_button.setEnabled(False)
        if hasattr(self, "instructions_progress"):
            self.instructions_progress.show()
        self._refresh_instruction_cache_status("Получаю манифест инструкций и сверяю SHA-256…")

        worker = InstructionsSyncThread(token, APP_ROOT / "instructions_cache", self)
        worker.synced.connect(self._on_instructions_sync_succeeded)
        worker.failed.connect(self._on_instructions_sync_failed)
        worker.finished.connect(self._on_instructions_sync_finished)
        self._instructions_sync_thread = worker
        worker.start()

    def _on_instructions_sync_succeeded(self, result: dict) -> None:
        version = str(result.get("instruction_version") or "неизвестна")
        count = int(result.get("files_count") or 0)
        checked = str(result.get("checked_at") or "")
        if result.get("updated"):
            message = f"Инструкции обновлены. Загружено и проверено документов: {count}. SHA-256 всех файлов совпал."
        else:
            message = f"Инструкции актуальны. Проверены манифест и {count} документов; изменения не требуются."
        if checked:
            message += f" Проверка: {checked}."
        self._refresh_instruction_cache_status(message)
        if hasattr(self, "instructions_version_label"):
            self.instructions_version_label.setText(f"Текущая версия инструкций: {version}")
        logging.info(
            "Central instructions verified: version=%s files=%s updated=%s",
            version, count, bool(result.get("updated")),
        )
        self._publish_cached_instructions()

    def _on_instructions_sync_failed(self, message: str) -> None:
        logging.warning("Central instruction refresh failed: %s", message)
        state = get_instruction_cache_status(APP_ROOT / "instructions_cache")
        if state:
            status = (
                f"Не удалось получить новую версию: {message} "
                f"Используется последняя проверенная локальная копия v{state.get('instruction_version')}."
            )
        else:
            status = f"Не удалось загрузить инструкции: {message}"
        self._refresh_instruction_cache_status(status)
        self._publish_cached_instructions()

    def _on_instructions_sync_finished(self) -> None:
        self._instructions_sync_busy = False
        if hasattr(self, "instructions_progress"):
            self.instructions_progress.hide()
        if hasattr(self, "instructions_check_button"):
            self.instructions_check_button.setEnabled(True)
        self._instructions_sync_thread = None
        self._refresh_global_operation()

    def _queue_instruction_publication(
        self, stream_ids: list[str] | None, *, config_changed: bool = False
    ) -> None:
        if stream_ids is None:
            self._instructions_publish_pending_all = True
            self._instructions_publish_pending_stream_ids.clear()
        elif not self._instructions_publish_pending_all:
            self._instructions_publish_pending_stream_ids.update(
                str(item).strip() for item in stream_ids if str(item).strip()
            )
        if config_changed and self._instructions_publish_busy:
            self._instructions_publish_pending = True
        if not self._instructions_publish_busy and not self._instruction_publish_drain_timer.isActive():
            self._instruction_publish_drain_timer.start(1500)

    def _drain_queued_instruction_publication(self) -> None:
        has_all = self._instructions_publish_pending_all
        pending_ids = set(self._instructions_publish_pending_stream_ids)
        if not has_all and not pending_ids:
            return
        if self._instructions_publish_busy:
            return
        if self._sync_busy or self._github_busy:
            self._instruction_publish_drain_timer.start(1500)
            return
        self._instructions_publish_pending_all = False
        self._instructions_publish_pending_stream_ids.clear()
        stream_ids = None if has_all else sorted(pending_ids)
        if hasattr(self, "streams_page"):
            self.streams_page.set_instruction_publication_pending(stream_ids)
        self._publish_cached_instructions(stream_ids=stream_ids)

    def _publish_cached_instructions(
        self, stream_ids: list[str] | None = None, *, config_changed: bool = False
    ) -> None:
        if self._instructions_publish_busy or self._sync_busy or self._github_busy:
            self._queue_instruction_publication(stream_ids, config_changed=config_changed)
            return
        self._instruction_publish_drain_timer.stop()
        self._instruction_retry_timer.stop()
        try:
            instruction_dir = select_best_instruction_bundle(
                APP_ROOT / "instructions_cache",
                APP_ROOT / "bootstrap" / "package" / "CHATGPT_INSTRUCTIONS",
            )
        except Exception as exc:
            logging.warning("No verified ChatGPT instruction bundle is available for workspace publishing: %s", exc)
            if hasattr(self, "streams_page"):
                self.streams_page.set_instruction_publication_failed(str(exc), stream_ids=stream_ids)
            if stream_ids is None:
                self._schedule_instruction_retry_for_enabled_streams()
            else:
                self._failed_instruction_stream_ids.update(stream_ids)
                self._schedule_instruction_retry(new_failure=True)
            self._refresh_instruction_cache_status(str(exc))
            return
        cloud_config = self.config.snapshot().get("cloud_agent", {})
        self._instructions_publish_pending = False
        self._instructions_publish_current_stream_ids = None if stream_ids is None else list(stream_ids)
        worker = InstructionsPublishThread(
            instruction_dir, cloud_config,
            APP_ROOT / "bootstrap" / "sync_backups", self,
            stream_ids=stream_ids,
        )
        self._instructions_publish_busy = True
        worker.published.connect(self._on_instructions_published)
        worker.failed.connect(self._on_instructions_publish_failed)
        worker.finished.connect(self._on_instructions_publish_finished)
        self._instructions_publish_thread = worker
        worker.start()
        self._refresh_global_operation()

    def _schedule_instruction_retry_for_enabled_streams(self) -> None:
        cloud = self.config.snapshot().get("cloud_agent", {})
        ids = {
            str(item.get("id") or "")
            for item in (cloud.get("streams") or [])
            if isinstance(item, dict) and item.get("enabled", True) and str(item.get("id") or "")
        }
        self._failed_instruction_stream_ids.update(ids)
        self._schedule_instruction_retry(new_failure=bool(ids))

    def _schedule_instruction_retry(self, *, new_failure: bool) -> None:
        cloud = self.config.snapshot().get("cloud_agent", {})
        enabled_ids = {
            str(item.get("id") or "")
            for item in (cloud.get("streams") or [])
            if isinstance(item, dict) and item.get("enabled", True) and str(item.get("id") or "")
        }
        self._failed_instruction_stream_ids.intersection_update(enabled_ids)
        if not self._failed_instruction_stream_ids:
            self._instruction_retry_timer.stop()
            self._instruction_retry_attempt = 0
            return
        if new_failure:
            self._instruction_retry_attempt = min(self._instruction_retry_attempt + 1, 6)
        delay = instruction_retry_delay_ms(max(1, self._instruction_retry_attempt))
        self._instruction_retry_timer.start(delay)
        logging.warning(
            "Instruction publication retry scheduled: streams=%s attempt=%s delay_seconds=%s",
            sorted(self._failed_instruction_stream_ids),
            self._instruction_retry_attempt,
            delay // 1000,
        )

    def _retry_failed_instruction_publications(self) -> None:
        stream_ids = sorted(self._failed_instruction_stream_ids)
        if not stream_ids:
            return
        if hasattr(self, "streams_page"):
            self.streams_page.set_instruction_publication_pending(stream_ids)
        logging.info("Automatically retrying instruction publication for streams: %s", stream_ids)
        self._publish_cached_instructions(stream_ids=stream_ids)

    def _on_instructions_published(self, result: dict) -> None:
        version = str(result.get("instruction_version") or "неизвестна")
        rows = list(result.get("results") or [])
        if hasattr(self, "streams_page"):
            if self._instructions_publish_pending:
                # A stream was changed while this worker was running. Its result
                # belongs to the previous configuration and must not unlock copy.
                self.streams_page.set_instruction_publication_pending()
            else:
                self.streams_page.set_instruction_publication_result(result)
                self._record_instruction_publication_outcome(result)
        published = [item for item in rows if item.get("status") in {"published", "current"}]
        errors = [item for item in rows if item.get("status") == "error"]
        skipped = [item for item in rows if item.get("status") == "skipped"]
        details = "; ".join(
            f"{item.get('repository')} / {item.get('branch') or 'default'}: "
            f"{len(item.get('written') or [])} файл(ов)"
            for item in published
        )
        message = (
            f"Инструкции v{version}: проверено рабочих репозиториев {len(published)}/{len(rows)}. "
            + (details if details else "Нет доступных рабочих репозиториев для публикации.")
        )
        if errors:
            error_text = "; ".join(
                f"{item.get('repository')}: {item.get('error')}" for item in errors
            )
            message += " Ошибки: " + error_text
        if skipped:
            skipped_text = "; ".join(
                f"{item.get('repository')}: {item.get('error')}" for item in skipped
            )
            message += " Пропущено: " + skipped_text
        self._refresh_instruction_cache_status(message)
        logging.info(
            "Workspace instruction publishing finished: version=%s total=%s published=%s failed=%s",
            version, result.get("total"), result.get("published"), result.get("failed"),
        )

    def _record_instruction_publication_outcome(self, result: dict) -> None:
        rows = {
            str(item.get("stream_id") or ""): item
            for item in (result or {}).get("results", [])
        }
        requested_ids = {
            str(item) for item in (result or {}).get("requested_stream_ids", []) if str(item)
        }
        if not requested_ids:
            requested_ids = set(rows)
        failed_ids = {
            stream_id for stream_id in requested_ids
            if stream_id not in rows or not is_instruction_publication_verified(rows[stream_id])
        }
        if bool((result or {}).get("scope_all", True)):
            self._failed_instruction_stream_ids = failed_ids
        else:
            self._failed_instruction_stream_ids.difference_update(requested_ids)
            self._failed_instruction_stream_ids.update(failed_ids)
        self._schedule_instruction_retry(new_failure=bool(failed_ids))

    def _on_instructions_publish_failed(self, message: str) -> None:
        logging.warning("Workspace instruction publishing failed: %s", message)
        stream_ids = self._instructions_publish_current_stream_ids
        if hasattr(self, "streams_page"):
            if self._instructions_publish_pending:
                self.streams_page.set_instruction_publication_pending()
            else:
                self.streams_page.set_instruction_publication_failed(message, stream_ids=stream_ids)
        if not self._instructions_publish_pending:
            if stream_ids is None:
                self._schedule_instruction_retry_for_enabled_streams()
            else:
                self._failed_instruction_stream_ids.update(stream_ids)
                self._schedule_instruction_retry(new_failure=bool(stream_ids))
        self._refresh_instruction_cache_status(f"Не удалось опубликовать инструкции в рабочие репозитории: {message}")

    def _on_instructions_publish_finished(self) -> None:
        self._instructions_publish_busy = False
        self._instructions_publish_thread = None
        self._instructions_publish_current_stream_ids = None
        self._refresh_global_operation()
        has_pending = (
            self._instructions_publish_pending_all
            or bool(self._instructions_publish_pending_stream_ids)
        )
        if has_pending:
            self._instructions_publish_pending = False
            self._drain_queued_instruction_publication()
        else:
            self._instructions_publish_pending = False
            self._start_workspace_sync()

    def _start_workspace_sync(self) -> None:
        if self._workspace_sync_busy:
            if hasattr(self, 'streams_page'): self.streams_page.status.setText('Синхронизация рабочих репозиториев уже выполняется.')
            return
        if self._instructions_publish_busy or self._sync_busy or self._github_busy:
            QTimer.singleShot(1800, self._start_workspace_sync)
            return
        cloud_cfg = self.config.snapshot().get('cloud_agent', {})
        primary_token = ""
        self._workspace_sync_busy = True
        self._refresh_global_operation()
        worker = WorkspaceSyncThread(cloud_cfg, primary_token, self)
        worker.synced.connect(self._on_workspace_sync_succeeded)
        worker.failed.connect(self._on_workspace_sync_failed)
        worker.finished.connect(self._on_workspace_sync_finished)
        self._workspace_sync_thread = worker
        worker.start()
        if hasattr(self, 'streams_page'): self.streams_page.status.setText('Сверяю шаблон Cloud Agent во всех дополнительных рабочих репозиториях…')

    def _on_workspace_sync_succeeded(self, result: dict) -> None:
        rows = list(result.get('results') or [])
        summary = f"Шаблон рабочих пространств: проверено {result.get('total', 0)} репозиториев; актуальны/обновлены {result.get('published', 0)}; конфликтов {result.get('conflicts', 0)}; ошибок {result.get('failed', 0)}."
        details = [f"{item.get('repository')}: " + (f"ошибка — {item.get('error')}" if item.get('status') == 'error' else f"конфликтов {len(item.get('conflicts') or [])}" if item.get('status') == 'conflicts' else f"обновлено файлов {len(item.get('written') or [])}") for item in rows]
        if details: summary += ' ' + '; '.join(details[:5])
        logging.info('Workspace template sync finished: %s', summary)
        if hasattr(self, 'streams_page'): self.streams_page.status.setText(summary)
        if hasattr(self, 'status_label'): self.status_label.setText(summary)

    def _on_workspace_sync_failed(self, message: str) -> None:
        logging.error('Workspace template sync failed: %s', message)
        if hasattr(self, 'streams_page'): self.streams_page.status.setText('Синхронизация рабочих репозиториев не выполнена: ' + message)

    def _on_workspace_sync_finished(self) -> None:
        self._workspace_sync_busy = False
        self._workspace_sync_thread = None
        self._refresh_global_operation()

    def _refresh_connection_summary(self) -> None:
        cloud_cfg = self.config.snapshot().get("cloud_agent", {})
        records = [item for item in (cloud_cfg.get("streams") or []) if isinstance(item, dict)]
        enabled = [item for item in records if item.get("enabled", True)]
        summary = f"Подключено рабочих потоков: {len(enabled)}"
        if hasattr(self, "repo_label"):
            self.repo_label.setText(summary)
        if hasattr(self, "github_card"):
            self.github_card.detail_label.setText(summary)
        if hasattr(self, "queue_card"):
            self.queue_card.detail_label.setText("Опрос рабочих репозиториев каждые 5 секунд")

    def _navigate(self, index: int) -> None:
        if index < 0 or index >= self.pages.count():
            return
        self._current_page = index
        self.pages.setCurrentIndex(index)
        title, _glyph = self.NAV_ITEMS[index]
        subtitles = [
            "Состояние приложения и локальной песочницы",
            "Подключения, GitHub-доступ, сайты и параметры очередей",
            "Голосовые события, громкость и скорость произношения",
            "Журналы работы и диагностика",
            "Профили специалистов, инструкции и локальные сценарии",
            "Проверка версии и установка обновлений",
        ]
        self.page_title.setText(title)
        self.page_subtitle.setText(subtitles[index])

    def _set_themed_button_icon(self, button: QPushButton, filename: str, token: str = "accent",
                                size: int = 22) -> None:
        icon_path = resource_path("app", "ui", "icons", filename)
        button.setProperty("themeIconPath", str(icon_path))
        button.setProperty("themeIconColorToken", token)
        button.setIcon(themed_icon(icon_path, self.theme, color=THEMES[self.theme][token]))
        button.setIconSize(QSize(size, size))

    def _refresh_theme_icons(self) -> None:
        palette = THEMES[self.theme]
        for button in self.findChildren(QPushButton):
            icon_path = str(button.property("themeIconPath") or "")
            token = str(button.property("themeIconColorToken") or "accent")
            if icon_path:
                button.setIcon(themed_icon(icon_path, self.theme, color=palette.get(token, palette["accent"])))
        for label in self.findChildren(QLabel):
            icon_path = str(label.property("themeIconPath") or "")
            if icon_path:
                label.setPixmap(themed_icon(icon_path, self.theme).pixmap(QSize(28, 28)))
            token = str(label.property("themeGlyphColorToken") or "")
            if token:
                label.setStyleSheet(
                    f"font-size: 19pt; color: {palette.get(token, palette['accent'])}; font-weight: 650;"
                )
        if hasattr(self, "active_tasks_table"):
            self.active_tasks_table.set_theme(self.theme)
        if hasattr(self, "agents_page"):
            self.agents_page.set_theme(self.theme)

    def toggle_theme(self) -> None:
        self.theme = "dark" if self.theme == "light" else "light"
        QApplication.instance().setStyleSheet(stylesheet(self.theme))
        self.config.save({"appearance": {"theme": self.theme}})
        if hasattr(self, "activity_line"):
            self.activity_line.set_theme(self.theme)
        self._refresh_theme_icons()
        self._update_theme_button()

    def _update_theme_button(self) -> None:
        if self.theme == "light":
            self.theme_button.setText("Тёмная тема")
            icon_name = "moon"
        else:
            self.theme_button.setText("Светлая тема")
            icon_name = "sun"
        icon_path = resource_path("app", "ui", "icons", f"{icon_name}.svg")
        self.theme_button.setProperty("themeIconPath", str(icon_path))
        self.theme_button.setProperty("themeIconColorToken", "accent")
        self.theme_button.setIcon(themed_icon(icon_path, self.theme, color=THEMES[self.theme]["accent"]))
        self.theme_button.setIconSize(QSize(30, 30))

    def start_agent(self) -> None:
        if self.agent_thread and self.agent_thread.isRunning():
            return
        cloud_cfg = self.config.snapshot().get("cloud_agent", {})
        streams = [
            item for item in (cloud_cfg.get("streams") or [])
            if isinstance(item, dict)
            and item.get("enabled", True)
            and str(item.get("repository") or "").strip()
            and str(item.get("token_enc") or "").strip()
        ]
        if not streams:
            self.status_label.setText(
                "Добавь хотя бы один рабочий поток с приватным GitHub-репозиторием и индивидуальным Token в разделе «Потоки»."
            )
            self.sidebar_status.setText("Ожидает настройки")
            self.restart_action.setText("Настроить потоки")
            self.restart_action.setVisible(True)
            return
        write_control(paused=self._paused, stop=False)
        worker = AgentThread(self.config, self.process_supervisor, self.speech, self, statistics=self.statistics)
        worker.status.connect(self._set_status)
        worker.progress.connect(self._on_agent_progress)
        worker.task_update.connect(self._on_task_update)
        worker.error.connect(self._agent_error)
        worker.finished.connect(self._agent_finished)
        self.agent_thread = worker
        self._agent_starting = True
        self._refresh_global_operation()
        self.agent_progress.show()
        self.status_label.setText("Подключаюсь к рабочему хранилищу и запускаю локальную песочницу…")
        self.sidebar_status.setText("Подключение…")
        self.restart_action.setVisible(False)
        worker.start()

    def _set_status(self, message: str) -> None:
        if self._agent_starting:
            self._agent_starting = False
            self.agent_progress.hide()
        if message.startswith("Выполняется задание:"):
            self._agent_job_busy = True
            self._agent_job_message = message
            self.agent_progress.show()
            if "запуск локального сценария" in message:
                self.agent_progress.setRange(0, 0)
                self.agent_progress.setTextVisible(False)
        elif message.startswith("Задание ") and (": completed;" in message or ": failed;" in message):
            self._agent_job_busy = False
            self._agent_job_message = ""
            self.agent_progress.hide()
            self.agent_progress.setRange(0, 0)
            self.agent_progress.setTextVisible(False)
        self.status_label.setText(message)
        self.sidebar_status.setText("На паузе" if self._paused else "Работает")
        self.tray.setToolTip(f"Cloud Agent — {message[:100]}")
        self._refresh_global_operation()

    def _agent_error(self, message: str) -> None:
        self._agent_starting = False
        self.agent_progress.hide()
        safe_message = "Ошибка выполнения. Подробности доступны в журнале диагностики."
        self._set_status(safe_message)
        self.sidebar_status.setText("Ошибка")
        self.tray.showMessage("Cloud Agent", safe_message, QSystemTrayIcon.MessageIcon.Warning, 8000)

    def _agent_finished(self) -> None:
        self._agent_starting = False
        self._agent_job_busy = False
        self._agent_job_message = ""
        self.agent_progress.hide()
        self._refresh_global_operation()
        if not self._allow_real_close:
            message = "Агент остановлен. Можно запустить его снова или проверить журнал."
            self.status_label.setText(message)
            self.sidebar_status.setText("Остановлен")
            self.restart_action.setVisible(True)

    def _reset_statistics(self) -> None:
        answer = QMessageBox.question(
            self, "Сбросить статистику?",
            "Все три счётчика будут установлены в ноль. Журналы, очередь заданий, история, "
            "файлы результатов и настройки не изменятся.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self.statistics.reset()
            self._refresh_state()
            logging.info("Overview counters were reset by the user")
        except Exception as exc:
            logging.exception("Could not reset overview counters")
            QMessageBox.critical(self, "Не удалось сбросить статистику", str(exc))

    def _refresh_state(self) -> None:
        try:
            totals = self.statistics.snapshot()
            self.accepted_stat_card.value_label.setText(f"{totals['accepted']:,}".replace(",", " "))
            self.sent_stat_card.value_label.setText(f"{totals['sent']:,}".replace(",", " "))
            self.errors_stat_card.value_label.setText(f"{totals['errors']:,}".replace(",", " "))
        except Exception:
            logging.debug("Could not refresh overview statistics", exc_info=True)
        running = bool(self.agent_thread and self.agent_thread.isRunning())
        self.restart_action.setVisible(not running)
        if hasattr(self, "active_tasks_table"):
            self.active_tasks_table.tick()
            self._update_task_summary()
        if running and self._paused:
            self.status_label.setText("Получение новых заданий приостановлено. Агент остаётся подключённым.")
            self.sidebar_status.setText("На паузе")
        elif running:
            self.sidebar_status.setText("Работает")

    def show_window(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _tray_activated(self, reason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self.show_window()

    def toggle_pause(self) -> None:
        if not self.agent_thread or not self.agent_thread.isRunning():
            return
        self._paused = not self._paused
        write_control(paused=self._paused)
        self.pause_action.setText("Возобновить получение заданий" if self._paused else "Приостановить получение заданий")
        message = "Получение заданий приостановлено." if self._paused else "Получение заданий возобновлено."
        self.status_label.setText(message)
        self.sidebar_status.setText("На паузе" if self._paused else "Работает")

    def _refresh_global_operation(self) -> None:
        task_activity = bool(
            getattr(self, "active_tasks_table", None)
            and self.active_tasks_table.counts().get("running", 0)
        )
        busy = (
            self._sync_busy or self._github_busy or self._agent_job_busy or task_activity
            or self._agent_starting or self._update_check_busy or self._update_download_busy
            or self._instructions_sync_busy or self._instructions_publish_busy
            or self._workspace_sync_busy or self._streams_maintenance_busy
            or self._update_token_check_busy
        )
        indicator = getattr(self, "activity_line", None)
        if indicator is not None:
            indicator.set_active(busy)

    def _get_saved_update_access_token(self) -> str:
        updates = self.config.snapshot().get("updates", {})
        encrypted = str(updates.get("access_token_enc") or "")
        return unprotect_secret(encrypted).strip() if encrypted else ""

    def _refresh_update_token_state(self) -> None:
        updates = self.config.snapshot().get("updates", {})
        configured = bool(str(updates.get("access_token_enc") or ""))

        if hasattr(self, "update_token_input"):
            if configured:
                # Never put the real secret back into the editor. The visible
                # dots are a status marker only and the field is read-only.
                self.update_token_input.setEchoMode(QLineEdit.EchoMode.Normal)
                self.update_token_input.setText("••••••••••••")
                self.update_token_input.setPlaceholderText("Токен сохранён")
                self.update_token_input.setEnabled(False)
            else:
                self.update_token_input.clear()
                self.update_token_input.setEchoMode(QLineEdit.EchoMode.Password)
                self.update_token_input.setPlaceholderText("Ключ доступа к обновлениям")
                self.update_token_input.setEnabled(True)

        if hasattr(self, "update_token_status"):
            self.update_token_status.setText(
                "Токен сохранён в переносимом зашифрованном хранилище. Поле заблокировано; для замены сначала удали токен."
                if configured else
                "Токен ещё не добавлен. Он нужен для обновлений приложения и автоматической загрузки центральных инструкций (Contents: Read-only)."
            )
        if hasattr(self, "update_token_save_button"):
            self.update_token_save_button.setEnabled(not configured)
        if hasattr(self, "update_token_check_button"):
            # Rechecking the stored token is allowed; the checker reads it from
            # Keep the secret out of the visible settings field; the portable vault stays unlocked in memory.
            self.update_token_check_button.setEnabled(True)
        if hasattr(self, "update_token_remove_button"):
            self.update_token_remove_button.setEnabled(configured)

    def _save_update_access_token(self) -> None:
        if self._update_check_busy or self._update_download_busy or self._update_token_check_thread is not None:
            QMessageBox.information(self, "Обновление занято", "Дождись завершения текущей проверки или загрузки.")
            return
        token = self.update_token_input.text().strip()
        if not token:
            QMessageBox.information(self, "Токен не указан", "Вставь персональный токен доступа в поле выше.")
            return
        try:
            self.config.save({"updates": {"access_token_enc": protect_secret(token)}})
        except Exception as exc:
            QMessageBox.critical(self, "Ошибка сохранения", f"Не удалось защитить и сохранить токен: {exc}")
            return
        self.update_token_input.clear()
        self._refresh_update_token_state()
        self.update_status_label.setText("Токен сохранён. Проверяю доступ к приватному репозиторию…")
        self._verify_update_access_token()

    def _verify_update_access_token(self) -> None:
        if self._update_token_check_thread is not None:
            return
        token = self.update_token_input.text().strip() if self.update_token_input.isEnabled() else ""
        if not token:
            try:
                token = self._get_saved_update_access_token()
            except Exception as exc:
                self.update_token_status.setText(f"Не удалось прочитать сохранённый токен: {exc}")
                return
        if not token:
            QMessageBox.information(self, "Токен не указан", "Вставь токен или сначала сохрани его.")
            return
        self.update_token_check_button.setEnabled(False)
        self.update_token_status.setText("Проверяю ключ доступа к источнику обновлений…")
        self._update_token_check_busy = True
        self._refresh_global_operation()
        worker = UpdateTokenCheckThread(token, self)
        worker.checked.connect(self._on_update_token_check_succeeded)
        worker.failed.connect(self._on_update_token_check_failed)
        worker.finished.connect(self._on_update_token_check_finished)
        self._update_token_check_thread = worker
        worker.start()

    def _on_update_token_check_succeeded(self, message: str) -> None:
        self.update_token_status.setText(message)
        QTimer.singleShot(150, lambda: self.sync_instructions(silent=True))
        QTimer.singleShot(250, lambda: self.check_for_updates(silent=True))

    def _on_update_token_check_failed(self, message: str) -> None:
        self.update_token_status.setText(f"Проверка не пройдена: {message}")
        logging.info("Updater token validation did not complete: %s", message)
        QMessageBox.warning(self, "Проверка токена обновлений", message)

    def _on_update_token_check_finished(self) -> None:
        self._update_token_check_thread = None
        self._update_token_check_busy = False
        self.update_token_check_button.setEnabled(True)
        self._refresh_global_operation()

    def _remove_update_access_token(self) -> None:
        if self._update_check_busy or self._update_download_busy or self._update_token_check_thread is not None:
            QMessageBox.information(self, "Обновление занято", "Дождись завершения текущей проверки или загрузки.")
            return
        answer = QMessageBox.question(
            self, "Удалить токен?",
            "Сохранённый токен доступа к обновлениям будет удалён с этого компьютера.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self.config.save({"updates": {"access_token_enc": ""}})
        except Exception as exc:
            QMessageBox.critical(self, "Ошибка удаления", str(exc))
            return
        self.update_token_input.clear()
        self.update_install_button.setEnabled(False)
        self.update_status_label.setText("Токен удалён. Автоматическая проверка обновлений и загрузка новых инструкций отключены; последняя локальная копия инструкций сохранена.")
        self.update_latest_label.setText("Последняя доступная версия: пока не проверена")
        self.update_notes_label.setText("Добавь отдельный read-only токен, чтобы включить обновления приложения и центральных инструкций.")
        self._latest_update_result = None
        self._refresh_update_token_state()

    def check_for_updates(self, silent: bool = False) -> None:
        if self._update_check_busy or self._update_download_busy:
            return
        try:
            token = self._get_saved_update_access_token()
        except Exception as exc:
            self.update_status_label.setText(f"Не удалось прочитать сохранённый токен: {exc}")
            if not silent:
                QMessageBox.warning(self, "Проверка обновлений", str(exc))
            return
        if not token:
            self.update_status_label.setText("Добавь отдельный read-only токен в этом разделе, чтобы включить проверку обновлений.")
            self.update_install_button.setEnabled(False)
            if not silent:
                QMessageBox.information(self, "Токен не настроен", "Вставь Fine-grained Token с доступом Contents: Read-only и сохрани его.")
            return
        self._update_check_busy = True
        self._refresh_global_operation()
        self.update_check_button.setEnabled(False)
        self.update_progress.show()
        self.update_status_label.setText("Проверяю манифест обновлений…")
        worker = UpdateCheckThread(token, self)
        worker.checked.connect(self._on_update_check_succeeded)
        worker.failed.connect(lambda message: self._on_update_check_failed(message, silent))
        worker.finished.connect(self._on_update_check_finished)
        self._update_check_thread = worker
        worker.start()

    def _on_update_check_succeeded(self, result: UpdateCheckResult) -> None:
        self._latest_update_result = result
        self.update_current_label.setText(f"Установленная версия: {result.current_version}")
        self.update_latest_label.setText(f"Последняя стабильная версия: {result.latest_version}")
        if result.update_available:
            self.update_status_label.setText(
                "Обнаружено обязательное обновление. Оно будет установлено при следующем запуске."
                if result.update_required else
                "Доступно необязательное обновление. Его можно установить вручную."
            )
            notes = result.manifest.release_notes.strip() or "Описание изменений не приложено."
            self.update_notes_label.setText(notes[:5000])
            self.update_install_button.setEnabled(True)
            self.tray.showMessage(
                "Доступно обновление Cloud Agent",
                f"Версия {result.latest_version}. Открой раздел «Обновление», чтобы посмотреть изменения.",
                QSystemTrayIcon.MessageIcon.Information,
                10000,
            )
        else:
            self.update_status_label.setText("Установлена последняя стабильная версия.")
            self.update_notes_label.setText("Новых обновлений пока нет.")
            self.update_install_button.setEnabled(False)

    def _on_update_check_failed(self, message: str, silent: bool = False) -> None:
        logging.info("Cloud Agent update check did not complete: %s", message)
        self.update_status_label.setText(f"Не удалось проверить обновления: {message}")
        self.update_install_button.setEnabled(False)
        if not silent:
            QMessageBox.warning(self, "Проверка обновлений", message)

    def _on_update_check_finished(self) -> None:
        self._update_check_busy = False
        self.update_progress.hide()
        self.update_check_button.setEnabled(not self._update_download_busy)
        self._update_check_thread = None
        self._refresh_global_operation()

    def install_available_update(self) -> None:
        result = self._latest_update_result
        if result is None or not result.update_available or self._update_download_busy:
            return
        try:
            token = self._get_saved_update_access_token()
        except Exception as exc:
            QMessageBox.warning(self, "Токен обновлений", str(exc))
            return
        if not token:
            QMessageBox.information(self, "Токен не настроен", "Сначала добавь токен доступа к обновлениям.")
            return
        if (self._sync_busy or self._github_busy or self._agent_job_busy
                or self._instructions_sync_busy or self._instructions_publish_busy
                or self._workspace_sync_busy or self._streams_maintenance_busy
                or self._update_token_check_busy):
            QMessageBox.information(
                self, "Cloud Agent занят",
                "Дождись завершения текущего задания, проверки подключения или синхронизации. Затем повтори установку.",
            )
            return
        package_kind = "windows-x64" if getattr(sys, "frozen", False) else "python"
        description = "готовой версии для Windows" if package_kind == "windows-x64" else "исходного комплекта"
        answer = QMessageBox.question(
            self,
            "Установить обновление?",
            f"Будет загружена версия {result.latest_version} для {description}.\n\n"
            "Cloud Agent закроется, сохранит резервную копию заменяемых файлов и запустится снова. "
            "Установка начнётся только после этого подтверждения.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        self._update_download_busy = True
        self._refresh_global_operation()
        self.update_check_button.setEnabled(False)
        self.update_install_button.setEnabled(False)
        self.update_progress.setRange(0, 1000)
        self.update_progress.setValue(0)
        self.update_progress.setTextVisible(True)
        self.update_progress.setFormat("0%")
        self.update_progress.show()
        self.update_status_label.setText("Загрузка пакета приложения и отдельного обновлятора: 0%")
        worker = UpdateDownloadThread(result.manifest, package_kind, token, self)
        worker.progress.connect(self._on_update_download_progress)
        worker.finished.connect(self._on_update_download_thread_finished)
        self._update_download_thread = worker
        worker.start()

    @staticmethod
    def _format_transfer_size(value: int) -> str:
        amount = max(0, int(value))
        units = ("Б", "КиБ", "МиБ", "ГиБ")
        size = float(amount)
        unit_index = 0
        while size >= 1024 and unit_index < len(units) - 1:
            size /= 1024
            unit_index += 1
        return f"{size:.1f} {units[unit_index]}"

    def _on_update_download_progress(self, current: int, total: int, filename: str) -> None:
        current = max(0, int(current))
        total = max(0, int(total))
        if total > 0:
            value = min(1000, int(current * 1000 / total))
            percent = min(100, int(current * 100 / total))
            self.update_progress.setRange(0, 1000)
            self.update_progress.setValue(value)
            self.update_progress.setTextVisible(True)
            self.update_progress.setFormat(
                f"{percent}% · {self._format_transfer_size(current)} / {self._format_transfer_size(total)}"
            )
            self.update_status_label.setText(
                f"Загружаю {filename}: {self._format_transfer_size(current)} из {self._format_transfer_size(total)}"
            )
        else:
            self.update_progress.setRange(0, 0)
            self.update_progress.setTextVisible(False)
            self.update_status_label.setText(str(filename or "Загрузка обновления…"))

    def _on_agent_progress(self, phase: str, current: int, total: int, detail: str) -> None:
        current = max(0, int(current))
        total = max(0, int(total))
        for bar in (self.agent_progress,):
            if total > 0:
                value = min(1000, int(current * 1000 / total))
                percent = min(100, int(current * 100 / total))
                bar.setRange(0, 1000)
                bar.setValue(value)
                bar.setTextVisible(True)
                bar.setFormat(
                    f"{percent}% · {self._format_transfer_size(current)} / {self._format_transfer_size(total)}"
                )
            else:
                bar.setRange(0, 0)
                bar.setTextVisible(False)
        summary = f"{phase}: {detail}" if detail else str(phase)
        if self._agent_job_busy:
            self._agent_job_message = summary
        self._refresh_global_operation()

    def _on_update_downloaded(self, payload: dict) -> None:
        helper_path = Path(payload["helper_path"])
        archive_path = Path(payload["package_path"])
        package_asset = payload["package_asset"]
        result = self._latest_update_result
        if result is None:
            self._on_update_download_failed("Результат проверки обновлений уже недоступен.")
            return
        mode = "exe" if getattr(sys, "frozen", False) else "python"
        command = [
            str(helper_path), "--apply",
            "--archive", str(archive_path),
            "--target", str(APP_ROOT),
            "--sha256", package_asset.sha256,
            "--version", result.latest_version,
            "--parent-pid", str(os.getpid()),
            "--restart-mode", mode,
        ]
        if mode == "python":
            command.extend(["--python-executable", sys.executable])
        try:
            creationflags = 0
            if os.name == "nt":
                creationflags = getattr(subprocess, "DETACHED_PROCESS", 0x00000008) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            subprocess.Popen(
                command,
                cwd=str(APP_ROOT),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                creationflags=creationflags,
            )
        except Exception as exc:
            logging.exception("Could not launch independent updater")
            self._on_update_download_failed(f"Не удалось запустить независимый обновлятор: {exc}")
            return

        self.update_status_label.setText("Обновлятор запущен. Завершаю Cloud Agent для безопасной замены файлов…")
        self._allow_real_close = True
        self.shutdown_agent()
        self.tray.hide()
        self.close()
        QApplication.quit()

    def _on_update_download_failed(self, message: str) -> None:
        logging.warning("Cloud Agent update download/install preparation failed: %s", message)
        self.update_status_label.setText(f"Установка не началась: {message}")
        self.update_progress.hide()
        QMessageBox.critical(self, "Не удалось подготовить обновление", message)

    def _on_update_download_thread_finished(self) -> None:
        worker = self._update_download_thread
        self._update_download_busy = False
        self._refresh_global_operation()
        self.update_progress.hide()
        self.update_progress.setRange(0, 0)
        self.update_progress.setTextVisible(False)
        self.update_check_button.setEnabled(True)
        self._update_download_thread = None
        if worker is None:
            return
        if worker.error_message:
            self._on_update_download_failed(worker.error_message)
            return
        if not worker.payload:
            self._on_update_download_failed("Обновлятор не получил загруженные файлы.")
            return
        self._on_update_downloaded(worker.payload)

    def _build_agents_page(self) -> None:
        self.agents_page = AgentsPage(self.config, self)
        self.agents_page.set_theme(self.theme)
        self.pages.addWidget(_scrollable_page(self.agents_page, self.pages))

    def _download_site_updater(self) -> None:
        """Save the checksum-verified bootstrap updater bundled with this app."""
        bundle_root = resource_path("server_components", "dch_site_handler")
        try:
            manifest_path = bundle_root / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            entry = manifest.get("files", {}).get("cloud-agent/updater.php")
            if not isinstance(entry, dict):
                raise RuntimeError("В манифесте PHP-компонентов отсутствует updater.php.")
            relative_path = Path(str(entry.get("path") or ""))
            if relative_path.is_absolute() or not relative_path.parts or ".." in relative_path.parts:
                raise RuntimeError("В манифесте указан небезопасный путь updater.php.")
            root_resolved = bundle_root.resolve()
            source = (bundle_root / relative_path).resolve()
            if not source.is_relative_to(root_resolved) or not source.is_file():
                raise RuntimeError("В комплекте приложения не найден встроенный updater.php.")
            contents = source.read_bytes()
            expected_sha256 = str(entry.get("sha256") or "").lower()
            actual_sha256 = hashlib.sha256(contents).hexdigest()
            if len(expected_sha256) != 64 or actual_sha256 != expected_sha256:
                raise RuntimeError("Контрольная сумма встроенного updater.php не совпадает с манифестом. Скачивание отменено.")
        except Exception as exc:
            QMessageBox.critical(self, "Не удалось подготовить updater.php", str(exc))
            logging.exception("Could not verify bundled DCH updater.php")
            return

        downloads = Path.home() / "Downloads"
        if not downloads.is_dir():
            downloads = Path.home()
        filename, _selected_filter = QFileDialog.getSaveFileName(
            self,
            "Сохранить начальный PHP-обновлятор",
            str(downloads / "updater.php"),
            "PHP-файлы (*.php)",
        )
        if not filename:
            return
        destination = Path(filename)
        if destination.name.lower() != "updater.php":
            QMessageBox.warning(
                self,
                "Неверное имя файла",
                "Для установки на хостинг файл должен называться updater.php. Повтори сохранение и оставь предложенное имя.",
            )
            return
        destination = destination.with_name("updater.php")
        output = QSaveFile(str(destination))
        if not output.open(QIODevice.OpenModeFlag.WriteOnly):
            QMessageBox.warning(self, "Не удалось сохранить updater.php", output.errorString())
            return
        try:
            written = output.write(contents)
            if written != len(contents):
                error = output.errorString() or "Записан не весь файл."
                output.cancelWriting()
                raise OSError(error)
            if not output.commit():
                raise OSError(output.errorString() or "Не удалось завершить безопасное сохранение файла.")
        except Exception as exc:
            output.cancelWriting()
            QMessageBox.warning(self, "Не удалось сохранить updater.php", str(exc))
            return

        QMessageBox.information(
            self,
            "Файл updater.php сохранён",
            f"Файл сохранён и проверен по SHA-256:\n{destination}\n\n"
            "Загрузи его на хостинг в папку /cloud-agent/ с тем же именем updater.php.",
        )
        logging.info("Bundled DCH updater.php exported to %s (sha256=%s)", destination, actual_sha256)

    def open_log(self) -> None:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        LOG_PATH.touch(exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(LOG_PATH)))

    def open_settings(self, voice_tab: bool = False) -> None:
        # Settings are now directly visible in their own navigation pages.
        self._navigate(2 if voice_tab else 1)

    def _request_agent_restart(self) -> None:
        worker = self.agent_thread
        if worker is None or not worker.isRunning():
            self.agent_thread = None
            self.start_agent()
            return
        if self._restart_poll_timer is not None:
            return
        self._restart_poll_attempts = 0
        worker.stop_event.set()
        self._agent_starting = True
        self._refresh_global_operation()
        self.agent_progress.show()
        self.status_label.setText("Подключение сохранено. Ожидаю безопасного завершения текущего задания перед перезапуском…")
        self.sidebar_status.setText("Перезапуск…")
        self._restart_poll_timer = QTimer(self)
        self._restart_poll_timer.timeout.connect(self._poll_agent_restart)
        self._restart_poll_timer.start(250)

    def _poll_agent_restart(self) -> None:
        self._restart_poll_attempts += 1
        worker = self.agent_thread
        if worker is not None and worker.isRunning():
            if self._restart_poll_attempts > 1200:
                self._restart_poll_timer.stop()
                self._restart_poll_timer = None
                self._agent_starting = False
                self.agent_progress.hide()
                self.sidebar_status.setText("Требуется перезапуск")
                QMessageBox.warning(
                    self, "Агент ещё занят",
                    "Параметры подключения сохранены. Агент пока выполняет текущее задание; для безопасного переключения дождись его завершения и перезапусти программу.",
                )
            return
        if self._restart_poll_timer is not None:
            self._restart_poll_timer.stop()
            self._restart_poll_timer = None
        self.agent_thread = None
        self.start_agent()

    def shutdown_agent(self) -> None:
        """Stop the queue worker and kill the complete sandbox process tree."""
        if self._shutdown_in_progress:
            return
        self._shutdown_in_progress = True
        timer = getattr(self, "timer", None)
        if timer is not None:
            timer.stop()
        try:
            write_control(stop=True)
        except Exception:
            logging.exception("Could not write the Cloud Agent stop flag")

        worker = self.agent_thread
        if worker is not None and worker.isRunning():
            worker.stop_event.set()
            if not worker.wait(12_000):
                logging.warning("Cloud Agent worker did not stop in 12 seconds; terminating sandbox Job Object")
                try:
                    self.process_supervisor.terminate_all(recreate=True, exit_code=125)
                except Exception:
                    logging.exception("Could not force-stop sandbox process tree")
                if not worker.wait(10_000):
                    logging.critical("Cloud Agent worker is stuck after sandbox termination; hard-exiting")
                    os._exit(125)
        self.agent_thread = None
        if self.speech is not None:
            try:
                self.speech.close()
            except Exception:
                logging.exception("Could not stop Windows speech synthesis worker")
        try:
            self.process_supervisor.close()
        except Exception:
            logging.exception("Could not close the sandbox process supervisor")

    def exit_application(self) -> None:
        if self._allow_real_close:
            return
        if self._sync_busy or self._github_busy or self._update_check_busy or self._update_download_busy or self._instructions_sync_busy or self._instructions_publish_busy or self._workspace_sync_busy or (hasattr(self, 'streams_page') and self.streams_page._maintenance_busy):
            QMessageBox.information(
                self, "Операция ещё выполняется",
                "Cloud Agent выполняет сетевую операцию. Дождись завершения проверки подключения, обновления, инструкций или синхронизации рабочих репозиториев.",
            )
            return
        self._allow_real_close = True
        self.shutdown_agent()
        self.tray.hide()
        self.close()
        QApplication.quit()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._allow_real_close:
            event.accept()
            return
        event.ignore()
        self.exit_application()


def ensure_runtime_with_progress(app: QApplication) -> None:
    progress = QProgressDialog("Подготовка локальной песочницы…", "Отмена", 0, 100)
    progress.setWindowTitle("Первый запуск Cloud Agent")
    progress.setWindowModality(Qt.WindowModality.ApplicationModal)
    progress.setMinimumDuration(0)
    progress.setAutoClose(False)
    progress.setAutoReset(False)

    def update(message: str, current: int, total: int) -> None:
        progress.setLabelText(message)
        progress.setValue(max(0, min(100, int(current * 100 / total))) if total else 0)
        app.processEvents()
        if progress.wasCanceled():
            raise InterruptedError("Установка runtime отменена пользователем.")

    try:
        ensure_runtime(update, SANDBOX_ROOT)
        progress.setValue(100)
    finally:
        progress.close()


def _startup_update_progress(app: QApplication, worker: QThread, title: str, label: str,
                             on_progress=None) -> dict:
    """Run an update worker with a responsive, non-cancellable modal progress dialog."""
    state: dict = {}
    if hasattr(worker, "checked"):
        worker.checked.connect(lambda value: state.update(result=value))
    if hasattr(worker, "failed"):
        worker.failed.connect(lambda message: state.update(error=str(message)))
    if on_progress is not None and hasattr(worker, "progress"):
        worker.progress.connect(on_progress)

    dialog = QProgressDialog(label, "", 0, 0)
    dialog.setWindowTitle(title)
    dialog.setCancelButton(None)
    dialog.setWindowModality(Qt.WindowModality.ApplicationModal)
    dialog.setMinimumDuration(0)
    dialog.setAutoClose(False)
    dialog.setAutoReset(False)
    dialog.show()
    worker.start()
    while worker.isRunning():
        app.processEvents()
        worker.wait(40)
    app.processEvents()
    dialog.close()
    return state


def _launch_startup_update(payload: dict, app_pid: int) -> None:
    """Start the independent helper; it waits until this process releases app files."""
    helper_path = Path(payload["helper_path"])
    package_path = Path(payload["package_path"])
    package_asset = payload["package_asset"]
    result = payload["manifest"]
    mode = "exe" if getattr(sys, "frozen", False) else "python"
    command = [
        str(helper_path), "--apply",
        "--archive", str(package_path),
        "--target", str(APP_ROOT),
        "--sha256", str(package_asset.sha256),
        "--version", str(result.version),
        "--parent-pid", str(app_pid),
        "--restart-mode", mode,
    ]
    if mode == "python":
        command.extend(["--python-executable", sys.executable])
    creationflags = 0
    if os.name == "nt":
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
    subprocess.Popen(
        command,
        cwd=str(APP_ROOT),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=creationflags,
    )


def _startup_update_gate(app: QApplication, config: ConfigStore) -> bool:
    """Check updates when a separate update credential exists; never block first launch."""
    encrypted = str(config.snapshot().get("updates", {}).get("access_token_enc") or "")
    token = ""
    if encrypted:
        try:
            token = unprotect_secret(encrypted).strip()
        except Exception as exc:
            logging.warning("Saved update token could not be decrypted: %s", exc)
            return True

    if not token:
        logging.info("Startup update check skipped: no separate update access token is configured.")
        return True

    check_state = _startup_update_progress(
        app,
        UpdateCheckThread(token),
        "Проверка обновлений",
        "Проверяю опубликованную версию Cloud Agent…",
    )
    result = check_state.get("result")
    error = str(check_state.get("error") or "")
    if error or result is None:
        logging.warning("Startup update check skipped: %s", error or "no result returned")
        return True

    if not result.update_required:
        logging.info(
            "Startup update check completed: current=%s latest=%s available=%s required=%s",
            result.current_version,
            result.latest_version,
            result.update_available,
            result.update_required,
        )
        return True

    decision = QMessageBox()
    decision.setIcon(QMessageBox.Icon.Information)
    decision.setWindowTitle("Обязательное обновление")
    decision.setText(f"Для продолжения работы необходимо установить Cloud Agent {result.latest_version}.")
    notes = str(result.manifest.release_notes or "").strip() or "Описание изменений не приложено."
    decision.setInformativeText(
        f"Установленная версия: {result.current_version}\\n\\n"
        "Это обязательное обновление. Продолжить работу без его установки нельзя.\\n\\n"
        + notes[:4500]
    )
    install_button = decision.addButton("Обновить", QMessageBox.ButtonRole.AcceptRole)
    decision.addButton("Выйти", QMessageBox.ButtonRole.RejectRole)
    decision.setDefaultButton(install_button)
    decision.exec()
    if decision.clickedButton() != install_button:
        return False

    package_kind = "windows-x64" if getattr(sys, "frozen", False) else "python"
    while True:
        progress_dialog = QProgressDialog(
            "Загружаю пакет приложения и независимый обновлятор…",
            "",
            0,
            0,
        )
        progress_dialog.setWindowTitle("Обязательное обновление")
        progress_dialog.setCancelButton(None)
        progress_dialog.setWindowModality(Qt.WindowModality.ApplicationModal)
        progress_dialog.setMinimumDuration(0)
        progress_dialog.setAutoClose(False)
        progress_dialog.setAutoReset(False)

        download_state: dict = {}
        worker = UpdateDownloadThread(result.manifest, package_kind, token)

        def update_download_progress(current: int, total: int, filename: str) -> None:
            progress_dialog.setLabelText(f"Загружаю {filename}…")
            if total > 0:
                progress_dialog.setRange(0, total)
                progress_dialog.setValue(min(total, max(0, int(current))))
            else:
                progress_dialog.setRange(0, 0)

        worker.progress.connect(update_download_progress)
        progress_dialog.show()
        worker.start()
        while worker.isRunning():
            app.processEvents()
            worker.wait(40)
        app.processEvents()
        progress_dialog.close()
        download_state["payload"] = worker.payload
        download_state["error"] = worker.error_message

        payload = download_state.get("payload")
        download_error = str(download_state.get("error") or "")
        if payload:
            try:
                _launch_startup_update(payload, os.getpid())
                logging.info("Mandatory update helper launched for version %s", result.latest_version)
                return False
            except Exception as exc:
                download_error = "Не удалось запустить независимый обновлятор."
                logging.exception("Could not launch mandatory update helper")

        retry = QMessageBox()
        retry.setIcon(QMessageBox.Icon.Critical)
        retry.setWindowTitle("Не удалось подготовить обновление")
        retry.setText("Обновление не установлено.")
        retry.setInformativeText(
            (download_error or "Не получен проверенный пакет обновления.")
            + "\\n\\nСтарая версия приложения не изменялась. Можно повторить загрузку или выйти."
        )
        retry_button = retry.addButton("Повторить", QMessageBox.ButtonRole.AcceptRole)
        retry.addButton("Выйти", QMessageBox.ButtonRole.RejectRole)
        retry.setDefaultButton(retry_button)
        retry.exec()
        if retry.clickedButton() != retry_button:
            return False



def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("Cloud Agent")
    app.setOrganizationName("OpenAICloudAgent")
    app.setQuitOnLastWindowClosed(False)
    smooth_scroll_controller = SmoothScrollController(app)
    app.installEventFilter(smooth_scroll_controller)
    icon = QIcon(str(resource_path("sandbox", "sandbox.ico")))
    if not icon.isNull():
        app.setWindowIcon(icon)

    lock = QLockFile(str(APP_ROOT / "cloud-agent.lock"))
    # Acquire the instance lock before truncating the session log. A second launch
    # must never clear the active instance's log file.
    lock.setStaleLockTime(0)
    if not lock.tryLock(0):
        pid, hostname, appname = 0, "", ""
        try:
            pid, hostname, appname = lock.getLockInfo()
        except Exception:
            pass
        QMessageBox.information(
            None, "Cloud Agent уже запущен",
            f"Похоже, программа уже работает. PID: {pid or 'не определён'}\n"
            f"Компьютер: {hostname or 'не определён'}\n"
            "Проверь системный трей и Диспетчер задач Windows.",
        )
        return 0

    configure_logging(clear_existing=True)
    integrity_report = verify_installed_integrity(APP_ROOT)
    if integrity_report.get("status") == "ok":
        logging.info("Installed code integrity OK: version=%s, files=%s",
                     integrity_report.get("version"), integrity_report.get("checked_files"))
    elif integrity_report.get("status") == "mismatch":
        logging.error("Installed code integrity mismatch: version=%s, problems=%s",
                      integrity_report.get("version"), integrity_report.get("problems"))
    else:
        logging.info("Installed code integrity manifest is not available yet (legacy installation).")
    try:
        import faulthandler
        crash_stream = (APP_ROOT / "cloud_agent_crash.log").open("a", encoding="utf-8")
        faulthandler.enable(file=crash_stream, all_threads=True)
    except Exception:
        logging.exception("Could not initialize Python crash diagnostics")

    def _uncaught_exception(exc_type, exc_value, exc_tb):
        logging.critical("Uncaught main-thread exception", exc_info=(exc_type, exc_value, exc_tb))
        sys.__excepthook__(exc_type, exc_value, exc_tb)

    sys.excepthook = _uncaught_exception
    process_supervisor: ChildProcessSupervisor | None = None
    window: MainWindow | None = None
    speech: SpeechNotifier | None = None
    try:
        try:
            process_supervisor = create_process_supervisor()
        except Exception as exc:
            logging.exception("Could not initialize crash-safe sandbox process supervision")
            QMessageBox.critical(
                None, "Не удалось включить контроль процессов",
                "Cloud Agent не будет запущен, поскольку Windows не позволила включить\n"
                "контроль фоновых процессов. Это необходимо,\n"
                "чтобы после аварии не оставались активные процессы выполнения.",
            )
            return 1

        config = ConfigStore()
        if not _unlock_portable_vault(config):
            return 0
        QApplication.instance().setStyleSheet(stylesheet(str(config.snapshot().get("appearance", {}).get("theme") or "light")))
        speech = SpeechNotifier(config, process_supervisor=process_supervisor)

        # A verified update check is a startup gate: an unavailable source is
        # never interpreted as "no updates", and a mandatory release blocks launch.
        if not _startup_update_gate(app, config):
            return 0

        # Install bundled agent modules after the update gate. Only exact, previously
        # shipped stock hashes can be replaced; customized modules remain untouched.
        try:
            cloud_agent_config = config.snapshot().get("cloud_agent", {})
            records = cloud_agent_config.get("agents", []) if isinstance(cloud_agent_config, dict) else []
            if not isinstance(records, list):
                records = []
            agent_ids = [record.get("id") for record in records if isinstance(record, dict)]
            for result in install_builtin_agent_modules(agent_ids):
                if result.get("status") != "up_to_date":
                    logging.info("Bundled agent module synchronization: %s", result)
        except Exception:
            logging.exception("Could not synchronize bundled agent modules")

        try:
            ensure_runtime_with_progress(app)
        except InterruptedError:
            return 2
        except Exception as exc:
            logging.exception("Could not prepare sandbox runtime")
            QMessageBox.critical(
                None, "Не удалось подготовить песочницу",
                f"Автоматическая загрузка компонентов не завершилась.\n\n{exc}\n\n"
                "Открой docs/RESTORE_RUNTIME_RU.md и восстанови компоненты вручную.",
            )
            return 1

        window = MainWindow(config, process_supervisor, speech)
        app.aboutToQuit.connect(window.shutdown_agent)
        window.show()
        if integrity_report.get("status") == "mismatch":
            problems = integrity_report.get("problems") or []
            details = "\n".join(f"• {item}" for item in problems[:10])
            if len(problems) > 10:
                details += f"\n… и ещё {len(problems) - 10}"
            message = (
                "Проверка обнаружила изменённые или отсутствующие компоненты Cloud Agent. "
                "Приложение продолжит работу, но рекомендуется установить обновление или восстановить файлы.\n\n"
                + details
            )
            QTimer.singleShot(700, lambda parent=window, message_text=message:
                QMessageBox.warning(parent, "Проверка целостности Cloud Agent", message_text))
        return app.exec()
    finally:
        if window is not None:
            window.shutdown_agent()
        try:
            write_control(stop=True)
        except Exception:
            logging.exception("Could not persist final stop flag")
        if process_supervisor is not None:
            process_supervisor.close()
        if speech is not None:
            speech.close()
        lock_vault()
        lock.unlock()


if __name__ == "__main__":
    raise SystemExit(main())
