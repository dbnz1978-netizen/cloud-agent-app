from __future__ import annotations

from copy import deepcopy

from PySide6.QtCore import Qt, Signal, QSize, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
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
    QTableWidgetItem,
    QHeaderView,
)

from app.core.agents import (
    build_agent_chat_prompt,
    normalize_agent_record,
    normalize_agent_records,
    slugify_agent_id,
)
from app.core.agent_workspace import ensure_agent_workspace, agent_workspace_path
from app.core.secret_store import protect_secret, delete_secret_reference


class AgentEditDialog(QDialog):
    """Single-page agent editor for profile, instructions and local secrets."""

    def __init__(self, cloud_config: dict, agent: dict | None = None, parent=None):
        super().__init__(parent)
        self.agent = deepcopy(agent or {})
        self.setWindowTitle("Изменение агента" if agent else "Создание агента")
        self.setMinimumSize(780, 820)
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

        intro = QLabel(
            "На этой странице задаются роль агента, инструкция и его локальные секреты. "
            "Настоящие ключи не публикуются в GitHub и не передаются ChatGPT."
        )
        intro.setWordWrap(True)
        intro.setObjectName("PageSubtitle")
        root.addWidget(intro)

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
        root.addWidget(identity)

        instructions_group = QGroupBox("Инструкция для ChatGPT")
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
            "Эта инструкция и перечень кодовых слов попадут в каталог GitHub. "
            "Значения API-ключей и паролей в каталог не попадают."
        )
        note.setWordWrap(True)
        note.setObjectName("PageSubtitle")
        instructions_layout.addWidget(note)
        root.addWidget(instructions_group, 1)

        secrets_group = QGroupBox("Секреты агента — только на этом компьютере")
        secrets_layout = QVBoxLayout(secrets_group)
        secrets_layout.setContentsMargins(15, 16, 15, 15)
        self.secrets_table = QTableWidget(0, 3)
        self.secrets_table.setHorizontalHeaderLabels(["Имя секрета", "Кодовое слово в инструкции", "Значение ключа"])
        self.secrets_table.verticalHeader().setVisible(False)
        self.secrets_table.setAlternatingRowColors(True)
        self.secrets_table.setMinimumHeight(150)
        self.secrets_table.setWordWrap(True)
        self.secrets_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.secrets_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.secrets_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        secrets_layout.addWidget(self.secrets_table)
        secret_actions = QHBoxLayout()
        add_secret = QPushButton("Добавить секрет")
        add_secret.clicked.connect(self._add_secret_row)
        secret_actions.addWidget(add_secret)
        secret_actions.addStretch(1)
        secrets_layout.addLayout(secret_actions)
        secret_note = QLabel(
            "Имя вводи латинскими заглавными буквами, например DEEPSEEK_API_KEY. "
            "Кодовое слово создаётся автоматически. При редактировании оставь поле значения пустым, "
            "чтобы сохранить уже записанный ключ."
        )
        secret_note.setWordWrap(True)
        secret_note.setObjectName("PageSubtitle")
        secrets_layout.addWidget(secret_note)
        root.addWidget(secrets_group)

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

    def _add_secret_row(self, *, name: str = "", placeholder: str = "", reference: str = "") -> None:
        row = self.secrets_table.rowCount()
        self.secrets_table.insertRow(row)
        name_input = QLineEdit(name)
        name_input.setPlaceholderText("DEEPSEEK_API_KEY")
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
        remove_button = QPushButton("Удалить")
        remove_button.clicked.connect(lambda _checked=False, target=row: self._remove_secret_row(target))
        self.secrets_table.setCellWidget(row, 0, name_input)
        self.secrets_table.setCellWidget(row, 1, placeholder_input)
        self.secrets_table.setCellWidget(row, 2, value_input)
        self.secrets_table.setItem(row, 0, QTableWidgetItem())
        self.secrets_table.setItem(row, 1, QTableWidgetItem())
        self.secrets_table.setItem(row, 2, QTableWidgetItem())
        self.secrets_table.item(row, 0).setData(Qt.ItemDataRole.UserRole, reference)
        self.secrets_table.setRowHeight(row, 48)
        name_input.textChanged.connect(lambda value, target=row: self._suggest_placeholder(target, value))
        if name:
            self._suggest_placeholder(row, name)

    def _suggest_placeholder(self, row: int, name: str) -> None:
        if row >= self.secrets_table.rowCount():
            return
        placeholder = self.secrets_table.cellWidget(row, 1)
        if placeholder is None or placeholder.isReadOnly():
            return
        normalized = "".join(ch for ch in str(name).upper() if ch.isalnum() or ch == "_")
        placeholder.setText("{{" + normalized + "}}" if normalized else "")

    def _remove_secret_row(self, row: int) -> None:
        if 0 <= row < self.secrets_table.rowCount():
            self.secrets_table.removeRow(row)
            # Reconnect row-indexed remove buttons after the table shifts.
            for current in range(self.secrets_table.rowCount()):
                button = self.secrets_table.cellWidget(current, 2)
                if isinstance(button, QPushButton):
                    button.clicked.disconnect()
            for current in range(self.secrets_table.rowCount()):
                value_widget = self.secrets_table.cellWidget(current, 2)
                if value_widget is None:
                    continue
                # The delete control is stored as a cell widget in the last column only
                # when using the compact row layout below; all active rows remain editable.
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
            item = self.secrets_table.item(row, 0)
            reference = str(item.data(Qt.ItemDataRole.UserRole) or "") if item else ""
            if not name and not placeholder and not secret_value and not reference:
                continue
            if secret_value:
                reference = protect_secret(secret_value, label=f"Секрет агента {self.id_input.text().strip()}: {name}")
                self._created_secret_refs.append(reference)
            if not reference:
                raise ValueError(f"Для секрета {name or 'без имени'} нужно ввести значение.")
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
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(12)

        intro = QLabel(
            "Создавай агентов на одной странице: описание, инструкция, локальный Python-код и секреты. "
            "ChatGPT запускает их только по прямому запросу пользователя."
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

        actions = QHBoxLayout()
        self.add_button = QPushButton("Добавить агента")
        self.add_button.setProperty("primary", True)
        self.add_button.clicked.connect(self._add)
        self.edit_button = QPushButton("Изменить")
        self.edit_button.clicked.connect(self._edit)
        self.toggle_button = QPushButton("Отключить")
        self.toggle_button.clicked.connect(self._toggle)
        self.remove_button = QPushButton("Удалить")
        self.remove_button.clicked.connect(self._remove)
        self.open_code_button = QPushButton("Открыть код агента")
        self.open_code_button.clicked.connect(self._open_code_folder)
        self.copy_button = QPushButton("Копировать инструкцию")
        self.copy_button.clicked.connect(self._copy_prompt)
        for button in (self.add_button, self.edit_button, self.toggle_button, self.remove_button, self.open_code_button, self.copy_button):
            actions.addWidget(button)
        actions.addStretch(1)
        root.addLayout(actions)

        self.status = QLabel()
        self.status.setObjectName("PageSubtitle")
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        self.refresh()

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
            item = QListWidgetItem(
                f"{record['name']} · {record['role']}\n"
                f"ID: {record['id']} · {state} · секретов: {secret_count}"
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
            "в GitHub публикуются только инструкции и список кодовых слов."
            if records else
            "Пока агентов нет. Добавь первого специалиста — локальная папка кода создастся автоматически."
        )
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
        for control in (self.edit_button, self.remove_button, self.copy_button, self.open_code_button):
            control.setEnabled(enabled)
        self.toggle_button.setEnabled(enabled)
        self.toggle_button.setText("Отключить" if agent and agent["enabled"] else "Включить")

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
        self.config.save({"cloud_agent": {"agents": normalized}})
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

    def _toggle(self) -> None:
        selected = self._selected()
        if selected is None:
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
            "Локальный Python-код и секреты этого агента также будут удалены. "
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
                "Этот файл не публикуется в GitHub."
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
            f"Инструкция агента «{selected['name']}» скопирована. Вставь её в нужный диалог ChatGPT."
        )
