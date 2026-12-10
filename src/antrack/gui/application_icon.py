"""Load the Antrack application icon from the installed package."""

from pathlib import Path

from PyQt5.QtGui import QIcon


def load_application_icon() -> QIcon:
    """Load the icon shared by the Qt window and the Windows executable."""
    path = Path(__file__).resolve().parents[1] / "assets" / "antrack.ico"
    return QIcon(str(path))
