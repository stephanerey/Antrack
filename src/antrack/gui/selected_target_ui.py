"""Layout shared by the live and replay readouts in the Selected Target group."""

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QGroupBox, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget


def set_tracking_button_state(
    button: QPushButton | None,
    *,
    tracking: bool = False,
    positioning: bool = False,
    pending: bool = False,
) -> None:
    """Display the action available for the current tracking state."""
    if button is None:
        return
    if tracking:
        text = "Stop Tracking"
    elif pending:
        text = "Cancel Start"
    elif positioning:
        text = "Stop Positioning"
    else:
        text = "Start Tracking"
    button.setText(text)
    if isinstance(button, QPushButton) and button.property("trackingActive") != tracking:
        button.setProperty("trackingActive", tracking)
        button.style().unpolish(button)
        button.style().polish(button)
        button.update()


def install_selected_target_layout(
    group: QGroupBox,
    header: QLabel,
    track: QPushButton,
    details: QWidget,
) -> None:
    header.setTextFormat(Qt.PlainText)
    header.setWordWrap(True)
    header.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    layout = QVBoxLayout(group)
    layout.setContentsMargins(10, 8, 10, 8)
    layout.setSpacing(5)
    layout.addWidget(header)
    track.setMinimumSize(154, 33)
    layout.addWidget(track, alignment=Qt.AlignHCenter)
    layout.addWidget(details, 1)
