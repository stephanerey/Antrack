"""Connect the settings editor to the running application."""

from configparser import Error as ConfigError

from PyQt5.QtWidgets import QMessageBox

from antrack.gui.axis_parameters_ui import AxisParametersPage
from antrack.gui.favorites import FavoriteTargets
from antrack.gui.flyby_precision_ui import FlybyPrecisionPage
from antrack.gui.settings_ui import SettingsDialog
from antrack.utils.settings_loader import SettingsSnapshot


class SettingsUiMixin:
    def show_settings(self) -> None:
        dialog = getattr(self, "_settings_dialog", None)
        if dialog is None:
            try:
                snapshot = getattr(self, "_settings_saved", None) or self._profile_snapshot()
            except (ConfigError, OSError, ValueError) as exc:
                QMessageBox.warning(self, "Settings", f"Unable to open the configuration file.\n\n{exc}")
                return

            favorites = getattr(self, "favorites", None)
            noise_monitor = getattr(self, "noise_measurement_widget", None)
            flyby_diagnostics = getattr(getattr(self, "ephem", None), "flyby_diagnostics", None)
            create_time_page = getattr(self, "create_time_sync_page", None)
            dialog = SettingsDialog(
                snapshot,
                self,
                qt_defaults={FavoriteTargets.settings_key: favorites.settings_records()} if favorites is not None else None,
                audio_outputs=noise_monitor.audio_output_choices() if noise_monitor is not None else (),
                axis_parameters_factory=lambda: AxisParametersPage(self._axis_parameters_context, self.settings),
                flyby_precision_factory=(lambda: FlybyPrecisionPage(flyby_diagnostics)) if flyby_diagnostics is not None else None,
                time_sync=create_time_page() if create_time_page is not None else None,
                tracking_active=lambda: bool(getattr(self, "tracker", None) and self.tracker.is_running()
                                             and not self.motion_settings_busy(allow_tracking_cycle=True)),
                tracking_generation=lambda: getattr(getattr(self, "tracker", None), "runtime_settings_generation", None),
                active_settings=lambda: self.settings,
                check_approval=getattr(self, "_project_settings_approval", None),
                pointing_status=self._pointing_settings_status,
            )
            dialog.file_saved.connect(self._on_configuration_saved)
            dialog.retry_requested.connect(self._retry_settings_activation)
            dialog.revert_requested.connect(self._revert_pending_settings)
            dialog.finished.connect(self._release_settings_dialog)
            self._settings_dialog = dialog
            self._show_settings_activation()
            dialog.check_external_changes()
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _release_settings_dialog(self, _result: int) -> None:
        dialog = self._settings_dialog
        self._settings_dialog = None
        restore_time = getattr(self, "_restore_saved_time_sync", None)
        if restore_time is not None:
            restore_time()
        dialog.deleteLater()

    def close_settings(self) -> None:
        dialog = getattr(self, "_settings_dialog", None)
        if dialog is not None:
            dialog.reject()

    def _axis_parameters_context(self) -> tuple[object | None, str]:
        if getattr(self, "_replay_display_active", False):
            return None, "Axis readback is available in live mode."
        controller = getattr(self, "axis_client", None)
        if controller is None or not self.has_connection():
            return None, "Connect AxisDriver to read its registers."
        if self.selected_antenna_mode() != "axis_driver":
            return None, "Register readback is available for the direct AxisDriver connection."
        scan_busy = getattr(self, "_scan_current_stage", None) in {"queued", "running", "paused", "move", "settle", "measure"}
        if (self._motion_controller_running() or scan_busy or getattr(self, "_scan_repeat_pending", False)
                or getattr(self, "_tracking_start_request", None) is not None
                or any(getattr(self, "_manual_jog_state", {}).values())):
            return controller, "Cached values · Stop motion and scanning before requesting a fresh read."
        return controller, ""

    def _on_configuration_saved(
        self, snapshot: SettingsSnapshot, fields: frozenset[tuple[str, str]]
    ) -> None:
        dialog = getattr(self, "_settings_dialog", None)
        expected = getattr(dialog, "confirmed_tracking_generation", None)
        tracker = getattr(self, "tracker", None)
        generation_matches = expected is None or getattr(tracker, "runtime_settings_generation", None) is expected
        self._schedule_settings_activation(snapshot, fields,
                                           allow_cycle=generation_matches and bool(getattr(dialog, "apply_on_next_cycle", False)))
