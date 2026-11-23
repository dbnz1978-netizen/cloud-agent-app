from __future__ import annotations

import uuid
import re
import logging

from pathlib import Path

from PySide6.QtCore import Qt, Signal, QThread, QTimer, QSize
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QApplication, QAbstractItemView, QCheckBox,
    QDialog, QDialogButtonBox, QFormLayout, QGroupBox, QHBoxLayout,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPushButton,
    QSlider, QVBoxLayout, QWidget,
)

from app.cloud_agent.streams import build_stream_chat_context, site_hostname, validate_branch, validate_repository, validate_stream_id
from app.cloud_agent.github_client import GitHubClient
from app.cloud_agent.repository_sync import RepositorySynchronizer
from app.core.paths import APP_ROOT, SANDBOX_ROOT
from app.sandbox.bootstrap import read_saved_key, extract_domain, save_key, clear_saved_key
from app.server_components.manager import ServerComponentsSynchronizer
from app.cloud_agent.repository_locks import repository_write_lock
from app.cloud_agent.repository_maintenance import build_completed_cleanup_plan, read_completed_job_stream_ids
from app.core.config import (
    POLL_SLIDER_STEPS, format_poll_seconds, normalize_poll_seconds,
    poll_seconds_to_slider_position, poll_slider_position_to_seconds,
)
from app.core.secret_store import protect_secret, unprotect_secret
from app.ui.help import help_icon


class StreamRepositoryCreateThread(QThread):
    completed = Signal(object)
    def __init__(self, token: str, repository_name: str, parent=None):
        super().__init__(parent)
        self.token = str(token)
        self.repository_name = str(repository_name)
    def run(self) -> None:
        info = None
        try:
            info = GitHubClient.create_private_repository(self.token, self.repository_name, 'Cloud Agent workspace')
            client = GitHubClient(self.token, info['repository'], info.get('default_branch') or 'main')
            try:
                identity = client.verify()
                if identity.get('private') is not True or not identity.get('can_write'): raise RuntimeError('Репозиторий создан, но токен не подтвердил доступ на запись.')
                sync = RepositorySynchronizer(client, APP_ROOT / 'bootstrap' / 'package', APP_ROOT / 'bootstrap' / 'sync_backups')
                with repository_write_lock(info['repository'], client.branch):
                    plan = sync.preview()
                    info['workspace_sync'] = sync.apply(plan, allow_deletes=False)
            finally:
                client.close()
            self.completed.emit({'ok': True, 'repository_info': info})
        except Exception as exc:
            self.completed.emit({'ok': False, 'repository_info': info, 'error': f'{type(exc).__name__}: {exc}'})


class StreamRepositoryDeleteThread(QThread):
    completed = Signal(object)
    def __init__(self, token: str, record: dict, parent=None):
        super().__init__(parent)
        self.token = str(token)
        self.record = dict(record)
    def run(self) -> None:
        try:
            GitHubClient.delete_app_created_repository(self.token, str(self.record.get('repository') or ''), int(self.record.get('repository_id') or 0), str(self.record.get('repository_owner') or ''))
            self.completed.emit({'ok': True, 'stream_id': self.record.get('id')})
        except Exception as exc:
            self.completed.emit({'ok': False, 'error': f'{type(exc).__name__}: {exc}'})


class TokenHelpDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Инструкция получения GitHub-токена')
        self.setMinimumWidth(600)
        layout = QVBoxLayout(self)
        label = QLabel(
            "<h3>Как создать Fine-grained personal access token</h3>"
            "<ol>"
            "<li>Откройте <a href='https://github.com/settings/personal-access-tokens/new'>страницу создания токена</a>.</li>"
            "<li>Укажите имя, например <b>Cloud Agent</b>, и срок действия.</li>"
            "<li>Для существующих репозиториев выберите владельца и Only select repositories, затем отметьте нужные приватные репозитории.</li>"
            "<li>Repository permissions: <b>Metadata — Read-only</b> и <b>Contents — Read and write</b>.</li>"
            "<li>Для автоматического создания и удаления репозиториев дополнительно нужны <b>Repository creation — Read and write</b> и <b>Administration — Read and write</b>.</li>"
            "<li>Нажмите Generate token и скопируйте его сразу: GitHub показывает значение только один раз.</li>"
            "<li>Вставьте токен в поле индивидуального доступа или сохраните в настройках основного потока в разделе «Потоки». Не отправляйте токен в чат.</li>"
            "</ol><p><b>Важно:</b> Administration: write позволяет управлять и удалять репозитории в пределах области токена. Для автоматического создания новых репозиториев может потребоваться доступ ко всем репозиториям владельца. Используйте отдельный токен только для Cloud Agent.</p>"
            "<p><a href='https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens'>Подробная официальная документация GitHub</a></p>"
        )
        label.setWordWrap(True)
        label.setTextFormat(Qt.TextFormat.RichText)
        label.setOpenExternalLinks(True)
        layout.addWidget(label)
        close_button = QPushButton('Понятно')
        close_button.clicked.connect(self.accept)
        layout.addWidget(close_button, 0, Qt.AlignmentFlag.AlignRight)


