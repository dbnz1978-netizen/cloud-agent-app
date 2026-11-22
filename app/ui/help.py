from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QPushButton


def help_icon(text: str, parent=None) -> QPushButton:
    """Compact, theme-aware contextual help control used throughout the desktop UI."""
    button = QPushButton('?', parent)
    button.setObjectName('HelpIcon')
    button.setFixedSize(28, 28)
    button.setAccessibleName('Справка')
    button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    button.setToolTip(str(text or '').strip())
    return button
