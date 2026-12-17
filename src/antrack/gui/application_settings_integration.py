"""Apply application startup and notification-area preferences."""

from PyQt5.QtWidgets import QMenu, QStyle, QSystemTrayIcon

from antrack.core.application_config import (
    APPLICATION_SECTION,
    LEGACY_APPLICATION_SECTION,
    ApplicationSettings,
    ApplicationSettingsError,
    load_application_settings,
)
from antrack.core.windows_startup import WindowsStartupError, configure_startup


class ApplicationSettingsMixin:
    def setup_application_settings(self) -> None:
        self._application_settings = ApplicationSettings()
        self._application_tray = None
        self._apply_application_configuration(self.settings)

    def _apply_application_configuration(self, settings, *, changed=(), path=None, strict=False) -> None:
        try:
            configuration = load_application_settings(settings)
        except ApplicationSettingsError as exc:
            if strict:
                raise
            self.logger.warning("Application settings not applied: %s/%s · %s", APPLICATION_SECTION, exc.field, exc)
            return

        if any((section, "START_WITH_WINDOWS") in changed for section in (APPLICATION_SECTION, LEGACY_APPLICATION_SECTION)):
            try:
                configure_startup(configuration.start_with_windows, config_path=path)
            except WindowsStartupError as exc:
                if strict:
                    raise
                self.status_bar.showMessage(f"Windows startup setting could not be applied · {exc}", 8000)
                self.logger.warning("Unable to configure Windows startup: %s", exc)
        self._application_settings = configuration
        self._update_application_tray()

    def _update_application_tray(self) -> None:
        show_icon = self._application_settings.tray_icon and QSystemTrayIcon.isSystemTrayAvailable()
        if show_icon and self._application_tray is None:
            icon = self.windowIcon()
            if icon.isNull():
                icon = self.style().standardIcon(QStyle.SP_ComputerIcon)
            self._application_tray = QSystemTrayIcon(icon, self)
            self._application_tray.setToolTip("Antrack")
            menu = QMenu(self)
            menu.addAction("Open Antrack", self.showNormal)
            menu.addAction("Time Sync…", self._show_time_sync_from_tray)
            menu.addAction("Quit", self.close)
            self._application_tray.setContextMenu(menu)
            self._application_tray.activated.connect(self._activate_application_tray)
        if self._application_tray is not None:
            self._application_tray.setVisible(show_icon)

    def _activate_application_tray(self, reason) -> None:
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.showNormal()
            self.raise_()
            self.activateWindow()

    def _show_time_sync_from_tray(self) -> None:
        self.showNormal()
        self.show_time_sync_settings()

    def _show_application_notification(self, title: str, message: str) -> None:
        if self._application_tray is not None and self._application_tray.isVisible():
            self._application_tray.showMessage(title, message)

    def _hide_application_minimized_window(self) -> None:
        if (self.isMinimized() and self._application_settings.minimize_to_tray
                and self._application_tray is not None and self._application_tray.isVisible()):
            self.hide()

    def close_application_settings(self) -> None:
        if self._application_tray is not None:
            self._application_tray.hide()
