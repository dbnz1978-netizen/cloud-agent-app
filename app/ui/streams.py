from __future__ import annotations

import uuid
import re
import logging

from pathlib import Path

from PySide6.QtCore import Qt, Signal, QThread, QTimer, QSize, QRect
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QApplication, QAbstractItemView, QCheckBox,
    QDialog, QDialogButtonBox, QFormLayout, QGroupBox, QHBoxLayout,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPushButton,
    QVBoxLayout, QWidget,
)

from app.cloud_agent.streams import build_stream_chat_context, site_hostname, validate_branch, validate_repository, validate_stream_id
from app.cloud_agent.github_client import GitHubClient
from app.core.paths import APP_ROOT
from app.sandbox.bootstrap import extract_domain
from app.server_components.manager import ServerComponentsSynchronizer
from app.cloud_agent.repository_maintenance import build_stream_cleanup_plan, read_stream_job_owners, read_stream_managed_paths
from app.cloud_agent.repository_locks import repository_write_lock
from app.core.secret_store import protect_secret, unprotect_secret
from app.ui.help import help_icon


def is_instruction_publication_verified(row: dict) -> bool:
    """Accept only a fully verified document set plus its manifest, without a fixed count."""
    if not isinstance(row, dict) or row.get("verified") is not True or row.get("manifest_verified") is not True:
        return False
    try:
        verified_files = int(row.get("verified_files") or 0)
        expected_files = int(row.get("expected_files") or 0)
        verified_documents = int(row.get("verified_documents") or 0)
    except (TypeError, ValueError):
        return False
    return verified_documents > 0 and expected_files == verified_files and expected_files > verified_documents


