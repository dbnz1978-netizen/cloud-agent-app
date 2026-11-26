from __future__ import annotations


from pathlib import Path
import re

from PySide6.QtCore import QByteArray, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer


THEMES = {
    "light": {
        "window": "#F4F6FA",
        "surface": "#FFFFFF",
        "surface_alt": "#F8FAFD",
        "sidebar": "#EEF2F8",
        "text": "#182230",
        "muted": "#657386",
        "border": "#E1E7EF",
        "accent": "#2563EB",
        "accent_hover": "#1D4ED8",
        "accent_soft": "#E5EEFF",
        "success": "#16834A",
        "success_soft": "#E7F6ED",
        "warning": "#A65D0A",
        "warning_soft": "#FFF3DF",
        "danger": "#C13C42",
        "input": "#FFFFFF",
        "selection": "#DCE8FF",
        "shadow": "rgba(30, 55, 90, 0.06)",
    },
    "dark": {
        "window": "#171A20",
        "surface": "#20252D",
        "surface_alt": "#252B35",
        "sidebar": "#1D222A",
        "text": "#EDF2F8",
        "muted": "#A0AABA",
        "border": "#343C48",
        "accent": "#78A9FF",
        "accent_hover": "#9ABEFF",
        "accent_soft": "#293C5C",
        "success": "#6BD39A",
        "success_soft": "#203B30",
        "warning": "#F2BA69",
        "warning_soft": "#463522",
        "danger": "#FF8589",
        "input": "#1A1F26",
        "selection": "#314968",
        "shadow": "rgba(0, 0, 0, 0.18)",
    },
}


