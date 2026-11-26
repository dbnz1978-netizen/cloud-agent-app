from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from pathlib import Path
import shutil
import uuid

from PySide6.QtCore import Qt, Signal, QSize, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
    QTableWidget,
    QHeaderView,
    QScrollArea,
)

from app.core.agents import (
    build_agent_chat_prompt,
    normalize_agent_record,
    normalize_agent_records,
    slugify_agent_id,
    validate_agent_public_text,
)
from app.core.agent_package import (
    AgentPackageError,
    export_agent_package,
    extract_agent_package,
    inspect_agent_package,
)
from app.core.agent_workspace import ensure_agent_workspace, agent_workspace_path
from app.core.paths import AGENTS_ROOT, BACKUPS_ROOT
from app.core.secret_store import protect_secret, delete_secret_reference, unprotect_secret
from app.ui.theme import THEMES, themed_icon


class AgentEditDialog(QDialog):
    """Single-page agent editor for profile, instructions and local secrets."""

    def __init__(self, cloud_config: dict, agent: dict | None = None, parent=None):
        super().__init__(parent)
        self.agent = deepcopy(agent or {})
        self.setObjectName("AgentEditDialog")
        self.setWindowTitle("Изменение агента" if agent else "Создание агента")
        screen = QApplication.primaryScreen()
        area = screen.availableGeometry() if screen is not None else None
        if area is not None:
            self.setMinimumSize(min(780, area.width()), min(660, area.height()))
            self.resize(
                min(900, max(min(780, area.width()), int(area.width() * 0.88))),
                min(920, max(min(660, area.height()), int(area.height() * 0.88))),
            )
        else:
            self.setMinimumSize(780, 660)
            self.resize(900, 920)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self._auto_id = not bool(agent)
        self._created_secret_refs: list[str] = []
        self._old_secret_refs = {
            str(item.get("reference") or "")
            for item in self.agent.get("secrets", [])
            if isinstance(item, dict) and item.get("reference")
        }

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        body = QWidget(self)
        body.setObjectName("AgentEditBody")
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(12)
        scroll = QScrollArea(self)
        scroll.setObjectName("AgentEditScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll.setWidget(body)
        root.addWidget(scroll, 1)

        intro = QLabel(
            "На этой странице задаются роль специалиста, правила работы и его локальные секреты. "
            "Настоящие ключи остаются только на этом компьютере и не передаются внешним сервисам."
        )
        intro.setWordWrap(True)
        intro.setObjectName("PageSubtitle")
        body_layout.addWidget(intro)

        identity = QGroupBox("Основная информация")
        form = QFormLayout(identity)
        form.setContentsMargins(15, 16, 15, 15)
        form.setHorizontalSpacing(16)
        form.setVerticalSpacing(10)

        self.name_input = QLineEdit(str(self.agent.get("name") or ""))
        self.name_input.setPlaceholderText("Например: Специалист DeepSeek")
        form.addRow("Название", self.name_input)

        self.id_input = QLineEdit(str(self.agent.get("id") or ""))
        self.id_input.setPlaceholderText("Создаётся автоматически из названия")
        self.id_input.setToolTip("Внутренний ID и имя локальной папки агента.")
        if agent:
            self.id_input.setReadOnly(True)
            self.id_input.setToolTip("ID уже созданного агента нельзя менять: он связан с локальной папкой кода.")
        form.addRow("ID", self.id_input)

        self.role_input = QLineEdit(str(self.agent.get("role") or ""))
        self.role_input.setPlaceholderText("Например: Запросы к API DeepSeek")
        form.addRow("Специализация", self.role_input)

        self.description_input = QLineEdit(str(self.agent.get("description") or ""))
        self.description_input.setPlaceholderText("Кратко: для каких задач нужен агент")
        form.addRow("Краткое описание", self.description_input)

        self.enabled_input = QCheckBox("Агент включён и доступен для вызова")
        self.enabled_input.setChecked(bool(self.agent.get("enabled", True)))
        form.addRow("Состояние", self.enabled_input)

        self.name_input.textChanged.connect(self._suggest_id)
        self.id_input.textEdited.connect(self._lock_id)
        body_layout.addWidget(identity)

        instructions_group = QGroupBox("Инструкция для помощника")
        instructions_layout = QVBoxLayout(instructions_group)
        instructions_layout.setContentsMargins(15, 16, 15, 15)
        self.instructions_input = QTextEdit()
        self.instructions_input.setMinimumHeight(190)
        self.instructions_input.setPlaceholderText(
            "Опиши назначение агента, доступные операции, параметры, которые нужно передавать, "
            "порядок работы и формат ожидаемого результата. Секреты указывай только через кодовые слова, "
            "например {{DEEPSEEK_API_KEY}}."
        )
        self.instructions_input.setPlainText(str(self.agent.get("instructions") or ""))
        instructions_layout.addWidget(self.instructions_input)
        note = QLabel(
            "Эта инструкция и перечень кодовых слов будут доступны помощнику в общем каталоге. "
            "Значения ключей и паролей остаются только на этом компьютере."
        )
        note.setWordWrap(True)
        note.setObjectName("PageSubtitle")
        instructions_layout.addWidget(note)
        body_layout.addWidget(instructions_group, 1)

        secrets_group = QGroupBox("Секреты агента — только на этом компьютере")
        secrets_group.setObjectName("AgentSecretsGroup")
        secrets_layout = QVBoxLayout(secrets_group)
        secrets_layout.setContentsMargins(15, 16, 15, 15)
        secrets_layout.setSpacing(12)
        self.secrets_table = QTableWidget(0, 4)
        self.secrets_table.setObjectName("AgentSecretsTable")
        self.secrets_table.setHorizontalHeaderLabels(["Имя секрета", "Кодовое слово", "Значение ключа", ""])
        self.secrets_table.verticalHeader().setVisible(False)
        self.secrets_table.verticalHeader().setDefaultSectionSize(42)
        self.secrets_table.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        self.secrets_table.setAlternatingRowColors(True)
        self.secrets_table.setMinimumHeight(184)
        self.secrets_table.setMaximumHeight(300)
        self.secrets_table.setWordWrap(False)
        self.secrets_table.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.secrets_table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.secrets_table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.secrets_table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.secrets_table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        header = self.secrets_table.horizontalHeader()
        header.setMinimumSectionSize(36)
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        self.secrets_table.setColumnWidth(0, 142)
        self.secrets_table.setColumnWidth(1, 154)
        self.secrets_table.setColumnWidth(3, 36)
        self.secrets_table.horizontalHeaderItem(0).setToolTip("Имя секрета латинскими заглавными буквами")
        self.secrets_table.horizontalHeaderItem(1).setToolTip("Автоматическое кодовое слово, которое используется в инструкции агента")
        secrets_layout.addWidget(self.secrets_table)
        secret_note = QLabel(
            "Имя вводи латинскими заглавными буквами, например DEEPSEEK_API_KEY. "
            "Кодовое слово создаётся автоматически. При редактировании оставь поле значения пустым, "
            "чтобы сохранить уже записанный ключ."
        )
        secret_note.setWordWrap(True)
        secret_note.setObjectName("PageSubtitle")
        secret_note.setContentsMargins(8, 4, 8, 0)
        secrets_layout.addWidget(secret_note)
        secret_actions = QHBoxLayout()
        secret_actions.setContentsMargins(8, 4, 0, 0)
        secret_actions.setSpacing(8)
        add_secret = QPushButton("＋  Добавить секрет")
        add_secret.setObjectName("AgentSecretAddButton")
        add_secret.setToolTip("Добавить ещё один локальный секрет")
        add_secret.clicked.connect(self._add_secret_row)
        secret_actions.addWidget(add_secret)
        secret_actions.addStretch(1)
        secrets_layout.addLayout(secret_actions)
        body_layout.addWidget(secrets_group)

        for item in self.agent.get("secrets", []):
            if isinstance(item, dict):
                self._add_secret_row(
                    name=str(item.get("name") or ""),
                    placeholder=str(item.get("placeholder") or ""),
                    reference=str(item.get("reference") or ""),
                )

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("Сохранить агента")
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _suggest_id(self, name: str) -> None:
        if self._auto_id:
            self.id_input.setText(slugify_agent_id(name))

    def _lock_id(self, _text: str) -> None:
        self._auto_id = False

    def _add_secret_row(self, _checked: bool = False, *, name: str = "", placeholder: str = "", reference: str = "") -> None:
        row = self.secrets_table.rowCount()
        self.secrets_table.insertRow(row)
        name_input = QLineEdit(name)
        name_input.setPlaceholderText("DEEPSEEK_API_KEY")
        name_input.setReadOnly(bool(reference))
        placeholder_input = QLineEdit(placeholder)
        placeholder_input.setPlaceholderText("{{DEEPSEEK_API_KEY}}")
        placeholder_input.setReadOnly(bool(reference))
        value_input = QLineEdit()
        value_input.setEchoMode(QLineEdit.EchoMode.Password)
        value_input.setPlaceholderText(
            "Ключ сохранён — пустое поле оставит его без изменений"
            if reference else "Вставь API-ключ или пароль"
        )
        value_input.setClearButtonEnabled(True)
        self.secrets_table.setCellWidget(row, 0, name_input)
        self.secrets_table.setCellWidget(row, 1, placeholder_input)
        self.secrets_table.setCellWidget(row, 2, value_input)
        name_input.setProperty("secret_reference", reference)
        name_input.textChanged.connect(lambda value, target=placeholder_input: self._set_placeholder(target, value))
        if name:
            self._set_placeholder(placeholder_input, name)
        value_input.setMinimumWidth(72)
        value_input.setToolTip("Значение секрета хранится только в локальном зашифрованном хранилище")
        self.secrets_table.setRowHeight(row, 54)
        self._refresh_remove_buttons()

    @staticmethod
    def _set_placeholder(placeholder_widget, name: str) -> None:
        if placeholder_widget is None or placeholder_widget.isReadOnly():
            return
        normalized = "".join(ch for ch in str(name).upper() if ch.isalnum() or ch == "_")
        placeholder_widget.setText("{{" + normalized + "}}" if normalized else "")

    def _refresh_remove_buttons(self) -> None:
        for row in range(self.secrets_table.rowCount()):
            previous = self.secrets_table.cellWidget(row, 3)
            if previous is not None:
                previous.deleteLater()
            cell = QWidget(self.secrets_table)
            cell.setObjectName("AgentSecretRemoveCell")
            cell_layout = QHBoxLayout(cell)
            cell_layout.setContentsMargins(0, 0, 0, 0)
            cell_layout.setSpacing(0)
            cell_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
            button = QPushButton("×")
            button.setObjectName("AgentSecretRemoveButton")
            button.setFlat(True)
            button.setFixedSize(26, 26)
            button.setToolTip("Удалить секрет")
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.clicked.connect(lambda _checked=False, target=row: self._remove_secret_row(target))
            cell_layout.addWidget(button, 0, Qt.AlignmentFlag.AlignCenter)
            self.secrets_table.setCellWidget(row, 3, cell)

    def _remove_secret_row(self, row: int) -> None:
        if 0 <= row < self.secrets_table.rowCount():
            self.secrets_table.removeRow(row)
            # Rebuild row-index callbacks after the table shifts.
            self._refresh_remove_buttons()
            # Removed references are cleaned after the new config is saved.

    def _read_secrets(self) -> list[dict]:
        rows = []
        for row in range(self.secrets_table.rowCount()):
            name_widget = self.secrets_table.cellWidget(row, 0)
            placeholder_widget = self.secrets_table.cellWidget(row, 1)
            value_widget = self.secrets_table.cellWidget(row, 2)
            name = str(name_widget.text() if name_widget else "").strip().upper()
            placeholder = str(placeholder_widget.text() if placeholder_widget else "").strip()
            secret_value = str(value_widget.text() if value_widget else "")
            reference = str(name_widget.property("secret_reference") or "") if name_widget else ""
            if not name and not placeholder and not secret_value and not reference:
                continue
            if secret_value:
                reference = protect_secret(secret_value, label=f"Секрет агента {self.id_input.text().strip()}: {name}")
                self._created_secret_refs.append(reference)
            rows.append({
                "name": name,
                "placeholder": placeholder,
                "label": name,
                "reference": reference,
            })
        return rows

    def cleanup_pending_secrets(self) -> None:
        for reference in self._created_secret_refs:
            try:
                delete_secret_reference(reference)
            except Exception:
                pass
        self._created_secret_refs.clear()

    def _validate_and_accept(self) -> None:
        try:
            candidate = {
                "id": self.id_input.text().strip().lower(),
                "name": self.name_input.text().strip(),
                "role": self.role_input.text().strip(),
                "description": self.description_input.text().strip(),
                "instructions": self.instructions_input.toPlainText().strip(),
                "secrets": self._read_secrets(),
                "enabled": self.enabled_input.isChecked(),
            }
            secret_values = [
                unprotect_secret(item["reference"])
                for item in candidate["secrets"] if item.get("reference")
            ]
            validate_agent_public_text(candidate, secret_values)
            missing_secrets = [item["name"] for item in candidate["secrets"] if not item.get("reference")]
            if missing_secrets and candidate["enabled"]:
                candidate["enabled"] = False
                self.enabled_input.setChecked(False)
                QMessageBox.information(
                    self,
                    "Секреты требуют настройки",
                    "Профиль будет сохранён выключенным, потому что на этом компьютере не заданы значения: "
                    + ", ".join(missing_secrets)
                    + ". Введи ключи в таблице секретов и затем включи агента.",
                )
            self.agent_data = normalize_agent_record(candidate)
        except Exception as exc:
            self.cleanup_pending_secrets()
            QMessageBox.warning(self, "Проверь профиль агента", str(exc))
            return
        self.accept()


class AgentsPage(QWidget):
    agentsChanged = Signal()

    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.config = config
        self.theme = "light"
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(12)

        intro = QLabel(
            "Создавай специалистов на одной странице: описание, инструкция, локальный модуль и секреты. "
            "Запуск выполняется только по прямому запросу пользователя."
        )
        intro.setObjectName("PageSubtitle")
        intro.setWordWrap(True)
        root.addWidget(intro)

        self.list_widget = QListWidget()
        self.list_widget.setObjectName("StreamList")
        self.list_widget.setMinimumHeight(230)
        self.list_widget.setSpacing(3)
        self.list_widget.setWordWrap(True)
        self.list_widget.setUniformItemSizes(False)
        self.list_widget.currentRowChanged.connect(self._update_actions)
        root.addWidget(self.list_widget, 1)

        actions = QVBoxLayout()
        actions.setSpacing(6)
        primary_actions = QHBoxLayout()
        primary_actions.setSpacing(6)
        secondary_actions = QHBoxLayout()
        secondary_actions.setSpacing(6)
        self.add_button = QPushButton("Добавить агента")
        self.add_button.setProperty("primary", True)
        self.add_button.clicked.connect(self._add)
        self.edit_button = QPushButton("Изменить")
        self.edit_button.clicked.connect(self._edit)
        self.toggle_button = QPushButton("Отключить")
        self.toggle_button.clicked.connect(self._toggle)
        self.remove_button = QPushButton()
        self.remove_button.setToolTip("Удалить агента")
        self.remove_button.setFixedSize(38, 38)
        self.remove_button.setToolTip("Удалить агента")
        self.remove_button.setAccessibleName("Удалить агента")
        self.remove_button.clicked.connect(self._remove)
        self.open_code_button = QPushButton("Код")
        self.open_code_button.setToolTip("Открыть локальную папку с кодом агента")
        self.open_code_button.setToolTip("Открыть локальную папку с кодом агента")
        self.open_code_button.clicked.connect(self._open_code_folder)
        self.copy_button = QPushButton("Инструкция")
        self.copy_button.setToolTip("Копировать инструкцию агента для диалога")
        self.copy_button.setToolTip("Копировать инструкцию агента для диалога")
        self.copy_button.clicked.connect(self._copy_prompt)
        self.export_button = QPushButton()
        self.export_button.setFixedSize(38, 38)
        self.export_button.setFixedSize(38, 38)
        self.export_button.setToolTip("Экспортировать агента в файл .cagent без ключей и паролей")
        self.export_button.setAccessibleName("Экспорт агента")
        self.export_button.clicked.connect(self._export)
        self.import_button = QPushButton()
        self.import_button.setFixedSize(38, 38)
        self.import_button.setFixedSize(38, 38)
        self.import_button.setToolTip("Импортировать агента из файла .cagent")
        self.import_button.setAccessibleName("Импорт агента")
        self.import_button.clicked.connect(self._import)
        for button in (self.add_button, self.edit_button, self.toggle_button):
            button.setMinimumHeight(38)
            primary_actions.addWidget(button)
        primary_actions.addStretch(1)
        for button in (self.open_code_button, self.copy_button):
            button.setMinimumHeight(38)
            secondary_actions.addWidget(button)
        secondary_actions.addStretch(1)
        for button in (self.remove_button, self.export_button, self.import_button):
            button.setIconSize(QSize(18, 18))
            secondary_actions.addWidget(button)
        actions.addLayout(primary_actions)
        actions.addLayout(secondary_actions)
        root.addLayout(actions)
        self.set_theme(self.theme)

        self.status = QLabel()
        self.status.setObjectName("PageSubtitle")
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        self.sync_status = QLabel()
        self.sync_status.setObjectName("PageSubtitle")
        self.sync_status.setWordWrap(True)
        root.addWidget(self.sync_status)
        self.refresh()


    def set_theme(self, theme: str) -> None:
        """Refresh all icon artwork to preserve contrast in both application themes."""
        self.theme = theme if theme in THEMES else "light"
        palette = THEMES[self.theme]
        icon_root = Path(__file__).resolve().parent / "icons"
        controls = (
            (self.remove_button, "trash.svg", "danger"),
            (self.open_code_button, "folder.svg", "text"),
            (self.copy_button, "file.svg", "accent"),
            (self.export_button, "export.svg", "text"),
            (self.import_button, "import.svg", "text"),
        )
        for button, filename, token in controls:
            button.setIcon(themed_icon(icon_root / filename, self.theme, color=palette[token]))
            button.setIconSize(QSize(18, 18))

    def _cloud_config(self) -> dict:
        return self.config.snapshot().get("cloud_agent", {})

    def _records(self) -> list[dict]:
        return normalize_agent_records(self._cloud_config())

    def refresh(self) -> None:
        selected_id = ""
        current = self.list_widget.currentItem()
        if current is not None:
            selected_id = str(current.data(Qt.ItemDataRole.UserRole) or "")
        self.list_widget.clear()
        try:
            records = self._records()
        except Exception as exc:
            self.status.setText(f"Не удалось прочитать профили агентов: {exc}")
            self._update_actions(-1)
            return
        selected_row = 0
        for index, record in enumerate(records):
            state = "включён" if record["enabled"] else "отключён"
            secret_count = len(record.get("secrets", []))
            missing_count = sum(1 for secret in record.get("secrets", []) if not secret.get("reference"))
            secret_status = f"секретов: {secret_count}"
            if missing_count:
                secret_status += f" · не настроено: {missing_count}"
            item = QListWidgetItem(
                f"{record['name']} · {record['role']}\n"
                f"ID: {record['id']} · {state} · {secret_status}"
            )
            item.setSizeHint(QSize(0, 66))
            item.setData(Qt.ItemDataRole.UserRole, record["id"])
            item.setToolTip(record["description"] or record["instructions"][:500])
            self.list_widget.addItem(item)
            if record["id"] == selected_id:
                selected_row = index
        if records:
            self.list_widget.setCurrentRow(selected_row)
        else:
            self.list_widget.setCurrentRow(-1)
        self.status.setText(
            f"Создано агентов: {len(records)} из 100. Код и ключи остаются в локальной папке приложения; "
            "в общем каталоге доступны только инструкции и список кодовых слов."
            if records else
            "Пока агентов нет. Добавь первого специалиста — локальная папка кода создастся автоматически."
        )
        cloud_config = self._cloud_config()
        installation_id = str(cloud_config.get("installation_id") or "")
        sync_state = str(cloud_config.get("agent_catalog_sync_status") or "pending")
        sync_message = str(cloud_config.get("agent_catalog_sync_message") or "Ожидает первой синхронизации")
        sync_at = str(cloud_config.get("agent_catalog_sync_at") or "")
        state_label = {
            "synced": "Синхронизирован",
            "warning": "Частично синхронизирован",
            "error": "Ошибка синхронизации",
            "pending": "Ожидает синхронизации",
        }.get(sync_state, "Ожидает синхронизации")
        installation_label = installation_id[:8] if installation_id else "не назначена"
        details = f"Установка: {installation_label} · {state_label}. {sync_message}"
        if sync_at:
            details += f" · Последняя публикация: {sync_at}"
        self.sync_status.setText(details)
        self._update_actions(self.list_widget.currentRow())

    def _selected(self) -> dict | None:
        item = self.list_widget.currentItem()
        if item is None:
            return None
        selected_id = str(item.data(Qt.ItemDataRole.UserRole) or "")
        return next((record for record in self._records() if record["id"] == selected_id), None)

    def _update_actions(self, row: int) -> None:
        agent = self._selected() if row >= 0 else None
        enabled = agent is not None
        for control in (self.edit_button, self.remove_button, self.copy_button, self.open_code_button, self.export_button):
            control.setEnabled(enabled)
        self.toggle_button.setEnabled(enabled)
        self.toggle_button.setText("Отключить" if agent and agent["enabled"] else "Включить")
        self.import_button.setEnabled(True)

    @staticmethod
    def _secret_refs(records: list[dict]) -> set[str]:
        return {
            str(secret.get("reference") or "")
            for record in records for secret in record.get("secrets", [])
            if secret.get("reference")
        }

    def _save_records(self, records: list[dict]) -> None:
        previous = self._records()
        normalized = normalize_agent_records({"agents": records})
        for record in normalized:
            ensure_agent_workspace(record["id"])
        from app.core.agents import reconcile_agent_tombstones
        cloud_config = self.config.snapshot().get("cloud_agent", {})
        tombstones = reconcile_agent_tombstones(
            cloud_config.get("agent_tombstones"), previous, normalized,
        )
        self.config.save({"cloud_agent": {
            "agents": normalized,
            "agent_tombstones": tombstones,
        }})
        previous_refs = self._secret_refs(previous)
        current_refs = self._secret_refs(normalized)
        for reference in previous_refs - current_refs:
            try:
                delete_secret_reference(reference)
            except Exception:
                pass
        self.refresh()
        self.agentsChanged.emit()

    def _add(self) -> None:
        dialog = AgentEditDialog(self._cloud_config(), parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            dialog.cleanup_pending_secrets()
            return
        try:
            self._save_records([*self._records(), dialog.agent_data])
            dialog._created_secret_refs.clear()
        except Exception as exc:
            dialog.cleanup_pending_secrets()
            QMessageBox.critical(self, "Не удалось сохранить агента", str(exc))

    def _edit(self) -> None:
        selected = self._selected()
        if selected is None:
            return
        dialog = AgentEditDialog(self._cloud_config(), selected, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            dialog.cleanup_pending_secrets()
            return
        try:
            records = [
                dialog.agent_data if item["id"] == selected["id"] else item
                for item in self._records()
            ]
            self._save_records(records)
            dialog._created_secret_refs.clear()
        except Exception as exc:
            dialog.cleanup_pending_secrets()
            QMessageBox.critical(self, "Не удалось сохранить изменения", str(exc))


    def _export(self) -> None:
        selected = self._selected()
        if selected is None:
            return
        suggested = f"{selected['id']}.cagent"
        filename, _filter = QFileDialog.getSaveFileName(
            self, "Экспорт агента", suggested, "Пакеты агентов (*.cagent)"
        )
        if not filename:
            return
        destination = Path(filename)
        if destination.suffix.lower() != ".cagent":
            destination = destination.with_suffix(".cagent")
        try:
            workspace = ensure_agent_workspace(selected["id"])
            output = export_agent_package(selected, workspace, destination)
            QMessageBox.information(
                self,
                "Экспорт завершён",
                f"Агент «{selected['name']}» сохранён:\n{output}\n\n"
                "Ключи, пароли и локальное хранилище секретов в файл не включены. "
                "На другом компьютере значения секретов нужно будет ввести заново.",
            )
            self.status.setText(f"Агент «{selected['name']}» экспортирован: {output.name}")
        except Exception as exc:
            QMessageBox.warning(self, "Не удалось экспортировать агента", str(exc))

    def _import(self) -> None:
        filename, _filter = QFileDialog.getOpenFileName(
            self, "Импорт агента", "", "Пакеты агентов (*.cagent)"
        )
        if not filename:
            return
        package_path = Path(filename)
        try:
            details = inspect_agent_package(package_path)
        except Exception as exc:
            QMessageBox.warning(self, "Не удалось прочитать пакет агента", str(exc))
            return

        incoming = details["agent"]
        secret_names = [item["name"] for item in incoming.get("secrets", [])]
        warning = QMessageBox(self)
        warning.setIcon(QMessageBox.Icon.Warning)
        warning.setWindowTitle("Импорт локального агента")
        warning.setText(f"Импортировать агента «{incoming['name']}»?")
        warning.setInformativeText(
            f"Файлов: {details['file_count']} · размер: {details['total_bytes']:,} байт\n"
            f"Локальных секретов: {len(secret_names)}"
            + (" (" + ", ".join(secret_names) + ")" if secret_names else "")
            + "\n\nВ пакете находится программный код, который будет исполняться на этом компьютере. "
            "Импортируй файлы только из доверенного источника. Дополнительные зависимости автоматически устанавливаться не будут. "
            "Настоящие ключи и пароли в пакет не входят."
        )
        import_button = warning.addButton("Продолжить импорт", QMessageBox.ButtonRole.AcceptRole)
        warning.addButton("Отмена", QMessageBox.ButtonRole.RejectRole)
        warning.setDefaultButton(import_button)
        warning.exec()
        if warning.clickedButton() != import_button:
            return

        existing = next(
            (item for item in self._records() if item["id"] == incoming["id"]),
            None,
        )
        replace_existing = False
        target_id = incoming["id"]
        preserved_refs: dict[str, str] = {}
        if existing is not None:
            conflict = QMessageBox(self)
            conflict.setIcon(QMessageBox.Icon.Warning)
            conflict.setWindowTitle("Агент с таким ID уже существует")
            conflict.setText(f"ID «{target_id}» уже используется.")
            conflict.setInformativeText(
                "Можно импортировать пакет как отдельную копию или заменить существующего агента. "
                "При замене будут сохранены локальные секреты с совпадающими именами, а старая папка кода будет скопирована в резервную копию."
            )
            copy_button = conflict.addButton("Импортировать копию", QMessageBox.ButtonRole.AcceptRole)
            replace_button = conflict.addButton("Заменить", QMessageBox.ButtonRole.DestructiveRole)
            conflict.addButton("Отмена", QMessageBox.ButtonRole.RejectRole)
            conflict.setDefaultButton(copy_button)
            conflict.exec()
            clicked = conflict.clickedButton()
            if clicked == copy_button:
                base_id = slugify_agent_id(f"{target_id}-copy")
                target_id = base_id
                suffix = 2
                existing_ids = {item["id"] for item in self._records()}
                while target_id in existing_ids or agent_workspace_path(target_id).exists():
                    target_id = slugify_agent_id(f"{base_id[:40]}-{suffix}")
                    suffix += 1
            elif clicked == replace_button:
                replace_existing = True
                preserved_refs = {
                    str(item.get("name") or "").upper(): str(item.get("reference") or "")
                    for item in existing.get("secrets", [])
                    if item.get("name") and item.get("reference")
                }
            else:
                return

        target_folder = agent_workspace_path(target_id)
        rollback_folder: Path | None = None
        backup_folder: Path | None = None
        if replace_existing:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            backup_root = BACKUPS_ROOT / "agents"
            backup_root.mkdir(parents=True, exist_ok=True)
            backup_folder = backup_root / f"{target_id}-{stamp}"
            rollback_folder = target_folder.with_name(f".{target_id}.pre-import-{uuid.uuid4().hex}")
            try:
                if target_folder.exists():
                    if target_folder.is_symlink() or not target_folder.is_dir():
                        raise AgentPackageError("Папка заменяемого агента не является обычной папкой.")
                    if any(item.is_symlink() for item in target_folder.rglob("*")):
                        raise AgentPackageError("В папке заменяемого агента обнаружена символическая ссылка.")
                    shutil.copytree(target_folder, backup_folder)
                    target_folder.rename(rollback_folder)
            except Exception as exc:
                QMessageBox.critical(self, "Не удалось подготовить замену", str(exc))
                return

        installed_folder = False
        try:
            imported = extract_agent_package(
                package_path,
                AGENTS_ROOT,
                agent_id=target_id,
                preserve_secret_refs=preserved_refs,
            )
            installed_folder = True
            current_records = self._records()
            if replace_existing:
                current_records = [item for item in current_records if item["id"] != target_id]
            self._save_records([*current_records, imported])
            if rollback_folder is not None and rollback_folder.exists():
                shutil.rmtree(rollback_folder, ignore_errors=True)
            self.status.setText(f"Агент «{imported['name']}» импортирован.")
            pending = [item["name"] for item in imported.get("secrets", []) if not item.get("reference")]
            if pending:
                QMessageBox.information(
                    self,
                    "Агент импортирован — настрой секреты",
                    f"Профиль и локальный код «{imported['name']}» установлены, но агент выключен.\n\n"
                    "Добавь на этом компьютере следующие значения: " + ", ".join(pending)
                    + ". Открой «Изменить», введи ключи и затем включи агента.",
                )
            else:
                QMessageBox.information(
                    self, "Импорт завершён",
                    f"Агент «{imported['name']}» успешно установлен.",
                )
        except Exception as exc:
            if installed_folder and target_folder.exists():
                shutil.rmtree(target_folder, ignore_errors=True)
            if rollback_folder is not None and rollback_folder.exists():
                try:
                    rollback_folder.rename(target_folder)
                except OSError:
                    QMessageBox.critical(
                        self, "Не удалось восстановить старого агента",
                        f"Импорт завершился ошибкой: {exc}\nСтарая папка сохранена здесь:\n{rollback_folder}",
                    )
                    return
            QMessageBox.critical(self, "Не удалось импортировать агента", str(exc))

    def _toggle(self) -> None:
        selected = self._selected()
        if selected is None:
            return
        if not selected["enabled"]:
            missing = [item["name"] for item in selected.get("secrets", []) if not item.get("reference")]
            if missing:
                QMessageBox.information(
                    self,
                    "Нужно настроить секреты",
                    "Сначала открой редактирование агента и введи значения: " + ", ".join(missing) + ".",
                )
                return
        selected["enabled"] = not selected["enabled"]
        try:
            records = [
                selected if item["id"] == selected["id"] else item
                for item in self._records()
            ]
            self._save_records(records)
        except Exception as exc:
            QMessageBox.critical(self, "Не удалось изменить состояние агента", str(exc))

    def _remove(self) -> None:
        selected = self._selected()
        if selected is None:
            return
        answer = QMessageBox.question(
            self, "Удалить агента?",
            f"Удалить профиль «{selected['name']}» ({selected['id']})?\n"
            "Локальный программный модуль и секреты этого агента также будут удалены. "
            "Уже отправленные задания и завершённые отчёты не изменятся.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            remaining = [item for item in self._records() if item["id"] != selected["id"]]
            self._save_records(remaining)
            # Remove only this profile's local module folder after the catalog/config save.
            folder = agent_workspace_path(selected["id"])
            if folder.exists() and not folder.is_symlink():
                import shutil
                shutil.rmtree(folder)
        except Exception as exc:
            QMessageBox.critical(self, "Не удалось удалить агента", str(exc))

    def _open_code_folder(self) -> None:
        selected = self._selected()
        if selected is None:
            return
        try:
            folder = ensure_agent_workspace(selected["id"])
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
            self.status.setText(
                f"Локальный код агента открыт: {folder}. Файл для редактирования: agent.py. "
                "Этот файл остаётся на этом компьютере и не передаётся в общее хранилище."
            )
        except Exception as exc:
            QMessageBox.warning(self, "Не удалось открыть код агента", str(exc))

    def _copy_prompt(self) -> None:
        selected = self._selected()
        if selected is None:
            return
        cloud = self._cloud_config()
        streams = [
            {
                "id": "main",
                "name": "Основной поток",
                "repository": cloud.get("repository", ""),
            },
            *[
                item for item in (cloud.get("streams") or [])
                if isinstance(item, dict)
            ],
        ]
        try:
            prompt = build_agent_chat_prompt(selected, streams)
            QApplication.clipboard().setText(prompt)
        except Exception as exc:
            QMessageBox.warning(self, "Не удалось подготовить инструкцию", str(exc))
            return
        self.status.setText(
            f"Инструкция агента «{selected['name']}» скопирована. Её можно вставить в нужный диалог с помощником."
        )
