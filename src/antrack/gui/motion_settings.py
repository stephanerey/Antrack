"""Apply saved antenna settings at the controller's safe boundaries."""

from __future__ import annotations

from antrack.core.antenna.operational_status import antenna_forced_return_axes
from antrack.core.antenna.position_offsets import load_position_offsets
from antrack.core.antenna.types import AntennaConnectionMode
from antrack.tracking.motion_refresh import motion_setting_value


_SCAN_PHASES = {"queued", "running", "paused", "move", "settle", "measure"}
_MANUAL_SPEED = {("ANTENNA", f"{axis}_speed_manual") for axis in ("az", "el")}
_OFFSETS = {("ANTENNA", f"{axis}_position_offset") for axis in ("az", "el")}
_NEXT_OPERATION = _MANUAL_SPEED | {
    ("ANTENNA", "positioning_az_error_threshold"), ("ANTENNA", "positioning_el_error_threshold"),
    ("ANTENNA", "positioning_stable_cycles"), ("ANTENNA", "rate_display_decimals"),
}
_RATE_ESTIMATION = {("ANTENNA", "rate_estimation_window_s"), ("ANTENNA", "rate_estimation_smoothing_alpha")}


class MotionSettingsMixin:
    def settings_scan_busy(self) -> bool:
        return bool(
            getattr(self, "_scan_current_stage", None) in _SCAN_PHASES
            or getattr(self, "_scan_repeat_pending", False)
            or getattr(self, "_scan_paused", False)
        )

    def _motion_settings_blocked(self) -> bool:
        client = getattr(self, "axis_client", None)
        positioner = getattr(self, "positioner", None)
        positioning_start = getattr(self, "_positioning_start_pending", None)
        positioning_queued = (
            positioning_start is not None and positioning_start == getattr(self, "_positioning_start_generation", 0)
        )
        return bool(
            self.settings_scan_busy()
            or getattr(self, "_replay_display_active", False)
            or getattr(self, "_tracking_start_request", None) is not None
            or positioning_queued
            or any(getattr(self, "_manual_jog_state", {}).values())
            or getattr(self, "_manual_recovery_axes", ())
            or antenna_forced_return_axes(client)
            or (positioner is not None and positioner.is_running())
        )

    def motion_settings_busy(self, *, allow_tracking_cycle: bool = False) -> bool:
        if self._motion_settings_blocked():
            return True
        tracker = getattr(self, "tracker", None)
        if tracker is not None and tracker.is_running():
            return not allow_tracking_cycle
        client = getattr(self, "axis_client", None)
        if client is None or not client.is_connected():
            return False
        if client.current_mode() == AntennaConnectionMode.AXIS_DRIVER:
            return not self.preview_axes_stationary()
        # Backends with no drive register keep their native status indication.
        status = client.axis_status
        return any(
            str(getattr(status.get(axis), "display_name", status.get(axis, ""))).upper() != "STOP"
            for axis in ("azimuth", "elevation")
        )

    def cancel_motion_configuration(self) -> None:
        tracker = getattr(self, "tracker", None)
        if tracker is not None:
            tracker.cancel_runtime_settings()

    def apply_motion_configuration(self, settings: dict, fields, *, allow_tracking_cycle: bool = False, revision=None) -> bool:
        """Acknowledge a settings group only after it reached its safe boundary."""
        keys = {(section.upper(), key.lower()) for section, key in fields}
        scan_keys = {field for field in keys if field[0] == "SCAN"}
        if keys - scan_keys <= _NEXT_OPERATION:
            # The positioner snapshots these at launch, and manual speed is used
            # when the next jog starts. A repeating scan keeps its current budget.
            return not scan_keys or not self.settings_scan_busy()
        if self.motion_settings_busy(allow_tracking_cycle=allow_tracking_cycle):
            return False

        tracker = getattr(self, "tracker", None)
        if tracker is not None:
            if tracker.is_running():
                # This predicate is also checked by the worker, without Qt I/O.
                # A scan/manual/recovery operation may have begun since Apply.
                return tracker.stage_runtime_settings(settings, lambda: not self._motion_settings_blocked(), revision=revision)
            diagnostics_changed = any(section == "TRACKING_DIAGNOSTICS" for section, _ in keys)
            if not tracker.configure_while_idle(settings, diagnostics_changed=diagnostics_changed):
                return False

        client = getattr(self, "axis_client", None)
        if client is not None and keys & _OFFSETS:
            client.set_position_offsets(load_position_offsets(settings))
        if client is not None and keys & _RATE_ESTIMATION:
            antenna = settings.get("ANTENNA", {})
            client.configure_rate_estimation(
                float(antenna.get("rate_estimation_window_s", 2.0)),
                float(antenna.get("rate_estimation_smoothing_alpha", 0.35)),
            )
        return True

    def refresh_motion_configuration(self, fields) -> None:
        keys = {(section.upper(), key.lower()) for section, key in fields}
        antenna = self.settings.get("ANTENNA", {})
        for axis, gauge in (("az", getattr(self, "g1", None)), ("el", getattr(self, "g2", None))):
            tolerance = f"{axis}_tracking_error_threshold"
            fallback = f"{axis}_error_threshold"
            if gauge is not None and keys & {("ANTENNA", tolerance), ("ANTENNA", fallback)}:
                gauge.set_error_threshold(float(motion_setting_value(antenna, tolerance)))
        if keys & _MANUAL_SPEED:
            self._set_default_manual_rates()
        mechanical = any(section == "AXIS_REPOSITIONING" for section, _ in keys) or bool(keys & (
            _OFFSETS | {("ANTENNA", "az_forbidden_ranges"), ("ANTENNA", "el_forbidden_ranges")}
        ))
        if mechanical:
            self._refresh_position_offset_indicator()
            self._refresh_effective_axis_limits()
            self._refresh_tracking_permission_ui()
            client = getattr(self, "axis_client", None)
            if keys & _OFFSETS and client is not None and client.is_connected():
                # Reuse the cached position stamp. A calibration edit does not
                # turn the cached feedback into a new position measurement.
                self.ui_display_antenna_status(client.get_antenna_telemetry())
            page = getattr(getattr(self, "_settings_dialog", None), "axis_parameters_page", None)
            if update := getattr(page, "update_settings", None):
                update(self.settings)
