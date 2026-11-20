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
        super().hide()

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

    def show(self) -> None:
        self._active = True
        super().show()
        self.progress_bar.show()
        self._sync_value_visibility()

    def hide(self) -> None:
        # Collapse the complete row when it is inactive. Keeping only the
        # empty fixed-height host visible created blank progress placeholders
        # on every page using this shared component.
        self._active = False
        self.progress_bar.hide()
        self.value_label.hide()
        super().hide()

    def setVisible(self, visible: bool) -> None:
        if visible:
            self.show()
        else:
            self.hide()