class HostingSetupHelpDialog(QDialog):
    """Compact, wrapping instructions for the one-time hosting key setup."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Инструкция первоначальной настройки хостинга")
        self.setMinimumWidth(520)
        self.resize(640, 430)
        layout = QVBoxLayout(self)
        label = QLabel(
            "<h3>Как подключить сайт к Cloud Agent</h3>"
            "<ol>"
            "<li>В корне сайта создайте папку <b>cloud-agent</b>, если её ещё нет.</li>"
            "<li>Скачайте из Cloud Agent файл <b>updater.php</b> и загрузите в эту папку только его.</li>"
            "<li>Откройте в обычном браузере адрес "
            "<b>https://ваш-домен/cloud-agent/updater.php</b>. Обязательно используйте HTTPS.</li>"
            "<li>При первом открытии появится единый <b>ключ хостинга</b>. Скопируйте его.</li>"
            "<li>Вставьте ключ в необязательное поле <b>Ключ хостинга</b> в настройках нужного потока в разделе «Потоки».</li>"
            "<li>Во вкладке «Потоки» нажмите <b>Проверить / обновить обработчики</b>. "
            "Cloud Agent установит два оставшихся PHP-файла и проверит их.</li>"
            "</ol>"
            "<p><b>Важно:</b> отдельный ключ обновлятора больше не нужен. Один ключ используется "
            "и для работы обработчика, и для установки/обновления PHP-файлов. Не передавайте его другим людям.</p>"
        )
        label.setWordWrap(True)
        label.setTextFormat(Qt.TextFormat.RichText)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        layout.addWidget(label)
        close_button = QPushButton("Понятно")
        close_button.clicked.connect(self.accept)
        layout.addWidget(close_button, 0, Qt.AlignmentFlag.AlignRight)


class StreamStorageCheckThread(QThread):
    finished_check = Signal(object)

    def __init__(self, targets: list[dict], parent=None):
        super().__init__(parent)
        self.targets = list(targets)

    def run(self) -> None:
        results = {}
        for target in self.targets:
            client = None
            try:
                if target.get("target_error"):
                    raise RuntimeError(target["target_error"])
                branch = str(target.get("branch") or "main")
                client = GitHubClient(target["token"], target["repository"], branch)
                identity = client.verify()
                if not target.get("branch"):
                    client.branch = str(identity.get("default_branch") or "main")
                head, entries = client.get_recursive_tree()
                blobs = [item for item in entries.values() if item.get("type") == "blob"]
                branch_bytes = sum(max(0, int(item.get("size") or 0)) for item in blobs)
                results[target["id"]] = {
                    "repository": target["repository"],
                    "branch": client.branch,
                    "repo_size_kb": int(identity.get("size_kb") or 0),
                    "branch_bytes": branch_bytes,
                    "file_count": len(blobs),
                    "head_sha": head,
                }
            except Exception as exc:
                results[target["id"]] = {
                    "repository": target.get("repository", ""),
                    "error": f"{type(exc).__name__}: {exc}",
                }
            finally:
                if client is not None:
                    client.close()
        self.finished_check.emit(results)


class StreamCleanupPreviewThread(QThread):
    preview_ready = Signal(object)

    def __init__(self, target: dict, parent=None):
        super().__init__(parent)
        self.target = dict(target)

    def run(self) -> None:
        client = None
        try:
            if self.target.get("target_error"):
                raise RuntimeError(self.target["target_error"])
            branch = str(self.target.get("branch") or "main")
            client = GitHubClient(self.target["token"], self.target["repository"], branch)
            identity = client.verify()
            if not identity.get("can_write"):
                raise RuntimeError("Для очистки нужно разрешение на запись в выбранное хранилище.")
            if not self.target.get("branch"):
                client.branch = str(identity.get("default_branch") or "main")
            head, entries = client.get_recursive_tree()
            ownership = read_completed_job_stream_ids(client, entries)
            self.preview_ready.emit({
                "target": self.target,
                "branch": client.branch,
                "head_sha": head,
                "job_stream_ids": ownership,
                "keep_plan": build_completed_cleanup_plan(
                    entries, include_history=False,
                    stream_id=self.target["id"], job_stream_ids=ownership,
                ),
                "history_plan": build_completed_cleanup_plan(
                    entries, include_history=True,
                    stream_id=self.target["id"], job_stream_ids=ownership,
                ),
                "error": "",
            })
        except Exception as exc:
            self.preview_ready.emit({
                "target": self.target,
                "error": f"{type(exc).__name__}: {exc}",
            })
        finally:
            if client is not None:
                client.close()


class StreamCleanupApplyThread(QThread):
    cleanup_done = Signal(object)

    def __init__(self, preview: dict, include_history: bool, parent=None):
        super().__init__(parent)
        self.preview = dict(preview)
        self.include_history = bool(include_history)

    def run(self) -> None:
        target = self.preview["target"]
        client = None
        try:
            branch = str(self.preview["branch"])
            client = GitHubClient(target["token"], target["repository"], branch)
            # Use the very same process-wide lock as the queue workers. Re-read
            # the branch while locked and refuse to apply a stale preview.
            with repository_write_lock(target["repository"], branch):
                head, entries = client.get_recursive_tree()
                if head != self.preview.get("head_sha"):
                    raise RuntimeError("Ветка изменилась после предварительного просмотра. Обнови размеры и повтори очистку.")
                ownership = read_completed_job_stream_ids(client, entries)
                plan = build_completed_cleanup_plan(
                    entries, include_history=self.include_history,
                    stream_id=target["id"], job_stream_ids=ownership,
                )
                expected = (
                    self.preview["history_plan"] if self.include_history
                    else self.preview["keep_plan"]
                )
                if plan["paths"] != expected["paths"]:
                    raise RuntimeError("Состав файлов изменился после предварительного просмотра. Очистка отменена.")
                result = client.commit_tree_changes(
                    {}, plan["paths"],
                    "Cloud Agent: clean completed job data",
                    expected_head_sha=head,
                )
            self.cleanup_done.emit({
                "ok": True, "plan": plan, "commit": result.get("commit"),
                "repository": target["repository"], "branch": branch,
                "stream_id": target["id"],
            })
        except Exception as exc:
            self.cleanup_done.emit({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        finally:
            if client is not None:
                client.close()


class ServerComponentsSyncThread(QThread):
    completed = Signal(object)

    def __init__(self, targets: list[dict], parent=None):
        super().__init__(parent)
        self.targets = [dict(item) for item in targets]

    def run(self) -> None:
        try:
            synchronizer = ServerComponentsSynchronizer()
            results = synchronizer.sync_many(self.targets)
            self.completed.emit({"ok": True, "results": results})
        except Exception as exc:
            logging.exception("DCH server component synchronization failed")
            self.completed.emit({"ok": False, "error": f"{type(exc).__name__}: {exc}", "results": []})


class StreamPrimaryVerifyThread(QThread):
    completed = Signal(object)

    def __init__(self, token: str, repository: str, branch: str, parent=None):
        super().__init__(parent)
        self.token = str(token)
        self.repository = str(repository)
        self.branch = str(branch or "")

    def run(self) -> None:
        client = None
        try:
            client = GitHubClient(self.token, self.repository, self.branch or "main")
            identity = client.verify()
            if identity.get("private") is not True or not identity.get("can_write"):
                raise RuntimeError("Нужен приватный репозиторий и разрешение Contents: Read and write.")
            actual_branch = self.branch or str(identity.get("default_branch") or "main")
            self.completed.emit({"ok": True, "branch": actual_branch})
        except Exception as exc:
            self.completed.emit({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        finally:
            if client is not None:
                client.close()


class PollIntervalSlider(QWidget):
    valueChanged = Signal(int)
    sliderPressed = Signal()
    sliderReleased = Signal()

    MIN_SECONDS = 5
    MAX_SECONDS = 3600
    MAX_POSITION = POLL_SLIDER_STEPS

    def __init__(self, seconds: int = 15, parent=None):
        super().__init__(parent)
        self.setObjectName("PollIntervalControl")
        self.setToolTip("Интервал опроса рабочих хранилищ: от 5 секунд до 1 часа.")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(2, 5, 2, 5)
        layout.setSpacing(2)
        value_row = QHBoxLayout()
        value_row.setContentsMargins(0, 0, 0, 0)
        value_row.addStretch(1)
        self.value_label = QLabel(format_poll_seconds(seconds))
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

    def _on_position_changed(self, position: int) -> None:
        seconds = poll_slider_position_to_seconds(position, self.MAX_POSITION)
        self.value_label.setText(format_poll_seconds(seconds))
        self.valueChanged.emit(seconds)

    def value(self) -> int:
        return poll_slider_position_to_seconds(self.slider.value(), self.MAX_POSITION)

    def setValue(self, seconds: int) -> None:
        self.slider.setValue(poll_seconds_to_slider_position(seconds, self.MAX_POSITION))
        self.value_label.setText(format_poll_seconds(self.value()))

    def isSliderDown(self) -> bool:
        return self.slider.isSliderDown()


class StreamEditDialog(QDialog):
    def __init__(
        self, primary_repository: str, primary_branch: str,
        stream: dict | None = None, parent=None, *,
        primary: bool = False, primary_token_available: bool = False,
    ):
        super().__init__(parent)
        self.stream = dict(stream or {})
        self.primary = bool(primary)
        self.primary_token_available = bool(primary_token_available)
        self.setWindowTitle(
            "Настройки основного потока" if self.primary
            else ("Изменение рабочего потока" if stream else "Добавление рабочего потока")
        )
        self.setMinimumWidth(620)
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(12)
        intro = QLabel(
            "Укажи доступ к приватному GitHub-хранилищу. Адрес сайта и ключ хостинга необязательны: "
            "поток может работать только с очередью заданий."
        )
        intro.setWordWrap(True)
        root.addWidget(intro)

        group = QGroupBox("Основные параметры")
        form = QFormLayout(group)
        form.setContentsMargins(15, 16, 15, 16)
        self.name_input = QLineEdit("Основной поток" if self.primary else str(self.stream.get("name") or ""))
        self.name_input.setPlaceholderText("Например: Сайт строительной компании")
        if self.primary:
            self.name_input.setReadOnly(True)
        form.addRow("Название потока", self.name_input)
        self.site_input = QLineEdit(str(self.stream.get("site_url") or ""))
        self.site_input.setPlaceholderText("Необязательно — https://example.ru")
        form.addRow("Адрес сайта", self.site_input)
        self.repository_input = QLineEdit(str(self.stream.get("repository") or ""))
        self.repository_input.setPlaceholderText(f"например: {primary_repository}")
        form.addRow("Рабочее хранилище", self.repository_input)
        self.create_repository_input = QCheckBox("Создать новый приватный репозиторий GitHub автоматически")
        self.create_repository_input.setVisible(not self.primary and stream is None)
        self.create_repository_input.toggled.connect(self._toggle_repository_creation)
        form.addRow("", self.create_repository_input)
        self.branch_input = QLineEdit(str(self.stream.get("branch") or ""))
        self.branch_input.setPlaceholderText(f"Пусто — ветка по умолчанию ({primary_branch})")
        form.addRow("Ветка", self.branch_input)
        root.addWidget(group)

        access = QGroupBox("Доступы")
        access_form = QFormLayout(access)
        access_form.setContentsMargins(15, 16, 15, 16)
        if not self.primary:
            self.inherit_token = QCheckBox("Использовать основной GitHub Token")
            self.inherit_token.setChecked(self.primary_token_available and not bool(self.stream.get("token_enc")))
            self.inherit_token.setEnabled(self.primary_token_available)
            access_form.addRow("Доступ к очереди", self.inherit_token)
        self.token_input = QLineEdit(str(self.stream.get("token") or ""))
        self.token_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.token_input.setPlaceholderText(
            "GitHub Token" if self.primary or not self.primary_token_available
            else "Необязательно — индивидуальный токен"
        )
        if not self.primary and self.stream.get("token_enc"):
            try:
                self.token_input.setText(unprotect_secret(self.stream["token_enc"]))
            except Exception:
                self.token_input.clear()
        self.token_input.setEnabled(self.primary or not self.inherit_token.isChecked())
        if not self.primary:
            self.inherit_token.toggled.connect(lambda enabled: self.token_input.setEnabled(not enabled))
        access_form.addRow("GitHub Token" if self.primary else "Индивидуальный Token", self.token_input)

        self.site_key_input = QLineEdit(str(self.stream.get("site_key") or ""))
        self.site_key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.site_key_input.setPlaceholderText("Необязательно — единый ключ из updater.php")
        key_enc = str(self.stream.get("site_key_enc") or "")
        if key_enc and not self.site_key_input.text():
            try:
                self.site_key_input.setText(unprotect_secret(key_enc))
            except Exception:
                self.site_key_input.clear()
        access_form.addRow("Ключ хостинга", self.site_key_input)
        if not self.primary:
            self.enabled_input = QCheckBox("Поток включён")
            self.enabled_input.setChecked(bool(self.stream.get("enabled", True)))
            access_form.addRow("Состояние", self.enabled_input)
        root.addWidget(access)

        stream_id = "main" if self.primary else (
            self.stream.get("id") or ("stream_" + uuid.uuid4().hex[:10])
        )
        self.id_label = QLabel(f"ID потока: {stream_id}")
        self.id_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.id_label.setObjectName("PageSubtitle")
        root.addWidget(self.id_label)
        note = QLabel(
            "Сайт и ключ хостинга можно не указывать. Если заполнить только ключ, адрес сайта будет определён автоматически. "
            "Если заполнены оба поля, домен ключа должен совпадать с адресом сайта."
        )
        note.setWordWrap(True)
        note.setObjectName("PageSubtitle")
        root.addWidget(note)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("Сохранить поток")
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _toggle_repository_creation(self, enabled: bool) -> None:
        self.repository_input.setPlaceholderText(
            "Например: my-site-workspace" if enabled else f"Пусто — {self.stream.get('repository') or 'основной репозиторий'}"
        )
        self.branch_input.setEnabled(not enabled)
        if enabled:
            self.branch_input.clear()

    def _validate_and_accept(self) -> None:
        name = "Основной поток" if self.primary else self.name_input.text().strip()
        if not name or len(name) > 100:
            QMessageBox.warning(self, "Название потока", "Укажи название длиной до 100 символов.")
            return
        try:
            site_url = self.site_input.text().strip()
            site_domain = site_hostname(site_url)
            create_repository = bool(self.create_repository_input.isChecked()) if not self.primary else False
            repository_name = self.repository_input.text().strip() if create_repository else ""
            if create_repository and not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", repository_name):
                raise ValueError("Укажи имя нового репозитория: латинские буквы, цифры, точка, дефис или подчёркивание.")
            repository = validate_repository(
                self.repository_input.text(), allow_empty=not self.primary and not create_repository
            ) if not create_repository else ""
            branch = validate_branch(self.branch_input.text(), allow_empty=True) if not create_repository else ""
            stream_id = "main" if self.primary else validate_stream_id(
                self.stream.get("id") or self.id_label.text().split(": ", 1)[-1]
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Проверь параметры потока", str(exc))
            return

        token = self.token_input.text().strip()
        if self.primary:
            if len(token) < 20:
                QMessageBox.warning(self, "GitHub Token", "Укажи действующий GitHub Token длиной не менее 20 символов.")
                return
            if not repository:
                QMessageBox.warning(self, "Рабочее хранилище", "Укажи приватный репозиторий в формате владелец/проект.")
                return
        else:
            inherited = self.inherit_token.isChecked()
            if not inherited and token and len(token) < 20:
                QMessageBox.warning(self, "GitHub Token", "Индивидуальный GitHub Token слишком короткий.")
                return
            if not inherited and not token and not self.primary_token_available:
                QMessageBox.warning(self, "GitHub Token", "Укажи индивидуальный GitHub Token или сначала настрой основной поток.")
                return

        site_key = self.site_key_input.text().strip()
        try:
            if site_key:
                key_domain = extract_domain(site_key)
                if site_domain and key_domain != site_domain:
                    raise ValueError("Ключ хостинга относится к домену, отличающемуся от адреса сайта.")
                if not site_domain:
                    site_url = f"https://{key_domain}"
                    site_domain = key_domain
        except ValueError as exc:
            QMessageBox.warning(self, "Проверь ключ хостинга", str(exc))
            return

        if self.primary:
            self.stream_data = {
                "id": "main", "name": name, "site_url": site_url,
                "repository": repository, "branch": branch,
                "token": token, "site_key": site_key,
            }
        else:
            inherited = self.inherit_token.isChecked()
            self.stream_data = {
                "id": stream_id, "name": name, "site_url": site_url,
                "repository": repository, "branch": branch,
                "token_enc": protect_secret(token) if token and not inherited else "",
                "site_key_enc": protect_secret(site_key) if site_key else "",
                "enabled": self.enabled_input.isChecked(),
                "create_repository": create_repository,
                "repository_name": repository_name,
            }
        self.accept()


class StreamsPage(QWidget):
    streamsChanged = Signal()
    syncRequested = Signal()
    busyChanged = Signal(bool)
    downloadUpdaterRequested = Signal()
    retryInstructionsRequested = Signal()
    workerSettingsChanged = Signal()

    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.config = config
        self._storage_results: dict[str, dict] = {}
        self._instruction_readiness: dict[str, dict] = {}
        self._maintenance_busy = False
        self._storage_thread = None
        self._cleanup_preview_thread = None
        self._cleanup_apply_thread = None
        self._server_components_thread = None
        self._server_components_silent = False
        self._server_components_results: dict[str, dict] = {}
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(12)

        defaults = self.config.snapshot().get("cloud_agent", {})
        pool_group = QGroupBox("Общие параметры работы потоков")
        pool_layout = QVBoxLayout(pool_group)
        pool_layout.setContentsMargins(16, 14, 16, 14)
        pool_layout.setSpacing(8)

        poll_row = QHBoxLayout()
        poll_row.addWidget(QLabel("Интервал опроса очередей"))
        self.poll_interval_input = PollIntervalSlider(
            normalize_poll_seconds(defaults.get("poll_seconds", 15)), self
        )
        poll_row.addWidget(self.poll_interval_input, 1)
        pool_layout.addLayout(poll_row)
        self.poll_interval_save_timer = QTimer(self)
        self.poll_interval_save_timer.setSingleShot(True)
        self.poll_interval_save_timer.setInterval(650)
        self.poll_interval_save_timer.timeout.connect(self._save_poll_interval)
        self.poll_interval_input.valueChanged.connect(lambda _value: self.poll_interval_save_timer.start())
        self.poll_interval_input.sliderPressed.connect(self.poll_interval_save_timer.stop)
        self.poll_interval_input.sliderReleased.connect(lambda: self.poll_interval_save_timer.start(200))

        self.worker_slider = QSlider(Qt.Orientation.Horizontal)
        self.worker_slider.setRange(1, 8)
        try:
            workers = max(1, min(8, int(defaults.get("max_concurrent_jobs", 2))))
        except (TypeError, ValueError):
            workers = 2
        self.worker_slider.setValue(workers)
        worker_row = QHBoxLayout()
        worker_row.addWidget(QLabel("Максимум одновременно выполняемых заданий"))
        self.worker_value = QLabel(str(workers))
        self.worker_value.setMinimumWidth(24)
        worker_row.addWidget(self.worker_slider, 1)
        worker_row.addWidget(self.worker_value)
        pool_layout.addLayout(worker_row)
        self.worker_slider.valueChanged.connect(lambda value: self.worker_value.setText(str(value)))
        self.worker_save_button = QPushButton("Сохранить")
        self.worker_save_button.clicked.connect(self._save_workers)
        pool_layout.addWidget(self.worker_save_button, 0, Qt.AlignmentFlag.AlignRight)
        root.addWidget(pool_group)

        security_group = QGroupBox("Безопасность выполнения")
        security_layout = QVBoxLayout(security_group)
        security_layout.setContentsMargins(16, 12, 16, 12)
        security_note = QLabel(
            "Сценарии из рабочего хранилища выполняются с правами текущей учётной записи Windows "
            "и могут обращаться к доступным файлам и сети."
        )
        security_note.setWordWrap(True)
        security_layout.addWidget(security_note)
        self.risk_ack_input = QCheckBox(
            "Я понимаю риск и разрешаю выполнение заданий из подключённых хранилищ."
        )
        self.risk_ack_input.setChecked(
            bool(self.config.snapshot().get("sandbox", {}).get("risk_acknowledged", False))
        )
        self.risk_ack_input.toggled.connect(self._save_risk_acknowledgement)
        security_layout.addWidget(self.risk_ack_input)
        root.addWidget(security_group)

        intro_row = QHBoxLayout()
        intro_title = QLabel('Рабочие потоки')
        intro_title.setObjectName('CardTitle')
        intro_row.addWidget(intro_title)
        intro_row.addStretch(1)
        help_button = help_icon('У каждого потока свой GitHub-доступ и рабочее хранилище. Адрес сайта и ключ хостинга необязательны; без них поток продолжает работать с очередью. Отдельный токен обновления приложения не используется для заданий.', self)
        intro_row.addWidget(help_button)
        root.addLayout(intro_row)
        self.token_help_button = QPushButton('ⓘ Инструкция получения GitHub-токена')
        self.token_help_button.setObjectName('LinkButton')
        self.token_help_button.setToolTip('Пошаговая инструкция и официальные ссылки GitHub.')
        self.token_help_button.clicked.connect(lambda: TokenHelpDialog(self).exec())
        root.addWidget(self.token_help_button, 0, Qt.AlignmentFlag.AlignLeft)

        self.list_widget = QListWidget()
        self.list_widget.setObjectName("StreamList")
        self.list_widget.setMinimumHeight(190)
        self.list_widget.setSpacing(3)
        self.list_widget.setWordWrap(True)
        self.list_widget.setUniformItemSizes(False)
        self.list_widget.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.list_widget.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.list_widget.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.list_widget.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.list_widget.currentRowChanged.connect(self._update_actions)
        root.addWidget(self.list_widget, 1)

        instruction_row = QHBoxLayout()
        instruction_row.setSpacing(8)
        self.instructions_status_label = QLabel(
            "Инструкции для ChatGPT ещё не проверены. Копирование параметров станет доступно после публикации всех файлов."
        )
        self.instructions_status_label.setObjectName("PageSubtitle")
        self.instructions_status_label.setWordWrap(True)
        instruction_row.addWidget(self.instructions_status_label, 1)
        self.retry_instructions_button = QPushButton("Повторить публикацию")
        self.retry_instructions_button.setToolTip(
            "Повторно опубликовать проверенные инструкции в выбранных рабочих хранилищах."
        )
        self.retry_instructions_button.clicked.connect(self._retry_instruction_publication)
        self.retry_instructions_button.hide()
        instruction_row.addWidget(self.retry_instructions_button)
        root.addLayout(instruction_row)

        self.action_panel = QWidget(self)
        self.action_panel.setObjectName("StreamActionPanel")
        actions = QHBoxLayout(self.action_panel)
        actions.setContentsMargins(0, 7, 0, 0)
        actions.setSpacing(8)
        self.copy_button = QPushButton("Параметры")
        self.copy_button.setObjectName("StreamParametersButton")
        self.copy_button.setIcon(QIcon(str(Path(__file__).resolve().parent / "icons" / "settings-white.svg")))
        self.copy_button.setIconSize(QSize(18, 18))
        self.copy_button.setToolTip("Копировать параметры выбранного рабочего потока")
        self.copy_button.clicked.connect(self._copy_selected)
        self.add_button = QPushButton("Добавить поток")
        self.add_button.setProperty("primary", True)
        self.add_button.clicked.connect(self._add)
        self.edit_button = QPushButton("Изменить")
        self.edit_button.clicked.connect(self._edit)
        self.remove_button = QPushButton("Удалить")
        self.remove_button.clicked.connect(self._remove)
        actions.addWidget(self.copy_button)
        actions.addWidget(self.add_button)
        actions.addWidget(self.edit_button)
        actions.addWidget(self.remove_button)
        actions.addStretch(1)
        for button in (self.copy_button, self.add_button, self.edit_button, self.remove_button):
            button.setMinimumHeight(38)
        root.addWidget(self.action_panel)

        self.maintenance_panel = QWidget(self)
        self.maintenance_panel.setObjectName("StreamMaintenancePanel")
        maintenance_actions = QVBoxLayout(self.maintenance_panel)
        maintenance_actions.setContentsMargins(0, 0, 0, 0)
        maintenance_actions.setSpacing(6)
        maintenance_row = QHBoxLayout()
        maintenance_row.setSpacing(8)
        sync_row = QHBoxLayout()
        sync_row.setSpacing(8)
        self.storage_button = QPushButton("Обновить размеры хранилищ")
        self.storage_button.clicked.connect(self._check_storage_sizes)
        self.cleanup_button = QPushButton("Очистить завершённые данные")
        self.cleanup_button.clicked.connect(self._preview_cleanup)
        self.server_components_button = QPushButton("Проверить / обновить обработчики")
        self.server_components_button.setToolTip(
            "Проверить наличие, версии, SHA-256 и PHP-синтаксис серверных компонентов на всех подключённых сайтах. "
            "При необходимости установить встроенный комплект и проверить работу API."
        )
        self.server_components_button.clicked.connect(self._sync_server_components)
        self.download_updater_button = QPushButton("Скачать updater.php")
        self.download_updater_button.setToolTip(
            "Скачать встроенный проверенный файл updater.php для добавления нового сайта."
        )
        self.download_updater_button.clicked.connect(self.downloadUpdaterRequested.emit)
        self.sync_button = QPushButton("Синхронизировать рабочие репозитории")
        self.sync_button.setToolTip("Обновить управляемые файлы и папки комплекта приложения во всех дополнительных потоках.")
        self.sync_button.clicked.connect(self.syncRequested.emit)
        maintenance_row.addWidget(self.storage_button)
        maintenance_row.addWidget(self.cleanup_button)
        maintenance_row.addWidget(self.server_components_button)
        maintenance_row.addStretch(1)
        download_row = QHBoxLayout()
        download_row.setSpacing(8)
        download_row.addWidget(self.download_updater_button)
        download_row.addStretch(1)
        sync_row.addWidget(self.sync_button)
        sync_row.addStretch(1)
        maintenance_actions.addLayout(maintenance_row)
        maintenance_actions.addLayout(download_row)
        maintenance_actions.addLayout(sync_row)
        self.storage_button.setMinimumHeight(36)
        self.cleanup_button.setMinimumHeight(36)
        self.server_components_button.setMinimumHeight(36)
        self.download_updater_button.setMinimumHeight(36)
        self.sync_button.setMinimumHeight(36)
        root.addWidget(self.maintenance_panel)

        self.status = QLabel()
        self.status.setObjectName("PageSubtitle")
        self.status.setWordWrap(True)
        self.status.setContentsMargins(8, 4, 8, 0)
        root.addWidget(self.status)
        self.server_components_status = QLabel("Серверные обработчики: состояние ещё не проверено.")
        self.server_components_status.setObjectName("PageSubtitle")
        self.server_components_status.setWordWrap(True)
        self.server_components_status.setContentsMargins(8, 0, 8, 0)
        root.addWidget(self.server_components_status)
        self.refresh()
        QTimer.singleShot(5200, lambda: self._sync_server_components(silent=True))

    def _records(self) -> list[dict]:
        return list(self.config.snapshot().get("cloud_agent", {}).get("streams") or [])

    def refresh(self) -> None:
        selected = max(0, self.list_widget.currentRow())
        self.list_widget.clear()
        records = self._records()
        cloud = self.config.snapshot().get("cloud_agent", {})
        main_repo = str(cloud.get("repository") or "репозиторий не указан")
        main_branch = str(cloud.get("branch") or "main")
        main_token_ready = bool(str(cloud.get("token_enc") or ""))
        all_records = [{
            "id": "main", "name": "Основной поток",
            "site_url": str(cloud.get("main_site_url") or ""),
            "repository": main_repo if main_repo != "репозиторий не указан" else "",
            "branch": main_branch, "token_enc": "",
            "main_token_ready": main_token_ready,
            "enabled": True,
        }, *records]
        for record in all_records:
            stream_id = str(record.get("id") or "main")
            repo = str(record.get("repository") or main_repo)
            branch = str(record.get("branch") or (main_branch if repo == main_repo else "по умолчанию"))
            if stream_id == "main":
                token_label = "GitHub Token настроен" if main_token_ready else "GitHub Token не задан"
            else:
                token_label = "индивидуальный Token" if record.get("token_enc") else (
                    "общий GitHub Token" if main_token_ready else "Token не задан"
                )
            state = "включён" if record.get("enabled", True) else "отключён"
            size = self._storage_results.get(stream_id)
            if size and not size.get("error") and size.get("branch"):
                branch = str(size["branch"])
            readiness = self._instruction_readiness.get(stream_id)
            if not record.get("enabled", True):
                readiness = {"status": "disabled", "message": "Поток отключён"}
                self._instruction_readiness[stream_id] = readiness
            elif readiness is None:
                readiness = {
                    "status": "pending",
                    "message": "Публикация инструкций ещё не подтверждена.",
                }
                self._instruction_readiness[stream_id] = readiness
            instruction_label = {
                "verified": "инструкции: готовы",
                "pending": "инструкции: проверяются",
                "error": "инструкции: ошибка",
                "disabled": "инструкции: поток выключен",
            }.get(str(readiness.get("status") or ""), "инструкции: не проверены")
            line = (
                f"{record.get('name') or stream_id}  ·  ID: {stream_id}  ·  "
                f"{repo or 'репозиторий не указан'} / {branch}  ·  {token_label}  ·  "
                f"{record.get('site_url') or 'сайт не подключён'}  ·  {state}  ·  {instruction_label}"
            )
            if size:
                if size.get("error"):
                    line += f"  ·  размер: недоступен"
                else:
                    line += (
                        f"  ·  хранилище ≈ {self._format_size(size.get('repo_size_kb', 0) * 1024)}"
                        f"  ·  ветка: {size.get('file_count', 0)} файлов / {self._format_size(size.get('branch_bytes', 0))}"
                    )
            item = QListWidgetItem(line)
            tooltip_parts = []
            if readiness.get("message"):
                tooltip_parts.append(str(readiness["message"]))
            if size and size.get("error"):
                tooltip_parts.append(str(size["error"]))
            elif size:
                tooltip_parts.append(
                    f"Размер хранилища (оценка): {self._format_size(size.get('repo_size_kb', 0) * 1024)}\n"
                    f"Текущая ветка: {size.get('branch')} · {size.get('file_count', 0)} файлов · "
                    f"{self._format_size(size.get('branch_bytes', 0))}"
                )
            if tooltip_parts:
                item.setToolTip("\n\n".join(tooltip_parts))
            self.list_widget.addItem(item)
        self.list_widget.setCurrentRow(min(selected, self.list_widget.count() - 1))
        self.status.setText(
            f"Потоков: {len(records) + 1}. Сайт и ключ хостинга настраиваются отдельно и не обязательны для работы очереди."
        )
        self._update_actions(self.list_widget.currentRow())

    def _selected_stream_id(self) -> str:
        row = self.list_widget.currentRow()
        if row <= 0:
            return "main"
        records = self._records()
        index = row - 1
        return str(records[index].get("id") or "") if index < len(records) else ""

    def _selected_instruction_readiness(self) -> dict:
        stream_id = self._selected_stream_id()
        return self._instruction_readiness.get(stream_id, {
            "status": "pending",
            "message": "Публикация инструкций ещё не подтверждена.",
        })

    def _update_instruction_status_display(self) -> None:
        readiness = self._selected_instruction_readiness()
        state = str(readiness.get("status") or "pending")
        self.instructions_status_label.setText(
            f"Инструкции для выбранного потока: {readiness.get('message') or state}"
        )
        show_retry = state == "error" and not self._maintenance_busy
        self.retry_instructions_button.setVisible(show_retry)
        self.retry_instructions_button.setEnabled(show_retry)

    def set_instruction_publication_pending(self) -> None:
        records = [{"id": "main", "enabled": True}, *self._records()]
        for record in records:
            stream_id = str(record.get("id") or "main")
            if record.get("enabled", True):
                self._instruction_readiness[stream_id] = {
                    "status": "pending",
                    "message": "Публикация и проверка 9 файлов инструкций выполняется.",
                }
            else:
                self._instruction_readiness[stream_id] = {
                    "status": "disabled", "message": "Поток отключён.",
                }
        self.refresh()

    def set_instruction_publication_result(self, result: dict) -> None:
        rows = {
            str(item.get("stream_id") or ""): item
            for item in (result or {}).get("results", [])
        }
        records = [{"id": "main", "enabled": True}, *self._records()]
        for record in records:
            stream_id = str(record.get("id") or "main")
            if not record.get("enabled", True):
                self._instruction_readiness[stream_id] = {
                    "status": "disabled", "message": "Поток отключён.",
                }
                continue
            row = rows.get(stream_id)
            if row and row.get("verified") is True and int(row.get("verified_files") or 0) == 9:
                count = int(row.get("verified_files") or 0)
                version = str(row.get("instruction_version") or result.get("instruction_version") or "неизвестна")
                self._instruction_readiness[stream_id] = {
                    "status": "verified",
                    "message": f"Готово: v{version}, проверено файлов: {count}.",
                }
            else:
                reason = str((row or {}).get("error") or "Cloud Agent не вернул подтверждение публикации для этого потока.")
                self._instruction_readiness[stream_id] = {
                    "status": "error", "message": reason,
                }
        self.refresh()

    def set_instruction_publication_failed(self, message: str) -> None:
        records = [{"id": "main", "enabled": True}, *self._records()]
        for record in records:
            stream_id = str(record.get("id") or "main")
            if record.get("enabled", True):
                self._instruction_readiness[stream_id] = {
                    "status": "error", "message": str(message),
                }
            else:
                self._instruction_readiness[stream_id] = {
                    "status": "disabled", "message": "Поток отключён.",
                }
        self.refresh()

    def _retry_instruction_publication(self) -> None:
        self.set_instruction_publication_pending()
        self.retryInstructionsRequested.emit()

    def _update_actions(self, row: int) -> None:
        self.edit_button.setEnabled(row >= 0 and not self._maintenance_busy)
        self.remove_button.setEnabled(row > 0 and not self._maintenance_busy)
        self.cleanup_button.setEnabled(row >= 0 and not self._maintenance_busy)
        readiness = self._selected_instruction_readiness()
        self.copy_button.setEnabled(
            not self._maintenance_busy and readiness.get("status") == "verified"
        )
        self._update_instruction_status_display()


    @staticmethod
    def _format_size(value: int | float) -> str:
        amount = max(0, float(value or 0))
        for unit in ("Б", "КиБ", "МиБ", "ГиБ"):
            if amount < 1024 or unit == "ГиБ":
                return f"{amount:.1f} {unit}"
            amount /= 1024
        return f"{amount:.1f} ГиБ"

    def _targets(self) -> list[dict]:
        cloud = self.config.snapshot().get("cloud_agent", {})
        primary_repo = str(cloud.get("repository") or "dbnz1978-netizen/chatgpt-cloud-agent")
        primary_branch = str(cloud.get("branch") or "main")
        primary_enc = str(cloud.get("token_enc") or "")
        primary_token = ""
        primary_error = ""
        try:
            primary_token = unprotect_secret(primary_enc).strip() if primary_enc else ""
            if not primary_token:
                primary_error = "Не настроен основной токен доступа."
        except Exception as exc:
            primary_error = f"Основной токен доступа не удалось прочитать: {exc}"
        targets = [{
            "id": "main", "name": "Основной поток",
            "repository": primary_repo, "branch": primary_branch,
            "token": primary_token, "target_error": primary_error,
        }]
        for record in self._records():
            repository = str(record.get("repository") or primary_repo)
            branch = str(record.get("branch") or (primary_branch if repository == primary_repo else ""))
            encoded = str(record.get("token_enc") or "")
            token = primary_token
            target_error = ""
            if encoded:
                try:
                    token = unprotect_secret(encoded).strip()
                    if not token:
                        target_error = "Индивидуальный токен доступа пуст."
                except Exception as exc:
                    token = ""
                    target_error = f"Индивидуальный токен доступа не удалось прочитать: {exc}"
            elif not token:
                target_error = primary_error or "Не настроен токен доступа."
            targets.append({
                "id": str(record.get("id") or ""),
                "name": str(record.get("name") or record.get("id") or ""),
                "repository": repository, "branch": branch, "token": token,
                "target_error": target_error,
            })
        return targets

    def _set_maintenance_busy(self, busy: bool, message: str = "") -> None:
        busy = bool(busy)
        self._maintenance_busy = busy
        self.busyChanged.emit(busy)
        self.storage_button.setEnabled(not busy)
        self.cleanup_button.setEnabled(not busy and self.list_widget.currentRow() >= 0)
        self.server_components_button.setEnabled(not busy)
        self.sync_button.setEnabled(not busy)
        self.add_button.setEnabled(not busy)
        self.edit_button.setEnabled(not busy and self.list_widget.currentRow() >= 0)
        self.remove_button.setEnabled(not busy and self.list_widget.currentRow() > 0)
        self.copy_button.setEnabled(
            not busy and self._selected_instruction_readiness().get("status") == "verified"
        )
        self.poll_interval_input.setEnabled(not busy)
        self.worker_slider.setEnabled(not busy)
        self.worker_save_button.setEnabled(not busy)
        self.risk_ack_input.setEnabled(not busy)
        if message:
            self.status.setText(message)
        self._update_instruction_status_display()

    def _server_component_targets(self) -> list[dict]:
        """Return only streams with a usable hosting key; site fields are optional."""
        main_hosting = read_saved_key(SANDBOX_ROOT / "sbx_config.json")
        main_key = main_hosting[0] if main_hosting else ""
        main_domain = main_hosting[1] if main_hosting else ""
        targets: list[dict] = []
        if main_key and main_domain:
            targets.append({
                "id": "main",
                "name": "Основной поток",
                "domain": main_domain,
                "hosting_key": main_key,
            })
        for record in self._records():
            if not record.get("enabled", True):
                continue
            stream_id = str(record.get("id") or "")
            domain = ""
            try:
                domain = site_hostname(record.get("site_url"))
            except Exception:
                domain = ""
            hosting_key = ""
            try:
                key_enc = str(record.get("site_key_enc") or "").strip()
                if key_enc:
                    hosting_key = unprotect_secret(key_enc).strip()
                    if not hosting_key:
                        raise ValueError("Ключ хостинга пуст.")
                    key_domain = extract_domain(hosting_key)
                    if domain and key_domain != domain:
                        raise ValueError("Ключ хостинга относится к другому домену.")
                    domain = key_domain
                elif main_key and domain and main_domain == domain:
                    hosting_key = main_key
                    domain = main_domain
            except Exception as exc:
                logging.warning("Could not resolve hosting key for stream %s: %s", stream_id, exc)
                hosting_key = ""
            if hosting_key and domain:
                targets.append({
                    "id": stream_id,
                    "name": str(record.get("name") or stream_id),
                    "domain": domain,
                    "hosting_key": hosting_key,
                })
        return targets

    def _sync_server_components(self, silent: bool = False) -> None:
        if self._maintenance_busy:
            return
        try:
            targets = self._server_component_targets()
        except Exception as exc:
            self.server_components_status.setText(f"Не удалось подготовить проверку серверных обработчиков: {exc}")
            if not silent:
                QMessageBox.warning(self, "Серверные обработчики", str(exc))
            return
        self._server_components_silent = bool(silent)
        configured = sum(1 for item in targets if item.get("hosting_key"))
        if configured == 0:
            message = "Проверка PHP-обработчиков не требуется: ни в одном потоке не указан ключ хостинга."
            self.server_components_status.setText(message)
            return
        self._set_maintenance_busy(True, "Проверяю серверные обработчики на подключённых сайтах…")
        self.server_components_status.setText("Проверка и при необходимости обновление серверных компонентов выполняется…")
        self._server_components_thread = ServerComponentsSyncThread(targets, self)
        self._server_components_thread.completed.connect(self._on_server_components_synced)
        self._server_components_thread.start()

    def _on_server_components_synced(self, payload: dict) -> None:
        self._set_maintenance_busy(False)
        if not payload.get("ok"):
            message = str(payload.get("error") or "Не удалось проверить серверные компоненты.")
            self.server_components_status.setText(message)
            if not self._server_components_silent:
                QMessageBox.warning(self, "Серверные обработчики", message)
            return
        results = list(payload.get("results") or [])
        self._server_components_results = {
            str(item.get("id") or ""): dict(item) for item in results
        }
        lines = []
        updated = current = setup = errors = 0
        for item in results:
            state = str(item.get("status") or "error")
            if state == "updated":
                updated += 1
                label = f"обновлено до {item.get('handler_version')}"
            elif state == "ok":
                current += 1
                label = f"актуально · {item.get('handler_version')}"
            elif state == "setup_required":
                setup += 1
                label = "нужен единый ключ хостинга"
            else:
                errors += 1
                label = str(item.get("message") or item.get("error") or "ошибка")
            lines.append(f"{item.get('name') or item.get('id')}: {label}")
        summary = (
            f"Серверные компоненты: обновлено — {updated}, уже актуальны — {current}, "
            f"требуют настройки — {setup}, ошибок — {errors}."
        )
        details = summary + ("\n\n" + "\n".join(lines) if lines else "\nНет подключённых сайтов.")
        self.server_components_status.setText(summary)
        self.status.setText(summary)
        logging.info("DCH server components check: %s", details.replace("\n", " | "))
        if not self._server_components_silent:
            QMessageBox.information(self, "Проверка серверных обработчиков", details)

    def _check_storage_sizes(self) -> None:
        if self._maintenance_busy:
            return
        try:
            targets = self._targets()
        except Exception as exc:
            QMessageBox.warning(self, "Не удалось проверить хранилища", str(exc))
            return
        self._set_maintenance_busy(True, "Получаю размеры рабочих хранилищ и состав файлов веток…")
        self._storage_thread = StreamStorageCheckThread(targets, self)
        self._storage_thread.finished_check.connect(self._on_storage_sizes_checked)
        self._storage_thread.start()

    def _on_storage_sizes_checked(self, results: dict) -> None:
        self._storage_results = dict(results or {})
        self._set_maintenance_busy(False)
        self.refresh()
        errors = sum(1 for item in self._storage_results.values() if item.get("error"))
        self.status.setText(
            f"Размеры обновлены для {len(self._storage_results) - errors} потоков."
            + (f" Не удалось проверить: {errors}." if errors else "")
        )

    def _selected_target(self) -> dict:
        row = self.list_widget.currentRow()
        targets = self._targets()
        if row < 0 or row >= len(targets):
            raise RuntimeError("Сначала выбери рабочий поток.")
        return targets[row]

    def _preview_cleanup(self) -> None:
        if self._maintenance_busy:
            return
        try:
            target = self._selected_target()
        except Exception as exc:
            QMessageBox.warning(self, "Очистка завершённых данных", str(exc))
            return
        self._set_maintenance_busy(True, f"Анализирую завершённые задания в {target['repository']}…")
        self._cleanup_preview_thread = StreamCleanupPreviewThread(target, self)
        self._cleanup_preview_thread.preview_ready.connect(self._on_cleanup_preview_ready)
        self._cleanup_preview_thread.start()

    def _on_cleanup_preview_ready(self, preview: dict) -> None:
        if preview.get("error"):
            self._set_maintenance_busy(False, "Не удалось подготовить очистку.")
            QMessageBox.warning(self, "Очистка не выполнена", preview["error"])
            return
        self._set_maintenance_busy(False)
        keep = preview["keep_plan"]
        history = preview["history_plan"]
        if not keep["paths"]:
            self.status.setText("Нет файлов завершённых заданий для очистки.")
            QMessageBox.information(
                self, "Очистка завершённых данных",
                "В выбранном хранилище нет файлов результатов, относящихся к завершённым заданиям. "
                "Входящие и выполняемые задания не затронуты.",
            )
            return
        repository = preview["target"]["repository"]
        branch = preview["branch"]
        text = (
            f"Хранилище: {repository} / {branch}\n"
            f"Завершённых заданий: {keep['jobs_count']}\n"
            f"Файлов результатов и входных данных: {keep['files_count']}\n"
            f"Объём выбранных файлов: {self._format_size(keep['total_bytes'])}\n\n"
            f"При сохранении истории будет удалено {keep['files_count']} файлов на {self._format_size(keep['total_bytes'])}. "
            f"При удалении также истории — {history['files_count']} файлов на {self._format_size(history['total_bytes'])}.\n\n"
            "Входящие и выполняемые задания, настройки, инструкции и файлы других потоков не удаляются. "
            "Старые версии файлов останутся в истории Git, поэтому общий размер хранилища может не уменьшиться."
        )
        box = QMessageBox(self)
        box.setWindowTitle("Подтверждение очистки")
        box.setIcon(QMessageBox.Icon.Warning)
        box.setText(text)
        keep_button = box.addButton("Очистить, сохранить историю", QMessageBox.ButtonRole.AcceptRole)
        history_button = box.addButton("Очистить вместе с историей", QMessageBox.ButtonRole.DestructiveRole)
        box.addButton("Отмена", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(keep_button)
        box.exec()
        clicked = box.clickedButton()
        if clicked not in (keep_button, history_button):
            return
        include_history = clicked == history_button
        selected_plan = history if include_history else keep
        if not selected_plan["paths"]:
            QMessageBox.information(self, "Очистка", "Нет файлов для удаления.")
            return
        self._set_maintenance_busy(True, "Удаляю выбранные файлы одним защищённым изменением…")
        self._cleanup_apply_thread = StreamCleanupApplyThread(preview, include_history, self)
        self._cleanup_apply_thread.cleanup_done.connect(self._on_cleanup_applied)
        self._cleanup_apply_thread.start()

    def _on_cleanup_applied(self, result: dict) -> None:
        self._set_maintenance_busy(False)
        if not result.get("ok"):
            QMessageBox.warning(self, "Очистка не выполнена", str(result.get("error") or "Неизвестная ошибка"))
            return
        plan = result["plan"]
        self._storage_results.pop(str(result.get("stream_id") or ""), None)
        self.refresh()
        self.status.setText(
            f"Очистка завершена: удалено файлов — {plan['files_count']}, "
            f"объём — {self._format_size(plan['total_bytes'])}. История Git не удаляется."
        )
        QMessageBox.information(
            self, "Очистка завершена",
            f"Удалено файлов: {plan['files_count']}\n"
            f"Обработано завершённых заданий: {plan['jobs_count']}\n"
            f"Объём: {self._format_size(plan['total_bytes'])}\n\n"
            "Изменение опубликовано в выбранной ветке. Более старые версии остаются в истории хранилища.",
        )

    def _copy_selected(self) -> None:
        readiness = self._selected_instruction_readiness()
        if readiness.get("status") != "verified":
            QMessageBox.warning(
                self, "Поток ещё не готов",
                str(readiness.get("message") or "Публикация инструкций в GitHub ещё не подтверждена."),
            )
            return
        row = self.list_widget.currentRow()
        cloud = self.config.snapshot().get("cloud_agent", {})
        main_repository = str(cloud.get("repository") or "dbnz1978-netizen/chatgpt-cloud-agent")
        main_branch = str(cloud.get("branch") or "main")
        if row <= 0:
            stream = {
                "id": "main",
                "name": "Основной поток",
                "site_url": str(cloud.get("main_site_url") or ""),
                "repository": main_repository,
                "branch": main_branch,
            }
        else:
            records = self._records()
            if row - 1 >= len(records):
                return
            stream = dict(records[row - 1])
            stream["repository"] = str(stream.get("repository") or main_repository)
            if not stream.get("branch") and stream["repository"] == main_repository:
                stream["branch"] = main_branch
        payload = build_stream_chat_context(stream, main_repository, main_branch)
        QApplication.clipboard().setText(payload)
        self.status.setText(
            f"Параметры потока «{stream.get('name') or stream.get('id')}» скопированы. "
            "Передай этот блок в нужный ИИ-чат."
        )

    def _save_poll_interval(self) -> None:
        value = normalize_poll_seconds(self.poll_interval_input.value())
        current = normalize_poll_seconds(
            self.config.snapshot().get("cloud_agent", {}).get("poll_seconds", 15)
        )
        if value == current:
            return
        try:
            self.config.save({"cloud_agent": {"poll_seconds": value}})
        except Exception as exc:
            logging.exception("Could not save the work queue polling interval")
            QMessageBox.critical(self, "Не удалось сохранить интервал", str(exc))
            return
        self.status.setText(f"Интервал опроса сохранён: {format_poll_seconds(value)}.")
        self.workerSettingsChanged.emit()

    def _save_risk_acknowledgement(self, checked: bool) -> None:
        try:
            self.config.save({"sandbox": {"risk_acknowledged": bool(checked)}})
        except Exception as exc:
            QMessageBox.critical(self, "Не удалось сохранить настройку безопасности", str(exc))
            self.risk_ack_input.blockSignals(True)
            self.risk_ack_input.setChecked(not checked)
            self.risk_ack_input.blockSignals(False)
            return
        self.status.setText(
            "Разрешение на выполнение заданий сохранено." if checked
            else "Выполнение заданий приостановится до подтверждения безопасности."
        )
        self.workerSettingsChanged.emit()

    def _save_workers(self) -> None:
        try:
            self.config.save({"cloud_agent": {"max_concurrent_jobs": self.worker_slider.value()}})
        except Exception as exc:
            QMessageBox.critical(self, "Не удалось сохранить", str(exc))
            return
        self.workerSettingsChanged.emit()
        self.status.setText(
            f"Сохранено: одновременно будет выполняться до {self.worker_slider.value()} заданий."
        )

    def _save_records(self, records: list[dict]) -> None:
        self.config.save({"cloud_agent": {"streams": records}})
        self._storage_results.clear()
        self.set_instruction_publication_pending()
        self.streamsChanged.emit()

    def _primary_token(self) -> str:
        encoded = str(self.config.snapshot().get("cloud_agent", {}).get("token_enc") or "")
        return unprotect_secret(encoded).strip() if encoded else ""

    def _dialog(self, stream: dict | None = None, *, primary: bool = False):
        cloud = self.config.snapshot().get("cloud_agent", {})
        main_repository = str(cloud.get("repository") or "")
        main_branch = str(cloud.get("branch") or "main")
        primary_token = ""
        try:
            primary_token = self._primary_token()
        except Exception:
            primary_token = ""
        if primary:
            hosting = read_saved_key(SANDBOX_ROOT / "sbx_config.json")
            main_stream = {
                "id": "main",
                "name": "Основной поток",
                "site_url": str(cloud.get("main_site_url") or ""),
                "repository": main_repository,
                "branch": main_branch,
                "token": primary_token,
                "site_key": hosting[0] if hosting else "",
            }
            return StreamEditDialog(
                main_repository, main_branch, stream=main_stream, parent=self,
                primary=True, primary_token_available=bool(primary_token),
            )
        return StreamEditDialog(
            main_repository, main_branch, stream=stream, parent=self,
            primary_token_available=bool(primary_token),
        )

    def _add(self) -> None:
        dialog = self._dialog()
        if dialog.exec() != QDialog.DialogCode.Accepted: return
        data = dict(dialog.stream_data)
        create_repository = bool(data.pop('create_repository', False))
        repository_name = str(data.pop('repository_name', '') or '')
        if not create_repository:
            records = self._records()
            records.append(data)
            try: self._save_records(records)
            except Exception as exc: QMessageBox.critical(self, 'Не удалось сохранить поток', str(exc))
            return
        cloud = self.config.snapshot().get('cloud_agent', {})
        try:
            encoded = data.get('token_enc') or cloud.get('token_enc') or ''
            token = unprotect_secret(encoded).strip() if encoded else ''
        except Exception as exc:
            QMessageBox.warning(self, 'GitHub Token', f'Не удалось прочитать токен: {exc}')
            return
        if not token:
            QMessageBox.warning(self, 'GitHub Token', 'Сначала настрой основной токен или укажи индивидуальный токен потока.')
            return
        self._set_maintenance_busy(True, 'Создаю приватный репозиторий GitHub и загружаю комплект Cloud Agent…')
        self._create_thread = StreamRepositoryCreateThread(token, repository_name, self)
        self._create_thread.completed.connect(lambda result, record=data: self._on_repository_created(record, result))
        self._create_thread.start()

    def _on_repository_created(self, record: dict, result: dict) -> None:
        self._set_maintenance_busy(False)
        info = result.get('repository_info') or {}
        if not info.get('repository'):
            QMessageBox.warning(self, 'Не удалось создать репозиторий', str(result.get('error') or 'GitHub не вернул адрес репозитория.'))
            return
        record.update({'repository': info['repository'], 'branch': info.get('default_branch') or 'main', 'created_by_app': True, 'repository_id': int(info.get('repository_id') or 0), 'repository_owner': str(info.get('owner') or '')})
        records = self._records()
        records.append(record)
        try: self._save_records(records)
        except Exception as exc:
            QMessageBox.critical(self, 'Репозиторий создан, поток не сохранён', f"{info['repository']} создан, но настройки не удалось сохранить: {exc}")
            return
        if result.get('error'):
            QMessageBox.warning(self, 'Репозиторий создан', f"Приватный репозиторий {info['repository']} создан и привязан к потоку. Первичная загрузка шаблона завершилась с ошибкой: {result['error']}. Приложение повторит синхронизацию при следующем запуске.")
        else:
            written = len((info.get('workspace_sync') or {}).get('written') or [])
            QMessageBox.information(
                self, 'Рабочий репозиторий создан',
                f"Создан приватный репозиторий {info['repository']} и загружен общий шаблон Cloud Agent (файлов: {written}). "
                "Инструкции для ChatGPT публикуются и проверяются отдельно. Параметры потока станут доступны для копирования после подтверждения всех файлов.",
            )
    def _edit(self) -> None:
        row = self.list_widget.currentRow()
        if row < 0:
            return
        if row == 0:
            dialog = self._dialog(primary=True)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            self._primary_pending = dict(dialog.stream_data)
            data = self._primary_pending
            self._set_maintenance_busy(True, "Проверяю доступ к приватному GitHub-хранилищу…")
            self._primary_verify_thread = StreamPrimaryVerifyThread(
                data["token"], data["repository"], data["branch"], self
            )
            self._primary_verify_thread.completed.connect(self._on_primary_stream_verified)
            self._primary_verify_thread.start()
            return

        records = self._records()
        if row - 1 >= len(records):
            return
        dialog = self._dialog(records[row - 1])
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        updated = dict(records[row - 1])
        updated.update(dialog.stream_data)
        updated.pop("create_repository", None)
        updated.pop("repository_name", None)
        records[row - 1] = updated
        try:
            self._save_records(records)
        except Exception as exc:
            QMessageBox.critical(self, "Не удалось сохранить поток", str(exc))

    def _on_primary_stream_verified(self, result: dict) -> None:
        self._set_maintenance_busy(False)
        data = dict(getattr(self, "_primary_pending", {}) or {})
        self._primary_pending = {}
        if not result.get("ok"):
            error = str(result.get("error") or "Не удалось проверить GitHub-доступ.")
            QMessageBox.warning(
                self, "Основной поток не сохранён",
                "Проверь GitHub Token, приватный репозиторий и разрешение Contents: Read and write.\n\n" + error,
            )
            return
        branch = str(result.get("branch") or data.get("branch") or "main")
        try:
            site_key = str(data.get("site_key") or "").strip()
            if site_key:
                save_key(SANDBOX_ROOT / "sbx_config.json", site_key, extract_domain(site_key))
            else:
                clear_saved_key(SANDBOX_ROOT / "sbx_config.json")
            self.config.save({"cloud_agent": {
                "enabled": True,
                "repository": str(data["repository"]),
                "branch": branch,
                "token_enc": protect_secret(str(data["token"])),
                "main_site_url": str(data.get("site_url") or ""),
            }})
        except Exception as exc:
            QMessageBox.critical(self, "Не удалось сохранить основной поток", str(exc))
            return
        self.refresh()
        self.status.setText("Основной поток сохранён. Настройки очереди будут применены при перезапуске агента.")
        self.streamsChanged.emit()

    def _remove(self) -> None:
        row = self.list_widget.currentRow()
        if row <= 0: return
        records = self._records()
        record = records[row - 1]
        if record.get('created_by_app') and record.get('repository_id') and record.get('repository_owner'):
            box = QMessageBox(self)
            box.setWindowTitle('Удаление рабочего потока')
            box.setIcon(QMessageBox.Icon.Warning)
            box.setText(f"Что сделать с потоком «{record.get('name') or record.get('id')}»?\nРепозиторий: {record.get('repository')}\n\nУдаление репозитория необратимо: GitHub удалит все файлы и историю.")
            remove_only = box.addButton('Удалить только поток', QMessageBox.ButtonRole.AcceptRole)
            remove_all = box.addButton('Удалить поток и репозиторий', QMessageBox.ButtonRole.DestructiveRole)
            box.addButton('Отмена', QMessageBox.ButtonRole.RejectRole)
            box.exec()
            choice = box.clickedButton()
            if choice not in (remove_only, remove_all): return
            if choice == remove_all:
                confirm = QMessageBox.question(self, 'Подтвердить удаление репозитория', f"Точно удалить приватный репозиторий {record.get('repository')} вместе со всей историей Git?\nЭту операцию нельзя отменить.", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
                if confirm != QMessageBox.StandardButton.Yes: return
                target = next((item for item in self._targets() if item.get('id') == record.get('id')), None)
                if not target or not target.get('token'):
                    QMessageBox.warning(self, 'Удаление отменено', 'Не удалось получить токен этого потока.')
                    return
                self._set_maintenance_busy(True, f"Проверяю ID и владельца {record.get('repository')} перед удалением…")
                self._delete_thread = StreamRepositoryDeleteThread(target['token'], record, self)
                self._delete_thread.completed.connect(lambda result, stream_id=record.get('id'): self._on_repository_deleted(stream_id, result))
                self._delete_thread.start()
                return
        else:
            answer = QMessageBox.question(self, 'Удалить рабочий поток', f"Удалить поток «{record.get('name') or record.get('id')}»?\nРепозиторий и файлы в нём останутся нетронутыми.", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes: return
        del records[row - 1]
        try: self._save_records(records)
        except Exception as exc: QMessageBox.critical(self, 'Не удалось удалить поток', str(exc))

    def _on_repository_deleted(self, stream_id: str, result: dict) -> None:
        self._set_maintenance_busy(False)
        if not result.get('ok'):
            QMessageBox.warning(self, 'Репозиторий не удалён', str(result.get('error') or 'Неизвестная ошибка'))
            return
        records = [item for item in self._records() if str(item.get('id') or '') != str(stream_id)]
        try: self._save_records(records)
        except Exception as exc:
            QMessageBox.critical(self, 'Репозиторий удалён, настройки не обновлены', str(exc))
            return
        QMessageBox.information(self, 'Удаление завершено', 'Приватный репозиторий и связанный с ним поток удалены.')