def stylesheet(theme: str = "light") -> str:
    """Return a consistent Fluent-inspired Qt stylesheet for the selected theme."""
    p = THEMES.get(theme, THEMES["light"])
    return f"""
    * {{ font-family: 'Segoe UI', 'Arial', sans-serif; font-size: 10pt; }}
    QMainWindow, QDialog {{ background: {p['window']}; color: {p['text']}; }}
    QDialog#AgentEditDialog {{ background: {p['window']}; color: {p['text']}; }}
    QWidget#AgentEditBody {{ background: {p['window']}; color: {p['text']}; }}
    QScrollArea#AgentEditScroll {{ background: {p['window']}; border: 0; }}
    QScrollArea#AgentEditScroll QWidget#qt_scrollarea_viewport {{ background: {p['window']}; }}
    QToolTip {{ background: {p['surface']}; color: {p['text']}; border: 1px solid {p['border']}; border-radius: 7px; padding: 8px 10px; font-size: 9pt; }}
    QWidget {{ color: {p['text']}; }}
    QWidget#AppShell {{ background: {p['window']}; }}
    QWidget#Sidebar {{ background: {p['sidebar']}; border-right: 1px solid {p['border']}; }}
    QWidget#MainPane {{ background: {p['window']}; }}
    QLabel {{ background: transparent; color: {p['text']}; }}
    QLabel#PageTitle {{ font-size: 22pt; font-weight: 650; }}
    QLabel#PageSubtitle {{ color: {p['muted']}; font-size: 10pt; }}
    QLabel#BrandTitle {{ font-size: 14pt; font-weight: 700; }}
    QLabel#BrandSubtitle, QLabel.muted {{ color: {p['muted']}; }}
    QLabel#CardTitle {{ font-size: 10.5pt; font-weight: 650; }}
    QLabel#CompactCardTitle {{ font-size: 9pt; font-weight: 650; }}
    QLabel#CardValue {{ font-size: 11pt; font-weight: 700; }}
    QLabel#StatusValue {{ font-size: 13pt; font-weight: 650; }}
    QLabel#StatusCardIcon {{ background: transparent; padding: 0; }}
    QLabel#PollIntervalValue {{ color: {p['accent']}; background: {p['accent_soft']}; border: 1px solid {p['border']}; border-radius: 9px; padding: 5px 11px; font-size: 12pt; font-weight: 700; }}
    QLabel#PollIntervalEndpoint {{ color: {p['muted']}; font-size: 9pt; }}
    QWidget#PollIntervalControl {{ background: transparent; border: 0; }}
    QFrame#Card {{ background: {p['surface']}; border: 1px solid {p['border']}; border-radius: 11px; }}
    QPushButton#CompactButton {{ padding: 4px 9px; min-height: 18px; font-size: 8.5pt; }}
    QToolButton#TaskActionButton {{ background: transparent; color: {p['text']}; border: 1px solid transparent; border-radius: 6px; padding: 2px; margin: 0; }}
    QToolButton#TaskActionButton:hover {{ background: {p['surface_alt']}; border: 1px solid {p['accent']}; }}
    QToolButton#TaskActionButton:pressed {{ background: {p['selection']}; border: 1px solid {p['accent']}; }}
    QToolButton#TaskActionButton[danger="true"] {{ color: {p['danger']}; }}
    QToolButton#TaskActionButton[danger="true"]:hover {{ background: {p['warning_soft']}; border: 1px solid {p['danger']}; }}
    QFrame#HeroCard {{ background: {p['surface']}; border: 1px solid {p['border']}; border-radius: 18px; }}
    QFrame#SoftCard {{ background: {p['surface_alt']}; border: 1px solid {p['border']}; border-radius: 12px; }}
    QFrame#WarningCard {{ background: {p['warning_soft']}; border: 1px solid {p['warning']}; border-radius: 12px; }}
    QPushButton#HelpIcon {{ min-width: 18px; max-width: 18px; min-height: 18px; max-height: 18px; border-radius: 9px; border: 1px solid {p['border']}; background: {p['surface_alt']}; color: {p['muted']}; padding: 0; margin: 0; font-size: 8pt; font-weight: 700; text-align: center; }}
    QPushButton#HelpIcon:hover {{ border: 1px solid {p['accent']}; color: {p['accent']}; background: {p['accent_soft']}; }}
    QPushButton#LinkButton {{ background: transparent; border: 0; color: {p['accent']}; text-align: left; padding: 4px 2px; margin: 0; }}
    QPushButton#LinkButton:hover {{ color: {p['accent_hover']}; text-decoration: underline; border: 0; }}
    QPushButton {{ background: {p['surface']}; color: {p['text']}; border: 1px solid {p['border']}; border-radius: 9px; padding: 9px 15px; min-height: 20px; margin: 1px; }}
    QPushButton:hover {{ background: {p['surface_alt']}; color: {p['text']}; border: 1px solid {p['accent']}; }}
    QPushButton:pressed {{ background: {p['selection']}; border: 1px solid {p['accent']}; }}
    QPushButton:focus {{ border: 1px solid {p['accent']}; }}
    QPushButton:disabled {{ color: {p['muted']}; background: {p['surface_alt']}; border: 1px solid {p['border']}; }}
    QPushButton[primary="true"] {{ background: {p['accent']}; color: {'#14233D' if theme == 'dark' else '#FFFFFF'}; border: 1px solid {p['accent']}; font-weight: 650; }}
    QPushButton[primary="true"]:hover {{ background: {p['accent_hover']}; color: {'#14233D' if theme == 'dark' else '#FFFFFF'}; border: 1px solid {p['accent_hover']}; }}
    QPushButton[nav="true"] {{ text-align: left; padding: 12px 14px; border: 0; margin: 0; border-radius: 10px; background: transparent; color: {p['muted']}; min-height: 28px; font-size: 12pt; font-weight: 600; }}
    QPushButton[nav="true"]:hover {{ background: {p['surface_alt']}; color: {p['text']}; border: 0; }}
    QPushButton[nav="true"]:checked {{ background: {p['accent_soft']}; color: {p['accent']}; border: 0; font-weight: 650; }}
    QPushButton#StreamParametersButton {{ background: #D92D3A; color: #FFFFFF; border: 1px solid #D92D3A; font-weight: 700; }}
    QPushButton#StreamParametersButton:hover {{ background: #C62836; color: #FFFFFF; border: 1px solid #C62836; }}
    QPushButton#StreamParametersButton:pressed {{ background: #A61F2A; color: #FFFFFF; border: 1px solid #A61F2A; }}
    QPushButton#StreamParametersButton:disabled {{ background: #D92D3A; color: #FFFFFF; border: 1px solid #D92D3A; }}
    QPushButton#AgentSecretRemoveButton {{ background: transparent; color: {p['danger']}; border: 0; margin: 0; border-radius: 14px; padding: 0; min-height: 0; max-width: 28px; font-size: 18pt; font-weight: 500; }}
    QPushButton#AgentSecretRemoveButton:hover {{ background: transparent; color: {"#111111" if theme == "light" else "#FFFFFF"}; border: 0; }}
    QPushButton#AgentSecretRemoveButton:pressed {{ background: transparent; color: {"#111111" if theme == "light" else "#FFFFFF"}; border: 0; }}
    QPushButton#AgentSecretAddButton {{ padding: 7px 12px; min-height: 18px; }}
    QLineEdit, QTextEdit, QPlainTextEdit, QComboBox {{ background: {p['input']}; color: {p['text']}; border: 1px solid {p['border']}; border-radius: 8px; padding: 8px 10px; margin: 1px; selection-background-color: {p['selection']}; min-height: 20px; }}
    QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus, QComboBox:focus {{ border: 1px solid {p['accent']}; margin: 1px; }}
    QListWidget#StreamList {{ background: {p['input']}; color: {p['text']}; border: 1px solid {p['border']}; border-radius: 10px; padding: 8px; outline: 0; }}
    QListWidget#StreamList:focus {{ border: 1px solid {p['accent']}; }}
    QListWidget#StreamList::item {{ background: transparent; color: {p['text']}; border: 1px solid transparent; border-radius: 7px; padding: 9px 12px; margin: 3px 4px; }}
    QListWidget#StreamList::item:hover {{ background: {p['surface_alt']}; border-color: {p['border']}; }}
    QListWidget#StreamList::item:selected {{ background: {p['accent_soft']}; color: {p['text']}; border: 1px solid {p['accent']}; }}
    QLabel#ProgressValue {{ background: transparent; color: {p['accent']}; font-size: 9pt; font-weight: 650; padding: 0 2px; }}
    QCheckBox {{ spacing: 9px; padding: 4px 2px; }}
    QCheckBox::indicator {{ width: 19px; height: 19px; border-radius: 6px; border: 1px solid {p['border']}; background: {p['input']}; }}
    QCheckBox::indicator:checked {{ background: {p['accent']}; border-color: {p['accent']}; }}
    QGroupBox {{ border: 1px solid {p['border']}; border-radius: 12px; margin-top: 12px; padding: 14px; font-weight: 650; background: {p['surface']}; }}
    QGroupBox::title {{ subcontrol-origin: margin; left: 12px; padding: 0 5px; color: {p['muted']}; }}
    QGroupBox#AgentSecretsGroup {{ background: {p['surface']}; border: 1px solid {p['border']}; border-radius: 12px; }}
    QTableWidget#AgentSecretsTable {{ background: {p['input']}; alternate-background-color: {p['surface_alt']}; color: {p['text']}; gridline-color: {p['border']}; border: 1px solid {p['border']}; border-radius: 8px; selection-background-color: {p['selection']}; selection-color: {p['text']}; }}
    QTableWidget#AgentSecretsTable::item {{ padding: 5px; }}
    QTableWidget#ActiveTaskTable {{ background: {p['input']}; alternate-background-color: {p['surface_alt']}; color: {p['text']}; border: 1px solid {p['border']}; border-radius: 10px; selection-background-color: {p['selection']}; selection-color: {p['text']}; }}
    QTableWidget#ActiveTaskTable::item {{ padding: 3px 5px; border-bottom: 1px solid {p['border']}; }}
    QTableWidget#ActiveTaskTable QHeaderView::section {{ padding: 6px 6px; font-size: 8.5pt; }}
    QTableWidget#TaskHistoryTable {{ background: {p['input']}; alternate-background-color: {p['surface_alt']}; color: {p['text']}; border: 1px solid {p['border']}; border-radius: 10px; selection-background-color: {p['selection']}; selection-color: {p['text']}; }}
    QTableWidget#TaskHistoryTable::item {{ padding: 3px 5px; border-bottom: 1px solid {p['border']}; }}
    QPushButton#TaskHistoryToggle {{ background: transparent; color: {p['accent']}; border: 0; padding: 4px 2px; min-height: 18px; text-align: left; font-weight: 650; }}
    QPushButton#TaskHistoryToggle:hover {{ color: {p['accent_hover']}; text-decoration: underline; border: 0; }}
    QLabel#HistoryMetaText {{ color: {p['text']}; font-size: 8.5pt; }}
    QLabel#TaskStreamName, QLabel#TaskTitleText {{ font-weight: 650; }}
    QLabel#TaskTableLegend {{ font-size: 7.5pt; }}
    QLabel#TaskTableLegend {{ color: {p['muted']}; font-size: 8pt; }}
    QLabel#TaskTableEmpty {{ color: {p['muted']}; background: {p['surface']}; border: 1px dashed {p['border']}; border-radius: 10px; font-size: 10pt; }}
    QTableWidget#AgentSecretsTable QLineEdit {{ margin: 3px 4px; min-height: 22px; }}
    QWidget#AgentSecretRemoveCell {{ background: transparent; }}
    QHeaderView::section {{ background: {p['surface_alt']}; color: {p['muted']}; border: 0; border-bottom: 1px solid {p['border']}; padding: 8px; font-weight: 600; }}
    QTabWidget::pane {{ border: 1px solid {p['border']}; border-radius: 12px; background: {p['surface']}; top: -1px; }}
    QTabBar::tab {{ background: {p['surface_alt']}; color: {p['muted']}; padding: 10px 18px; margin-right: 4px; border-top-left-radius: 8px; border-top-right-radius: 8px; }}
    QTabBar::tab:selected {{ background: {p['surface']}; color: {p['accent']}; font-weight: 650; }}
    QScrollArea {{ border: 0; background: transparent; }}
    QScrollArea#ScrollablePage {{ border: 0; background: transparent; }}
    QScrollArea#ScrollablePage > QWidget > QWidget {{ background: transparent; }}
    QScrollBar:vertical {{ background: transparent; width: 7px; margin: 3px 2px; }}
    QScrollBar:horizontal {{ background: transparent; height: 7px; margin: 2px 3px; }}
    QScrollBar::handle:vertical {{ background: {p['border']}; border-radius: 3px; min-height: 26px; margin: 0; }}
    QScrollBar::handle:horizontal {{ background: {p['border']}; border-radius: 3px; min-width: 26px; margin: 0; }}
    QScrollBar::handle:vertical:hover, QScrollBar::handle:horizontal:hover {{ background: {p['muted']}; }}
    QScrollBar::handle:vertical:pressed, QScrollBar::handle:horizontal:pressed {{ background: {p['accent']}; }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0; height: 0; border: 0; background: transparent; }}
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical,
    QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{ background: transparent; }}
    QSlider {{ min-height: 46px; padding-top: 10px; padding-bottom: 10px; background: transparent; }}
    QSlider::groove:horizontal {{ height: 6px; background: {p['border']}; border-radius: 3px; margin: 0 2px; }}
    QSlider::sub-page:horizontal {{ background: {p['accent']}; border-radius: 3px; }}
    QSlider::handle:horizontal {{ background: {p['accent']}; width: 22px; height: 22px; margin: -8px 0; border: 2px solid {p['surface']}; border-radius: 11px; }}
    QSlider::handle:horizontal:hover {{ background: {p['accent_hover']}; }}
    QWidget#ProgressIndicator {{ background: transparent; border: 0; }}
    QWidget#ActivityDot {{ background: {p['accent']}; border-radius: 3px; }}
    QProgressBar {{ background: {p['surface_alt']}; color: transparent; border: 1px solid {p['border']}; border-radius: 4px; text-align: left; padding: 0; min-height: 7px; max-height: 7px; }}
    QProgressBar::chunk {{ background: {p['accent']}; border-radius: 3px; }}
    QMenu {{ background: {p['surface']}; border: 1px solid {p['border']}; padding: 5px; }}
    QMenu::item {{ padding: 7px 25px; border-radius: 6px; }}
    QMenu::item:selected {{ background: {p['accent_soft']}; color: {p['accent']}; }}
    QToolTip {{ background: {p['surface']}; color: {p['text']}; border: 1px solid {p['border']}; padding: 5px 8px; }}
    QMessageBox {{ background: {p['window']}; }}
    """


def themed_icon(path: str | Path, theme: str = "light", *, color: str | None = None,
                size: int = 32) -> QIcon:
    """Render a monochrome SVG with a palette-aware color instead of a fixed-color system icon."""
    source_path = Path(path)
    try:
        source = source_path.read_text(encoding="utf-8")
    except OSError:
        return QIcon()
    palette = THEMES.get(theme, THEMES["light"])
    if color:
        source = re.sub(
            r'((?:stroke|fill)=")#[0-9A-Fa-f]{3,8}(")',
            lambda match: match.group(1) + color + match.group(2),
            source,
        )
    else:
        replacements = {
            "#3978E8": palette["accent"],
            "#16834A": palette["success"],
            "#B7791F": palette["warning"],
        }
        for original, replacement in replacements.items():
            source = source.replace(original, replacement)
    renderer = QSvgRenderer(QByteArray(source.encode("utf-8")))
    if not renderer.isValid():
        return QIcon(str(source_path))
    pixel_size = max(16, int(size))
    pixmap = QPixmap(pixel_size, pixel_size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    renderer.render(painter)
    painter.end()
    return QIcon(pixmap)
