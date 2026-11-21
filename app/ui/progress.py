from __future__ import annotations

from PySide6.QtCore import QAbstractAnimation, QPropertyAnimation, Qt
from PySide6.QtGui import QColor, QImage, QLinearGradient, QPainter, QPalette
from PySide6.QtWidgets import (
    QGraphicsOpacityEffect, QLabel, QProgressBar, QSizePolicy, QWidget,
)


class ActivityDot(QWidget):
    """Small theme-colored activity dot that gently blinks while an operation is active."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("ActivityDot")
        self.setFixedSize(7, 7)
        effect = QGraphicsOpacityEffect(self)
        effect.setOpacity(0.28)
        self.setGraphicsEffect(effect)
        self._blink = QPropertyAnimation(effect, b"opacity", self)
        self._blink.setDuration(900)
        self._blink.setStartValue(0.28)
        self._blink.setKeyValueAt(0.5, 1.0)
        self._blink.setEndValue(0.28)
        self._blink.setLoopCount(-1)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._blink.state() != QAbstractAnimation.State.Running:
            self._blink.start()

    def hideEvent(self, event) -> None:
        self._blink.stop()
        effect = self.graphicsEffect()
        if isinstance(effect, QGraphicsOpacityEffect):
            effect.setOpacity(1.0)
        super().hideEvent(event)


class FadingLabel(QLabel):
    """A single-line QLabel that fades its right edge when text exceeds the width."""

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self.setWordWrap(False)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        if text:
            self.setToolTip(text)

    def setText(self, text: str) -> None:
        value = str(text or "")
        super().setText(value)
        self.setToolTip(value)
        self.update()

    def paintEvent(self, event) -> None:
        text = self.text()
        rect = self.contentsRect()
        if not text or rect.width() <= 0 or self.fontMetrics().horizontalAdvance(text) <= rect.width():
            super().paintEvent(event)
            return

        dpr = max(1.0, float(self.devicePixelRatioF()))
        image = QImage(
            max(1, round(self.width() * dpr)),
            max(1, round(self.height() * dpr)),
            QImage.Format.Format_ARGB32_Premultiplied,
        )
        image.setDevicePixelRatio(dpr)
        image.fill(Qt.GlobalColor.transparent)

        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        painter.setFont(self.font())
        painter.setPen(self.palette().color(QPalette.ColorRole.WindowText))
        painter.drawText(rect, int(self.alignment()) | int(Qt.TextFlag.TextSingleLine), text)
        painter.end()

        fade_width = min(34, max(18, rect.width() // 5))
        gradient = QLinearGradient(rect.right() - fade_width, 0, rect.right(), 0)
        gradient.setColorAt(0.0, QColor(0, 0, 0, 255))
        gradient.setColorAt(1.0, QColor(0, 0, 0, 0))
        mask = QPainter(image)
        mask.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
        mask.fillRect(rect, gradient)
        mask.end()

        output = QPainter(self)
        output.drawImage(0, 0, image)
        output.end()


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

        from PySide6.QtWidgets import QHBoxLayout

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
