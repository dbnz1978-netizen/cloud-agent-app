from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QProgressBar, QSizePolicy, QWidget


class ProgressIndicator(QWidget):
    """A compact progress row with its value shown beside, never inside, the bar.

    The row is hidden while idle and only takes layout space during an active
    operation, so empty progress placeholders do not appear across the UI.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("ProgressIndicator")
        self._active = False
        self._show_value = False

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        self.progress_bar = QProgressBar(self)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(7)
        self.progress_bar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        layout.addWidget(self.progress_bar, 1)

        self.value_label = QLabel(self)
        self.value_label.setObjectName("ProgressValue")
        self.value_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.value_label.setMinimumWidth(48)
        self.value_label.setMaximumWidth(250)
        self.value_label.setText("")
        layout.addWidget(self.value_label, 0)

        self.progress_bar.hide()
        self.value_label.hide()
        super().setFixedHeight(22)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._set_active_visibility(False)

    def setRange(self, minimum: int, maximum: int) -> None:
        self.progress_bar.setRange(minimum, maximum)

    def setValue(self, value: int) -> None:
        self.progress_bar.setValue(value)

    def setTextVisible(self, visible: bool) -> None:
        self._show_value = bool(visible)
        self._sync_value_visibility()

    def setFormat(self, text: str) -> None:
        self.value_label.setText(str(text))
        self._sync_value_visibility()

    def setFixedHeight(self, height: int) -> None:
        # The caller historically requests a 7px bar. Keep enough room for the
        # surrounding row and the external value label.
        super().setFixedHeight(max(22, int(height) + 15))

    def _sync_value_visibility(self) -> None:
        show_value = self._active and self._show_value and bool(self.value_label.text())
        self.value_label.setVisible(show_value)

    def _set_active_visibility(self, visible: bool) -> None:
        self._active = bool(visible)
        # Call the QWidget base implementation directly. Calling super().hide()
        # here would re-enter this class's setVisible override through Qt.
        QWidget.setVisible(self, self._active)
        self.progress_bar.setVisible(self._active)
        self._sync_value_visibility()

    def show(self) -> None:
        self._set_active_visibility(True)

    def hide(self) -> None:
        self._set_active_visibility(False)

    def setVisible(self, visible: bool) -> None:
        self._set_active_visibility(bool(visible))
