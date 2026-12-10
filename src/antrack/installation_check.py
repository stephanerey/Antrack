"""Read-only checks for libraries and resources in the Windows bundle."""

from __future__ import annotations

from pathlib import Path
import platform
import sys

from PyQt5.QtCore import PYQT_VERSION_STR, QT_VERSION_STR
from PyQt5.QtWidgets import QApplication, QMainWindow
from PyQt5.uic import loadUi
import numpy as np
from sgp4.api import Satrec
from skyfield.api import load, load_file
from skyfield.data import hipparcos
import spiceypy

from antrack.core.instruments.soapy_runtime import runtime_status
from antrack.gui import main_ui
from antrack.gui.application_icon import load_application_icon
from antrack.gui.user_manual import UserManualDialog
from antrack.utils.paths import get_ephemeris_dir, get_tle_dir, get_user_data_dir


def check_installation(qt_args: list[str]) -> dict:
    """Load the packaged desktop dependencies without running live controllers."""
    if not getattr(sys, "frozen", False):
        raise ValueError("Use --verify-install with the packaged Antrack executable.")
    app = QApplication([sys.argv[0], *qt_args])
    icon = load_application_icon()
    if icon.pixmap(32, 32).isNull():
        raise RuntimeError("The bundled Antrack application icon is missing or unreadable.")
    app.setWindowIcon(icon)
    window = QMainWindow()
    loadUi(str(Path(main_ui.__file__).with_name("main_3.ui")), window)
    if window.tabWidget.count() < 1:
        raise RuntimeError("Antrack's Qt form contains no tabs.")
    manual = UserManualDialog(window)
    if manual.browser.document().isEmpty():
        raise RuntimeError("The bundled user manual is empty.")
    if manual.browser.missing_images:
        images = ", ".join(manual.browser.missing_images)
        raise RuntimeError(f"Missing or unreadable user manual images: {images}")

    with (get_ephemeris_dir() / "hip_main.dat").open("rb") as handle:
        stars = hipparcos.load_dataframe(handle)
    if stars.empty:
        raise RuntimeError("The bundled Hipparcos catalogue is empty.")
    kernel = load_file(str(get_ephemeris_dir() / "de440s.bsp"))
    try:
        earth = kernel["earth"].at(load.timescale(builtin=True).utc(2026, 1, 1))
        if not np.isfinite(earth.position.km).all():
            raise RuntimeError("The bundled ephemeris does not return Earth's position.")
    finally:
        kernel.close()

    lines = (get_tle_dir() / "celestrak_stations.tle").read_text(encoding="utf-8").splitlines()
    first = next(index for index, line in enumerate(lines) if line.startswith("1 "))
    if Satrec.twoline2rv(lines[first], lines[first + 1]).satnum <= 0:
        raise RuntimeError("The bundled satellite elements are invalid.")

    status = runtime_status()
    if (Path(sys._MEIPASS) / "soapy_runtime").exists() and not (status.get("bundle_verified") and status.get("core_loaded")):
        raise RuntimeError(f"The private Soapy core did not load: {status}")
    return {
        "ok": True,
        "python": platform.python_version(),
        "architecture": platform.machine(),
        "qt": QT_VERSION_STR,
        "pyqt": PYQT_VERSION_STR,
        "qt_platform": app.platformName(),
        "spice": spiceypy.tkvrsn("TOOLKIT"),
        "hipparcos_rows": len(stars),
        "profile": str(get_user_data_dir()),
        "application_icon": True,
        "user_manual": True,
        "soapy": status,
    }
