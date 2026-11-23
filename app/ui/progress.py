from __future__ import annotations

from PySide6.QtCore import (
    QAbstractAnimation, QEvent, QEasingCurve, QObject, Property,
    QPropertyAnimation, Qt, QRectF, QSize,
)
from PySide6.QtGui import QColor, QImage, QLinearGradient, QPainter, QPalette
from app.ui.theme import THEMES
from PySide6.QtWidgets import (
    QAbstractScrollArea, QGraphicsOpacityEffect, QLabel, QProgressBar,
    QSizePolicy, QWidget,
)




class SmoothScrollController(QObject):
    """Animate wheel scrolling in every Qt scroll area without changing drag behavior."""

    def __init__(self, parent=None):
        super().__init__(parent)

    @staticmethod
    def _scroll_area_for(watched):
        widget = watched if isinstance(watched, QWidget) else None
        while widget is not None:
            if isinstance(widget, QAbstractScrollArea):
                return widget
            widget = widget.parentWidget()
        return None

    def eventFilter(self, watched, event):
        if event.type() != QEvent.Type.Wheel:
            return False
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            return False

        area = self._scroll_area_for(watched)
        if area is None:
            return False

        pixel_delta = event.pixelDelta()
        angle_delta = event.angleDelta()
        shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        use_horizontal = shift or (
            bool(pixel_delta.x()) and not bool(pixel_delta.y())
        ) or (
            bool(angle_delta.x()) and not bool(angle_delta.y())
        )

        if use_horizontal:
            bar = area.horizontalScrollBar()
            delta = pixel_delta.x() or (
                pixel_delta.y() if shift else 0
            ) or (angle_delta.y() if shift else angle_delta.x())
        else:
            bar = area.verticalScrollBar()
            delta = pixel_delta.y() if pixel_delta.y() else angle_delta.y()

        if not delta or bar.maximum() <= bar.minimum():
            return False

        current = bar.value()
        if pixel_delta.x() or pixel_delta.y():
            distance = float(delta)
        else:
            steps = float(delta) / 120.0
            distance = steps * max(24, int(bar.singleStep()) * 3)

        target = int(round(current - distance))
        target = max(bar.minimum(), min(bar.maximum(), target))
        if target == current:
            return False

        animation = getattr(bar, "_cloud_agent_wheel_animation", None)
        if animation is None:
            animation = QPropertyAnimation(bar, b"value", bar)
            animation.setEasingCurve(QEasingCurve.Type.OutCubic)
            setattr(bar, "_cloud_agent_wheel_animation", animation)

        animation.stop()
        animation.setDuration(max(120, min(220, 120 + int(abs(target - current) * 0.35))))
        animation.setStartValue(current)
        animation.setEndValue(target)
        animation.start()
        event.accept()
        return True


class TopActivityLine(QWidget):
    """Thin shared activity indicator with a looping segment moving left to right."""

    def __init__(self, theme: str = "light", parent=None):
        super().__init__(parent)
        self.setObjectName("TopActivityLine")
        self.setFixedHeight(3)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._position = 0.0
        self._active = False
        initial_palette = THEMES.get(theme, THEMES["light"])
        self._background_color = QColor(initial_palette["window"])
        self._track_color = QColor(initial_palette["border"])
        self._accent_color = QColor(initial_palette["accent"])
        self._animation = QPropertyAnimation(self, b"position", self)
        self._animation.setDuration(1450)
        self._animation.setStartValue(0.0)
        self._animation.setEndValue(1.0)
        self._animation.setLoopCount(-1)

    def _get_position(self) -> float:
        return self._position

    def _set_position(self, value: float) -> None:
        self._position = max(0.0, min(1.0, float(value)))
        self.update()

    position = Property(float, _get_position, _set_position)

    def set_active(self, active: bool) -> None:
        active = bool(active)
        if active == self._active:
            return
        self._active = active
        if active:
            self._position = 0.0
            self._animation.start()
        else:
            self._animation.stop()
            self._position = 0.0
        self.update()

    def set_theme(self, theme: str) -> None:
        palette = THEMES.get(str(theme), THEMES["light"])
        self._background_color = QColor(palette["window"])
        self._track_color = QColor(palette["border"])
        self._accent_color = QColor(palette["accent"])
        self.update()

    def paintEvent(self, event) -> None:
        if self.width() <= 0:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        painter.fillRect(self.rect(), self._track_color if self._active else self._background_color)
        if self._active:
            segment_width = max(72.0, self.width() * 0.17)
            x = (self.width() + segment_width) * self._position - segment_width
            painter.fillRect(QRectF(x, 0.0, segment_width, float(self.height())), self._accent_color)
        painter.end()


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
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        if text:
            self.setToolTip(text)

    def minimumSizeHint(self) -> QSize:
        # The full status remains available in the tooltip. Do not let its
        # unwrapped text impose a minimum width on the containing page.
        base = super().minimumSizeHint()
        return QSize(0, max(1, base.height()))

    def sizeHint(self) -> QSize:
        base = super().sizeHint()
        return QSize(0, max(1, base.height()))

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
        self.setMinimumWidth(0)

        from PySide6.QtWidgets import QHBoxLayout

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        self.progress_bar = QProgressBar(self)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(7)
        self.progress_bar.setMinimumWidth(0)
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
