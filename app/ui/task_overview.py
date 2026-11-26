from __future__ import annotations

import time
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)


class ActiveTasksTable(QWidget):
    """Live view of queued, running and unresolved Cloud Agent jobs."""

    actionRequested = Signal(str, str, str)
    countsChanged = Signal(object)

    HEADERS = (
        "Поток / репозиторий",
        "Задание",
        "Состояние",
        "Прогресс",
        "Передача данных",
        "Время",
        "Действия",
    )

    def __init__(self, parent=None):
        super().__init__(parent)
        self._tasks: dict[str, dict[str, Any]] = {}
        self._visible_records: list[dict[str, Any]] = []
        self.setObjectName("ActiveTasksPanel")
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        header = QHBoxLayout()
        title = QLabel("Активные задания")
        title.setObjectName("CardTitle")
        header.addWidget(title)
        header.addStretch(1)
        self.legend = QLabel("● В работе    ● В очереди    ● Требуют внимания")
        self.legend.setObjectName("TaskTableLegend")
        header.addWidget(self.legend)
        root.addLayout(header)

        self.table = QTableWidget(0, len(self.HEADERS), self)
        self.table.setObjectName("ActiveTaskTable")
        self.table.setHorizontalHeaderLabels(list(self.HEADERS))
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(True)
        self.table.setShowGrid(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.table.setMinimumHeight(190)
        self.table.setMaximumHeight(420)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        header_view = self.table.horizontalHeader()
        header_view.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header_view.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header_view.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header_view.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header_view.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        header_view.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        header_view.setSectionResizeMode(6, QHeaderView.ResizeMode.ResizeToContents)
        self.table.setColumnWidth(0, 155)
        self.table.setColumnWidth(1, 170)
        root.addWidget(self.table)

        self.empty_label = QLabel("Сейчас активных и требующих внимания заданий нет")
        self.empty_label.setObjectName("TaskTableEmpty")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.setMinimumHeight(48)
        root.addWidget(self.empty_label)
        self.refresh()

    @staticmethod
    def _key(stream_id: str, job_id: str) -> str:
        return f"{stream_id}::{job_id}"

    @staticmethod
    def _format_bytes(value: int) -> str:
        amount = max(0, int(value))
        return f"{amount / (1024 * 1024):.2f} МБ".replace(".", ",")

    @staticmethod
    def _format_elapsed(seconds: float) -> str:
        total = max(0, int(seconds))
        hours, remainder = divmod(total, 3600)
        minutes, secs = divmod(remainder, 60)
        if hours:
            return f"{hours:02d}:{minutes:02d}:{secs:02d}"
        return f"{minutes:02d}:{secs:02d}"

    def clear(self) -> None:
        self._tasks.clear()
        self.refresh()

    def remove_local(self, stream_id: str, job_id: str) -> None:
        self._tasks.pop(self._key(stream_id, job_id), None)
        self.refresh()

    def apply_event(self, event: dict) -> None:
        if not isinstance(event, dict):
            return
        kind = str(event.get("event") or "")
        stream_id = str(event.get("stream_id") or "")
        job_id = str(event.get("job_id") or "")
        if kind == "connections":
            self.countsChanged.emit(self.counts())
            return
        if not stream_id or not job_id:
            return
        key = self._key(stream_id, job_id)
        if kind in {"completed", "removed"}:
            self._tasks.pop(key, None)
            self.refresh()
            return
        if kind not in {
            "queued", "started", "progress", "heartbeat", "cancel_requested",
            "failed", "cancelled", "attention",
        }:
            return

        now = time.monotonic()
        current = self._tasks.get(key, {})
        previous_state = str(current.get("state") or "")
        if kind == "queued" and previous_state in {
            "running", "downloading", "uploading", "cancelling", "failed", "cancelled", "attention",
        }:
            # Queue polling is repeated every few seconds; it must never downgrade
            # an already claimed task to queued.
            current.update({
                "stream_name": event.get("stream_name", current.get("stream_name", "")),
                "repository": event.get("repository", current.get("repository", "")),
                "branch": event.get("branch", current.get("branch", "")),
            })
            current["last_seen"] = now
            self._tasks[key] = current
            return

        record = dict(current)
        record.update({
            "stream_id": stream_id,
            "job_id": job_id,
            "stream_name": str(event.get("stream_name") or record.get("stream_name") or stream_id),
            "repository": str(event.get("repository") or record.get("repository") or ""),
            "branch": str(event.get("branch") or record.get("branch") or "main"),
            "title": str(event.get("title") or record.get("title") or job_id),
            "stage": str(event.get("stage") or record.get("stage") or ""),
            "detail": str(event.get("detail") or record.get("detail") or ""),
            "last_seen": now,
        })
        if kind == "queued":
            record.setdefault("queued_at_monotonic", now)
            record["state"] = "queued"
            record["local_active"] = False
        elif kind == "started":
            record["state"] = "running"
            record["started_at_monotonic"] = now
            record["last_activity_monotonic"] = now
            record["local_active"] = True
        elif kind == "progress":
            record["state"] = str(event.get("state") or "running")
            record["last_activity_monotonic"] = now
            record["local_active"] = bool(event.get("local_active", True))
            current_bytes = max(0, int(event.get("current_bytes") or 0))
            previous_bytes = int(record.get("current_bytes") or 0)
            previous_sample = record.get("transfer_sample_monotonic")
            previous_direction = str(record.get("direction") or "")
            direction = str(event.get("direction") or "")
            previous_time = float(previous_sample or now)
            elapsed = max(0.001, now - previous_time)
            if previous_sample is None or previous_direction != direction or current_bytes < previous_bytes:
                # Establish a fresh baseline when a transfer starts or changes direction.
                record["speed_bps"] = 0.0
            else:
                record["speed_bps"] = (current_bytes - previous_bytes) / elapsed
            record["transfer_sample_monotonic"] = now
            record["current_bytes"] = current_bytes
            record["total_bytes"] = max(0, int(event.get("total_bytes") or 0))
            record["direction"] = direction
        elif kind == "heartbeat":
            record["state"] = str(event.get("state") or "running")
            record["last_activity_monotonic"] = now
            record["local_active"] = bool(event.get("local_active", True))
        elif kind == "cancel_requested":
            record["state"] = "cancelling"
            record["last_activity_monotonic"] = now
            record["local_active"] = True
        elif kind in {"failed", "cancelled"}:
            record["state"] = kind
            record["local_active"] = False
            record["last_activity_monotonic"] = now
            record["retry_available"] = bool(event.get("retry_available", True))
        elif kind == "attention":
            record["state"] = "attention"
            record["local_active"] = bool(event.get("local_active", False))
            record["last_activity_monotonic"] = now
            record["retry_available"] = bool(event.get("retry_available", False))
        for key_name in ("retry_parent", "attempt_of", "safe_to_retry", "worker_session_id", "can_reset"):
            if key_name in event:
                record[key_name] = event[key_name]
        self._tasks[key] = record
        self.refresh()

    def counts(self) -> dict[str, int]:
        now = time.monotonic()
        queued = running = attention = 0
        for record in self._tasks.values():
            state = str(record.get("state") or "")
            if state == "queued":
                queued += 1
            elif state in {"running", "downloading", "uploading", "cancelling"}:
                last = float(record.get("last_activity_monotonic") or now)
                if record.get("local_active") and now - last > 90:
                    attention += 1
                else:
                    running += 1
            elif state in {"attention", "failed", "cancelled"}:
                attention += 1
        return {"active": len(self._tasks), "queued": queued, "running": running, "attention": attention}

    def refresh(self) -> None:
        records = list(self._tasks.values())
        records.sort(key=lambda item: (
            0 if item.get("state") in {"attention", "failed", "cancelled"} else
            1 if item.get("state") in {"running", "downloading", "uploading", "cancelling"} else 2,
            float(item.get("started_at_monotonic") or item.get("queued_at_monotonic") or 0),
        ))
        self._visible_records = records
        self.table.setRowCount(len(records))
        now = time.monotonic()
        for row, record in enumerate(records):
            self._set_cell(row, 0, self._flow_widget(record))
            self._set_cell(row, 1, self._task_widget(record))
            self._set_cell(row, 2, self._status_widget(record, now))
            self._set_cell(row, 3, self._progress_widget(record))
            self._set_cell(row, 4, self._transfer_widget(record))
            self._set_cell(row, 5, self._elapsed_widget(record, now))
            self._set_cell(row, 6, self._actions_widget(record, now))
            self.table.setRowHeight(
                row,
                76 if record.get("state") in {"failed", "cancelled", "attention"} else
                66 if record.get("state") in {"downloading", "uploading"} else 54,
            )
        has_rows = bool(records)
        self.table.setVisible(has_rows)
        self.empty_label.setVisible(not has_rows)
        self.empty_label.setText(
            "Сейчас активных и требующих внимания заданий нет" if not has_rows else ""
        )
        self.countsChanged.emit(self.counts())

    def _set_cell(self, row: int, column: int, widget: QWidget) -> None:
        self.table.setCellWidget(row, column, widget)

    @staticmethod
    def _cell_box() -> tuple[QWidget, QVBoxLayout]:
        box = QWidget()
        layout = QVBoxLayout(box)
        layout.setContentsMargins(7, 4, 7, 4)
        layout.setSpacing(2)
        return box, layout

    def _flow_widget(self, record: dict) -> QWidget:
        box, layout = self._cell_box()
        name = QLabel(str(record.get("stream_name") or "Поток"))
        name.setStyleSheet("font-weight: 650;")
        name.setWordWrap(True)
        repository = str(record.get("repository") or "")
        branch = str(record.get("branch") or "")
        details = QLabel(f"{repository} · {branch}" if repository else branch)
        details.setObjectName("BrandSubtitle")
        details.setWordWrap(True)
        layout.addWidget(name)
        layout.addWidget(details)
        return box

    def _task_widget(self, record: dict) -> QWidget:
        box, layout = self._cell_box()
        title = QLabel(str(record.get("title") or record.get("job_id") or "Задание"))
        title.setStyleSheet("font-weight: 600;")
        title.setWordWrap(True)
        task_id = QLabel(str(record.get("job_id") or ""))
        task_id.setObjectName("BrandSubtitle")
        task_id.setText(task_id.text()[:14])
        layout.addWidget(title)
        layout.addWidget(task_id)
        return box

    def _effective_state(self, record: dict, now: float) -> tuple[str, str, str]:
        state = str(record.get("state") or "")
        if state in {"running", "downloading", "uploading", "cancelling"}:
            last = float(record.get("last_activity_monotonic") or now)
            if record.get("local_active") and now - last > 90:
                return "attention", "Нет подтверждения активности", "warning"
        labels = {
            "queued": ("В очереди", "info"),
            "running": ("Выполняется", "success"),
            "downloading": ("Получение файлов", "info"),
            "uploading": ("Передача результатов", "info"),
            "cancelling": ("Останавливается", "warning"),
            "attention": ("Требует внимания", "warning"),
            "failed": ("Ошибка", "danger"),
            "cancelled": ("Остановлено", "muted"),
        }
        label, tone = labels.get(state, ("Проверяется", "warning"))
        return state, label, tone

    def _status_widget(self, record: dict, now: float) -> QWidget:
        box, layout = self._cell_box()
        state, text, tone = self._effective_state(record, now)
        colors = {
            "success": "#16834A", "info": "#2563EB", "warning": "#B7791F",
            "danger": "#C13C42", "muted": "#78869A",
        }
        badge = QLabel(text)
        badge.setStyleSheet(f"font-weight: 700; color: {colors[tone]};")
        badge.setWordWrap(True)
        detail = QLabel(str(record.get("stage") or record.get("detail") or ""))
        detail.setObjectName("BrandSubtitle")
        detail.setWordWrap(True)
        layout.addWidget(badge)
        layout.addWidget(detail)
        box.setProperty("taskEffectiveState", state)
        return box

    def _progress_widget(self, record: dict) -> QWidget:
        box, layout = self._cell_box()
        state = str(record.get("state") or "")
        current = max(0, int(record.get("current_bytes") or 0))
        total = max(0, int(record.get("total_bytes") or 0))
        bar = QProgressBar()
        bar.setTextVisible(False)
        bar.setFixedHeight(8)
        if total > 0 and state in {"downloading", "uploading"}:
            bar.setRange(0, 1000)
            bar.setValue(min(1000, int(current * 1000 / total)))
            value = QLabel(f"{min(100, int(current * 100 / total))}%")
        elif state in {"running", "cancelling", "downloading", "uploading"}:
            bar.setRange(0, 0)
            value = QLabel("Передача" if state in {"downloading", "uploading"} else "Работает")
        else:
            bar.setRange(0, 100)
            bar.setValue(0)
            bar.hide()
            value = QLabel("—")
        value.setObjectName("BrandSubtitle")
        layout.addWidget(bar)
        layout.addWidget(value)
        return box

    def _transfer_widget(self, record: dict) -> QWidget:
        box, layout = self._cell_box()
        current = max(0, int(record.get("current_bytes") or 0))
        total = max(0, int(record.get("total_bytes") or 0))
        direction = str(record.get("direction") or "")
        speed = max(0.0, float(record.get("speed_bps") or 0))
        if direction == "download":
            verb = "Получено"
        elif direction == "upload":
            verb = "Отправлено"
        else:
            verb = ""
        if direction and total:
            amount = QLabel(f"{verb}: {self._format_bytes(current)} / {self._format_bytes(total)}")
            rate = QLabel(f"{speed / (1024 * 1024):.1f} МБ/с".replace(".", ","))
            rate.setObjectName("BrandSubtitle")
            layout.addWidget(amount)
            layout.addWidget(rate)
            if record.get("detail"):
                detail_text = str(record.get("detail"))
                if " · " in detail_text:
                    detail_text = detail_text.split(" · ", 1)[0]
                detail = QLabel(detail_text[:32])
                detail.setObjectName("BrandSubtitle")
                detail.setWordWrap(True)
                layout.addWidget(detail)
        elif direction:
            amount = QLabel(f"{verb}: {self._format_bytes(current)}")
            rate = QLabel(f"{speed / (1024 * 1024):.1f} МБ/с".replace(".", ","))
            rate.setObjectName("BrandSubtitle")
            layout.addWidget(amount)
            layout.addWidget(rate)
            if record.get("detail"):
                detail_text = str(record.get("detail"))
                if " · " in detail_text:
                    detail_text = detail_text.split(" · ", 1)[0]
                detail = QLabel(detail_text[:32])
                detail.setObjectName("BrandSubtitle")
                detail.setWordWrap(True)
                layout.addWidget(detail)
        else:
            label = QLabel("—")
            label.setObjectName("BrandSubtitle")
            layout.addWidget(label)
        return box

    def _elapsed_widget(self, record: dict, now: float) -> QWidget:
        box, layout = self._cell_box()
        started = record.get("started_at_monotonic")
        queued = record.get("queued_at_monotonic")
        base_value = started if started is not None else queued
        base = float(base_value) if base_value is not None else None
        label = QLabel(self._format_elapsed(now - base) if base is not None else "—")
        label.setStyleSheet("font-weight: 650;")
        hint = QLabel(
            "ожидание" if started is None and queued is not None else
            "в работе" if started is not None else "после перезапуска"
        )
        hint.setObjectName("BrandSubtitle")
        layout.addWidget(label)
        layout.addWidget(hint)
        box.elapsed_label = label
        box.elapsed_hint = hint
        box.elapsed_base = base
        return box

    def tick(self) -> None:
        """Refresh elapsed clocks and stale badges without restarting progress animations."""
        now = time.monotonic()
        for row, record in enumerate(self._visible_records):
            elapsed = self.table.cellWidget(row, 5)
            if elapsed is not None and hasattr(elapsed, "elapsed_label"):
                if elapsed.elapsed_base is not None:
                    elapsed.elapsed_label.setText(
                        self._format_elapsed(now - float(elapsed.elapsed_base))
                    )
            state, _label, _tone = self._effective_state(record, now)
            current_state = self.table.cellWidget(row, 2)
            rendered = current_state.property("taskEffectiveState") if current_state else None
            if rendered != state:
                self.table.setCellWidget(row, 2, self._status_widget(record, now))
                self.table.cellWidget(row, 2).setProperty("taskEffectiveState", state)
                self.table.setCellWidget(row, 6, self._actions_widget(record, now))
        self.countsChanged.emit(self.counts())

    def _actions_widget(self, record: dict, now: float) -> QWidget:
        cell = QWidget()
        layout = QVBoxLayout(cell)
        layout.setContentsMargins(3, 3, 3, 3)
        layout.setSpacing(3)
        state, _label, _tone = self._effective_state(record, now)
        stream_id = str(record.get("stream_id") or "")
        job_id = str(record.get("job_id") or "")
        local_active = bool(record.get("local_active"))
        actions: list[tuple[str, str, str]] = []
        if state == "queued":
            actions.append(("remove", "Удалить", "Удалить только запись из inbox после проверки, что она не выполняется"))
        elif state in {"running", "downloading", "uploading", "cancelling"}:
            actions.append(("cancel", "Остановить", "Остановить только это задание"))
        elif state == "attention":
            actions.append(("inspect", "Проверить", "Сверить running/inbox/completed в GitHub; файлы не изменяются"))
            if local_active:
                actions.append(("cancel", "Остановить", "Остановить локальный исполнитель этой задачи"))
            elif record.get("can_reset"):
                actions.append(("reset", "Сбросить", "Только для старой сессии. Не останавливает процесс на другом компьютере."))
        elif state in {"failed", "cancelled"}:
            if record.get("retry_available") or record.get("safe_to_retry"):
                actions.append(("retry", "Повторить", "Создать новую попытку с новым ID; исходный результат сохранится"))
            actions.append(("forget", "Убрать", "Убрать строку и локальные данные повтора; GitHub-история останется"))
        for action, label, tooltip in actions:
            button = QPushButton(label)
            button.setMinimumHeight(26)
            button.setMaximumHeight(30)
            button.setToolTip(tooltip)
            if action == "cancel":
                button.setProperty("danger", True)
            button.clicked.connect(
                lambda _checked=False, a=action, s=stream_id, j=job_id:
                    self.actionRequested.emit(a, s, j)
            )
            layout.addWidget(button)
        if not actions:
            quiet = QLabel("—")
            quiet.setObjectName("BrandSubtitle")
            quiet.setAlignment(Qt.AlignmentFlag.AlignCenter)
            layout.addWidget(quiet)
        return cell
