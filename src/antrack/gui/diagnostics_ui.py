"""Top-level diagnostics and utility dialog wiring for MainUi."""

from __future__ import annotations

from PyQt5.QtWidgets import QAction, QDialog, QMessageBox, QVBoxLayout

from antrack.app_info import version
from antrack.gui.diagnostics.diagnostics_ui import ThreadDiagnosticsUI
from antrack.gui.diagnostics.rs485_monitor import Rs485MonitorDialog
from antrack.gui.dialogs.log_viewer_ui import LogViewerDialog
from antrack.gui.replay_ui import SessionReplayDialog
from antrack.gui.user_manual import UserManualDialog
from antrack.utils.paths import get_logs_dir


class DiagnosticsUiMixin:
    """Menu and dialog wiring kept out of the main composition root."""

    def setup_menu(self):
        """Configure the application menu."""
        menu_bar = self.menuBar()

        file_menu = menu_bar.addMenu("Files")
        exit_action = QAction("Quit", self)
        exit_action.triggered.connect(self.close)
        file_menu.addAction(exit_action)

        tools_menu = menu_bar.addMenu("Tools")
        show_settings = getattr(self, "show_settings", None)
        if show_settings is not None:
            settings_action = QAction("Settings...", self)
            settings_action.triggered.connect(show_settings)
            tools_menu.addAction(settings_action)
        show_time_sync = getattr(self, "show_time_sync_settings", None)
        if show_time_sync is not None:
            time_action = QAction("Time Sync…", self)
            time_action.triggered.connect(show_time_sync)
            tools_menu.addAction(time_action)
        thread_diag_action = QAction("Thread Diagnostics", self)
        thread_diag_action.triggered.connect(self.show_thread_diagnostics)
        tools_menu.addAction(thread_diag_action)
        rs485_monitor_action = QAction("RS485 Monitor", self)
        rs485_monitor_action.triggered.connect(self.show_rs485_monitor)
        tools_menu.addAction(rs485_monitor_action)
        replay_action = QAction("Session Replay...", self)
        replay_action.triggered.connect(self.show_session_replay)
        tools_menu.addAction(replay_action)
        pointing_action = QAction("Pointing Server…", self)
        pointing_action.triggered.connect(self.show_pointing_server)
        tools_menu.addAction(pointing_action)

        help_menu = menu_bar.addMenu("Help")
        manual_action = QAction("User Manual", self)
        manual_action.triggered.connect(self.show_user_manual)
        help_menu.addAction(manual_action)
        view_log_action = QAction("Display logs...", self)
        view_log_action.triggered.connect(self.show_log_viewer)
        help_menu.addAction(view_log_action)
        about_action = QAction("About", self)
        about_action.triggered.connect(self.show_about)
        help_menu.addAction(about_action)

    def show_user_manual(self):
        """Open or raise the offline user manual."""
        manual = getattr(self, "_user_manual", None)
        if manual is None:
            try:
                manual = UserManualDialog(self)
            except (OSError, UnicodeError) as exc:
                self.logger.error("Unable to open the user manual: %s", exc)
                QMessageBox.warning(self, "User Manual", f"Unable to open the user manual: {exc}")
                return
            self._user_manual = manual
        manual.show()
        manual.raise_()
        manual.activateWindow()

    def show_thread_diagnostics(self):
        """Show the thread diagnostics dialog."""
        try:
            dlg = QDialog(self)
            dlg.setWindowTitle("Thread Diagnostics")
            dlg.resize(900, 650)
            layout = QVBoxLayout(dlg)
            layout.addWidget(ThreadDiagnosticsUI(self.thread_manager, parent=dlg))
            dlg.exec_()
        except Exception as exc:
            self.logger.error(f"Erreur lors de l'affichage du diagnostic des threads: {exc}")
            QMessageBox.warning(
                self,
                "Thread Diagnostics",
                f"Unable to show thread diagnostics: {exc}",
            )

    def show_rs485_monitor(self):
        """Show or raise the single non-modal RS485 monitor instance."""
        try:
            monitor = getattr(self, "_rs485_monitor", None)
            if monitor is None:
                monitor = Rs485MonitorDialog(self)
                self._rs485_monitor = monitor
            monitor.show()
            monitor.raise_()
            monitor.activateWindow()
        except Exception as exc:
            self.logger.error("Unable to display RS485 monitor: %s", exc)
            QMessageBox.warning(self, "RS485 Monitor", f"Unable to display RS485 monitor: {exc}")

    def show_session_replay(self):
        """Open the read-only replay view and connect its visual projection."""
        replay = getattr(self, "_session_replay", None)
        if replay is None:
            telemetry = getattr(self, "telemetry", None)
            replay = SessionReplayDialog(
                get_logs_dir() / "sessions",
                parent=self,
                active_session_path=telemetry.path if telemetry is not None else None,
            )
            display_view = getattr(self, "_display_replay_view", None)
            if display_view is not None:
                replay.view_changed.connect(display_view)
            self._session_replay = replay
        replay.show()
        replay.raise_()
        replay.activateWindow()

    def show_pointing_server(self):
        """Report the current listener independently of the antenna link."""
        server = getattr(self, "_pointing_server", None)
        status = server.status if server is not None else None
        if status is None:
            text = getattr(self, "_pointing_server_error", None) or (
                "The pointing server is disabled. To enable it, open Settings, show unset settings, "
                "edit POINTING_SERVER, then restart Antrack."
            )
        elif status.address is not None and status.state == "listening":
            host, port = status.address
            address = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
            text = f"Listening on {address}\nTCP / JSON Lines\nConnected clients: {status.client_count}"
            if status.snapshot_error:
                text += f"\nSnapshot error: {status.snapshot_error}"
        else:
            text = status.error or f"Pointing server is {status.state}."
        QMessageBox.information(self, "Pointing Server", text)

    def show_about(self):
        """Display the About dialog."""
        QMessageBox.about(
            self,
            "About Antenna Tracker",
            f"Antenna Noise Tracker {version}\n\n"
            f"Author: Stephane Rey\n"
            f"Date: 10.09.2025",
        )

    def show_log_viewer(self):
        """Show the log viewer dialog."""
        try:
            LogViewerDialog(self).exec_()
        except Exception as exc:
            self.logger.error(f"Erreur show_log_viewer: {exc}")
            QMessageBox.warning(self, "Application Log", f"Unable to open the log: {exc}")
