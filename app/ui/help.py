from __future__ import annotations

from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QPushButton, QToolTip


def help_icon(text: str, parent=None) -> QPushButton:
    """Compact, theme-aware contextual help control used throughout the desktop UI."""
    button = QPushButton('?', parent)
    button.setObjectName('HelpIcon')
    button.setFixedSize(18, 18)
    button.setAccessibleName('Справка')
    button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    help_text = str(text or '').strip()
    button.setToolTip(help_text)
    if help_text:
        button.clicked.connect(
            lambda _checked=False, target=button, content=help_text: QToolTip.showText(
                target.mapToGlobal(QPoint(0, target.height() + 4)),
                content,
                target,
            )
        )
    return button
