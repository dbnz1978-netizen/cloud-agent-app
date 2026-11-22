from __future__ import annotations

from copy import deepcopy

from PySide6.QtCore import Qt, Signal, QSize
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
)

from app.core.agents import (
    build_agent_chat_prompt,
    normalize_agent_record,
    normalize_agent_records,
    slugify_agent_id,
)


class AgentEditDialog(QDialog):
    """Compact editor for an unrestricted specialist profile."""

    def __init__(self, cloud_config: dict, agent: dict | None = None, parent=None):
        super().__init__(parent)
        self.agent = deepcopy(agent or {})
        self.setWindowTitle("Изменение агента" if agent else "Создание агента")
        self.setMinimumSize(650, 600)
        self.resize(760, 720)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self._auto_id = not bool(agent)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        intro = QLabel(
            "Определи специализацию и инструкции агента. Отдельные ограничения на операции и рабочие потоки "
            "не задаются: агент использует все возможности, доступные основному ИИ и Cloud Agent."
        )
        intro.setWordWrap(True)
        intro.setObjectName("PageSubtitle")
        root.addWidget(intro)

        identity = QGroupBox("Профиль специалиста")
        form = QFormLayout(identity)
        form.setContentsMargins(15, 16, 15, 15)
        form.setHorizontalSpacing(16)
        form.setVerticalSpacing(10)

        self.name_input = QLineEdit(str(self.agent.get("name") or ""))
        self.name_input.setPlaceholderText("Например: Специалист по сайтам")
        form.addRow("Название", self.name_input)

        self.id_input = QLineEdit(str(self.agent.get("id") or ""))
        self.id_input.setPlaceholderText("Создаётся автоматически из названия")
        self.id_input.setToolTip("Внутренний идентификатор профиля. Создаётся автоматически.")
        form.addRow("ID", self.id_input)

        self.role_input = QLineEdit(str(self.agent.get("role") or ""))
        self.role_input.setPlaceholderText("Например: Разработка и обслуживание сайтов")
        form.addRow("Специализация", self.role_input)

        self.description_input = QLineEdit(str(self.agent.get("description") or ""))
        self.description_input.setPlaceholderText("Краткое описание задач специалиста")
        form.addRow("Описание", self.description_input)

        self.enabled_input = QCheckBox("Агент включён")
        self.enabled_input.setChecked(bool(self.agent.get("enabled", True)))
        form.addRow("Состояние", self.enabled_input)

        self.name_input.textChanged.connect(self._suggest_id)
        self.id_input.textEdited.connect(self._lock_id)
        root.addWidget(identity)

        instructions_group = QGroupBox("Инструкции для агента")
        instructions_layout = QVBoxLayout(instructions_group)
        instructions_layout.setContentsMargins(15, 16, 15, 15)

        self.instructions_input = QTextEdit()
        self.instructions_input.setMinimumHeight(240)
        self.instructions_input.setPlaceholderText(
            "Подробно опиши специализацию, порядок работы, требования к качеству, "
            "как проверять результат и в каком виде отчитываться основному ИИ."
        )
        self.instructions_input.setPlainText(str(self.agent.get("instructions") or ""))
        instructions_layout.addWidget(self.instructions_input)

        instructions_note = QLabel(
            "Эти инструкции будут добавлены к поручениям основного ИИ. Все доступные приложению инструменты "
            "и рабочие потоки остаются доступны без отдельных переключателей в профиле."
        )
        instructions_note.setWordWrap(True)
        instructions_note.setObjectName("PageSubtitle")
        instructions_layout.addWidget(instructions_note)
        root.addWidget(instructions_group, 1)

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

    def _validate_and_accept(self) -> None:
        candidate = {
            "id": self.id_input.text().strip().lower(),
            "name": self.name_input.text().strip(),
            "role": self.role_input.text().strip(),
            "description": self.description_input.text().strip(),
            "instructions": self.instructions_input.toPlainText().strip(),
            "enabled": self.enabled_input.isChecked(),
        }
        try:
            self.agent_data = normalize_agent_record(candidate)
        except ValueError as exc:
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
            "Создавай собственных специалистов с отдельными ролями и инструкциями. Все агенты используют "
            "возможности основного ИИ и Cloud Agent без персональных списков разрешённых операций и потоков."
        )
        intro.setObjectName("PageSubtitle")
        intro.setWordWrap(True)
        root.addWidget(intro)

        security = QGroupBox("Как работают агенты")
        security_layout = QVBoxLayout(security)
        security_layout.setContentsMargins(15, 13, 15, 13)
        security_layout.addWidget(QLabel(
            "Модель и основной диалог выбираются в ChatGPT. Агент выполняет поручения основного ИИ "
            "и использует все функции и рабочие потоки, доступные Cloud Agent. Общие ограничения "
            "песочницы, Windows и подключённых сервисов одинаковы для всех агентов."
        ))
        root.addWidget(security)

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
        self.copy_button = QPushButton("Копировать инструкцию")
        self.copy_button.clicked.connect(self._copy_prompt)
        for button in (self.add_button, self.edit_button, self.toggle_button, self.remove_button, self.copy_button):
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
            status = "включён" if record["enabled"] else "отключён"
            item = QListWidgetItem(
                f"{record['name']}  ·  {record['role']}\n"
                f"ID: {record['id']}  ·  {status}"
            )
            item.setSizeHint(QSize(0, 62))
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
            f"Создано агентов: {len(records)} из 100. Профили сохраняются в папке приложения и переносятся вместе с ней."
            if records else
            "Пока нет ни одного агента. Нажми «Добавить агента», чтобы создать первый профиль."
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
        for control in (self.edit_button, self.remove_button, self.copy_button):
            control.setEnabled(enabled)
        self.toggle_button.setEnabled(enabled)
        self.toggle_button.setText("Отключить" if agent and agent["enabled"] else "Включить")

    def _save_records(self, records: list[dict]) -> None:
        normalized = normalize_agent_records({"agents": records})
        self.config.save({"cloud_agent": {"agents": normalized}})
        self.refresh()
        self.agentsChanged.emit()

    def _add(self) -> None:
        dialog = AgentEditDialog(self._cloud_config(), parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            self._save_records([*self._records(), dialog.agent_data])
        except Exception as exc:
            QMessageBox.critical(self, "Не удалось сохранить агента", str(exc))

    def _edit(self) -> None:
        selected = self._selected()
        if selected is None:
            return
        dialog = AgentEditDialog(self._cloud_config(), selected, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            records = [
                dialog.agent_data if item["id"] == selected["id"] else item
                for item in self._records()
            ]
            self._save_records(records)
        except Exception as exc:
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
            "Уже созданные задания и результаты в рабочем хранилище не изменятся.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self._save_records([item for item in self._records() if item["id"] != selected["id"]])
        except Exception as exc:
            QMessageBox.critical(self, "Не удалось удалить агента", str(exc))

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
