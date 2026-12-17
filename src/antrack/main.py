# Antenna Tracker
# Author : Stephane Rey
# Date   : 07.07.2023

import argparse
import ctypes
import json
import os
from pathlib import Path
import sys

# Allow direct execution via `python main.py` from `src/antrack`.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from antrack.app_info import APP_NAME, display_version

import logging
from logging.handlers import TimedRotatingFileHandler
from PyQt5.QtWidgets import QApplication, QMessageBox
from PyQt5.QtCore import QLocale, QUrl
from PyQt5.QtGui import QDesktopServices

from antrack.core.antenna.config import load_antenna_connection_config
from antrack.threading_utils.thread_manager import ThreadManager
from antrack.tracking.tracking_manager import TrackingManager
from antrack.utils.paths import (
    get_log_file,
    get_logs_dir,
    initialize_user_profile,
    migrate_legacy_installation,
)
from antrack.utils.qt_settings import read_legacy_qt_preferences
from antrack.utils.settings_loader import (
    SettingsJsonError, initialize_settings_profile, last_good_settings_path, restore_last_good_profile,
)
from antrack.utils.paths import get_settings_profile
from antrack.core.application_config import ApplicationSettingsError, load_application_settings
from antrack.gui.application_icon import load_application_icon
from antrack.gui.startup_splash import StartupSplash
from antrack.gui.theme import apply_theme

logger = logging.getLogger("main")


def _configure_logging() -> None:
    get_logs_dir().mkdir(parents=True, exist_ok=True)
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    file_handler = TimedRotatingFileHandler(
        get_log_file(), when="D", interval=1, backupCount=7, encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    root_logger.addHandler(file_handler)
    if sys.stdout is not None:
        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(formatter)
        root_logger.addHandler(console)


def _report_operation(report_path: Path | None, payload: dict) -> None:
    report = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if report_path is not None:
        report_path.write_text(report, encoding="utf-8")
    elif sys.stdout is not None:
        print(report, end="")


def _import_legacy(source: Path, report_path: Path | None) -> int:
    try:
        result = migrate_legacy_installation(source)
    except (OSError, ValueError, RuntimeError) as exc:
        _report_operation(report_path, {"ok": False, "error": str(exc)})
        return 1
    _report_operation(report_path, {
        "ok": True,
        "profile": str(result.profile),
        "copied": result.copied,
        "preserved": result.preserved,
    })
    return 0


def _open_settings_profile(explicit_path):
    profile = get_settings_profile(explicit_path)
    legacy = read_legacy_qt_preferences() if profile.default_profile and not profile.active.exists() else None
    return initialize_settings_profile(explicit_path, legacy_preferences=legacy)


def _offer_profile_recovery(path: Path, detail: str, qt_args: list[str]) -> None:
    app = QApplication.instance() or QApplication([sys.argv[0], *qt_args])
    apply_theme(app)
    dialog = QMessageBox(QMessageBox.Critical, "Settings recovery", detail)
    dialog.setInformativeText("Correct the file or restore a valid copy. Restart Antrack to use the corrected settings.")
    folder = dialog.addButton("Open settings folder", QMessageBox.ActionRole)
    restore = dialog.addButton("Restore last valid profile…", QMessageBox.ActionRole)
    restore.setEnabled(last_good_settings_path(path).is_file())
    close = dialog.addButton(QMessageBox.Close)
    dialog.setDefaultButton(close)
    dialog.setEscapeButton(close)
    while True:
        dialog.exec()
        choice = dialog.clickedButton()
        if choice is folder:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent)))
        elif choice is restore:
            confirmed = QMessageBox.question(
                dialog, "Restore profile", "Replace the active settings with the last valid copy? "
                "Antrack will save a copy of the current file beside it.", QMessageBox.Yes | QMessageBox.Cancel,
                QMessageBox.Cancel,
            )
            if confirmed == QMessageBox.Yes:
                try:
                    restore_last_good_profile(path)
                except (OSError, ValueError, RuntimeError) as exc:
                    QMessageBox.warning(dialog, "Restore failed", str(exc))
                else:
                    QMessageBox.information(dialog, "Settings restored", "Restart Antrack to use the restored profile.")
                    return
        else:
            return


