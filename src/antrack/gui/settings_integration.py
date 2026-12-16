"""Connect the settings editor to the running application."""

from configparser import Error as ConfigError

from PyQt5.QtWidgets import QMessageBox

from antrack.core.application_config import APPLICATION_SECTION
from antrack.core.time_config import TIME_SYNC_SECTION
from antrack.gui.axis_parameters_ui import AxisParametersPage
from antrack.gui.favorites import FavoriteTargets
from antrack.gui.flyby_precision_ui import FlybyPrecisionPage
from antrack.gui.settings_ui import SettingsDialog
from antrack.tracking.horizon import HORIZON_SECTION, HorizonFormatError, load_artificial_horizon
from antrack.utils.settings_loader import SettingsSnapshot, open_settings_snapshot
from antrack.utils.settings_schema import SCAN_SECTION, get_setting_spec


class SettingsUiMixin:
    def show_settings(self) -> None:
        dialog = getattr(self, "_settings_dialog", None)
        if dialog is None:
            try:
                snapshot = open_settings_snapshot()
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
                axis_parameters=AxisParametersPage(self._axis_parameters_context, self.settings),
                flyby_precision=FlybyPrecisionPage(flyby_diagnostics) if flyby_diagnostics is not None else None,
                time_sync=create_time_page() if create_time_page is not None else None,
            )
            dialog.file_saved.connect(self._on_configuration_saved)
            dialog.preferences_saved.connect(self._on_preferences_saved)
            dialog.finished.connect(self._release_settings_dialog)
            self._settings_dialog = dialog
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
        changed = {(section.casefold(), key.casefold()) for section, key in fields}
        if any(section == TIME_SYNC_SECTION.casefold() for section, _ in changed):
            apply_time = getattr(self, "_apply_time_sync_configuration", None)
            if apply_time is not None:
                apply_time(snapshot.settings)
        if any(section == APPLICATION_SECTION.casefold() for section, _ in changed):
            apply_application = getattr(self, "_apply_application_configuration", None)
            if apply_application is not None:
                apply_application(snapshot.settings, changed=fields, path=snapshot.path)
        if {key for section, key in changed if section == "sdr"} & {
            "source_mode", "udp_bind_host", "udp_bind_port", "udp_peer_host",
        }:
            apply_source = getattr(self, "_apply_sdr_input_settings", None)
            if apply_source is not None:
                apply_source(snapshot.settings)
        if any(section == HORIZON_SECTION.casefold() for section, _key in changed):
            self._update_horizon_restart_notice(snapshot)
        connection_updates = {}
        for section, values in snapshot.settings.items():
            for key, value in values.items():
                field = (section.casefold(), key.casefold())
                if field not in changed:
                    continue
                if field == (SCAN_SECTION.casefold(), "settle_timeout_margin_s"):
                    self.settings.setdefault(SCAN_SECTION, {})[field[1]] = value
                    continue
                spec = get_setting_spec(section, key)
                if spec is not None and spec.activation == "reconnect":
                    connection_updates.setdefault(section, {})[key] = value
        if connection_updates:
            self.queue_connection_settings(connection_updates)

    def _update_horizon_restart_notice(self, snapshot: SettingsSnapshot) -> None:
        try:
            saved = load_artificial_horizon(snapshot.settings)
        except HorizonFormatError:
            return
        active = getattr(getattr(self, "ephem", None), "horizon_profile", None)
        pending = saved != active
        self._show_pending_horizon(pending)
        if pending:
            self.status_bar.showMessage("Site horizon saved. Restart Antrack to apply it.", 8000)

    def _on_preferences_saved(self, values: dict[str, object]) -> None:
        favorites = getattr(self, "favorites", None)
        if favorites is not None and FavoriteTargets.settings_key in values:
            favorites.reload_preferences()
        noise_monitor = getattr(self, "noise_measurement_widget", None)
        if noise_monitor is not None and any(key.startswith("noise_monitor/") for key in values):
            noise_monitor.apply_saved_preferences(values)
