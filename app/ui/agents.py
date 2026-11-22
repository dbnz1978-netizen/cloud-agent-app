from __future__ import annotations

from copy import deepcopy

from PySide6.QtCore import Qt, Signal, QSize
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from app.core.agents import (
    DEFAULT_ALLOWED_TASKS,
    TASK_CATALOG,
    build_agent_chat_prompt,
    normalize_agent_record,
    normalize_agent_records,
    slugify_agent_id,
)


class AgentEditDialog(QDialog):
    """Visual editor for one local specialist profile."""

    def __init__(self, cloud_config: dict, agent: dict | None = None, parent=None):
        super().__init__(parent)
        self.agent = deepcopy(agent or {})
        self.setWindowTitle("Изменение агента" if agent else "Создание агента")
        self.setMinimumSize(720, 720)
        self.resize(860, 880)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self._auto_id = not bool(agent)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)
        intro = QLabel(
            "Настрой роль и инструкции специалиста, выбери операции, которыми он может пользоваться, "
            "и рабочие потоки. Эти ограничения проверяются локально при выполнении заданий."
        )
        intro.setWordWrap(True)
        intro.setObjectName("PageSubtitle")
        root.addWidget(intro)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(2, 4, 8, 8)
        body_layout.setSpacing(12)
        scroll.setWidget(body)
        root.addWidget(scroll, 1)

        identity = QGroupBox("Карточка агента")
        form = QFormLayout(identity)
        form.setContentsMargins(15, 16, 15, 15)
        form.setHorizontalSpacing(16)
        form.setVerticalSpacing(10)
        self.name_input = QLineEdit(str(self.agent.get("name") or ""))
        self.name_input.setPlaceholderText("Например: Специалист по файлам")
        form.addRow("Название", self.name_input)
        self.id_input = QLineEdit(str(self.agent.get("id") or ""))
        self.id_input.setPlaceholderText("Создаётся автоматически из названия")
        self.id_input.setToolTip("Стабильный идентификатор агента. Используется в поле agent_id заданий.")
        form.addRow("ID агента", self.id_input)
        self.role_input = QLineEdit(str(self.agent.get("role") or ""))
        self.role_input.setPlaceholderText("Например: Анализирует файлы и архивы")
        form.addRow("Специализация", self.role_input)
        self.description_input = QLineEdit(str(self.agent.get("description") or ""))
        self.description_input.setPlaceholderText("Кратко: для каких задач предназначен этот агент")
        form.addRow("Описание", self.description_input)
        self.name_input.textChanged.connect(self._suggest_id)
        self.id_input.textEdited.connect(self._lock_id)
        body_layout.addWidget(identity)

        instructions_group = QGroupBox("Инструкции для ChatGPT")
        instructions_layout = QVBoxLayout(instructions_group)
        instructions_layout.setContentsMargins(15, 16, 15, 15)
        self.instructions_input = QTextEdit()
        self.instructions_input.setMinimumHeight(170)
        self.instructions_input.setPlaceholderText(
            "Опиши, как агент должен рассуждать и выполнять поручения: порядок действий, "
            "что проверять, какие результаты возвращать и чего не делать."
        )
        self.instructions_input.setPlainText(str(self.agent.get("instructions") or ""))
        instructions_layout.addWidget(self.instructions_input)
        instructions_note = QLabel(
            "Эти инструкции будут включены в текст, который можно скопировать в ChatGPT. "
            "Cloud Agent отдельно проверит локальные разрешения из следующих разделов."
        )
        instructions_note.setWordWrap(True)
        instructions_note.setObjectName("PageSubtitle")
        instructions_layout.addWidget(instructions_note)
        body_layout.addWidget(instructions_group)

        tools_group = QGroupBox("Разрешённые операции")
        tools_layout = QVBoxLayout(tools_group)
        tools_layout.setContentsMargins(15, 16, 15, 15)
        self.task_checks: dict[str, QCheckBox] = {}
        grid = QGridLayout()
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(8)
        existing_tasks = set(self.agent.get("allowed_tasks", DEFAULT_ALLOWED_TASKS))
        for index, (task_name, (label, description)) in enumerate(TASK_CATALOG.items()):
            checkbox = QCheckBox(label)
            checkbox.setChecked(task_name in existing_tasks)
            checkbox.setToolTip(f"{task_name}\n{description}")
            self.task_checks[task_name] = checkbox
            grid.addWidget(checkbox, index // 2, index % 2)
        tools_layout.addLayout(grid)
        self.allow_python = QCheckBox("Разрешить выполнение произвольного Python-кода")
        self.allow_python.setChecked(bool(self.agent.get("allow_python", False)))
        self.allow_python.setToolTip(
            "Повышенный риск. Такой код может использовать все возможности, которые допускает выбранный режим песочницы. "
            "Разрешение не расширяет ограничения режима песочницы."
        )
        tools_layout.addWidget(self.allow_python)
        python_warning = QLabel(
            "Python — не отдельная безопасная операция: это запуск кода в рамках глобального режима песочницы. "
            "Оставляй выключенным, если агенту достаточно операций из списка выше."
        )
        python_warning.setWordWrap(True)
        python_warning.setObjectName("PageSubtitle")
        tools_layout.addWidget(python_warning)
        body_layout.addWidget(tools_group)

        scope_group = QGroupBox("Доступ к рабочим потокам")
        scope_layout = QVBoxLayout(scope_group)
        scope_layout.setContentsMargins(15, 16, 15, 15)
        self.stream_checks: dict[str, QCheckBox] = {}
        cloud = cloud_config or {}
        streams = [
            {"id": "main", "name": "Основной поток", "repository": cloud.get("repository", "")},
            *[
                {
                    "id": str(item.get("id") or ""),
                    "name": str(item.get("name") or item.get("id") or ""),
                    "site_url": str(item.get("site_url") or ""),
                }
                for item in (cloud.get("streams") or [])
                if isinstance(item, dict) and str(item.get("id") or "").strip()
            ],
        ]
        if "stream_ids" in self.agent:
            selected_streams = set(self.agent.get("stream_ids") or [])
            allow_all_streams = not selected_streams
        else:
            # Least-privilege default: a newly created agent starts on the
            # primary queue only. The user can opt into all streams explicitly.
            selected_streams = {"main"}
            allow_all_streams = False
        self.all_streams_checkbox = QCheckBox("Все рабочие потоки (включая добавленные позднее)")
        self.all_streams_checkbox.setChecked(allow_all_streams)
        scope_layout.addWidget(self.all_streams_checkbox)
        for stream in streams:
            stream_id = str(stream["id"])
            checkbox = QCheckBox(f"{stream['name']} · {stream_id}")
            checkbox.setChecked(not selected_streams or stream_id in selected_streams)
            self.stream_checks[stream_id] = checkbox
            scope_layout.addWidget(checkbox)
        self.all_streams_checkbox.toggled.connect(self._set_stream_checks_enabled)
        self._set_stream_checks_enabled(self.all_streams_checkbox.isChecked())
        body_layout.addWidget(scope_group)

        runtime_group = QGroupBox("Лимиты выполнения")
        runtime_form = QFormLayout(runtime_group)
        runtime_form.setContentsMargins(15, 16, 15, 15)
        self.timeout_input = QSpinBox()
        self.timeout_input.setRange(10, 86400)
        self.timeout_input.setSingleStep(60)
        self.timeout_input.setSuffix(" сек.")
        self.timeout_input.setValue(int(self.agent.get("max_timeout_seconds", 1800)))
        runtime_form.addRow("Максимальное время задания", self.timeout_input)
        self.enabled_input = QCheckBox("Агент включён и может принимать задания")
        self.enabled_input.setChecked(bool(self.agent.get("enabled", True)))
        runtime_form.addRow("Состояние", self.enabled_input)
        body_layout.addWidget(runtime_group)
        body_layout.addStretch(1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("Сохранить агента")
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _suggest_id(self, name: str) -> None:
        if self._auto_id:
            self.id_input.setText(slugify_agent_id(name))

    def _lock_id(self, _text: str) -> None:
        self._auto_id = False

    def _set_stream_checks_enabled(self, all_enabled: bool) -> None:
        for checkbox in self.stream_checks.values():
            checkbox.setEnabled(not all_enabled)

    def _validate_and_accept(self) -> None:
        selected_tasks = [name for name, checkbox in self.task_checks.items() if checkbox.isChecked()]
        if not selected_tasks and not self.allow_python.isChecked():
            QMessageBox.warning(
                self, "Не выбраны операции",
                "Разреши хотя бы одну операцию или отдельно включи выполнение Python-кода.",
            )
            return
        if self.all_streams_checkbox.isChecked():
            stream_ids = []
        else:
            stream_ids = [name for name, checkbox in self.stream_checks.items() if checkbox.isChecked()]
            if not stream_ids:
                QMessageBox.warning(self, "Рабочие потоки", "Выбери хотя бы один поток или включи доступ ко всем потокам.")
                return
        candidate = {
            "id": self.id_input.text().strip().lower(),
            "name": self.name_input.text().strip(),
            "role": self.role_input.text().strip(),
            "description": self.description_input.text().strip(),
            "instructions": self.instructions_input.toPlainText().strip(),
            "allowed_tasks": selected_tasks,
            "allow_python": self.allow_python.isChecked(),
            "stream_ids": stream_ids,
            "max_timeout_seconds": self.timeout_input.value(),
            "enabled": self.enabled_input.isChecked(),
        }
        try:
            self.agent_data = normalize_agent_record(candidate)
        except ValueError as exc:
            QMessageBox.warning(self, "Проверь настройки агента", str(exc))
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
            "Создавай специализированные профили для разных задач. У каждого профиля свои инструкции, "
            "разрешённые операции и рабочие потоки. Инструкция копируется в ChatGPT, а ограничения проверяет "
            "локальный Cloud Agent при получении задания."
        )
        intro.setObjectName("PageSubtitle")
        intro.setWordWrap(True)
        root.addWidget(intro)

        security = QGroupBox("Как работают агенты")
        security_layout = QVBoxLayout(security)
        security_layout.setContentsMargins(15, 13, 15, 13)
        security_layout.addWidget(QLabel(
            "Модель выбирается на стороне ChatGPT. Cloud Agent не отправляет запросы к языковой модели, "
            "а применяет agent_id, разрешённые операции, доступ к потокам и временной лимит задания."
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
            stream_text = "все потоки" if not record["stream_ids"] else ", ".join(record["stream_ids"])
            operation_count = len(record["allowed_tasks"])
            python_text = " · Python разрешён" if record["allow_python"] else ""
            item = QListWidgetItem(
                f"{record['name']}  ·  {record['role']}\n"
                f"ID: {record['id']}  ·  {status}  ·  операций: {operation_count}{python_text}  ·  потоки: {stream_text}"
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
