"""SDRBridge colors for the native Qt controls used by Antrack."""

from PyQt5.QtGui import QColor, QPalette
from PyQt5.QtWidgets import QApplication


# Keep padding small for the antenna controls sized in Qt Designer.
DARK_STYLESHEET = """
QGroupBox {
    background: #102236;
    border: 1px solid #29465d;
    border-radius: 7px;
    margin-top: 9px;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 7px;
    padding: 0 3px;
    color: #a9c0d3;
}
QFrame[card="true"] {
    background: #102236;
    border: 1px solid #29465d;
    border-radius: 7px;
}
QMainWindow#MainWindow QFrame#line, QMainWindow#MainWindow QFrame#line_2 {
    background: #29465d;
    border: 0;
}
QLabel[role="muted"] { color: #9cb3c5; }
QLabel[role="success"] { color: #74e5b9; }
QLabel[role="warning"] { color: #ffcc78; }
QLabel[role="danger"] { color: #ff9dad; }
QLineEdit, QPlainTextEdit {
    background: #182e43;
    border: 1px solid #3a5267;
    border-radius: 4px;
    padding: 1px 3px;
}
QLineEdit:focus, QPlainTextEdit:focus { border-color: #39d5e4; }
QPushButton, QToolButton {
    background: #17334c;
    color: #dceaf4;
    border: 1px solid #31546e;
    border-radius: 5px;
    padding: 2px 6px;
}
QPushButton:hover, QToolButton:hover { background: #1d405e; border-color: #4481a7; }
QPushButton:focus, QToolButton:focus { border-color: #39d5e4; }
QPushButton:pressed, QToolButton:pressed, QToolButton:checked { background: #246fae; }
QPushButton:disabled, QToolButton:disabled { color: #829bad; background: #102438; border-color: #243f53; }
QPushButton[accent="true"], QToolButton[accent="true"] { background: #2477d4; border-color: #429bef; color: white; }
QPushButton#pushButton_antenna_manual, QPushButton#compactEmergencyStop {
    background: #c92a2a;
    border-color: #606060;
    color: white;
    font-weight: bold;
}
QPushButton#pushButton_antenna_manual:hover, QPushButton#compactEmergencyStop:hover { background: #df3b3b; }
QPushButton#pushButton_antenna_manual:pressed, QPushButton#compactEmergencyStop:pressed { background: #a92121; }
QPushButton#pushButton_antenna_manual:disabled, QPushButton#compactEmergencyStop:disabled {
    background: #542b39;
    color: #b98e96;
}
QPushButton#pushButton_antenna_manual_left, QPushButton#pushButton_antenna_manual_right { padding: 0; }
QPushButton#pushButton_antenna_track {
    background: #a82634;
    border-color: #d64c59;
    color: #ffffff;
    font-weight: bold;
}
QPushButton#pushButton_antenna_track:hover { background: #bb3342; }
QPushButton#pushButton_antenna_track:pressed { background: #8b202b; }
QPushButton#pushButton_antenna_track:disabled {
    background: #542b39;
    border-color: #8b4759;
    color: #e8bac1;
}
QPushButton#pushButton_antenna_track[trackingActive="true"] {
    background: #126445;
    border-color: #2a9b72;
    color: #ffffff;
}
QPushButton#pushButton_antenna_track[trackingActive="true"]:hover { background: #187753; }
QPushButton#pushButton_antenna_track[trackingActive="true"]:pressed { background: #0c5338; }
QTabWidget::pane { border: 1px solid #29465d; }
QTabBar::tab {
    color: #adbecd;
    padding: 5px 8px;
    border: 1px solid transparent;
    border-bottom: 2px solid transparent;
}
QTabBar::tab:selected { color: #eef9ff; background: #122940; border-bottom-color: #38cffa; }
QTabBar::tab:hover:!selected { color: #dceaf4; background: #0e2235; }
QAbstractItemView { border: 1px solid #29465d; gridline-color: #274257; }
QHeaderView::section {
    background: #173047;
    color: #bed1df;
    border: 0;
    border-bottom: 1px solid #38566c;
    padding: 4px;
}
QMenu { background: #102236; border: 1px solid #31536a; }
QMenu::item:selected { background: #1e5278; }
QStatusBar { color: #a9c0d3; background: #081827; }
QToolTip { color: #edf8ff; background: #18334a; border: 1px solid #3d637e; }
"""


def apply_theme(app: QApplication) -> None:
    """Install the same theme for the full window, compact view and dialogs."""
    app.setStyle("Fusion")
    palette = QPalette()
    colors = {
        QPalette.Window: "#071522",
        QPalette.WindowText: "#dceaf4",
        QPalette.Base: "#102236",
        QPalette.AlternateBase: "#0d1d2d",
        QPalette.Text: "#dceaf4",
        QPalette.Button: "#17334c",
        QPalette.ButtonText: "#dceaf4",
        QPalette.Highlight: "#1e5278",
        QPalette.HighlightedText: "#eef9ff",
        QPalette.Link: "#39d5e4",
        QPalette.PlaceholderText: "#9cb3c5",
    }
    for role, color in colors.items():
        palette.setColor(role, QColor(color))
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        palette.setColor(QPalette.Disabled, role, QColor("#829bad"))
    app.setPalette(palette)
    app.setStyleSheet(DARK_STYLESHEET)
