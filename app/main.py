from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path

from PySide6.QtCore import QIODevice, QLockFile, QSaveFile, QThread, QTimer, Qt, QUrl, Signal, QSize
from PySide6.QtGui import QAction, QCloseEvent, QDesktopServices, QIcon
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QLabel,
    QLineEdit, QMainWindow, QMenu, QMessageBox, QProgressDialog, QProgressBar, QPushButton,
    QSystemTrayIcon, QVBoxLayout, QWidget, QGroupBox, QSlider, QHBoxLayout,
    QFrame, QStackedWidget, QButtonGroup, QTabWidget, QGridLayout, QInputDialog,
    QScrollArea, QFileDialog,
)

from app.cloud_agent import APP_REPOSITORY, DEFAULT_BRANCH
from app.cloud_agent.agent import CloudAgent, configure_logging
from app.cloud_agent.github_client import GitHubClient
from app.cloud_agent.instruction_publisher import publish_instructions_to_streams, select_best_instruction_bundle
from app.cloud_agent.repository_sync import RepositorySynchronizer, is_protected_runtime_repository, sync_workspace_to_streams
from app.cloud_agent.runtime_manager import ensure_runtime
from app.core.config import (
    ConfigStore, normalize_poll_seconds, poll_seconds_to_slider_position,
    poll_slider_position_to_seconds, format_poll_seconds, POLL_SLIDER_STEPS,
)
from app.core.paths import APP_ROOT, CONTROL_PATH, LOG_PATH, SANDBOX_ROOT, VAULT_PATH
from app.core.statistics import AgentStatistics
from app.core.process_lifecycle import ChildProcessSupervisor, create_process_supervisor
from app.core.secret_store import (
    protect_secret, unprotect_secret, configure_default_vault,
    unlock_automatic_vault, lock_vault,
)
from app.core.secret_migration import migrate_legacy_secrets
from app.core.speech import SpeechNotifier
from app.sandbox.bootstrap import (
    extract_domain, read_saved_key, save_key,
    read_saved_updater_key, save_updater_key, clear_saved_updater_key,
)
from app.ui.theme import stylesheet
from app.ui.help import help_icon
from app.ui.streams import StreamsPage
from app.ui.agents import AgentsPage
from app.ui.progress import FadingLabel, ProgressIndicator, SmoothScrollController, TopActivityLine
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

    try:
        report = migrate_legacy_secrets(config, SANDBOX_ROOT / "sbx_config.json")
        if report.get("warnings"):
            QMessageBox.warning(
                None, "Проверка старых подключений",
                "Часть старых секретов не удалось автоматически перенести. Они не удалены.\n\n"
                + "\n".join(report["warnings"][:10]),
            )
        elif report.get("migrated"):
            logging.info("Migrated %s legacy secret(s) into the passwordless vault", report["migrated"])
    except Exception:
        logging.exception("Could not migrate legacy credentials into the portable vault")
        QMessageBox.warning(
            None, "Перенос старых секретов",
            "Не удалось завершить автоматический перенос старых секретов. Старые настройки сохранены; "
            "проверь подключения перед дальнейшей работой.",
        )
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


class PollIntervalSlider(QWidget):
    """Fluent-styled logarithmic poll interval slider (5 seconds to 1 hour)."""

    valueChanged = Signal(int)
    sliderPressed = Signal()
    sliderReleased = Signal()

    MIN_SECONDS = 5
    MAX_SECONDS = 3600
    MAX_POSITION = POLL_SLIDER_STEPS

    def __init__(self, seconds: int = 15, parent=None):
        super().__init__(parent)
        self.setObjectName("PollIntervalControl")
        self.setToolTip("Интервал опроса рабочего хранилища: от 5 секунд до 1 часа. Чем чаще опрос, тем больше сетевых запросов.")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(2, 5, 2, 5)
        layout.setSpacing(2)

        value_row = QHBoxLayout()
        value_row.setContentsMargins(0, 0, 0, 0)
        value_row.addStretch(1)
        self.value_label = QLabel(self._format_seconds(seconds))
        self.value_label.setObjectName("PollIntervalValue")
        value_row.addWidget(self.value_label)
        layout.addLayout(value_row)

        self.slider = QSlider(Qt.Orientation.Horizontal, self)
        self.slider.setObjectName("PollIntervalSlider")
        self.slider.setRange(0, self.MAX_POSITION)
        self.slider.setTickPosition(QSlider.TickPosition.TicksBelow)
        self.slider.setTickInterval(50)
        self.slider.setMinimumHeight(46)
        self.slider.setTracking(True)
        layout.addWidget(self.slider)

        endpoint_row = QHBoxLayout()
        endpoint_row.setContentsMargins(1, 0, 1, 0)
        minimum_label = QLabel("5 секунд")
        minimum_label.setObjectName("PollIntervalEndpoint")
        maximum_label = QLabel("1 час")
        maximum_label.setObjectName("PollIntervalEndpoint")
        endpoint_row.addWidget(minimum_label)
        endpoint_row.addStretch(1)
        endpoint_row.addWidget(maximum_label)
        layout.addLayout(endpoint_row)

        self.slider.valueChanged.connect(self._on_position_changed)
        self.slider.sliderPressed.connect(self.sliderPressed)
        self.slider.sliderReleased.connect(self.sliderReleased)
        self.setValue(seconds)

    @staticmethod
    def _format_seconds(seconds: int) -> str:
        return format_poll_seconds(seconds)

    def _seconds_for_position(self, position: int) -> int:
        return poll_slider_position_to_seconds(position, self.MAX_POSITION)

    def _position_for_seconds(self, seconds: int) -> int:
        return poll_seconds_to_slider_position(seconds, self.MAX_POSITION)

    def _on_position_changed(self, position: int) -> None:
        seconds = self._seconds_for_position(position)
        self.value_label.setText(self._format_seconds(seconds))
        self.valueChanged.emit(seconds)

    def value(self) -> int:
        return self._seconds_for_position(self.slider.value())

    def setValue(self, seconds: int) -> None:
        self.slider.setValue(self._position_for_seconds(seconds))
        self.value_label.setText(self._format_seconds(self.value()))

    def isSliderDown(self) -> bool:
        return self.slider.isSliderDown()