class StreamRepositoryCreateThread(QThread):
    completed = Signal(object)
    def __init__(self, token: str, repository_name: str, parent=None):
        super().__init__(parent)
        self.token = str(token)
        self.repository_name = str(repository_name)
    def run(self) -> None:
        info = None
        try:
            info = GitHubClient.create_private_repository(
                self.token, self.repository_name, "Cloud Agent workspace"
            )
            client = GitHubClient(
                self.token, info["repository"], info.get("default_branch") or "main"
            )
            try:
                identity = client.verify()
                if identity.get("private") is not True or not identity.get("can_write"):
                    raise RuntimeError("Репозиторий создан, но токен не подтвердил доступ на запись.")
                info["default_branch"] = str(identity.get("default_branch") or client.branch or "main")
            finally:
                client.close()
            # Do not preload the workspace package here. The app publishes the
            # verified instruction bundle first, then safely syncs remaining
            # managed files. This avoids creating a false ownership marker over
            # pre-existing paths and keeps the setup order identical to manual
            # repository adoption.
            self.completed.emit({"ok": True, "repository_info": info})
        except Exception as exc:
            self.completed.emit({
                "ok": False, "repository_info": info,
                "error": f"{type(exc).__name__}: {exc}",
            })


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
            "<li>Вставьте токен в поле индивидуального доступа в настройках нужного потока. Не отправляйте токен в чат.</li>"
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
            candidates = list(self.target.get("stream_candidates") or [])
            selected_repository = str(self.target.get("repository") or "").strip().casefold()
            selected_branch = str(client.branch or "main").strip().casefold()
            same_branch_streams = []
            for candidate in candidates:
                repository = str(candidate.get("repository") or "").strip().casefold()
                candidate_branch = str(candidate.get("branch") or client.branch or "main").strip().casefold()
                if repository == selected_repository and candidate_branch == selected_branch:
                    same_branch_streams.append(candidate)
            if not same_branch_streams:
                same_branch_streams = [{
                    "id": self.target.get("id"),
                    "legacy_ids": self.target.get("legacy_ids") or [],
                }]
            shared_repository = len({str(item.get("id") or "").casefold() for item in same_branch_streams}) > 1
            ownership = read_stream_job_owners(client, entries)
            selected_owner_ids = {
                str(self.target.get("id") or "").casefold(),
                *(str(value or "").casefold() for value in (self.target.get("legacy_ids") or [])),
            }
            remote_owner_ids = {
                owner for owner in ownership.values()
                if owner and owner not in {"__unknown__", "__conflict__"}
            }
            # A second stream_id found in the branch is proof that the branch is
            # shared, even when the other stream is not currently in local settings.
            if remote_owner_ids - selected_owner_ids:
                shared_repository = True
            shared_stream_ids = list(dict.fromkeys(
                [str(item.get("id") or "") for item in same_branch_streams]
                + sorted(remote_owner_ids)
            ))
            managed_paths = read_stream_managed_paths(client, entries)
            plan = build_stream_cleanup_plan(
                entries,
                stream_id=str(self.target.get("id") or ""),
                job_stream_ids=ownership,
                legacy_ids=self.target.get("legacy_ids") or [],
                shared_repository=shared_repository,
                managed_paths=managed_paths,
            )
            self.preview_ready.emit({
                "target": self.target,
                "branch": client.branch,
                "head_sha": head,
                "job_stream_ids": ownership,
                "managed_paths": sorted(managed_paths),
                "shared_repository": shared_repository,
                "shared_stream_ids": shared_stream_ids,
                "plan": plan,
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

    def __init__(self, preview: dict, parent=None):
        super().__init__(parent)
        self.preview = dict(preview)

    def run(self) -> None:
        target = self.preview["target"]
        client = None
        try:
            branch = str(self.preview["branch"])
            client = GitHubClient(target["token"], target["repository"], branch)
            # Serialize against queue writers and reject a stale cleanup preview.
            with repository_write_lock(target["repository"], branch):
                head, entries = client.get_recursive_tree()
                if head != self.preview.get("head_sha"):
                    raise RuntimeError(
                        "Ветка изменилась после предварительного просмотра. "
                        "Обнови список и повтори очистку."
                    )
                ownership = read_stream_job_owners(client, entries)
                managed_paths = read_stream_managed_paths(client, entries)
                if sorted(managed_paths) != self.preview.get("managed_paths", []):
                    raise RuntimeError("Список базовых файлов изменился после предварительного просмотра. Очистка отменена.")
                plan = build_stream_cleanup_plan(
                    entries,
                    stream_id=str(target.get("id") or ""),
                    job_stream_ids=ownership,
                    legacy_ids=target.get("legacy_ids") or [],
                    shared_repository=bool(self.preview.get("shared_repository")),
                    managed_paths=managed_paths,
                )
                expected = self.preview.get("plan") or {}
                if plan["paths"] != expected.get("paths"):
                    raise RuntimeError(
                        "Состав файлов изменился после предварительного просмотра. "
                        "Очистка отменена, чтобы не затронуть новые данные."
                    )
                if plan["active_job_ids"]:
                    raise RuntimeError(
                        "В выбранном потоке ещё выполняются задания: "
                        + ", ".join(plan["active_job_ids"])
                        + ". Дождись их завершения и повтори очистку."
                    )
                result = client.commit_tree_changes(
                    {}, plan["paths"],
                    "Cloud Agent: clear stream workspace",
                    expected_head_sha=head,
                ) if plan["paths"] else {"commit": ""}

            self.cleanup_done.emit({
                "ok": True,
                "plan": plan,
                "commit": result.get("commit"),
                "repository": target["repository"],
                "branch": branch,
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


class StreamRepositoryVerifyThread(QThread):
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
            client.branch = actual_branch
            client.get_branch_head()
            self.completed.emit({"ok": True, "branch": actual_branch})
        except Exception as exc:
            self.completed.emit({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        finally:
            if client is not None:
                client.close()


class StreamEditDialog(QDialog):
    def __init__(self, stream: dict | None = None, parent=None):
        super().__init__(parent)
        self.stream = dict(stream or {})
        self.setWindowTitle("Изменение рабочего потока" if stream else "Добавление рабочего потока")
        self.setMinimumWidth(620)
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(12)
        intro = QLabel("Каждый поток имеет собственный приватный GitHub-репозиторий и токен. Можно подключить существующее хранилище или создать новое автоматически.")
        intro.setWordWrap(True)
        root.addWidget(intro)
        group = QGroupBox("Рабочее подключение")
        form = QFormLayout(group)
        form.setContentsMargins(15, 16, 15, 16)
        self.name_input = QLineEdit(str(self.stream.get("name") or ""))
        self.name_input.setPlaceholderText("Например: Сайт строительной компании")
        form.addRow("Название потока", self.name_input)
        self.site_input = QLineEdit(str(self.stream.get("site_url") or ""))
        self.site_input.setPlaceholderText("Необязательно — https://example.ru")
        form.addRow("Адрес сайта", self.site_input)
        self.repository_input = QLineEdit(str(self.stream.get("repository") or ""))
        self.repository_input.setPlaceholderText("Например: владелец/репозиторий")
        form.addRow("GitHub-репозиторий", self.repository_input)
        self.create_repository_input = QCheckBox("Создать новый приватный репозиторий GitHub автоматически")
        self.create_repository_input.setVisible(stream is None)
        self.create_repository_input.toggled.connect(self._toggle_repository_creation)
        form.addRow("", self.create_repository_input)
        self.branch_input = QLineEdit(str(self.stream.get("branch") or ""))
        self.branch_input.setPlaceholderText("Пусто — использовать ветку по умолчанию репозитория")
        form.addRow("Ветка", self.branch_input)
        root.addWidget(group)

        access = QGroupBox("Доступы этого потока")
        access_form = QFormLayout(access)
        access_form.setContentsMargins(15, 16, 15, 16)
        self.token_input = QLineEdit()
        self.token_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.token_input.setPlaceholderText("GitHub Token с Contents: Read and write")
        token_enc = str(self.stream.get("token_enc") or "")
        if token_enc:
            try:
                self.token_input.setText(unprotect_secret(token_enc))
            except Exception:
                self.token_input.clear()
        access_form.addRow("Индивидуальный GitHub Token", self.token_input)
        self.site_key_input = QLineEdit()
        self.site_key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.site_key_input.setPlaceholderText("Необязательно — единый ключ из updater.php")
        key_enc = str(self.stream.get("site_key_enc") or "")
        if key_enc:
            try:
                self.site_key_input.setText(unprotect_secret(key_enc))
            except Exception:
                self.site_key_input.clear()
        access_form.addRow("Ключ хостинга", self.site_key_input)
        self.enabled_input = QCheckBox("Поток включён")
        self.enabled_input.setChecked(bool(self.stream.get("enabled", True)))
        access_form.addRow("Состояние", self.enabled_input)
        root.addWidget(access)

        stream_id = self.stream.get("id") or ("stream_" + uuid.uuid4().hex[:10])
        self.id_label = QLabel(f"ID потока: {stream_id}")
        self.id_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.id_label.setObjectName("PageSubtitle")
        root.addWidget(self.id_label)
        note = QLabel("Для подключения существующего репозитория укажи его полный адрес owner/repository, ветку и токен. Существующие файлы проекта сохраняются; служебная синхронизация не должна их перезаписывать.")
        note.setWordWrap(True)
        note.setObjectName("PageSubtitle")
        root.addWidget(note)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("Сохранить поток")
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _toggle_repository_creation(self, enabled: bool) -> None:
        self.repository_input.setPlaceholderText("Имя нового репозитория, например my-site-workspace" if enabled else "Например: владелец/репозиторий")
        self.branch_input.setEnabled(not enabled)
        if enabled:
            self.branch_input.clear()

    def _validate_and_accept(self) -> None:
        name = self.name_input.text().strip()
        if not name or len(name) > 100:
            QMessageBox.warning(self, "Название потока", "Укажи название длиной до 100 символов.")
            return
        try:
            site_url = self.site_input.text().strip()
            site_domain = site_hostname(site_url)
            create_repository = bool(self.create_repository_input.isChecked())
            repository_name = self.repository_input.text().strip() if create_repository else ""
            if create_repository and not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", repository_name):
                raise ValueError("Укажи имя нового репозитория: латинские буквы, цифры, точка, дефис или подчёркивание.")
            repository = "" if create_repository else validate_repository(self.repository_input.text(), allow_empty=False)
            if not create_repository and not repository:
                raise ValueError("Укажи существующий GitHub-репозиторий в формате владелец/репозиторий.")
            branch = validate_branch(self.branch_input.text(), allow_empty=True) if not create_repository else ""
            stream_id = validate_stream_id(self.stream.get("id") or self.id_label.text().split(": ", 1)[-1])
        except ValueError as exc:
            QMessageBox.warning(self, "Проверь параметры потока", str(exc))
            return
        token = self.token_input.text().strip()
        if len(token) < 20:
            QMessageBox.warning(self, "GitHub Token", "Укажи индивидуальный GitHub Token длиной не менее 20 символов.")
            return
        site_key = self.site_key_input.text().strip()
        try:
            if site_key:
                key_domain = extract_domain(site_key)
                if site_domain and key_domain != site_domain:
                    raise ValueError("Ключ хостинга относится к домену, отличающемуся от адреса сайта.")
                if not site_domain:
                    site_url = f"https://{key_domain}"
        except ValueError as exc:
            QMessageBox.warning(self, "Проверь ключ хостинга", str(exc))
            return
        self.stream_data = {
            "id": stream_id, "name": name, "site_url": site_url,
            "repository": repository, "branch": branch,
            "token_enc": protect_secret(token),
            "site_key_enc": protect_secret(site_key) if site_key else "",
            "enabled": self.enabled_input.isChecked(),
            "create_repository": create_repository, "repository_name": repository_name,
        }
        self.accept()


class StreamsPage(QWidget):
    streamsChanged = Signal()
    busyChanged = Signal(bool)
    retryInstructionsRequested = Signal(str)
    retryAllInstructionsRequested = Signal()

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

        intro_row = QHBoxLayout()
        intro_title = QLabel('Рабочие потоки')
        intro_title.setObjectName('CardTitle')
        intro_row.addWidget(intro_title)
        intro_row.addStretch(1)
        help_button = help_icon('Каждый поток имеет собственный GitHub Token и репозиторий. Можно подключать существующие проекты или создавать новые; адрес сайта и ключ хостинга необязательны.', self)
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
        self.list_widget.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list_widget.setTextElideMode(Qt.TextElideMode.ElideNone)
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
        self.update_all_instructions_button = QPushButton("Обновить все потоки")
        self.update_all_instructions_button.setToolTip(
            "Проверить и при необходимости обновить инструкции во всех включённых рабочих потоках."
        )
        self.update_all_instructions_button.clicked.connect(
            lambda _checked=False: self.retryAllInstructionsRequested.emit()
        )
        instruction_row.addWidget(self.update_all_instructions_button)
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

        maintenance_actions = QHBoxLayout()
        maintenance_actions.setContentsMargins(0, 2, 0, 0)
        maintenance_actions.setSpacing(8)
        self.storage_button = QPushButton("Обновить размеры хранилищ")
        self.storage_button.setToolTip("Проверить общий размер репозиториев и размер файлов в текущих ветках.")
        self.storage_button.clicked.connect(self._check_storage_sizes)
        self.cleanup_button = QPushButton("Очистить поток")
        self.cleanup_button.setToolTip(
            "Удалить все накопленные файлы выбранного потока, сохранив инструкции и служебную структуру."
        )
        self.cleanup_button.clicked.connect(self._preview_cleanup)
        for button in (self.storage_button, self.cleanup_button):
            button.setMinimumHeight(38)
        maintenance_actions.addWidget(self.storage_button)
        maintenance_actions.addWidget(self.cleanup_button)
        maintenance_actions.addStretch(1)
        root.addLayout(maintenance_actions)

        self.status = QLabel()
        self.status.setObjectName("PageSubtitle")
        self.status.setWordWrap(True)
        self.status.setContentsMargins(8, 4, 8, 0)
        root.addWidget(self.status)
        self.refresh()
        QTimer.singleShot(5200, lambda: self._sync_server_components(silent=True))

    def _records(self) -> list[dict]:
        return list(self.config.snapshot().get("cloud_agent", {}).get("streams") or [])

    def refresh(self) -> None:
        selected = self.list_widget.currentRow()
        self.list_widget.clear()
        records = self._records()
        for record in records:
            stream_id = str(record.get("id") or "")
            repository = str(record.get("repository") or "репозиторий не указан")
            branch = str(record.get("branch") or "ветка по умолчанию")
            token_label = "индивидуальный Token настроен" if record.get("token_enc") else "Token не задан"
            state = "включён" if record.get("enabled", True) else "отключён"
            size = self._storage_results.get(stream_id)
            if size and not size.get("error") and size.get("branch"):
                branch = str(size["branch"])
            readiness = self._instruction_readiness.get(stream_id)
            if not record.get("enabled", True):
                readiness = {"status": "disabled", "message": "Поток отключён"}
                self._instruction_readiness[stream_id] = readiness
            elif readiness is None:
                readiness = {"status": "pending", "message": "Публикация инструкций ещё не подтверждена."}
                self._instruction_readiness[stream_id] = readiness
            instruction_label = {
                "verified": "инструкции: готовы", "pending": "инструкции: проверяются",
                "error": "инструкции: ошибка", "disabled": "инструкции: поток выключен",
            }.get(str(readiness.get("status") or ""), "инструкции: не проверены")
            lines = [
                f"{record.get('name') or stream_id}  ·  ID: {stream_id}",
                f"{repository} / {branch}",
                str(record.get("site_url") or "сайт не подключён"),
                f"{token_label}  ·  {state}  ·  {instruction_label}",
            ]
            if size:
                if size.get("error"):
                    lines.append("размер хранилища: недоступен")
                else:
                    lines.append(
                        f"хранилище ≈ {self._format_size(size.get('repo_size_kb', 0) * 1024)}"
                        f"  ·  ветка: {size.get('file_count', 0)} файлов / {self._format_size(size.get('branch_bytes', 0))}"
                    )
            line = "\n".join(lines)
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
        if self.list_widget.count():
            self.list_widget.setCurrentRow(min(max(0, selected), self.list_widget.count() - 1))
        else:
            self.list_widget.setCurrentRow(-1)
        self._update_stream_item_heights()
        self.status.setText(
            f"Потоков: {len(records)}. Каждый поток использует собственные GitHub-доступы и рабочее хранилище."
        )
        self._update_actions(self.list_widget.currentRow())

    def _stream_item_height(self, text: str) -> int:
        width = max(140, self.list_widget.viewport().width() - 42)
        bounds = self.list_widget.fontMetrics().boundingRect(
            QRect(0, 0, width, 2000),
            int(Qt.TextFlag.TextWordWrap),
            str(text or ""),
        )
        return max(72, bounds.height() + 28)

    def _update_stream_item_heights(self) -> None:
        if not hasattr(self, "list_widget"):
            return
        for row in range(self.list_widget.count()):
            item = self.list_widget.item(row)
            item_width = max(120, self.list_widget.viewport().width() - 16)
            item.setSizeHint(QSize(item_width, self._stream_item_height(item.text())))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_stream_item_heights()

    def _selected_stream_id(self) -> str:
        row = self.list_widget.currentRow()
        records = self._records()
        return str(records[row].get("id") or "") if 0 <= row < len(records) else ""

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
        has_enabled_streams = any(bool(item.get("enabled", True)) for item in self._records())
        self.update_all_instructions_button.setEnabled(not self._maintenance_busy and has_enabled_streams)

    def set_instruction_publication_pending(self, stream_ids: list[str] | None = None) -> None:
        targets = None if stream_ids is None else {str(item) for item in stream_ids}
        records = self._records()
        for record in records:
            stream_id = str(record.get("id") or "")
            if not record.get("enabled", True):
                self._instruction_readiness[stream_id] = {
                    "status": "disabled", "message": "Поток отключён.",
                }
            elif targets is None or stream_id in targets:
                self._instruction_readiness[stream_id] = {
                    "status": "pending",
                    "message": "Публикация и проверка комплекта инструкций выполняется.",
                }
        self.refresh()

    def set_instruction_publication_result(self, result: dict) -> None:
        rows = {
            str(item.get("stream_id") or ""): item
            for item in (result or {}).get("results", [])
        }
        records = self._records()
        scope_all = bool((result or {}).get("scope_all", True))
        requested_ids = {str(item) for item in (result or {}).get("requested_stream_ids", []) if str(item)}
        if scope_all and not requested_ids:
            requested_ids = {str(item.get("id") or "") for item in records if item.get("enabled", True)}
        for record in records:
            stream_id = str(record.get("id") or "")
            if not record.get("enabled", True):
                self._instruction_readiness[stream_id] = {
                    "status": "disabled", "message": "Поток отключён.",
                }
                continue
            if stream_id not in requested_ids:
                continue
            row = rows.get(stream_id)
            if row and is_instruction_publication_verified(row):
                documents = int(row.get("verified_documents") or 0)
                count = int(row.get("verified_files") or 0)
                version = str(row.get("instruction_version") or result.get("instruction_version") or "неизвестна")
                self._instruction_readiness[stream_id] = {
                    "status": "verified",
                    "message": f"Готово: v{version}, документов: {documents}, файлов с манифестом: {count}.",
                }
            else:
                reason = str((row or {}).get("error") or "Cloud Agent не вернул подтверждение публикации для этого потока.")
                self._instruction_readiness[stream_id] = {
                    "status": "error", "message": reason,
                }
        self.refresh()

    def set_instruction_publication_failed(
        self, message: str, stream_ids: list[str] | None = None
    ) -> None:
        targets = None if stream_ids is None else {str(item) for item in stream_ids}
        records = self._records()
        for record in records:
            stream_id = str(record.get("id") or "")
            if not record.get("enabled", True):
                self._instruction_readiness[stream_id] = {
                    "status": "disabled", "message": "Поток отключён.",
                }
            elif targets is None or stream_id in targets:
                self._instruction_readiness[stream_id] = {
                    "status": "error", "message": str(message),
                }
        self.refresh()

    def _retry_instruction_publication(self) -> None:
        stream_id = self._selected_stream_id()
        if not stream_id:
            return
        self.set_instruction_publication_pending([stream_id])
        self.retryInstructionsRequested.emit(stream_id)

    def _update_actions(self, row: int) -> None:
        has_selection = 0 <= row < len(self._records())
        self.edit_button.setEnabled(has_selection and not self._maintenance_busy)
        self.remove_button.setEnabled(has_selection and not self._maintenance_busy)
        readiness = self._selected_instruction_readiness()
        self.copy_button.setEnabled(has_selection and not self._maintenance_busy and readiness.get("status") == "verified")
        self.storage_button.setEnabled(not self._maintenance_busy)
        self.cleanup_button.setEnabled(has_selection and not self._maintenance_busy)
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
        targets: list[dict] = []
        for record in self._records():
            token = ""
            error = ""
            encoded = str(record.get("token_enc") or "")
            try:
                token = unprotect_secret(encoded).strip() if encoded else ""
                if not token:
                    error = "Для этого потока не задан GitHub Token."
            except Exception as exc:
                error = f"GitHub Token этого потока не удалось прочитать: {exc}"
            repository = str(record.get("repository") or "").strip()
            if not repository:
                error = error or "Для этого потока не задан GitHub-репозиторий."
            targets.append({
                "id": str(record.get("id") or ""),
                "name": str(record.get("name") or record.get("id") or ""),
                "repository": repository, "branch": str(record.get("branch") or ""),
                "token": token, "target_error": error,
                "legacy_ids": list(record.get("legacy_ids") or []),
            })
        return targets

    def _set_maintenance_busy(self, busy: bool, message: str = "") -> None:
        busy = bool(busy)
        self._maintenance_busy = busy
        self.busyChanged.emit(busy)
        self.add_button.setEnabled(not busy)
        has_selection = 0 <= self.list_widget.currentRow() < len(self._records())
        self.edit_button.setEnabled(not busy and has_selection)
        self.remove_button.setEnabled(not busy and has_selection)
        self.copy_button.setEnabled(not busy and has_selection and self._selected_instruction_readiness().get("status") == "verified")
        self.storage_button.setEnabled(not busy)
        self.cleanup_button.setEnabled(not busy and has_selection)
        self.update_all_instructions_button.setEnabled(
            not busy and any(bool(item.get("enabled", True)) for item in self._records())
        )
        if message:
            self.status.setText(message)
        self._update_instruction_status_display()

    def _server_component_targets(self) -> list[dict]:
        """Return only enabled streams with their own usable hosting key."""
        targets: list[dict] = []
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
                        raise ValueError("Ключ хостинга относится к домену, отличающемуся от адреса сайта.")
                    domain = key_domain
            except Exception as exc:
                logging.warning("Could not resolve hosting key for stream %s: %s", stream_id, exc)
                hosting_key = ""
            if hosting_key and domain:
                targets.append({
                    "id": stream_id, "name": str(record.get("name") or stream_id),
                    "domain": domain, "hosting_key": hosting_key,
                })
        return targets

    def _sync_server_components(self, silent: bool = False) -> None:
        if self._maintenance_busy:
            return
        try:
            targets = self._server_component_targets()
        except Exception as exc:
            self.status.setText(f"Не удалось подготовить проверку серверных обработчиков: {exc}")
            if not silent:
                QMessageBox.warning(self, "Серверные обработчики", str(exc))
            return
        self._server_components_silent = bool(silent)
        configured = sum(1 for item in targets if item.get("hosting_key"))
        if configured == 0:
            message = "Проверка PHP-обработчиков не требуется: ни в одном потоке не указан ключ хостинга."
            self.status.setText(message)
            return
        self._set_maintenance_busy(True, "Проверяю серверные обработчики на подключённых сайтах…")
        self.status.setText("Проверка и при необходимости обновление серверных компонентов выполняется…")
        self._server_components_thread = ServerComponentsSyncThread(targets, self)
        self._server_components_thread.completed.connect(self._on_server_components_synced)
        self._server_components_thread.start()

    def _on_server_components_synced(self, payload: dict) -> None:
        self._set_maintenance_busy(False)
        if not payload.get("ok"):
            message = str(payload.get("error") or "Не удалось проверить серверные компоненты.")
            self.status.setText(message)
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
        target = dict(targets[row])
        target["stream_candidates"] = [
            {
                "id": str(record.get("id") or ""),
                "legacy_ids": list(record.get("legacy_ids") or []),
                "repository": str(record.get("repository") or "").strip(),
                "branch": str(record.get("branch") or "").strip(),
            }
            for record in self._records()
        ]
        return target

    def _preview_cleanup(self) -> None:
        if self._maintenance_busy:
            return
        try:
            target = self._selected_target()
        except Exception as exc:
            QMessageBox.warning(self, "Очистка потока", str(exc))
            return
        self._set_maintenance_busy(True, f"Анализирую содержимое потока в {target['repository']}…")
        self._cleanup_preview_thread = StreamCleanupPreviewThread(target, self)
        self._cleanup_preview_thread.preview_ready.connect(self._on_cleanup_preview_ready)
        self._cleanup_preview_thread.start()

    def _on_cleanup_preview_ready(self, preview: dict) -> None:
        if preview.get("error"):
            self._set_maintenance_busy(False, "Не удалось подготовить очистку потока.")
            QMessageBox.warning(self, "Очистка потока не выполнена", preview["error"])
            return
        self._set_maintenance_busy(False)
        plan = preview.get("plan") or {}
        if plan.get("active_job_ids"):
            active = ", ".join(plan["active_job_ids"])
            QMessageBox.warning(
                self, "Поток ещё выполняет задания",
                "Нельзя безопасно очищать поток, пока в нём выполняются задания:\n"
                f"{active}\n\nДождись завершения этих заданий и повтори очистку.",
            )
            return
        if not plan.get("paths"):
            self.status.setText("Выбранный поток уже находится в исходном состоянии.")
            QMessageBox.information(
                self, "Очистка потока",
                "В выбранном потоке нет накопленных файлов для удаления. "
                "Инструкции и служебная структура сохранены.",
            )
            return

        repository = str(preview["target"].get("repository") or "")
        branch = str(preview.get("branch") or "main")
        shared = bool(preview.get("shared_repository"))
        text = (
            f"Поток: {preview['target'].get('name') or preview['target'].get('id')}\n"
            f"Хранилище: {repository} / {branch}\n"
            f"Файлов будет удалено: {plan['files_count']}\n"
            f"Объём текущих файлов: {self._format_size(plan['total_bytes'])}\n\n"
            "Будут удалены задания, результаты, входные файлы, артефакты и остальные накопленные файлы выбранного потока.\n"
            "Сохранятся инструкции, служебные папки и их маркеры, а также все базовые файлы комплекта Cloud Agent из манифеста.\n"
        )
        if shared:
            other_ids = [
                value for value in (preview.get("shared_stream_ids") or [])
                if str(value).casefold() != str(preview["target"].get("id") or "").casefold()
            ]
            text += (
                "\nВНИМАНИЕ: ветка используется несколькими потоками. "
                "Будут удалены только файлы заданий с ID выбранного потока"
                + (f"; другие потоки: {', '.join(other_ids)}." if other_ids else ".")
                + " Файлы, принадлежность которых нельзя надёжно определить, останутся нетронутыми.\n"
            )
        text += (
            "\nФайлы исчезнут из текущего состояния ветки, но история Git сохранится. "
            "Поэтому общий размер репозитория в GitHub может не уменьшиться."
        )
        answer = QMessageBox.question(
            self,
            "Подтверждение полной очистки потока",
            text + "\n\nПродолжить?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        self._set_maintenance_busy(True, "Очищаю выбранный поток и сохраняю служебную структуру…")
        self._cleanup_apply_thread = StreamCleanupApplyThread(preview, self)
        self._cleanup_apply_thread.cleanup_done.connect(self._on_cleanup_applied)
        self._cleanup_apply_thread.start()

    def _on_cleanup_applied(self, result: dict) -> None:
        self._set_maintenance_busy(False)
        if not result.get("ok"):
            QMessageBox.warning(self, "Очистка потока не выполнена", str(result.get("error") or "Неизвестная ошибка"))
            return
        plan = result["plan"]
        self._storage_results.pop(str(result.get("stream_id") or ""), None)
        self.refresh()
        self.status.setText(
            f"Поток очищен: удалено файлов — {plan['files_count']}, "
            f"объём — {self._format_size(plan['total_bytes'])}. Инструкции и служебная структура сохранены."
        )
        QMessageBox.information(
            self, "Очистка завершена",
            f"Удалено файлов: {plan['files_count']}\n"
            f"Обработано заданий: {plan['jobs_count']}\n"
            f"Объём удалённых текущих файлов: {self._format_size(plan['total_bytes'])}\n\n"
            "Инструкции, служебные папки и настройки потока сохранены. "
            "Старая история Git не удалялась.",
        )

    def _copy_selected(self) -> None:
        readiness = self._selected_instruction_readiness()
        if readiness.get("status") != "verified":
            QMessageBox.warning(self, "Поток ещё не готов", str(readiness.get("message") or "Публикация инструкций в GitHub ещё не подтверждена."))
            return
        row = self.list_widget.currentRow()
        records = self._records()
        if row < 0 or row >= len(records):
            return
        stream = dict(records[row])
        payload = build_stream_chat_context(stream)
        QApplication.clipboard().setText(payload)
        self.status.setText(f"Параметры потока «{stream.get('name') or stream.get('id')}» скопированы. Передай этот блок в нужный ИИ-чат.")

    def _save_records(self, records: list[dict]) -> None:
        self.config.save({"cloud_agent": {"streams": records}})
        self._storage_results.clear()
        self.set_instruction_publication_pending()
        self.streamsChanged.emit()

    def _add(self) -> None:
        dialog = StreamEditDialog(parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        data = dict(dialog.stream_data)
        create_repository = bool(data.pop("create_repository", False))
        repository_name = str(data.pop("repository_name", "") or "")
        if create_repository:
            try:
                token = unprotect_secret(str(data.get("token_enc") or "")).strip()
            except Exception as exc:
                QMessageBox.warning(self, "GitHub Token", f"Не удалось прочитать токен: {exc}")
                return
            self._set_maintenance_busy(True, "Создаю приватный репозиторий и загружаю комплект Cloud Agent…")
            self._create_thread = StreamRepositoryCreateThread(token, repository_name, self)
            self._create_thread.completed.connect(lambda result, record=data: self._on_repository_created(record, result))
            self._create_thread.start()
            return
        self._pending_stream_operation = {"kind": "add", "record": data}
        self._verify_pending_stream()

    def _verify_pending_stream(self) -> None:
        pending = dict(getattr(self, "_pending_stream_operation", {}) or {})
        record = dict(pending.get("record") or {})
        try:
            token = unprotect_secret(str(record.get("token_enc") or "")).strip()
        except Exception as exc:
            self._pending_stream_operation = {}
            QMessageBox.warning(self, "GitHub Token", f"Не удалось прочитать токен потока: {exc}")
            return
        self._set_maintenance_busy(True, "Проверяю приватный GitHub-репозиторий и права доступа…")
        self._verify_thread = StreamRepositoryVerifyThread(token, str(record.get("repository") or ""), str(record.get("branch") or ""), self)
        self._verify_thread.completed.connect(self._on_stream_repository_verified)
        self._verify_thread.start()

    def _on_stream_repository_verified(self, result: dict) -> None:
        self._set_maintenance_busy(False)
        pending = dict(getattr(self, "_pending_stream_operation", {}) or {})
        self._pending_stream_operation = {}
        if not result.get("ok"):
            QMessageBox.warning(
                self, "Поток не сохранён",
                "Проверь, что репозиторий существует, является приватным, а токен имеет Contents: Read and write.\n\n"
                + str(result.get("error") or "Не удалось проверить GitHub-доступ."),
            )
            return
        record = dict(pending.get("record") or {})
        record["branch"] = str(result.get("branch") or record.get("branch") or "main")
        records = self._records()
        if pending.get("kind") == "edit":
            index = next((i for i, item in enumerate(records) if str(item.get("id") or "") == str(record.get("id") or "")), -1)
            if index < 0:
                QMessageBox.warning(self, "Поток не сохранён", "Поток больше не найден в списке. Обнови список и повтори.")
                return
            records[index] = record
        else:
            records.append(record)
        try:
            self._save_records(records)
        except Exception as exc:
            QMessageBox.critical(self, "Не удалось сохранить поток", str(exc))
            return
        self.status.setText(f"Поток «{record.get('name') or record.get('id')}» подключён к {record.get('repository')} / {record['branch']}.")

    def _on_repository_created(self, record: dict, result: dict) -> None:
        self._set_maintenance_busy(False)
        info = result.get('repository_info') or {}
        if not info.get('repository'):
            QMessageBox.warning(self, 'Не удалось создать репозиторий', str(result.get('error') or 'GitHub не вернул адрес репозитория.'))
            return
        if not result.get("ok"):
            QMessageBox.warning(
                self, "Репозиторий создан, но не подключён",
                f"GitHub создал {info['repository']}, однако проверка приватности или прав записи не прошла. "
                "Поток не сохранён. Репозиторий остался в GitHub и его можно подключить после исправления доступа.\n\n"
                + str(result.get("error") or "Проверка доступа не завершилась успешно."),
            )
            return
        record.update({'repository': info['repository'], 'branch': info.get('default_branch') or 'main', 'created_by_app': True, 'repository_id': int(info.get('repository_id') or 0), 'repository_owner': str(info.get('owner') or '')})
        records = self._records()
        records.append(record)
        try: self._save_records(records)
        except Exception as exc:
            QMessageBox.critical(self, 'Репозиторий создан, поток не сохранён', f"{info['repository']} создан, но настройки не удалось сохранить: {exc}")
            return
        QMessageBox.information(
            self, "Рабочий репозиторий создан",
            f"Создан приватный репозиторий {info['repository']}. "
            "Cloud Agent сначала опубликует и проверит инструкции, затем добавит остальные отсутствующие служебные файлы. "
            "Существующие файлы и данные проекта автоматически не перезаписываются."
        )
    def _edit(self) -> None:
        row = self.list_widget.currentRow()
        records = self._records()
        if row < 0 or row >= len(records):
            return
        original = dict(records[row])
        dialog = StreamEditDialog(original, parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        updated = dict(original)
        updated.update(dialog.stream_data)
        updated.pop("create_repository", None)
        updated.pop("repository_name", None)
        self._pending_stream_operation = {"kind": "edit", "record": updated}
        self._verify_pending_stream()

    def _remove(self) -> None:
        row = self.list_widget.currentRow()
        if row < 0: return
        records = self._records()
        if row >= len(records): return
        record = records[row]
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
        del records[row]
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