def main() -> int:
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument("--settings", type=Path, help="Path to the Antrack configuration file")
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--import-legacy", type=Path, help="Import missing files from a previous Antrack installation")
    operation.add_argument("--verify-install", action="store_true", help="Check the installed Qt and scientific runtime")
    parser.add_argument("--report", type=Path, help="Write the maintenance result to a JSON file")
    args, qt_args = parser.parse_known_args(sys.argv[1:])
    if args.import_legacy is not None:
        return _import_legacy(args.import_legacy, args.report)
    if args.verify_install:
        try:
            from antrack.installation_check import check_installation

            initialize_user_profile()
            _open_settings_profile(args.settings)
            report = check_installation(qt_args)
        except Exception as exc:
            _report_operation(args.report, {"ok": False, "error": str(exc)})
            return 1
        _report_operation(args.report, report)
        return 0
    if args.report is not None:
        parser.error("--report requires --import-legacy or --verify-install")

    app_version = display_version()
    app = None
    splash = None
    thread_manager = None

    try:
        initialize_user_profile()
        _configure_logging()
        logger.info("Starting %s %s", APP_NAME, app_version)
        try:
            snapshot = _open_settings_profile(args.settings)
        except SettingsJsonError as exc:
            logger.warning("Settings recovery · %s", exc)
            _offer_profile_recovery(get_settings_profile(args.settings).active, str(exc), qt_args)
            return 1
        os.environ["ANTRACK_CONFIG_PATH"] = str(snapshot.path)
        logger.info("Loading settings from %s", snapshot.path)
        settings = snapshot.settings
        for note in snapshot.migration_notices:
            logger.warning("Settings migration · %s", note)
        logger.info("Paramètres chargés avec succès")

        antenna_config = load_antenna_connection_config(settings)
        perf_settings = settings.get("PERFORMANCE", settings.get("performance", {})) if isinstance(settings, dict) else {}
        max_workers = int(perf_settings.get("max_workers", 4))
        logger.info(
            "Configuration antenne: mode=%s axis_server=%s:%s",
            antenna_config.mode.value,
            antenna_config.axis_server.host,
            antenna_config.axis_server.port,
        )

        # Qt app
        QLocale.setDefault(QLocale(QLocale.English, QLocale.UnitedStates))
        if sys.platform == "win32":
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Antrack.Antrack")
        app = QApplication([sys.argv[0], *qt_args])
        app.setApplicationName(APP_NAME)
        app.setWindowIcon(load_application_icon())
        apply_theme(app)

        try:
            start_minimized = load_application_settings(settings).start_minimized
        except ApplicationSettingsError:
            start_minimized = False
        if not start_minimized:
            splash = StartupSplash(app.windowIcon())
            splash.show()
            splash.showMessage("Loading the interface…")

        # Import and initialize the GUI after the splash can render.
        from antrack.gui.main_ui import MainUi

        # Thread manager
        thread_manager = ThreadManager(max_workers=max_workers)
        thread_manager.tracking_manager = TrackingManager(thread_manager=thread_manager, settings=settings)
        logger.info("Gestionnaire de threads initialisé")

        # UI
        if splash is not None:
            splash.showMessage("Initializing pointing and tracking…")
        ui = MainUi(thread_manager=thread_manager, settings=settings, settings_snapshot=snapshot)
        if ui._application_settings.start_minimized:
            ui.showMinimized()
        else:
            ui.show()
        if splash is not None:
            splash.finish(ui)
        logger.info("Interface graphique initialisée")

        exit_code = app.exec_()

        logger.info("Fermeture de l'application...")
        thread_manager.shutdown(graceful=True, timeout_s=0.5)

        return int(exit_code)

    except Exception as e:
        if splash is not None:
            splash.close()
        logger.exception("Erreur lors de l'initialisation de l'application")

        # Ensure a QApplication exists before showing a QMessageBox
        if QApplication.instance() is None:
            app = QApplication(sys.argv)

        QMessageBox.critical(
            None,
            "Startup Error",
            f"Antrack could not start: {e}\n\n"
            "See the application log for details."
        )

        # Best-effort cleanup
        if thread_manager is not None:
            try:
                thread_manager.stop_all_threads()
            except Exception:
                logger.exception("Erreur pendant le nettoyage des threads")

        return 1


if __name__ == "__main__":
    raise SystemExit(main())