class SettingsDialog(QDialog):
    def __init__(self, config: ConfigStore, speech: SpeechNotifier | None = None, parent=None):
        super().__init__(parent)
        self.config = config
        self.speech = speech
        self.setWindowTitle("Настройки")
        self.setMinimumSize(720, 620)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)

        screen = self.screen() or QApplication.primaryScreen()
        if screen is not None:
            area = screen.availableGeometry()
            self.resize(min(940, int(area.width() * 0.88)), min(820, int(area.height() * 0.88)))
        else:
            self.resize(900, 760)

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 20, 22, 18)
        root.setSpacing(14)
        heading_row = QHBoxLayout()
        heading = QLabel("Настройки")
        heading.setObjectName("PageTitle")
        heading_row.addWidget(heading)
        heading_row.addStretch(1)
        heading_row.addWidget(help_icon("Настройки подключения, безопасность выполнения и голосовые уведомления Windows.", self))
        root.addLayout(heading_row)

        self.tabs = QTabWidget()
        self.tabs.tabBar().setContentsMargins(19, 0, 0, 0)
        root.addWidget(self.tabs, 1)

        connection_page = QWidget()
        connection_layout = QVBoxLayout(connection_page)
        connection_layout.setContentsMargins(18, 18, 18, 18)
        connection_layout.setSpacing(14)
        connection_layout.addWidget(help_icon("Укажи ключ PHP-обработчика и адрес рабочего хранилища. Приложение проверит доступ и сохранит параметры подключения. Задания и результаты будут передаваться через выбранное хранилище.", self), 0, Qt.AlignmentFlag.AlignRight)

        connection_group = QGroupBox("Подключение")
        form = QFormLayout(connection_group)
        form.setContentsMargins(16, 18, 16, 16)
        form.setHorizontalSpacing(18)
        form.setVerticalSpacing(12)

        self.host_key = QLineEdit()
        self.host_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.host_key.setPlaceholderText("Ключ обработчика на хостинге")
        saved_host = read_saved_key(SANDBOX_ROOT / "sbx_config.json")
        if saved_host:
            self.host_key.setText(saved_host[0])
        form.addRow("Ключ хостинга", self.host_key)

        self.host_updater_key = QLineEdit()
        self.host_updater_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.host_updater_key.setPlaceholderText("Отдельный ключ DCH Updater (необязательно)")
        saved_updater = read_saved_updater_key(SANDBOX_ROOT / "sbx_config.json")
        if saved_updater:
            self.host_updater_key.setText(saved_updater[0])
        form.addRow("Ключ обновлятора", self.host_updater_key)
        updater_note = QLabel(
            "Для первоначальной настройки создайте в корне сайта папку /cloud-agent/, загрузите в неё только updater.php "
            "и откройте https://домен/cloud-agent/updater.php. Скопируйте показанный ключ сюда."
        )
        updater_note.setWordWrap(True)
        updater_note.setObjectName("PageSubtitle")
        form.addRow("", updater_note)

        self.github_token = QLineEdit()
        self.github_token.setEchoMode(QLineEdit.EchoMode.Password)
        self.github_token.setPlaceholderText("Персональный токен доступа")
        token_enc = str(config.snapshot().get("cloud_agent", {}).get("token_enc") or "")
        if token_enc:
            try:
                self.github_token.setText(unprotect_secret(token_enc))
            except Exception:
                logging.warning("Saved GitHub token could not be decrypted", exc_info=True)
        form.addRow("Токен доступа", self.github_token)

        cloud_cfg = config.snapshot().get("cloud_agent", {})
        repository_value = str(cloud_cfg.get("repository") or "").strip()
        if not token_enc and repository_value == APP_REPOSITORY:
            repository_value = ""
        self.repository_input = QLineEdit(repository_value)
        self.repository_input.setPlaceholderText("например: организация/проект")
        form.addRow("Репозиторий", self.repository_input)
        self.branch_input = QLineEdit(str(cloud_cfg.get("branch") or DEFAULT_BRANCH))
        self.branch_input.setPlaceholderText("Пусто — ветка по умолчанию")
        form.addRow("Ветка", self.branch_input)
        self.poll_interval_input = PollIntervalSlider(normalize_poll_seconds(cloud_cfg.get("poll_seconds", 15)))
        form.addRow("Интервал получения заданий", self.poll_interval_input)
        connection_layout.addWidget(connection_group)

        warning_card = QFrame()
        warning_card.setObjectName("WarningCard")
        warning_layout = QVBoxLayout(warning_card)
        warning_layout.setContentsMargins(16, 12, 16, 12)
        warning_title = QLabel("Безопасность выполнения")
        warning_title.setStyleSheet("font-weight: 650;")
        warning_layout.addWidget(warning_title)
        warning = QLabel(
            "Программный сценарий из выбранного хранилища выполняется от имени текущей учётной записи Windows. "
            "Он может обращаться к доступным файлам и сети. Закрытый доступ к хранилищу сам по себе не ограничивает его права."
        )
        warning.setWordWrap(True)
        warning_layout.addWidget(warning)
        connection_layout.addWidget(warning_card)
        self.risk_ack = QCheckBox("Я понимаю риск и разрешаю выполнение заданий из выбранного хранилища.")
        self.risk_ack.setChecked(bool(config.snapshot().get("sandbox", {}).get("risk_acknowledged", False)))
        connection_layout.addWidget(self.risk_ack)
        self.setup_status = QLabel("Очередь заданий используется только для передачи задач и результатов. Обычный репозиторий при необходимости получает комплект файлов Cloud Agent.")
        self.setup_status.setObjectName("PageSubtitle")
        self.setup_status.setWordWrap(True)
        connection_layout.addWidget(self.setup_status)
        self.setup_progress = ProgressIndicator()
        self.setup_progress.setRange(0, 0)
        self.setup_progress.setTextVisible(False)
        self.setup_progress.setFixedHeight(7)
        self.setup_progress.hide()
        connection_layout.addWidget(self.setup_progress)
        connection_layout.addStretch(1)
        self.tabs.addTab(_scrollable_page(connection_page, self.tabs), "Подключение")

        voice_page = QWidget()
        voice_layout = QVBoxLayout(voice_page)
        voice_layout.setContentsMargins(18, 18, 18, 18)
        voice_layout.setSpacing(12)
        voice_layout.addWidget(help_icon("Настрой, какие события озвучивать, а также громкость и скорость произношения.", self), 0, Qt.AlignmentFlag.AlignRight)

        speech_cfg = config.snapshot().get("speech", {})
        speech_group = QGroupBox("Голосовые уведомления")
        speech_layout = QVBoxLayout(speech_group)
        speech_layout.setContentsMargins(16, 18, 16, 16)
        speech_layout.setSpacing(7)
        self.speech_enabled = QCheckBox("Использовать синтезатор речи Windows")
        self.speech_enabled.setChecked(bool(speech_cfg.get("enabled", True)))
        speech_layout.addWidget(self.speech_enabled)

        event_controls = {
            "receive": QCheckBox("Получение нового задания и входных файлов"),
            "send": QCheckBox("Успешная отправка результатов в облако"),
            "receive_error": QCheckBox("Ошибка получения задания или входных файлов"),
            "send_error": QCheckBox("Ошибка отправки отчёта или результатов"),
            "processing_error": QCheckBox("Ошибка выполнения задания в песочнице"),
            "connection_error": QCheckBox("Потеря соединения с облаком"),
            "connection_restored": QCheckBox("Восстановление соединения с облаком"),
        }
        for key, control in event_controls.items():
            control.setChecked(bool(speech_cfg.get(key, True)))
            speech_layout.addWidget(control)
        self.speech_receive = event_controls["receive"]
        self.speech_send = event_controls["send"]
        self.speech_receive_error = event_controls["receive_error"]
        self.speech_send_error = event_controls["send_error"]
        self.speech_processing_error = event_controls["processing_error"]
        self.speech_connection_error = event_controls["connection_error"]
        self.speech_connection_restored = event_controls["connection_restored"]

        volume_row = QHBoxLayout()
        volume_row.setContentsMargins(0, 7, 0, 7)
        volume_row.addWidget(QLabel("Громкость"))
        self.speech_volume = QSlider(Qt.Orientation.Horizontal)
        self.speech_volume.setMinimumHeight(42)
        self.speech_volume.setRange(0, 100)
        try:
            saved_volume = int(speech_cfg.get("volume", 85))
        except (TypeError, ValueError):
            saved_volume = 85
        self.speech_volume.setValue(max(0, min(100, saved_volume)))
        self.speech_volume_label = QLabel(f"{self.speech_volume.value()}%")
        self.speech_volume_label.setMinimumWidth(48)
        self.speech_volume.valueChanged.connect(lambda value: self.speech_volume_label.setText(f"{value}%"))
        volume_row.addWidget(self.speech_volume, 1)
        volume_row.addWidget(self.speech_volume_label)
        speech_layout.addLayout(volume_row)

        rate_row = QHBoxLayout()
        rate_row.setContentsMargins(0, 7, 0, 7)
        rate_row.addWidget(QLabel("Скорость речи"))
        self.speech_rate = QSlider(Qt.Orientation.Horizontal)
        self.speech_rate.setMinimumHeight(42)
        self.speech_rate.setRange(-10, 10)
        self.speech_rate.setSingleStep(1)
        self.speech_rate.setPageStep(2)
        self.speech_rate.setTickPosition(QSlider.TickPosition.TicksBelow)
        self.speech_rate.setTickInterval(2)
        try:
            saved_rate = int(speech_cfg.get("rate", 0))
        except (TypeError, ValueError):
            saved_rate = 0
        self.speech_rate.setValue(max(-10, min(10, saved_rate)))
        self.speech_rate_label = QLabel()
        self.speech_rate_label.setMinimumWidth(125)
        self.speech_rate.valueChanged.connect(self._update_speech_rate_label)
        self._update_speech_rate_label(self.speech_rate.value())
        rate_row.addWidget(self.speech_rate, 1)
        rate_row.addWidget(self.speech_rate_label)
        rate_row.addWidget(help_icon("0 — обычная скорость; отрицательные значения замедляют речь, положительные ускоряют. Используется установленный голос Windows.", self))
        speech_layout.addLayout(rate_row)

        self.speech_test_button = QPushButton("Проверить голос")
        self.speech_test_button.setProperty("primary", True)
        self.speech_test_button.clicked.connect(self._test_speech)
        speech_layout.addWidget(self.speech_test_button, 0, Qt.AlignmentFlag.AlignLeft)
        self.speech_enabled.toggled.connect(
            lambda enabled: [control.setEnabled(enabled) for control in (*event_controls.values(), self.speech_volume, self.speech_rate)]
        )
        self.speech_enabled.toggled.emit(self.speech_enabled.isChecked())
        voice_layout.addWidget(speech_group)
        voice_layout.addStretch(1)
        self.tabs.addTab(_scrollable_page(voice_page, self.tabs), "Голос")

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        save_button = buttons.button(QDialogButtonBox.StandardButton.Save)
        if save_button is not None:
            save_button.setText("Сохранить настройки")
            save_button.setProperty("primary", True)
        self.setup_save_button = save_button
        self.setup_cancel_button = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._save_and_accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _update_speech_rate_label(self, value: int) -> None:
        if value < 0:
            description = "медленнее"
        elif value > 0:
            description = "быстрее"
        else:
            description = "обычная"
        self.speech_rate_label.setText(f"{value:+d} · {description}" if value else "0 · обычная")

    def _test_speech(self) -> None:
        if self.speech is None:
            QMessageBox.information(self, "Проверка голоса", "Синтезатор речи будет доступен после запуска Cloud Agent.")
            return
        self.speech.test(volume=self.speech_volume.value(), rate=self.speech_rate.value())

    def _set_setup_busy(self, busy: bool, message: str) -> None:
        self.setup_progress.setVisible(busy)
        self.setup_status.setText(message)
        self.setup_save_button.setEnabled(not busy)
        if self.setup_cancel_button is not None:
            self.setup_cancel_button.setEnabled(not busy)

    def _save_and_accept(self) -> None:
        if getattr(self, "_setup_busy", False):
            return
        host_key = self.host_key.text().strip()
        updater_key = self.host_updater_key.text().strip()
        token = self.github_token.text().strip()
        repository = self.repository_input.text().strip()
        requested_branch = self.branch_input.text().strip()
        if not host_key or not token or not repository:
            QMessageBox.warning(self, "Не заполнены данные", "Нужно ввести ключ хостинга, токен доступа и имя рабочего хранилища.")
            self.tabs.setCurrentIndex(0)
            return
        if not self.risk_ack.isChecked():
            QMessageBox.warning(self, "Требуется подтверждение", "Подтверди, что понимаешь риск выполнения кода в песочнице.")
            self.tabs.setCurrentIndex(0)
            return
        try:
            domain = extract_domain(host_key)
        except ValueError as exc:
            QMessageBox.critical(self, "Ключ хостинга не принят", str(exc))
            self.tabs.setCurrentIndex(0)
            return
        if updater_key:
            try:
                updater_domain = extract_domain(updater_key)
                if updater_domain != domain:
                    raise ValueError("Ключ DCH Updater относится к другому домену.")
            except ValueError as exc:
                QMessageBox.critical(self, "Ключ обновлятора не принят", str(exc))
                self.tabs.setCurrentIndex(0)
                return

        self._pending_setup = {
            "host_key": host_key,
            "updater_key": updater_key,
            "domain": domain,
            "token": token,
            "repository": repository,
            "requested_branch": requested_branch,
            "branch": requested_branch or DEFAULT_BRANCH,
        }
        self._setup_busy = True
        self._set_setup_busy(True, "Проверяю параметры доступа…")
        self._setup_verify_thread = GitHubVerifyThread(token, repository, requested_branch, self)
        self._setup_verify_thread.finished.connect(self._on_setup_verify_finished)
        self._setup_verify_thread.start()

    def _on_setup_verify_finished(self) -> None:
        worker = self._setup_verify_thread
        if worker is None:
            return
        if worker.error_message:
            self._on_setup_failed(worker.error_message)
            return
        self._on_setup_verified(worker.payload or {})

    def _on_setup_verified(self, payload: dict) -> None:
        self._pending_setup["branch"] = str(payload.get("branch") or DEFAULT_BRANCH)
        self._pending_setup["identity"] = payload.get("identity") or {}

        # The protected runtime repository is a transport queue for jobs and
        # results, not an application package repository. Its prompts and
        # bootstrap assets are delivered with Cloud Agent releases, so a first
        # connection must validate credentials and save settings without trying
        # to publish the local bootstrap package there.
        if is_protected_runtime_repository(self._pending_setup["repository"]):
            self._on_setup_applied({"mode": "queue_only"})
            return

        self._set_setup_busy(True, "Доступ подтверждён. Проверяю структуру и комплект файлов…")
        self._setup_preview_thread = RepositorySyncPreviewThread(
            self._pending_setup["token"], self._pending_setup["repository"], self._pending_setup["branch"], self
        )
        self._setup_preview_thread.finished.connect(self._on_setup_preview_finished)
        self._setup_preview_thread.start()

    def _on_setup_preview_finished(self) -> None:
        worker = self._setup_preview_thread
        if worker is None:
            return
        if worker.error_message:
            self._on_setup_failed(worker.error_message)
            return
        self._on_setup_preview_ready(worker.plan, worker.identity or {})

    def _on_setup_preview_ready(self, plan, identity: dict) -> None:
        try:
            self._set_setup_busy(True, "Проверка завершена. Подготовка первоначальной синхронизации…")
            decisions = resolve_repository_sync_plan(plan, self, allow_delete_prompt=False)
            if decisions.get("cancelled"):
                self._setup_busy = False
                self._set_setup_busy(False, "Подключение отменено. Изменения в рабочем хранилище не опубликованы.")
                return
            self._set_setup_busy(True, "Подготавливаю рабочее хранилище. Не закрывай окно…")
            self._setup_apply_thread = RepositorySyncApplyThread(
                self._pending_setup["token"], self._pending_setup["repository"],
                self._pending_setup["branch"], plan, decisions, self,
            )
            self._setup_apply_thread.finished.connect(self._on_setup_apply_finished)
            self._setup_apply_thread.start()
        except Exception as exc:
            self._on_setup_failed(f"{type(exc).__name__}: {exc}")

    def _on_setup_apply_finished(self) -> None:
        worker = self._setup_apply_thread
        if worker is None:
            return
        if worker.error_message:
            self._on_setup_failed(worker.error_message)
            return
        self._on_setup_applied(worker.result or {})

    def _on_setup_applied(self, sync_result: dict) -> None:
        pending = self._pending_setup
        try:
            save_key(SANDBOX_ROOT / "sbx_config.json", pending["host_key"], pending["domain"])
            if pending.get("updater_key"):
                save_updater_key(SANDBOX_ROOT / "sbx_config.json", pending["updater_key"], pending["domain"])
            else:
                clear_saved_updater_key(SANDBOX_ROOT / "sbx_config.json")
            self.config.save({
                "cloud_agent": {
                    "enabled": True,
                    "repository": pending["repository"],
                    "branch": pending["branch"],
                    "token_enc": protect_secret(pending["token"]),
                    "poll_seconds": self.poll_interval_input.value(),
                },
                "sandbox": {
                    "path": str(SANDBOX_ROOT),
                    "path_mode": "project",
                    "execution_mode": "full_access",
                    "risk_acknowledged": True,
                    "timeout_seconds": 1800,
                },
                "speech": {
                    "enabled": self.speech_enabled.isChecked(),
                    "receive": self.speech_receive.isChecked(),
                    "send": self.speech_send.isChecked(),
                    "receive_error": self.speech_receive_error.isChecked(),
                    "send_error": self.speech_send_error.isChecked(),
                    "processing_error": self.speech_processing_error.isChecked(),
                    "connection_error": self.speech_connection_error.isChecked(),
                    "connection_restored": self.speech_connection_restored.isChecked(),
                    "volume": self.speech_volume.value(),
                    "rate": self.speech_rate.value(),
                },
            })
        except Exception as exc:
            self._on_setup_failed(f"Не удалось сохранить локальные настройки: {exc}")
            return

        self._setup_busy = False
        if sync_result.get("mode") == "queue_only":
            self._set_setup_busy(False, "Подключение к очереди заданий завершено.")
            note = (
                "\n\nРепозиторий подключён в режиме очереди: он используется только для передачи "
                "заданий и результатов. Пакет приложения и инструкции обновляются через выпуски Cloud Agent."
            )
        else:
            self._set_setup_busy(False, "Подключение и подготовка репозитория завершены.")
            note = "\n\nКомплект файлов синхронизирован."
            if sync_result.get("unresolved_conflicts"):
                note += "\nНе разрешены конфликты: " + ", ".join(sync_result["unresolved_conflicts"][:8])
            if sync_result.get("backed_up_remote"):
                note += "\nСтарые версии файлов сохранены локально: " + str(len(sync_result["backed_up_remote"]))
            if sync_result.get("pending_deletions"):
                note += "\nОжидают отдельного подтверждения удаления: " + str(len(sync_result["pending_deletions"]))
        identity = pending.get("identity") or {}
        QMessageBox.information(
            self, "Подключение проверено",
            f"Хранилище: {identity.get('full_name') or pending['repository']} / {pending['branch']}\n"
            f"Хостинг: {pending['domain']}{note}",
        )
        self.accept()

    def _on_setup_failed(self, message: str) -> None:
        self._setup_busy = False
        self._set_setup_busy(False, "Не удалось завершить подключение. Исправь параметры и повтори.")
        logging.warning("Initial Cloud Agent setup failed: %s", message)
        QMessageBox.critical(
            self, "Не удалось подготовить подключение",
            "Проверь ключи доступа, адрес хранилища и разрешение на чтение и запись. Подробности доступны в журнале диагностики.",
        )


class AgentThread(QThread):
    status = Signal(str)
    progress = Signal(str, int, int, str)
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

    def run(self) -> None:
        agent = None
        try:
            agent = CloudAgent(
                self.config, stop_event=self.stop_event, on_status=self.status.emit,
                process_supervisor=self.process_supervisor, speech=self.speech,
                on_progress=self.progress.emit, statistics=self.statistics,
            )
            agent.run_forever()
        except Exception as exc:
            logging.exception("Cloud Agent stopped with an error")
            self.error.emit(f"{type(exc).__name__}: {exc}")
            if self.speech is not None:
                self.speech.notify("processing_error", "Ошибка запуска Cloud Agent. Проверьте журнал работы.")
        finally:
            if agent is not None:
                agent.close()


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


class CredentialsCheckThread(QThread):
    """Check stored credentials while the startup spinner remains responsive."""
    def __init__(self, config: ConfigStore, parent=None):
        super().__init__(parent)
        self.config = config
        self.ready = False

    def run(self) -> None:
        self.ready = _credentials_ready(self.config)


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

    def __init__(self, instruction_dir: Path, cloud_config: dict, backup_root: Path, parent=None):
        super().__init__(parent)
        self.instruction_dir = Path(instruction_dir)
        self.cloud_config = dict(cloud_config or {})
        self.backup_root = Path(backup_root)

    def run(self) -> None:
        try:
            result = publish_instructions_to_streams(
                self.instruction_dir, self.cloud_config, self.backup_root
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
        ("Подключение", "sync"),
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
        self._instructions_publish_pending = False
        self._instructions_publish_thread: InstructionsPublishThread | None = None
        self._workspace_sync_busy = False
        self._workspace_sync_thread: WorkspaceSyncThread | None = None
        self._streams_maintenance_busy = False
        self._update_token_check_busy = False
        self._update_check_busy = False
        self._update_download_busy = False
        self._restart_poll_timer: QTimer | None = None
        self._restart_poll_attempts = 0
        self.poll_interval_save_timer = QTimer(self)
        self.poll_interval_save_timer.setSingleShot(True)
        self.poll_interval_save_timer.setInterval(650)
        self.poll_interval_save_timer.timeout.connect(self._save_poll_interval)
        self.statistics = AgentStatistics()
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
            button.setIcon(QIcon(str(resource_path("app", "ui", "icons", f"{icon_name}.svg"))))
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
        self._build_github_page()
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
        self.restart_action.triggered.connect(self.start_agent)
        self.restart_action.setVisible(False)
        settings_action = QAction("Настройки подключений", menu)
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
        self.timer.start(1500)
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
        icon_name: str | None = None,
    ) -> QFrame:
        frame = QFrame()
        frame.setObjectName("Card")
        frame.setMinimumHeight(132)
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(5)
        top = QHBoxLayout()
        icon = QLabel()
        if icon_name:
            icon.setObjectName("StatusCardIcon")
            icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
            icon.setFixedSize(40, 40)
            icon_path = resource_path("app", "ui", "icons", icon_name)
            icon.setPixmap(QIcon(str(icon_path)).pixmap(QSize(36, 36)))
        else:
            icon.setText(glyph)
            icon.setStyleSheet("font-size: 23pt; color: #3978E8; font-weight: 650;")
        top.addWidget(icon)
        top.addStretch(1)
        layout.addLayout(top)
        title_label = QLabel(title)
        title_label.setObjectName("BrandSubtitle")
        layout.addWidget(title_label)
        value_label = QLabel(value)
        value_label.setObjectName("CardValue")
        layout.addWidget(value_label)
        detail_label = QLabel(detail)
        detail_label.setObjectName("BrandSubtitle")
        detail_label.setWordWrap(True)
        layout.addWidget(detail_label)
        frame.value_label = value_label
        frame.detail_label = detail_label
        return frame

    def _build_overview_page(self) -> None:
        page = QWidget()
        page.setMinimumWidth(0)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(18)

        hero = QFrame()
        hero.setObjectName("HeroCard")
        hero.setMinimumWidth(0)
        hero_layout = QHBoxLayout(hero)
        hero_layout.setContentsMargins(22, 19, 22, 19)
        hero_layout.setSpacing(16)
        status_column = QVBoxLayout()
        status_column.setSpacing(5)
        eyebrow = QLabel("ЛОКАЛЬНЫЙ ИСПОЛНИТЕЛЬ")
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
        self.agent_progress.setFixedHeight(7)
        self.agent_progress.setMinimumWidth(0)
        self.agent_progress.hide()
        status_column.addWidget(self.agent_progress)
        hero_layout.addLayout(status_column, 1)

        controls = QVBoxLayout()
        controls.setSpacing(8)
        self.pause_button = QPushButton("Приостановить задания")
        self.pause_button.setProperty("primary", True)
        self.pause_button.clicked.connect(self.toggle_pause)
        controls.addWidget(self.pause_button)
        self.restart_button = QPushButton("Запустить агент")
        self.restart_button.clicked.connect(self.start_agent)
        self.restart_button.hide()
        controls.addWidget(self.restart_button)
        hero_layout.addLayout(controls)
        layout.addWidget(hero)

        cards = QHBoxLayout()
        cards.setSpacing(14)
        cloud_cfg = self.config.snapshot().get("cloud_agent", {})
        self.github_card = self._card(
            "Подключение", "Активно",
            f"{cloud_cfg.get('repository') or 'Не настроено'}",
            icon_name="status-active.svg",
        )
        self.sandbox_card = self._card(
            "Локальное выполнение", "Готово", "Задания и работа с файлами",
            icon_name="status-ready.svg",
        )
        poll_seconds = normalize_poll_seconds(cloud_cfg.get("poll_seconds", 15))
        self.queue_card = self._card(
            "Очередь заданий", "Ожидание",
            f"Получение заданий каждые {poll_seconds} секунд",
            icon_name="status-waiting.svg",
        )
        for card in (self.github_card, self.sandbox_card, self.queue_card):
            cards.addWidget(card, 1)
        layout.addLayout(cards)

        stats_heading = QHBoxLayout()
        stats_title = QLabel("Статистика работы")
        stats_title.setObjectName("CardTitle")
        stats_heading.addWidget(stats_title)
        stats_heading.addStretch(1)
        self.reset_statistics_button = QPushButton("Сбросить статистику")
        self.reset_statistics_button.clicked.connect(self._reset_statistics)
        stats_heading.addWidget(self.reset_statistics_button)
        layout.addLayout(stats_heading)
        stats_row = QHBoxLayout()
        stats_row.setSpacing(14)
        self.accepted_stat_card = self._card("Заданий принято", "0", "Всего принято локальным агентом", "✓")
        self.sent_stat_card = self._card("Отчётов отправлено", "0", "Успешная публикация результатов", "↑")
        self.errors_stat_card = self._card("Ошибок", "0", "Сбои заданий и подключения", "!")
        for stat_card in (self.accepted_stat_card, self.sent_stat_card, self.errors_stat_card):
            stat_card.setMinimumHeight(112)
            stats_row.addWidget(stat_card, 1)
        layout.addLayout(stats_row)

        actions = QHBoxLayout()
        actions.setSpacing(10)
        self.settings_button = QPushButton("Настройки подключений")
        self.settings_button.setIcon(QIcon(str(resource_path("app", "ui", "icons", "sync.svg"))))
        self.settings_button.setIconSize(QSize(28, 28))
        self.settings_button.clicked.connect(lambda: self._navigate(1))
        self.log_button = QPushButton("Открыть журнал")
        self.log_button.setIcon(QIcon(str(resource_path("app", "ui", "icons", "logs.svg"))))
        self.log_button.setIconSize(QSize(28, 28))
        self.log_button.clicked.connect(self.open_log)
        self.updater_download_button = QPushButton("Скачать updater.php")
        self.updater_download_button.setObjectName("DownloadUpdaterButton")
        self.updater_download_button.setIcon(QIcon(str(resource_path("app", "ui", "icons", "update.svg"))))
        self.updater_download_button.setIconSize(QSize(22, 22))
        self.updater_download_button.setToolTip(
            "Сохранить встроенный и проверенный updater.php для первоначальной установки на новый сайт."
        )
        self.updater_download_button.clicked.connect(self._download_site_updater)
        for button in (self.settings_button, self.log_button, self.updater_download_button):
            button.setMinimumHeight(42)
            actions.addWidget(button)
        actions.addStretch(1)
        layout.addLayout(actions)

        layout.addStretch(1)
        self.pages.addWidget(_scrollable_page(page, self.pages))

    def _build_github_page(self) -> None:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)
        card = QFrame()
        card.setObjectName("Card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(24, 22, 24, 22)
        card_layout.setSpacing(15)
        card_layout.addWidget(self._make_label("Параметры подключения", "CardTitle"))

        cloud_cfg = self.config.snapshot().get("cloud_agent", {})
        repository_value = str(cloud_cfg.get("repository") or "").strip()
        if not cloud_cfg.get("token_enc") and repository_value == APP_REPOSITORY:
            repository_value = ""
        self.repo_label = QLabel(
            f"{repository_value or 'Не настроено'} / {cloud_cfg.get('branch') or DEFAULT_BRANCH}"
        )
        self.repo_label.setObjectName("StatusValue")
        self.repo_label.setWordWrap(True)
        card_layout.addWidget(self.repo_label)

        form = QFormLayout()
        form.setHorizontalSpacing(18)
        form.setVerticalSpacing(14)
        self.github_repository_input = QLineEdit(repository_value)
        self.github_repository_input.setPlaceholderText("например: организация/проект")
        form.addRow("Репозиторий", self.github_repository_input)
        self.github_branch_input = QLineEdit(str(cloud_cfg.get("branch") or DEFAULT_BRANCH))
        self.github_branch_input.setPlaceholderText("Пусто — ветка по умолчанию")
        form.addRow("Ветка", self.github_branch_input)

        self.github_token_input = QLineEdit()
        self.github_token_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.github_token_input.setPlaceholderText("Персональный токен доступа")
        token_enc = str(cloud_cfg.get("token_enc") or "")
        if token_enc:
            try:
                self.github_token_input.setText(unprotect_secret(token_enc))
            except Exception:
                logging.warning("Saved GitHub token could not be decrypted for the GitHub page", exc_info=True)
        form.addRow("Токен доступа", self.github_token_input)

        self.github_host_key_input = QLineEdit()
        self.github_host_key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.github_host_key_input.setPlaceholderText("Ключ обработчика на твоём хостинге")
        saved_host_key = read_saved_key(SANDBOX_ROOT / "sbx_config.json")
        if saved_host_key:
            self.github_host_key_input.setText(saved_host_key[0])
        form.addRow("Ключ хостинга", self.github_host_key_input)

        self.github_updater_key_input = QLineEdit()
        self.github_updater_key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.github_updater_key_input.setPlaceholderText("Ключ DCH Updater с этого же сайта")
        saved_updater_key = read_saved_updater_key(SANDBOX_ROOT / "sbx_config.json")
        if saved_updater_key:
            self.github_updater_key_input.setText(saved_updater_key[0])
        form.addRow("Ключ обновлятора", self.github_updater_key_input)
        form.addRow("", QLabel(
            "Первый раз создайте папку /cloud-agent/ в корне сайта, загрузите в неё только updater.php и откройте "
            "https://домен/cloud-agent/updater.php через HTTPS. Скопируйте показанный одноразово ключ в это поле. После сохранения приложение будет "
            "проверять и при необходимости восстанавливать серверные PHP-файлы."
        ))
        self.poll_interval_input = PollIntervalSlider(normalize_poll_seconds(cloud_cfg.get("poll_seconds", 15)))
        self.poll_interval_input.valueChanged.connect(self._on_poll_interval_value_changed)
        self.poll_interval_input.sliderPressed.connect(self.poll_interval_save_timer.stop)
        self.poll_interval_input.sliderReleased.connect(self._save_poll_interval)
        form.addRow("Интервал получения заданий", self.poll_interval_input)
        card_layout.addLayout(form)
        card_layout.addWidget(help_icon("Этот основной токен используется потоками по умолчанию, если для них не задан индивидуальный токен. Токен обновления приложения хранится отдельно и никогда не используется для очередей.", self), 0, Qt.AlignmentFlag.AlignRight)

        token_options = QHBoxLayout()
        self.github_show_token = QCheckBox("Показать секреты")
        self.github_show_token.toggled.connect(self._toggle_github_secrets_visibility)
        token_options.addWidget(self.github_show_token)
        token_options.addStretch(1)
        card_layout.addLayout(token_options)

        card_layout.addWidget(help_icon("Токен доступа хранится локально в защищённом виде. Ключ обработчика также остаётся на этом компьютере. Секреты не отправляются в рабочее хранилище.", self), 0, Qt.AlignmentFlag.AlignRight)

        self.github_status_label = QLabel("Изменения параметров вступят в силу после проверки и сохранения.")
        self.github_status_label.setObjectName("PageSubtitle")
        self.github_status_label.setWordWrap(True)
        card_layout.addWidget(self.github_status_label)
        self.github_progress = ProgressIndicator()
        self.github_progress.setRange(0, 0)
        self.github_progress.setTextVisible(False)
        self.github_progress.setFixedHeight(7)
        self.github_progress.hide()
        card_layout.addWidget(self.github_progress)

        self.github_save_button = QPushButton("Проверить и сохранить подключение")
        self.github_save_button.setProperty("primary", True)
        self.github_save_button.clicked.connect(self._save_github_connection)
        card_layout.addWidget(self.github_save_button, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(card)
        layout.addStretch(1)
        self.pages.addWidget(_scrollable_page(page, self.pages))

    def _build_streams_page(self) -> None:
        self.streams_page = StreamsPage(self.config, self)
        self.streams_page.streamsChanged.connect(self._on_streams_changed)
        self.streams_page.syncRequested.connect(self._start_workspace_sync)
        self.streams_page.busyChanged.connect(self._on_streams_busy_changed)
        self.streams_page.retryInstructionsRequested.connect(self._retry_instruction_publication)
        self.streams_page.workerSettingsChanged.connect(self._on_stream_worker_settings_changed)
        self.streams_page.downloadUpdaterRequested.connect(self._download_site_updater)
        self.pages.addWidget(_scrollable_page(self.streams_page, self.pages))

    def _on_streams_busy_changed(self, busy: bool) -> None:
        self._streams_maintenance_busy = bool(busy)
        self._refresh_global_operation()

    def _on_streams_changed(self) -> None:
        if hasattr(self, "streams_page"):
            self.streams_page.set_instruction_publication_pending()
        self._request_agent_restart()
        self.status_label.setText("Настройки потоков сохранены. Перезапускаю обработчик очередей…")
        self._publish_cached_instructions()
        if hasattr(self, "streams_page"):
            QTimer.singleShot(1800, lambda: self.streams_page._sync_server_components(silent=True))

    def _retry_instruction_publication(self) -> None:
        if hasattr(self, "streams_page"):
            self.streams_page.set_instruction_publication_pending()
        self._publish_cached_instructions()

    def _on_stream_worker_settings_changed(self) -> None:
        self._request_agent_restart()
        self.status_label.setText("Настройки числа исполнителей сохранены.")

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
        events_layout = QVBoxLayout(events_group)
        events_layout.setSpacing(8)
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
            events_layout.addWidget(control)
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

    def _publish_cached_instructions(self) -> None:
        if self._instructions_publish_busy or self._sync_busy or self._github_busy:
            self._instructions_publish_pending = True
            return
        self._instructions_publish_pending = False
        try:
            instruction_dir = select_best_instruction_bundle(
                APP_ROOT / "instructions_cache",
                APP_ROOT / "bootstrap" / "package" / "CHATGPT_INSTRUCTIONS",
            )
        except Exception as exc:
            logging.warning("No verified ChatGPT instruction bundle is available for workspace publishing: %s", exc)
            if hasattr(self, "streams_page"):
                self.streams_page.set_instruction_publication_failed(str(exc))
            self._refresh_instruction_cache_status(str(exc))
            return
        cloud_config = self.config.snapshot().get("cloud_agent", {})
        worker = InstructionsPublishThread(
            instruction_dir, cloud_config,
            APP_ROOT / "bootstrap" / "sync_backups", self,
        )
        self._instructions_publish_busy = True
        worker.published.connect(self._on_instructions_published)
        worker.failed.connect(self._on_instructions_publish_failed)
        worker.finished.connect(self._on_instructions_publish_finished)
        self._instructions_publish_thread = worker
        worker.start()
        self._refresh_global_operation()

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

    def _on_instructions_publish_failed(self, message: str) -> None:
        logging.warning("Workspace instruction publishing failed: %s", message)
        if hasattr(self, "streams_page"):
            if self._instructions_publish_pending:
                self.streams_page.set_instruction_publication_pending()
            else:
                self.streams_page.set_instruction_publication_failed(message)
        self._refresh_instruction_cache_status(f"Не удалось опубликовать инструкции в рабочие репозитории: {message}")

    def _on_instructions_publish_finished(self) -> None:
        self._instructions_publish_busy = False
        self._instructions_publish_thread = None
        self._refresh_global_operation()
        if self._instructions_publish_pending:
            self._publish_cached_instructions()
        else:
            self._start_workspace_sync()

    def _start_workspace_sync(self) -> None:
        if self._workspace_sync_busy:
            if hasattr(self, 'streams_page'): self.streams_page.status.setText('Синхронизация рабочих репозиториев уже выполняется.')
            return
        if self._instructions_publish_busy or self._sync_busy or self._github_busy:
            QTimer.singleShot(1800, self._start_workspace_sync)
            return
        cloud_cfg = self.config.snapshot().get('cloud_agent', {})
        try:
            token_enc = str(cloud_cfg.get('token_enc') or '')
            primary_token = unprotect_secret(token_enc).strip() if token_enc else ''
        except Exception as exc:
            logging.warning('Could not read primary token for workspace sync: %s', exc)
            primary_token = ''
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
        repository = str(cloud_cfg.get("repository") or APP_REPOSITORY)
        branch = str(cloud_cfg.get("branch") or DEFAULT_BRANCH)
        if hasattr(self, "repo_label"):
            self.repo_label.setText(f"{repository} / {branch}")
        if hasattr(self, "github_card"):
            self.github_card.detail_label.setText(f"{repository} / {branch}")

    def _navigate(self, index: int) -> None:
        if index < 0 or index >= self.pages.count():
            return
        self._current_page = index
        self.pages.setCurrentIndex(index)
        title, _glyph = self.NAV_ITEMS[index]
        subtitles = [
            "Состояние подключений и локальной среды выполнения",
            "Параметры основного хранилища и безопасного подключения",
            "Отдельные сайты, хранилища, ключи доступа и параллельные задания",
            "Голосовые события, громкость и скорость произношения",
            "Журналы работы и диагностика",
            "Профили специалистов, инструкции и локальные сценарии",
            "Проверка версии и установка обязательных обновлений при запуске",
        ]
        self.page_title.setText(title)
        self.page_subtitle.setText(subtitles[index])

    def toggle_theme(self) -> None:
        self.theme = "dark" if self.theme == "light" else "light"
        QApplication.instance().setStyleSheet(stylesheet(self.theme))
        self.config.save({"appearance": {"theme": self.theme}})
        if hasattr(self, "activity_line"):
            self.activity_line.set_theme(self.theme)
        self._update_theme_button()

    def _update_theme_button(self) -> None:
        if self.theme == "light":
            self.theme_button.setText("Тёмная тема")
            icon_name = "moon"
        else:
            self.theme_button.setText("Светлая тема")
            icon_name = "sun"
        self.theme_button.setIcon(QIcon(str(resource_path("app", "ui", "icons", f"{icon_name}.svg"))))
        self.theme_button.setIconSize(QSize(30, 30))

    def start_agent(self) -> None:
        if self.agent_thread and self.agent_thread.isRunning():
            return
        write_control(paused=self._paused, stop=False)
        worker = AgentThread(self.config, self.process_supervisor, self.speech, self, statistics=self.statistics)
        worker.status.connect(self._set_status)
        worker.progress.connect(self._on_agent_progress)
        worker.error.connect(self._agent_error)
        worker.finished.connect(self._agent_finished)
        self.agent_thread = worker
        self._agent_starting = True
        self._refresh_global_operation()
        self.agent_progress.show()
        self.status_label.setText("Подключаюсь к рабочему хранилищу и запускаю локальную песочницу…")
        self.sidebar_status.setText("Подключение…")
        self.pause_button.setEnabled(True)
        self.restart_button.hide()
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
            self.pause_button.setEnabled(False)
            self.restart_button.show()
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
        self.pause_button.setEnabled(running)
        self.restart_button.setVisible(not running)
        self.restart_action.setVisible(not running)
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
        text = "Возобновить получение заданий" if self._paused else "Приостановить задания"
        self.pause_button.setText(text)
        self.pause_action.setText("Возобновить получение заданий" if self._paused else "Приостановить получение заданий")
        message = "Получение заданий приостановлено." if self._paused else "Получение заданий возобновлено."
        self.status_label.setText(message)
        self.sidebar_status.setText("На паузе" if self._paused else "Работает")

    def _set_sync_busy(self, busy: bool, message: str = "") -> None:
        self._sync_busy = busy
        if busy and hasattr(self, "poll_interval_save_timer"):
            self.poll_interval_save_timer.stop()
        for button_name in ("sync_button", "sync_page_button"):
            button = getattr(self, button_name, None)
            if button is not None:
                button.setEnabled(not busy)
        if hasattr(self, "sync_tray_action"):
            self.sync_tray_action.setEnabled(not busy)
        if hasattr(self, "github_save_button"):
            self.github_save_button.setEnabled(not busy and not self._github_busy)
        if hasattr(self, "poll_interval_input"):
            self.poll_interval_input.setEnabled(not busy and not self._github_busy)
        if hasattr(self, "sync_progress"):
            self.sync_progress.setVisible(busy)
            if busy:
                self.sync_progress.setRange(0, 0)
                self.sync_progress.setTextVisible(False)
        if hasattr(self, "sync_status_label") and message:
            self.sync_status_label.setText(message)
        self._refresh_global_operation()

    def _on_sync_progress(self, phase: str, current: int, total: int, detail: str) -> None:
        current = max(0, int(current))
        total = max(0, int(total))
        if total > 0:
            value = min(1000, int(current * 1000 / total))
            percent = min(100, int(current * 100 / total))
            self.sync_progress.setRange(0, 1000)
            self.sync_progress.setValue(value)
            self.sync_progress.setTextVisible(True)
            self.sync_progress.setFormat(f"{percent}% · {current}/{total}")
        else:
            self.sync_progress.setRange(0, 0)
            self.sync_progress.setTextVisible(False)
        label = f"{phase}: {detail}" if detail else str(phase)
        self.sync_status_label.setText(label)
        self._refresh_global_operation()

    def _finish_sync(self, message: str = "Проверка завершена.") -> None:
        self._set_sync_busy(False, message)
        self.sync_progress.setRange(0, 0)
        self.sync_progress.setTextVisible(False)
        if hasattr(self, "sync_button"):
            self.sync_button.setEnabled(True)
        if hasattr(self, "sync_page_button"):
            self.sync_page_button.setEnabled(True)
        if hasattr(self, "sync_tray_action"):
            self.sync_tray_action.setEnabled(True)
        self._sync_preview_thread = None
        self._sync_apply_thread = None
        if hasattr(self, "sync_button"):
            self.sync_button.setText("Синхронизировать комплект")
        if hasattr(self, "sync_page_button"):
            self.sync_page_button.setText("Проверить и синхронизировать")
        if self._instructions_publish_pending:
            self._publish_cached_instructions()

    def sync_repository_package(self) -> None:
        if self._sync_busy or self._github_busy:
            return
        cloud_cfg = self.config.snapshot().get("cloud_agent", {})
        token_enc = str(cloud_cfg.get("token_enc") or "")
        if not token_enc:
            QMessageBox.warning(self, "Нет токена доступа", "Сначала открой раздел «Подключение» и сохрани параметры.")
            self._navigate(1)
            return
        try:
            token = unprotect_secret(token_enc)
            repository = str(cloud_cfg.get("repository") or APP_REPOSITORY)
            branch = str(cloud_cfg.get("branch") or DEFAULT_BRANCH)
        except Exception as exc:
            QMessageBox.critical(self, "Не удалось прочитать подключение", str(exc))
            return

        self._set_sync_busy(True, "Подключение к рабочему хранилищу и анализ файлов комплекта…")
        self.sync_button.setText("Проверяем…")
        self.sync_page_button.setText("Проверяем…")
        self._sync_preview_thread = RepositorySyncPreviewThread(token, repository, branch, self)
        self._sync_preview_thread.progress.connect(self._on_sync_progress)
        self._sync_preview_thread.finished.connect(self._on_sync_preview_finished)
        self._sync_preview_thread.start()

    def _on_sync_preview_finished(self) -> None:
        worker = self._sync_preview_thread
        if worker is None:
            return
        if worker.error_message:
            self._on_sync_failed(worker.error_message)
            return
        self._on_sync_preview_ready(worker.plan, worker.identity or {})

    def _on_sync_preview_ready(self, plan, identity: dict) -> None:
        if not self._sync_busy:
            return
        self._set_sync_busy(True, "Анализ завершён. Подготовка безопасного плана изменений…")
        try:
            decisions = resolve_repository_sync_plan(plan, self, allow_delete_prompt=True)
            if decisions.get("cancelled"):
                self._finish_sync("Синхронизация отменена. Репозиторий не изменён.")
                return
            cloud_cfg = self.config.snapshot().get("cloud_agent", {})
            token = unprotect_secret(str(cloud_cfg.get("token_enc") or ""))
            repository = str(cloud_cfg.get("repository") or APP_REPOSITORY)
            branch = str(cloud_cfg.get("branch") or DEFAULT_BRANCH)
            self._set_sync_busy(True, "Публикация изменений в рабочее хранилище. Не закрывай приложение…")
            self._sync_apply_thread = RepositorySyncApplyThread(
                token, repository, branch, plan, decisions, self
            )
            self._sync_apply_thread.progress.connect(self._on_sync_progress)
            self._sync_apply_thread.finished.connect(self._on_sync_apply_finished)
            self._sync_apply_thread.start()
        except Exception as exc:
            self._on_sync_failed(f"{type(exc).__name__}: {exc}")

    def _on_sync_apply_finished(self) -> None:
        worker = self._sync_apply_thread
        if worker is None:
            return
        if worker.error_message:
            self._on_sync_failed(worker.error_message)
            return
        self._on_sync_applied(worker.result or {})

    def _on_sync_applied(self, result: dict) -> None:
        message = (
            f"Репозиторий: {self.config.snapshot().get('cloud_agent', {}).get('repository')}\n"
            f"Записано файлов: {len(result.get('written') or [])}\n"
            f"Локальных резервных копий: {len(result.get('backed_up_remote') or [])}\n"
            f"Удалено файлов: {len(result.get('deleted') or [])}\n"
            f"Принято одинаковых файлов: {len(result.get('adopted') or [])}\n"
            f"Неразрешённые конфликты: {len(result.get('unresolved_conflicts') or [])}\n"
            f"Ожидают удаления: {len(result.get('pending_deletions') or [])}"
        )
        self._finish_sync("Синхронизация завершена.")
        self.sync_button.setText("Синхронизировать комплект")
        self.sync_page_button.setText("Проверить и синхронизировать")
        QMessageBox.information(self, "Синхронизация завершена", message)

    def _on_sync_failed(self, message: str) -> None:
        logging.error("Repository package sync failed: %s", message)
        self._finish_sync("Синхронизация не выполнена. Проверь подключение и журнал.")
        self.sync_button.setText("Синхронизировать комплект")
        self.sync_page_button.setText("Проверить и синхронизировать")
        QMessageBox.critical(self, "Ошибка синхронизации", message)

    def _toggle_github_secrets_visibility(self, visible: bool) -> None:
        mode = QLineEdit.EchoMode.Normal if visible else QLineEdit.EchoMode.Password
        self.github_token_input.setEchoMode(mode)
        self.github_host_key_input.setEchoMode(mode)
        self.github_updater_key_input.setEchoMode(mode)

    def _set_github_busy(self, busy: bool, message: str = "") -> None:
        self._github_busy = busy
        if busy and hasattr(self, "poll_interval_save_timer"):
            self.poll_interval_save_timer.stop()
        self.github_save_button.setEnabled(not busy)
        self.github_progress.setVisible(busy)
        self.poll_interval_save_timer.stop()
        for field_name in ("github_repository_input", "github_branch_input", "github_token_input", "github_host_key_input", "github_updater_key_input", "github_show_token"):
            field = getattr(self, field_name, None)
            if field is not None:
                field.setEnabled(not busy)
        if hasattr(self, "poll_interval_input"):
            self.poll_interval_input.setEnabled(not busy and not self._sync_busy)
        if message:
            self.github_status_label.setText(message)
        self._refresh_global_operation()
        if not busy and getattr(self, "_instructions_publish_pending", False):
            self._publish_cached_instructions()

    def _refresh_global_operation(self) -> None:
        busy = (
            self._sync_busy or self._github_busy or self._agent_job_busy
            or self._agent_starting or self._update_check_busy or self._update_download_busy
            or self._instructions_sync_busy or self._instructions_publish_busy
            or self._workspace_sync_busy or self._streams_maintenance_busy
            or self._update_token_check_busy
        )
        indicator = getattr(self, "activity_line", None)
        if indicator is not None:
            indicator.set_active(busy)

    def _save_github_connection(self) -> None:
        if self._github_busy or self._sync_busy:
            return
        token = self.github_token_input.text().strip()
        host_key = self.github_host_key_input.text().strip()
        updater_key = self.github_updater_key_input.text().strip()
        repository = self.github_repository_input.text().strip()
        branch = self.github_branch_input.text().strip()
        if not token or not repository or "/" not in repository:
            QMessageBox.warning(self, "Проверь параметры", "Укажи токен доступа и адрес хранилища в формате организация/проект.")
            return
        try:
            host_domain = extract_domain(host_key)
        except ValueError as exc:
            QMessageBox.warning(self, "Проверь ключ хостинга", str(exc))
            return
        if updater_key:
            try:
                if extract_domain(updater_key) != host_domain:
                    raise ValueError("Ключ DCH Updater относится к другому домену.")
            except ValueError as exc:
                QMessageBox.warning(self, "Проверь ключ обновлятора", str(exc))
                return
        self._github_pending = {
            "token": token, "host_key": host_key, "host_domain": host_domain,
            "updater_key": updater_key,
            "repository": repository, "branch": branch,
        }
        self._set_github_busy(True, "Проверяю параметры доступа к рабочему хранилищу…")
        self._github_verify_thread = GitHubVerifyThread(token, repository, branch, self)
        self._github_verify_thread.finished.connect(self._on_github_verify_thread_finished)
        self._github_verify_thread.start()

    def _on_github_verify_thread_finished(self) -> None:
        worker = self._github_verify_thread
        if worker is None:
            return
        if worker.error_message:
            self._on_github_verify_failed(worker.error_message)
            return
        self._on_github_verified(worker.payload or {})

    def _on_github_verified(self, payload: dict) -> None:
        pending = getattr(self, "_github_pending", {})
        branch = str(payload.get("branch") or pending.get("branch") or DEFAULT_BRANCH)
        identity = payload.get("identity") or {}
        repository = str(pending.get("repository") or self.github_repository_input.text().strip())
        token = str(pending.get("token") or self.github_token_input.text().strip())
        try:
            save_key(SANDBOX_ROOT / "sbx_config.json", str(pending["host_key"]), str(pending["host_domain"]))
            if pending.get("updater_key"):
                save_updater_key(SANDBOX_ROOT / "sbx_config.json", str(pending["updater_key"]), str(pending["host_domain"]))
            else:
                clear_saved_updater_key(SANDBOX_ROOT / "sbx_config.json")
            self.config.save({"cloud_agent": {
                "enabled": True,
                "repository": repository,
                "branch": branch,
                "token_enc": protect_secret(token),
                "poll_seconds": self.poll_interval_input.value(),
            }})
        except Exception as exc:
            self._set_github_busy(False, "Не удалось сохранить параметры подключения.")
            QMessageBox.critical(self, "Ошибка сохранения", str(exc))
            return
        self.github_repository_input.setText(repository)
        self.github_branch_input.setText(branch)
        self._refresh_connection_summary()
        if hasattr(self, "streams_page"):
            self.streams_page.refresh()
        self.github_status_label.setText(
            f"Подключение подтверждено: {identity.get('full_name') or repository} / {branch}. "
            f"Токен доступа и ключ хостинга сохранены локально ({pending['host_domain']})."
        )
        self._set_github_busy(False)
        QMessageBox.information(self, "Подключение проверено", f"Хранилище: {identity.get('full_name') or repository}\nВетка: {branch}\nПрава записи подтверждены.")
        self._request_agent_restart()
        self._publish_cached_instructions()
        if hasattr(self, "streams_page"):
            QTimer.singleShot(1500, lambda: self.streams_page._sync_server_components(silent=True))

    def _on_poll_interval_value_changed(self, value: int) -> None:
        value = normalize_poll_seconds(value)
        if hasattr(self, "queue_card"):
            self.queue_card.detail_label.setText(f"Получение заданий каждые {PollIntervalSlider._format_seconds(value)}")
        if hasattr(self, "github_status_label"):
            self.github_status_label.setText(
                f"Выбран интервал: {PollIntervalSlider._format_seconds(value)}. Сохранение произойдёт автоматически."
            )
        if not (self._github_busy or self._sync_busy) and not self.poll_interval_input.isSliderDown():
            self.poll_interval_save_timer.start()

    def _save_poll_interval(self) -> None:
        if self._github_busy or self._sync_busy:
            return
        self.poll_interval_save_timer.stop()
        value = normalize_poll_seconds(self.poll_interval_input.value())
        current = normalize_poll_seconds(self.config.snapshot().get("cloud_agent", {}).get("poll_seconds", 15))
        if value == current:
            return
        try:
            self.config.save({"cloud_agent": {"poll_seconds": value}})
        except Exception as exc:
            logging.exception("Could not save polling interval")
            QMessageBox.critical(self, "Не удалось сохранить интервал", str(exc))
            return
        if hasattr(self, "queue_card"):
            self.queue_card.detail_label.setText(f"Получение заданий каждые {PollIntervalSlider._format_seconds(value)}")
        if hasattr(self, "github_status_label"):
            self.github_status_label.setText(
                f"Интервал сохранён автоматически: {PollIntervalSlider._format_seconds(value)}. Перезапускаю опрос…"
            )
        self._request_agent_restart()

    def _on_github_verify_failed(self, message: str) -> None:
        self._set_github_busy(False, "Не удалось проверить подключение. Исправь параметры и повтори.")
        logging.warning("GitHub connection verification failed: %s", message)
        QMessageBox.critical(
            self, "Ошибка подключения",
            "Не удалось проверить параметры доступа. Проверь ключ доступа, адрес хранилища "
            "и разрешение на чтение и запись. Подробности доступны в журнале диагностики.",
        )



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
        self._navigate(3 if voice_tab else 1)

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


def _credentials_ready(config: ConfigStore) -> bool:
    host = read_saved_key(SANDBOX_ROOT / "sbx_config.json")
    encrypted = str(config.snapshot().get("cloud_agent", {}).get("token_enc") or "")
    if not host or not encrypted:
        return False
    try:
        token = unprotect_secret(encrypted)
        cloud_cfg = config.snapshot().get("cloud_agent", {})
        client = GitHubClient(
            token, str(cloud_cfg.get("repository") or APP_REPOSITORY),
            str(cloud_cfg.get("branch") or DEFAULT_BRANCH),
        )
        try:
            identity = client.verify()
            head_sha, _tree = client.get_recursive_tree()
            return bool(identity.get("private") and identity.get("can_write") and head_sha)
        finally:
            client.close()
    except Exception:
        logging.warning("Saved credentials could not be verified", exc_info=True)
        return False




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


def _prompt_startup_update_token(app: QApplication, config: ConfigStore) -> str | None:
    """Collect and verify a per-computer read-only update credential."""
    while True:
        token, accepted = QInputDialog.getText(
            None,
            "Доступ к обновлениям",
            "Для проверки новых версий нужен отдельный read-only ключ доступа к приватному источнику обновлений.\n"
            "Ключ будет сохранён только на этом компьютере в зашифрованном хранилище.",
            QLineEdit.EchoMode.Password,
        )
        if not accepted:
            return None
        token = str(token or "").strip()
        if not token:
            QMessageBox.information(None, "Ключ не указан", "Введи ключ доступа или закрой окно, чтобы выйти.")
            continue

        state = _startup_update_progress(
            app,
            UpdateTokenCheckThread(token),
            "Проверка доступа",
            "Проверяю доступ к источнику обновлений…",
        )
        error = str(state.get("error") or "")
        if error:
            QMessageBox.warning(
                None,
                "Не удалось проверить ключ",
                error + "\n\nПроверь ключ и разрешение Contents: Read-only. Можно ввести другой ключ или выйти.",
            )
            continue
        try:
            config.save({"updates": {"access_token_enc": protect_secret(token)}})
        except Exception as exc:
            QMessageBox.critical(
                None,
                "Не удалось сохранить ключ",
                f"Ключ не сохранён в локальном зашифрованном хранилище.\n\n{exc}",
            )
            return None
        return token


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
    """Require a successful startup check and install any manifest-mandated release."""
    encrypted = str(config.snapshot().get("updates", {}).get("access_token_enc") or "")
    token = ""
    if encrypted:
        try:
            token = unprotect_secret(encrypted).strip()
        except Exception as exc:
            logging.warning("Saved update token could not be decrypted: %s", exc)
            QMessageBox.warning(
                None,
                "Ключ обновлений недоступен",
                "Не удалось прочитать сохранённый ключ доступа к обновлениям. Введи его заново.",
            )

    if not token:
        token = _prompt_startup_update_token(app, config) or ""
        if not token:
            return False

    while True:
        check_state = _startup_update_progress(
            app,
            UpdateCheckThread(token),
            "Проверка обновлений",
            "Проверяю опубликованную версию Cloud Agent…",
        )
        result = check_state.get("result")
        error = str(check_state.get("error") or "")
        if error or result is None:
            dialog = QMessageBox()
            dialog.setIcon(QMessageBox.Icon.Warning)
            dialog.setWindowTitle("Не удалось проверить обновления")
            dialog.setText("Проверка обновлений не завершилась успешно.")
            dialog.setInformativeText(
                (error or "Источник обновлений не вернул результат.")
                + "\n\nБез успешной проверки нельзя подтвердить, что версия приложения актуальна."
            )
            retry_button = dialog.addButton("Повторить", QMessageBox.ButtonRole.AcceptRole)
            change_button = dialog.addButton("Изменить ключ", QMessageBox.ButtonRole.ActionRole)
            exit_button = dialog.addButton("Выйти", QMessageBox.ButtonRole.RejectRole)
            dialog.setDefaultButton(retry_button)
            dialog.exec()
            clicked = dialog.clickedButton()
            if clicked == retry_button:
                continue
            if clicked == change_button:
                token = _prompt_startup_update_token(app, config) or ""
                if token:
                    continue
            return False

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
            f"Установленная версия: {result.current_version}\n\n"
            "Это обязательное обновление. Продолжить работу без его установки нельзя.\n\n"
            + notes[:4500]
        )
        install_button = decision.addButton("Обновить", QMessageBox.ButtonRole.AcceptRole)
        exit_button = decision.addButton("Выйти", QMessageBox.ButtonRole.RejectRole)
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
                    download_error = f"Не удалось запустить независимый обновлятор: {exc}"
                    logging.exception("Could not launch mandatory update helper")

            retry = QMessageBox()
            retry.setIcon(QMessageBox.Icon.Critical)
            retry.setWindowTitle("Не удалось подготовить обновление")
            retry.setText("Обновление не установлено.")
            retry.setInformativeText(
                (download_error or "Не получен проверенный пакет обновления.")
                + "\n\nСтарая версия приложения не изменялась. Можно повторить загрузку или выйти."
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

        # Verify stored credentials in a worker thread and keep an indeterminate
        # progress indicator animated while network requests are in flight.
        cloud_cfg = config.snapshot().get("cloud_agent", {})
        host_saved = read_saved_key(SANDBOX_ROOT / "sbx_config.json")
        token_saved = str(cloud_cfg.get("token_enc") or "")
        credentials_ready = False
        if host_saved and token_saved:
            check_thread = CredentialsCheckThread(config)
            progress = QProgressDialog("Проверяю сохранённое подключение к рабочему хранилищу…", "", 0, 0)
            progress.setWindowTitle("Проверка подключения")
            progress.setCancelButton(None)
            progress.setWindowModality(Qt.WindowModality.ApplicationModal)
            progress.setMinimumDuration(0)
            progress.show()
            check_thread.start()
            while check_thread.isRunning():
                app.processEvents()
                check_thread.wait(40)
            app.processEvents()
            progress.close()
            credentials_ready = bool(check_thread.ready)

        if not credentials_ready:
            settings = SettingsDialog(config, speech)
            if settings.exec() != QDialog.DialogCode.Accepted:
                return 0

        # A verified update check is a startup gate: an unavailable source is
        # never interpreted as "no updates", and a mandatory release blocks launch.
        if not _startup_update_gate(app, config):
            return 0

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
