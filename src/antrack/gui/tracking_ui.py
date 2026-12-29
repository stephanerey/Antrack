"""Tracking-related UI extraction for MainUi."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from math import isfinite

from PyQt5.QtGui import QFont
from PyQt5.QtCore import QTimer, Qt
from PyQt5.QtWidgets import (
    QGridLayout,
    QLabel,
    QMessageBox,
    QVBoxLayout,
    QWidget,
)

from antrack.core.antenna.operational_status import antenna_forced_return_axes
from antrack.tracking.motion_refresh import motion_setting_value
from antrack.gui.ui_styles import (
    green_label_color,
    lightgrey_label_color,
    orange_label_color,
    red_label_color,
    standard_label_color,
)
from antrack.gui.event_countdown import format_next_event_countdown, next_event_tooltip
from antrack.gui.replay_ui import block_live_command_during_replay
from antrack.gui.selected_target_ui import install_selected_target_layout, set_tracking_button_state
from antrack.gui.spacecraft_visibility import occultation_label, occultation_tooltip
from antrack.gui.target_table import TargetEntry, TargetTable
from antrack.gui.widgets.angle_gauge_widget import ScanAxisReadout
from antrack.gui.widgets.multi_track_card import MultiTrackStrip
from antrack.tracking.positioning import PositioningController
from antrack.tracking.tracking import Tracker, automatic_tracking_elevation_allowed
from antrack.tracking.tracking_diagnostics import load_tracking_diagnostics_config


def _distance_or_none(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value) and value > 0:
        return float(value)
    return None


def _short_azimuth_delta(az_deg: float, reference_deg: float) -> float:
    return (az_deg - reference_deg + 180.0) % 360.0 - 180.0


_DOPPLER_DETAILS = {
    "station_range_rate_unavailable": "The station range rate is unavailable for this epoch.",
    "catalog_has_no_velocity": "The target catalog has no range rate.",
    "common_sightline_unavailable": "The two velocity terms are unavailable on a common line of sight and epoch.",
    "not_applicable": "This target has no planet or probe term.",
}

_MANUAL_JOG_BUTTONS = (
    ("pushButton_antenna_manual_left", "az", "CCW"),
    ("pushButton_antenna_manual_right", "az", "CW"),
    ("pushButton_antenna_manual_up", "el", "UP"),
    ("pushButton_antenna_manual_bottom", "el", "DOWN"),
)


class TrackingUiMixin:
    """Keep tracking selection and tracking-state UI logic out of main_ui.py."""

    _DEFAULT_MANUAL_AZ_RATE = 150.0
    _DEFAULT_MANUAL_EL_RATE = 150.0

    def setup_manual_antenna_controls(self):
        """Wire manual controls and initialize the idle state in Manual mode."""
        self._manual_control_mode = True
        self._manual_setpoint_mode = True
        self._manual_jog_state = {"az": None, "el": None}
        self._manual_recovery_axes: set[str] = set()

        command_signal = getattr(getattr(self, "axis_client", None), "manual_command_finished", None)
        if command_signal is not None:
            try:
                command_signal.disconnect(self._on_manual_command_finished)
            except Exception:
                pass
            command_signal.connect(self._on_manual_command_finished)

        manual_btn = getattr(self, "pushButton_antenna_manual", None)
        if manual_btn is not None:
            manual_btn.setCheckable(False)
            try:
                manual_btn.clicked.disconnect()
            except Exception:
                pass
            manual_btn.setText("Emergency Stop")
            manual_btn.setToolTip("Stop both antenna axes immediately.")
            manual_btn.clicked.connect(self.on_emergency_stop_clicked)

        goto_btn = getattr(self, "pushButton_antenna_manual_goto", None)
        if goto_btn is not None:
            goto_btn.clicked.connect(self.on_manual_goto_clicked)

        for attr_name, axis, direction in _MANUAL_JOG_BUTTONS:
            button = getattr(self, attr_name, None)
            if button is None:
                continue
            button.setAutoRepeat(False)
            button.pressed.connect(lambda a=axis, d=direction: self._start_manual_jog(a, d))
            button.released.connect(lambda a=axis: self._stop_manual_jog(a))

        self._set_manual_control_mode(True)

    def _antenna_settings(self) -> dict:
        settings = getattr(self, "settings", None)
        if not isinstance(settings, dict):
            return {}
        return settings.get("ANTENNA", settings.get("antenna", {})) or {}

    def _scan_probe_tracking_offset(self) -> tuple[float, float]:
        az = float(getattr(self, "_scan_probe_offset_az_deg", 0.0) or 0.0)
        el = float(getattr(self, "_scan_probe_offset_el_deg", 0.0) or 0.0)
        return az, el

    def _apply_tracking_offset_to_pointing(self, az_deg: float, el_deg: float) -> tuple[float, float]:
        probe_az, probe_el = self._scan_probe_tracking_offset()
        return float(az_deg) + probe_az, float(el_deg) + probe_el

    def _tracking_theoretical_pointing(self) -> tuple[float, float] | None:
        tracked_object = getattr(self, "tracked_object", None)
        az = getattr(tracked_object, "az_theoretical_deg", None)
        el = getattr(tracked_object, "el_theoretical_deg", None)
        if not isinstance(az, (int, float)) or not isinstance(el, (int, float)):
            return None
        return float(az), float(el)

    def _refresh_tracking_setpoints_from_theoretical(self) -> bool:
        if getattr(self, "_manual_setpoint_mode", False):
            return False
        theoretical = self._tracking_theoretical_pointing()
        if theoretical is None or not hasattr(self, "tracked_object"):
            return False
        az_set, el_set = self._apply_tracking_offset_to_pointing(*theoretical)
        self.tracked_object.az_set = float(az_set)
        self.tracked_object.el_set = float(el_set)
        return True

    def _update_selected_target_snr_display(self, snr_db: float, mode: str) -> None:
        if hasattr(self, "target_snr_label"):
            if isinstance(snr_db, (int, float)):
                self.target_snr_label.setText(f"{float(snr_db):.2f} dB ({mode})")
            else:
                self.target_snr_label.setText("-")

    def _set_scan_probe_offset_state(self, az_offset_deg: float, el_offset_deg: float) -> None:
        self._scan_probe_offset_az_deg = float(az_offset_deg)
        self._scan_probe_offset_el_deg = float(el_offset_deg)
        if hasattr(self, "tracked_object"):
            self.tracked_object.scan_probe_offset_az_deg = float(az_offset_deg)
            self.tracked_object.scan_probe_offset_el_deg = float(el_offset_deg)
        self._refresh_tracking_setpoints_from_theoretical()

    def set_scan_probe_offset(self, az_offset_deg: float, el_offset_deg: float) -> None:
        self._set_scan_probe_offset_state(az_offset_deg, el_offset_deg)

    def clear_scan_probe_offset(self) -> None:
        self.set_scan_probe_offset(0.0, 0.0)

    def _cancel_tracking_start(self) -> None:
        self._auto_restart_tracking = False
        if getattr(self, "_tracking_start_request", None) is not None:
            self._tracking_start_request = None
            set_tracking_button_state(getattr(self, "pushButton_antenna_track", None))

    def _cancel_scan_for_motion_stop(self, *, tracking_only: bool = False) -> None:
        scan = getattr(self, "scan_session", None)
        if scan is None or (tracking_only and getattr(self, "_scan_active_center_mode", "") != "tracking_relative"):
            return
        if scan.is_running() or getattr(self, "_scan_repeat_pending", False):
            try:
                self._stop_scan_session()
            except Exception as exc:
                self.logger.error("Scan cancellation during motion stop: %s", exc)

    def _stop_tracking_loop_from_ui(self, *, preserve_axes=()):
        """Stop motor tracking while keeping the selected ephemeris active."""
        self._cancel_tracking_start()
        self._cancel_scan_for_motion_stop(tracking_only=True)
        try:
            self.logger.info("[UI] STOP tracking")
        except Exception:
            pass
        try:
            if getattr(self, "tracker", None) is not None:
                if preserve_axes:
                    self.tracker.stop(preserve_axes=preserve_axes)
                else:
                    self.tracker.stop()
        except Exception:
            pass
        self.stop_tracking_ui_timer()
        self._ui_show_tracking_stopped()
        set_tracking_button_state(getattr(self, "pushButton_antenna_track", None))

    def _stop_positioning_loop_from_ui(self, *, preserve_axes=()):
        """Stop the fixed-position controller and restore the idle UI state."""
        try:
            if getattr(self, "positioner", None) is not None:
                if preserve_axes:
                    self.positioner.stop(preserve_axes=preserve_axes)
                else:
                    self.positioner.stop()
        except Exception:
            pass
        self.stop_tracking_ui_timer()
        self._ui_show_tracking_stopped()
        set_tracking_button_state(getattr(self, "pushButton_antenna_track", None))

    def _motion_controller_running(self) -> bool:
        tracker_running = bool(getattr(self, "tracker", None) and self.tracker.is_running())
        positioner_running = bool(getattr(self, "positioner", None) and self.positioner.is_running())
        return tracker_running or positioner_running

    def _manual_control_widgets(self):
        return (
            "lineEdit_azimuth_goto_pos",
            "lineEdit_elevation_goto_pos",
            "lineEdit_azimuth_goto_rate",
            "lineEdit_elevation_goto_rate",
            "pushButton_antenna_manual_goto",
        )

    def _apply_manual_mode_ui(self):
        enabled = bool(getattr(self, "_manual_control_mode", False))
        for attr_name in self._manual_control_widgets():
            widget = getattr(self, attr_name, None)
            if widget is not None:
                widget.setEnabled(enabled)
        self._refresh_manual_jog_buttons()

    def _manual_jog_block_reason(self, axis: str, direction: str) -> str | None:
        checker = getattr(getattr(self, "axis_client", None), "manual_jog_block_reason", None)
        return checker(axis, direction) if callable(checker) else None

    def _refresh_manual_jog_buttons(self) -> None:
        enabled = bool(getattr(self, "_manual_control_mode", False))
        manual_jog_state = getattr(self, "_manual_jog_state", {})
        forced_axes = antenna_forced_return_axes(getattr(self, "axis_client", None))
        for name, axis, direction in _MANUAL_JOG_BUTTONS:
            button = getattr(self, name, None)
            if button is None:
                continue
            reason = self._manual_jog_block_reason(axis, direction)
            if manual_jog_state.get(axis) == direction:
                forced = axis.upper() in forced_axes
                if reason:
                    # A firmware takeover may end an outward jog, but an
                    # operator-owned jog still needs an explicit stop.
                    if forced and axis not in self._manual_recovery_axes:
                        manual_jog_state[axis] = None
                    else:
                        self._stop_manual_jog(axis)
                elif forced:
                    self._manual_recovery_axes.add(axis)
            button.setEnabled(enabled and reason is None)
            button.setToolTip(reason or "")

    def _set_default_manual_rates(self) -> None:
        antenna = self._antenna_settings()
        configured_rates = (
            (
                "lineEdit_azimuth_goto_rate",
                motion_setting_value(antenna, "az_speed_manual"),
                self._DEFAULT_MANUAL_AZ_RATE,
            ),
            (
                "lineEdit_elevation_goto_rate",
                motion_setting_value(antenna, "el_speed_manual"),
                self._DEFAULT_MANUAL_EL_RATE,
            ),
        )
        for attr_name, configured_rate, fallback_rate in configured_rates:
            widget = getattr(self, attr_name, None)
            if widget is not None:
                try:
                    rate = float(configured_rate)
                    if rate <= 0.0:
                        raise ValueError("manual speed must be positive")
                except (TypeError, ValueError):
                    rate = fallback_rate
                widget.setText(f"{rate:g}")

    def _set_manual_control_mode(self, enabled: bool):
        """Reflect the automatic Manual/Auto state without controlling motion."""
        enabled = bool(enabled)
        self._manual_control_mode = enabled
        if enabled:
            self._set_default_manual_rates()
        else:
            self._stop_manual_jog("az")
            self._stop_manual_jog("el")
        self._apply_manual_mode_ui()
        if enabled:
            try:
                if hasattr(self, "label_antenna_status"):
                    self.label_antenna_status.setText("Manual")
                    self.label_antenna_status.setStyleSheet(orange_label_color)
            except Exception:
                pass

    def on_manual_mode_toggled(self, checked: bool):
        """Compatibility hook: the mode is now driven by tracking state."""
        del checked
        self._apply_manual_mode_ui()

    def on_emergency_stop_clicked(self):
        """Stop motion controllers and unconditionally request both axes to stop."""
        self._cancel_tracking_start()
        self._positioning_start_generation = getattr(self, "_positioning_start_generation", 0) + 1
        self._positioning_start_pending = None
        self._cancel_scan_for_motion_stop()
        try:
            if getattr(self, "tracker", None) is not None:
                self.tracker.stop()
        except Exception as exc:
            self.logger.error(f"Emergency stop tracker error: {exc}")
        try:
            if getattr(self, "positioner", None) is not None:
                self.positioner.stop()
        except Exception as exc:
            self.logger.error(f"Emergency stop positioner error: {exc}")

        self.stop_tracking_ui_timer()
        self._manual_jog_state = {"az": None, "el": None}
        self._manual_recovery_axes = set()

        try:
            axis_client = getattr(self, "axis_client", None)
            if axis_client is not None:
                emergency_stop = getattr(axis_client, "emergency_stop_async", None)
                if callable(emergency_stop):
                    emergency_stop()
                else:
                    axis_client.stop_manual_axis_async("az")
                    axis_client.stop_manual_axis_async("el")
        except Exception as exc:
            self.logger.error(f"Emergency stop antenna command error: {exc}")

        self._ui_show_tracking_stopped()
        set_tracking_button_state(getattr(self, "pushButton_antenna_track", None))
        try:
            self.status_bar.showMessage("EMERGENCY STOP: antenna motion stopped", 5000)
        except Exception:
            pass

    def _manual_rate_for_axis(self, axis: str) -> float | None:
        edit_attr = "lineEdit_azimuth_goto_rate" if axis == "az" else "lineEdit_elevation_goto_rate"
        widget = getattr(self, edit_attr, None)
        raw = (widget.text() if widget is not None else "") or ""
        raw = raw.strip()
        if not raw:
            return None
        try:
            rate = float(raw)
        except Exception:
            return None
        return rate if isfinite(rate) and rate > 0 else None

    def _start_manual_jog(self, axis: str, direction: str):
        if block_live_command_during_replay(self):
            return
        if not getattr(self, "_manual_control_mode", False):
            return
        if not self.has_connection():
            return
        if self._manual_jog_block_reason(axis, direction):
            self._refresh_manual_jog_buttons()
            return
        if not getattr(self.axis_client, "supports_manual_jog", lambda: True)():
            QMessageBox.information(
                self,
                "Manual",
                "Manual jog is not available for the selected antenna backend.",
            )
            return

        rate = self._manual_rate_for_axis(axis)
        if rate is None:
            QMessageBox.information(
                self,
                "Manual",
                "Enter a positive speed for the selected axis.",
            )
            return

        self._cancel_scan_for_motion_stop()
        try:
            if getattr(self, "positioner", None) and self.positioner.is_running():
                self._stop_positioning_loop_from_ui()
            if getattr(self, "tracker", None) and self.tracker.is_running():
                self._stop_tracking_loop_from_ui()
        except Exception:
            pass

        try:
            self._manual_jog_state[axis] = direction
            if axis.upper() in antenna_forced_return_axes(self.axis_client):
                self._manual_recovery_axes.add(axis)
            self.axis_client.manual_jog_async(axis, direction, rate)

            if hasattr(self, "label_antenna_status"):
                self.label_antenna_status.setText("Manual")
                self.label_antenna_status.setStyleSheet(orange_label_color)
        except Exception as exc:
            self._manual_jog_state[axis] = None
            self._manual_recovery_axes.discard(axis)
            self.logger.error(f"_start_manual_jog error: {exc}")

    def _stop_manual_jog(self, axis: str):
        if not getattr(self, "axis_client", None):
            return
        if axis in getattr(self, "_manual_recovery_axes", ()):
            self._manual_recovery_axes.remove(axis)
        try:
            if axis == "az" and self._manual_jog_state.get("az") is not None:
                self._manual_jog_state["az"] = None
                self.axis_client.stop_manual_axis_async("az")
            elif axis == "el" and self._manual_jog_state.get("el") is not None:
                self._manual_jog_state["el"] = None
                self.axis_client.stop_manual_axis_async("el")
        except Exception as exc:
            self.logger.error(f"_stop_manual_jog error: {exc}")

        if not any(self._manual_jog_state.values()) and getattr(self, "_manual_control_mode", False):
            try:
                if hasattr(self, "label_antenna_status"):
                    self.label_antenna_status.setText("Manual")
                    self.label_antenna_status.setStyleSheet(orange_label_color)
            except Exception:
                pass

    def _on_manual_command_finished(self, command_name: str, success: bool, message: str):
        if success:
            return
        self.logger.error("Manual command %s failed: %s", command_name, message)
        if hasattr(self, "label_antenna_status"):
            self.label_antenna_status.setText("Manual command error")
            self.label_antenna_status.setStyleSheet(red_label_color)

    def on_manual_goto_clicked(self):
        if block_live_command_during_replay(self):
            return
        if not getattr(self, "_manual_control_mode", False):
            return
        if not self.has_connection():
            QMessageBox.warning(self, "Manual", "Connect to Axis first.")
            return

        az_widget = getattr(self, "lineEdit_azimuth_goto_pos", None)
        el_widget = getattr(self, "lineEdit_elevation_goto_pos", None)
        az_raw = (az_widget.text() if az_widget is not None else "") or ""
        el_raw = (el_widget.text() if el_widget is not None else "") or ""
        try:
            az_set = float(az_raw.strip())
            el_set = float(el_raw.strip())
            if not isfinite(az_set) or not isfinite(el_set):
                raise ValueError("Pointing angles must be finite")
        except Exception:
            QMessageBox.information(
                self,
                "Manual Goto",
                "Enter a valid azimuth and elevation.",
            )
            return

        self.start_fixed_positioning(az_set, el_set, label="Manual Goto")

    def _apply_manual_setpoints(self, az_set: float, el_set: float):
        """Load explicit AZ/EL setpoints into the shared tracking state and UI."""
        self.tracked_object.az_set = float(az_set)
        self.tracked_object.el_set = float(el_set)
        self.tracked_object.az_error = 0.0
        self.tracked_object.el_error = 0.0

        if hasattr(self, "label_antenna_az_set_deg"):
            self.label_antenna_az_set_deg.setText(f"{float(az_set):.2f}°")
        if hasattr(self, "label_antenna_el_set_deg"):
            self.label_antenna_el_set_deg.setText(f"{float(el_set):.2f}°")

        try:
            self.g1.set_setpoint(float(az_set))
            self.g2.set_setpoint(float(el_set))
        except Exception:
            pass

    def _ensure_positioner(self) -> bool:
        if self.positioner is not None and getattr(self.positioner, "axis_client_qt", None) is not self.axis_client:
            try:
                self.positioner.stop()
            except Exception:
                pass
            self.positioner = None
        if self.positioner is None:
            try:
                self.positioner = PositioningController(
                    self.axis_client,
                    self.settings,
                    self.thread_manager,
                    self.tracked_object,
                    telemetry=getattr(self, "telemetry", None),
                )
            except Exception as exc:
                self.logger.error(f"Impossible d'initialiser le positioner: {exc}")
                QMessageBox.warning(self, "Positioning", "Unable to initialize positioning.")
                return False
        elif not self.positioner.is_running():
            # An operation keeps the settings it starts with, including a pair of
            # pointing tolerances. An idle controller can be reused for a new one.
            self.positioner.configure_next_operation(self.settings)
        return True

    def _clear_selected_target_details(self):
        """Clear non-pointing fields when the target context is no longer an ephemeris object."""
        try:
            tracked_object = getattr(self, "tracked_object", None)
            if tracked_object is not None:
                tracked_object.distance_km = None
                tracked_object.distance_au = None
            text_fields = (
                "label_object_distance_km",
                "label_object_distance_au",
                "distance_label",
                "target_ra_label",
                "target_dec_label",
                "target_dist_au_label",
                "target_el_now_label",
                "target_next_event_label",
                "target_dur_label",
                "target_aos_label",
                "target_los_label",
                "target_max_el_label",
                "target_max_el_time_label",
            )
            for attr in text_fields:
                if hasattr(self, attr):
                    widget = getattr(self, attr)
                    widget.setText("-")
                    widget.setStyleSheet("")
                    try:
                        widget.setToolTip("-")
                    except Exception:
                        pass
            if hasattr(self, "target_visible_now_label"):
                self.target_visible_now_label.setText("-")
                self.target_visible_now_label.setStyleSheet("")
                try:
                    self.target_visible_now_label.setToolTip("-")
                except Exception:
                    pass
            self._update_spacecraft_details({})
            self._update_doppler_details({})
        except Exception as exc:
            self.logger.error(f"_clear_selected_target_details error: {exc}")

    def _start_fixed_positioning_motion(self, attempts_left: int = 20, generation: int | None = None):
        """Start fixed-position motion toward the already-loaded AZ/EL setpoints."""
        waiting = False
        try:
            if generation is not None and generation != getattr(self, "_positioning_start_generation", 0):
                return
            if not self.has_connection():
                self._positioning_motion_expected = False
                self.logger.warning("[Positioning] Start abandoned: antenna disconnected")
                self.status_bar.showMessage("Positioning unavailable: antenna disconnected", 5000)
                return
            if getattr(self, "tracker", None) and self.tracker.is_running():
                if attempts_left > 0:
                    waiting = True
                    QTimer.singleShot(
                        100,
                        lambda: self._start_fixed_positioning_motion(attempts_left - 1, generation),
                    )
                else:
                    self.logger.warning("[Positioning] Tracker still running; fixed-position restart abandoned")
                    self._positioning_motion_expected = False
                    self.status_bar.showMessage("Stop tracking before starting positioning.", 5000)
                return
            if getattr(self, "positioner", None) and self.positioner.is_running():
                if attempts_left > 0:
                    waiting = True
                    QTimer.singleShot(
                        100,
                        lambda: self._start_fixed_positioning_motion(attempts_left - 1, generation),
                    )
                else:
                    self._positioning_motion_expected = False
                    self.logger.warning("[Positioning] Previous positioner still running; restart abandoned")
                    self.status_bar.showMessage("Wait for the previous movement to stop.", 5000)
                return
            if not self._ensure_positioner():
                return
            if hasattr(self, "pushButton_antenna_track"):
                self.pushButton_antenna_track.setEnabled(True)
            self.positioner.start()
            if not self.positioner.is_running():
                self._positioning_motion_expected = False
                self.logger.error("[Positioning] Worker failed to start")
                self.status_bar.showMessage("Positioning is unavailable.", 5000)
                return
            set_tracking_button_state(getattr(self, "pushButton_antenna_track", None), positioning=True)
            self._positioning_motion_expected = True
            self.start_tracking_ui_timer()
            label = getattr(self, "_pending_positioning_label", "Positioning")
            self.status_bar.showMessage(f"{label} in progress", 3000)
        except Exception as exc:
            self.logger.error(f"_start_fixed_positioning_motion error: {exc}")
        finally:
            if not waiting and (generation is None or generation == getattr(self, "_positioning_start_generation", 0)):
                self._positioning_start_pending = None

        try:
            self._update_tracking_ui()
        except Exception:
            pass

    def start_fixed_positioning(self, az_set: float, el_set: float, label: str = "Goto"):
        """Drive the antenna to a fixed AZ/EL target and stop on arrival."""
        self._cancel_scan_for_motion_stop()
        self._cancel_tracking_start()
        self._manual_setpoint_mode = True
        self._positioning_start_generation = getattr(self, "_positioning_start_generation", 0) + 1
        generation = self._positioning_start_generation
        self._positioning_motion_expected = False
        self._pending_positioning_label = str(label)

        if getattr(self, "tracker", None) and self.tracker.is_running():
            self._stop_tracking_loop_from_ui()
        if getattr(self, "positioner", None) and self.positioner.is_running():
            self._stop_positioning_loop_from_ui()

        try:
            self.ephem.stop_object("primary")
        except Exception:
            pass

        self._mark_fixed_target(str(label), "Fixed")
        self._apply_manual_setpoints(az_set, el_set)
        telemetry = getattr(self, "telemetry", None)
        if telemetry is not None:
            telemetry.publish(
                "target", "fixed_position", {"name": label, "object_type": "Fixed", "az": az_set, "el": el_set}
            )
        if hasattr(self, "pushButton_antenna_track"):
            self.pushButton_antenna_track.setEnabled(True)
            set_tracking_button_state(self.pushButton_antenna_track)

        try:
            if hasattr(self, "label_tracked_object"):
                self.label_tracked_object.setText(label)
                self._apply_selected_target_header_style()
        except Exception:
            pass

        self._clear_selected_target_details()
        self.status_bar.showMessage(f"Starting {label}…", 3000)
        self._positioning_start_pending = generation
        QTimer.singleShot(
            100,
            lambda: self._start_fixed_positioning_motion(attempts_left=20, generation=generation),
        )

    def _apply_selected_target_header_style(self):
        """Keep the selected-target header centered and visually prominent."""
        if not hasattr(self, "label_tracked_object"):
            return
        self.label_tracked_object.setAlignment(Qt.AlignCenter)
        font = self.label_tracked_object.font() or QFont()
        base_size = getattr(self, "_selected_target_header_base_point_size", None)
        if not isinstance(base_size, int) or base_size <= 0:
            base_size = font.pointSize()
            if base_size <= 0:
                base_size = 9
            self._selected_target_header_base_point_size = base_size
        font.setBold(True)
        font.setPointSize(max(14, base_size + 2))
        self.label_tracked_object.setFont(font)
        self.label_tracked_object.setStyleSheet(orange_label_color)

    def _select_target_from_card(self, obj_type: str, name: str):
        table = getattr(self, "target_table", None)
        entry = table.entry_for(obj_type, name) if table is not None else TargetEntry(obj_type, name, name)
        return self._activate_target(entry)

    def _target_selection_blocked(self) -> bool:
        if block_live_command_during_replay(self):
            return True
        active_scan = getattr(self, "_scan_current_stage", None) in {
            "queued", "running", "paused", "move", "settle", "measure",
        } or getattr(self, "_scan_repeat_pending", False)
        if (
            self._motion_controller_running()
            or getattr(self, "_tracking_start_request", None) is not None
            or any(getattr(self, "_manual_jog_state", {}).values())
            or active_scan
        ):
            self.status_bar.showMessage("Stop movement or scanning before changing the target.", 4000)
            return True
        return False

    def _clear_spacecraft_target_pose(self) -> None:
        clear_pose = getattr(getattr(self, "multi_cards", None), "clear_spacecraft_pose", None)
        if callable(clear_pose):
            clear_pose()

    def _mark_fixed_target(self, name: str, object_type: str) -> None:
        self._active_catalog_target = None
        table = getattr(self, "target_table", None)
        if table is not None:
            table.set_active(TargetEntry(object_type, name, name))
        self._selected_target_name = name
        clear_preview = getattr(self, "clear_calibration_preview", None)
        if callable(clear_preview):
            clear_preview()
        self._clear_spacecraft_target_pose()

    def _activate_target(self, entry: TargetEntry) -> bool:
        if not entry.query or self._target_selection_blocked():
            return False
        self._manual_setpoint_mode = False
        self._auto_restart_tracking = False
        self._active_catalog_target = entry
        table = getattr(self, "target_table", None)
        if table is not None:
            table.set_active(entry)
        self._clear_spacecraft_target_pose()
        self._selected_target_name = entry.name
        self._prime_selected_target_display(entry.name, entry.object_type)
        self.ephem.start_object("primary", entry.object_type, entry.query, interval=0.1)
        request_preview = getattr(self, "request_calibration_plot_refresh", None)
        if callable(request_preview):
            request_preview(step_s=2.0, target=(entry.object_type, entry.query))
        self.status_bar.showMessage(f"Target selected: {entry.name}", 3000)
        return True

    def _on_target_row_requested(self, entry: TargetEntry) -> None:
        try:
            self._activate_target(entry)
        except Exception as exc:
            self.logger.error("Sélection de cible impossible : %s", exc)
            self.status_bar.showMessage("Unable to select the target.", 4000)

    def _prime_selected_target_display(self, name: str, obj_type: str):
        """Show the newly selected target immediately while fresh ephemeris is loading."""
        try:
            if getattr(self, "_tracking_start_request", None) is not None:
                self._cancel_tracking_start()
            telemetry = getattr(self, "telemetry", None)
            if telemetry is not None:
                telemetry.publish("target", "ephemeris", {"name": name, "object_type": obj_type}, valid=False)
            if hasattr(self, "label_tracked_object"):
                self.label_tracked_object.setText(str(name or "-"))
                self._apply_selected_target_header_style()

            self._clear_selected_target_details()

            running = self._motion_controller_running()
            if not running:
                self.tracked_object.az_set = None
                self.tracked_object.el_set = None
                self.tracked_object.az_theoretical_deg = None
                self.tracked_object.el_theoretical_deg = None
                for attr in ("label_antenna_az_set_deg", "label_antenna_el_set_deg"):
                    if hasattr(self, attr):
                        widget = getattr(self, attr)
                        widget.setText("-")
                        widget.setStyleSheet("")
                self._update_tracking_ui()
        except Exception as exc:
            self.logger.error(f"_prime_selected_target_display error: {exc}")

    def _setup_selected_target_groupbox(self) -> bool:
        """Create the live target-info labels inside groupBox_SelectedTarget when available."""
        group = getattr(self, "groupBox_SelectedTarget", None)
        if group is None:
            return False
        if getattr(self, "_selected_target_groupbox_ready", False):
            return True

        self._selected_target_groupbox_ready = True

        if not hasattr(self, "label_tracked_object"):
            self.label_tracked_object = QLabel("-", group)
        self.label_tracked_object.setTextFormat(Qt.PlainText)
        self._apply_selected_target_header_style()

        for attr in (
            "label_LocalTime_10",
            "label_LocalTime_11",
            "label_LocalTime_19",
            "label_antenna_az_set_deg",
            "label_antenna_el_set_deg",
            "label_object_distance_km",
        ):
            if hasattr(self, attr):
                try:
                    getattr(self, attr).hide()
                except Exception:
                    pass

        panel = QWidget(group)
        panel.setObjectName("selected_target_info_panel")

        layout = QGridLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setHorizontalSpacing(8)
        layout.setVerticalSpacing(3)
        layout.setColumnStretch(1, 1)

        def add_row(row: int, title: str, attr_name: str):
            title_label = QLabel(title, panel)
            value_label = QLabel("-", panel)
            title_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            value_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            title_label.setMinimumWidth(82)
            value_label.setStyleSheet("")
            setattr(self, attr_name, value_label)
            layout.addWidget(title_label, row, 0)
            layout.addWidget(value_label, row, 1)
            return title_label, value_label

        add_row(0, "Azimuth", "label_antenna_az_set_deg")
        add_row(1, "Elevation", "label_antenna_el_set_deg")
        add_row(2, "Distance (km)", "label_object_distance_km")
        add_row(3, "RA", "target_ra_label")
        add_row(4, "DEC", "target_dec_label")
        add_row(5, "Distance (AU)", "target_dist_au_label")
        self.target_visibility_title, _ = add_row(6, "Visible", "target_visible_now_label")
        add_row(7, "EL Now", "target_el_now_label")
        add_row(8, "Next Event", "target_next_event_label")
        add_row(9, "Duration", "target_dur_label")
        add_row(10, "AOS", "target_aos_label")
        add_row(11, "LOS", "target_los_label")
        add_row(12, "Max EL", "target_max_el_label")
        add_row(13, "Max EL @", "target_max_el_time_label")
        self._spacecraft_doppler_rows = (
            add_row(14, "Observer – Planet", "target_doppler_planet_label"),
            add_row(15, "Spacecraft – Planet", "target_doppler_probe_label"),
        )
        self.target_doppler_title, _ = add_row(16, "Doppler factor", "target_doppler_label")
        add_row(17, "Radial velocity", "target_radial_velocity_label")
        self._spacecraft_detail_rows = (
            add_row(18, "Occultation", "target_occultation_label"),
            add_row(19, "Next transition", "target_occultation_event_label"),
            add_row(20, "Trajectory", "target_trajectory_label"),
        )
        for name, value in (*self._spacecraft_doppler_rows, *self._spacecraft_detail_rows):
            name.hide()
            value.hide()
            value.setWordWrap(True)

        for title, _ in self._spacecraft_doppler_rows:
            title.setWordWrap(True)
        self.target_doppler_title.setWordWrap(True)
        self.target_max_el_time_label.setWordWrap(True)
        layout.setRowStretch(21, 1)
        self._selected_target_info_panel = panel
        install_selected_target_layout(group, self.label_tracked_object, self.pushButton_antenna_track, panel)
        return True

    def has_setpoints(self) -> bool:
        az = getattr(self.tracked_object, "az_set", None)
        el = getattr(self.tracked_object, "el_set", None)
        return isinstance(az, (int, float)) and isinstance(el, (int, float))

    def _tracking_target_below_horizon(self) -> bool:
        elevation = getattr(getattr(self, "tracked_object", None), "el_set", None)
        return isinstance(elevation, (int, float)) and not automatic_tracking_elevation_allowed(elevation)

    def _show_tracking_below_horizon_message(self, *, dialog: bool) -> None:
        message = "Tracking unavailable: target elevation is below 0 degrees."
        self.status_bar.showMessage(message, 5000)
        if hasattr(self, "label_antenna_status"):
            self.label_antenna_status.setText("Tracking suspended: below horizon")
            self.label_antenna_status.setStyleSheet(red_label_color)
        if dialog:
            QMessageBox.information(self, "Tracking", message)

    def setup_tracker_tab(self):
        container = getattr(self, "tab_TargetObject", None)
        if container is None:
            self.logger.warning("tab_TargetObject introuvable dans l’interface")
            return

        layout = QVBoxLayout(container)
        self.target_table = TargetTable(
            submit_task=self.thread_manager.submit_task,
            format_time=lambda utc: self.format_event_time_for_ui(utc, compact=True),
            parent=container,
        )
        self.target_table.target_requested.connect(self._on_target_row_requested)
        layout.addWidget(self.target_table, 1)
        self.ephemeris_data_info = self.target_table.catalog_label
        self.ephemeris_data_info_timer = QTimer(container)
        self.ephemeris_data_info_timer.setInterval(60_000)
        self.ephemeris_data_info_timer.timeout.connect(self._refresh_ephemeris_data_info)
        self.ephemeris_data_info_timer.start()

        if not self._setup_selected_target_groupbox():
            grid = QGridLayout()
            row = 0

            def add_row(title: str, attr_name: str):
                nonlocal row
                title_label = QLabel(title)
                grid.addWidget(title_label, row, 0)
                value = QLabel("-")
                setattr(self, attr_name, value)
                grid.addWidget(value, row, 1)
                row += 1
                return title_label, value

            add_row("Azimuth:", "azimuth_label")
            add_row("Elevation:", "elevation_label")
            add_row("Distance (km):", "distance_label")
            add_row("RA (hms):", "target_ra_label")
            add_row("DEC (dms):", "target_dec_label")
            add_row("Distance (AU):", "target_dist_au_label")
            add_row("Visible now:", "target_visible_now_label")
            add_row("Next event:", "target_next_event_label")
            add_row("AOS (UTC):", "target_aos_label")
            add_row("LOS (UTC):", "target_los_label")
            add_row("Duration:", "target_dur_label")
            add_row("Max EL:", "target_max_el_label")
            add_row("Max EL @ (UTC):", "target_max_el_time_label")
            add_row("EL NOW:", "target_el_now_label")
            self._spacecraft_doppler_rows = (
                add_row("Observer – Planet", "target_doppler_planet_label"),
                add_row("Spacecraft – Planet", "target_doppler_probe_label"),
            )
            for title, value in self._spacecraft_doppler_rows:
                title.hide()
                value.hide()
            self.target_doppler_title, _ = add_row("Doppler factor", "target_doppler_label")
            add_row("Radial velocity", "target_radial_velocity_label")

            layout.addLayout(grid)

    def update_secondary_dropdown(self):
        """Refresh the target category controls for existing callers."""
        self._refresh_ephemeris_data_info()

    def _refresh_ephemeris_data_info(self):
        table = getattr(self, "target_table", None)
        ephem = getattr(self, "ephem", None)
        if table is None or ephem is None:
            return
        schedule_refresh = getattr(ephem, "schedule_data_refresh", None)
        if callable(schedule_refresh):
            schedule_refresh()
        table.bind_ephemeris(ephem)
        table.refresh_catalog()

    def _on_pose_updated(self, key: str, payload: dict):
        """
        Receive computed positions from EphemerisService.
        Only the 'primary' key updates the tracking selection state.
        """
        try:
            if key != "primary":
                return
            if getattr(self, "_manual_setpoint_mode", False):
                return
            active = getattr(self, "_active_catalog_target", None)
            if active is not None and payload.get("object_type") == active.object_type and payload.get("name") == active.query:
                payload = {**payload, "name": active.name}

            az = payload.get("az")
            el = payload.get("el")
            dist_km = _distance_or_none(payload.get("dist_km"))
            dist_au = _distance_or_none(payload.get("dist_au"))
            ra_hms = payload.get("ra_hms")
            dec_dms = payload.get("dec_dms")
            data_error = payload.get("data_error")

            if data_error:
                if payload.get("custom_source") or getattr(active, "source", ""):
                    # A lost/expired custom trajectory must never leave the old
                    # setpoint available to the controller or to a later Start.
                    tracker = getattr(self, "tracker", None)
                    if getattr(self, "_tracking_start_request", None) is not None or (
                        tracker is not None and tracker.is_running()
                    ):
                        self._stop_tracking_loop_from_ui()
                    self.tracked_object.az_set = self.tracked_object.el_set = None
                    self.tracked_object.az_theoretical_deg = self.tracked_object.el_theoretical_deg = None
                    if data_error != getattr(self, "_last_target_data_error", None):
                        self._clear_selected_target_details()
                    self._refresh_tracking_permission_ui()
                if data_error != getattr(self, "_last_target_data_error", None):
                    self._last_target_data_error = data_error
                    self.status_bar.showMessage(f"Ephemeris unavailable: {data_error}", 15000)
                    self._refresh_ephemeris_data_info()
            else:
                prior_error = getattr(self, "_last_target_data_error", None)
                status_bar = getattr(self, "status_bar", None)
                if prior_error and status_bar is not None:
                    if status_bar.currentMessage() == f"Ephemeris unavailable: {prior_error}":
                        status_bar.clearMessage()
                self._last_target_data_error = None

            telemetry = getattr(self, "telemetry", None)
            if telemetry is not None:
                target = dict(payload)
                telemetry.publish(
                    "target",
                    "ephemeris",
                    target,
                    measured_at=target.pop("calculated_at", None),
                    measured_monotonic=target.pop("calculated_monotonic", None),
                    valid=not data_error and all(isinstance(angle, (int, float)) and isfinite(angle) for angle in (az, el)),
                )
            if isinstance(az, (int, float)):
                self.tracked_object.az_theoretical_deg = float(az)
            if isinstance(el, (int, float)):
                self.tracked_object.el_theoretical_deg = float(el)

            corrected_az = az
            corrected_el = el
            if isinstance(az, (int, float)) and isinstance(el, (int, float)):
                self._refresh_tracking_setpoints_from_theoretical()
                corrected_az = self.tracked_object.az_set
                corrected_el = self.tracked_object.el_set
            elif isinstance(corrected_az, (int, float)):
                self.tracked_object.az_set = corrected_az
            if isinstance(corrected_el, (int, float)):
                self.tracked_object.el_set = corrected_el
            self.tracked_object.distance_km = dist_km
            self.tracked_object.distance_au = dist_au
            if isinstance(ra_hms, tuple):
                hour, minute, second = ra_hms
                self.tracked_object.ra_set.decimal_hours = hour + minute / 60.0 + second / 3600.0
            if isinstance(dec_dms, tuple):
                degree, minute, second = dec_dms
                sign = -1 if degree < 0 else 1
                self.tracked_object.dec_set.decimal_degrees = payload.get(
                    "dec_degrees", (abs(degree) + minute / 60.0 + second / 3600.0) * sign
                )

            payload = dict(payload)
            payload["az"] = corrected_az
            payload["el"] = corrected_el
            self.ui_update_tracked_display(payload)
            self._update_tracking_ui()

            az_ok = isinstance(self.tracked_object.az_set, (int, float))
            el_ok = isinstance(self.tracked_object.el_set, (int, float))
            if self.telemetry_ready and az_ok and el_ok and hasattr(self, "pushButton_antenna_track"):
                self._refresh_tracking_permission_ui()

            try:
                if hasattr(self, "calib_plots") and self.calib_plots is not None:
                    self.calib_plots.update_current(corrected_az, corrected_el)
            except Exception:
                pass

        except Exception as exc:
            self.logger.error(f"Erreur _on_pose_updated: {exc}")

    def start_object_selection_tracking(self):
        """Apply the target selected by the table or legacy callers."""
        self.on_apply_target_clicked()

    def track_object(self):
        """Compatibility entry point."""
        self.start_object_selection_tracking()

    def _update_spacecraft_details(self, payload: dict) -> None:
        rows = getattr(self, "_spacecraft_detail_rows", ())
        custom = payload.get("custom_source")
        spacecraft = payload.get("object_type") == "Spacecraft" and not custom
        if hasattr(self, "target_visibility_title"):
            self.target_visibility_title.setText("Above horizon" if spacecraft else "Visible")
        for title, value in rows:
            title.setVisible(spacecraft)
            value.setVisible(spacecraft)
        if rows and custom:
            title, value = rows[-1]
            title.show()
            value.show()
            title.setText("Position source")
            value.setText(payload.get("ephemeris_source", "—"))
            expires = payload.get("expires_utc")
            value.setToolTip("\n".join(filter(None, (
                payload.get("source_description"), f"Valid until {expires}" if expires else "",
                payload.get("source_warning"), payload.get("data_error"),
            ))))
            return
        if rows:
            rows[-1][0].setText("Trajectory")
        if not rows or not spacecraft:
            return

        text, style = occultation_label(payload, with_body=True)
        tooltip = occultation_tooltip(payload)
        self.target_occultation_label.setText(text)
        self.target_occultation_label.setStyleSheet(style)
        self.target_occultation_label.setToolTip(tooltip)
        event_time = payload.get("occultation_next_utc")
        event_kind = payload.get("occultation_next_kind")
        event = f"{event_kind.capitalize()} ~{self.format_event_time_for_ui(event_time)}" if event_kind and event_time else "—"
        self.target_occultation_event_label.setText(event)
        self.target_occultation_event_label.setToolTip(tooltip)

        trajectory = payload.get("ephemeris_source") or "—"
        precision_status = {
            "pending": ("Flyby pending", "Loading the topocentric flyby window."),
            "unavailable": ("Flyby unavailable", "Topocentric flyby coverage unavailable."),
            "cooldown": ("Flyby retry", "Waiting to retry flyby ephemerides."),
        }.get(payload.get("precision_status"))
        if precision_status:
            notice, detail = precision_status
            self.target_trajectory_label.setText(f"{trajectory} · {notice}")
            self.target_trajectory_label.setToolTip(detail)
        else:
            self.target_trajectory_label.setText(trajectory)
            self.target_trajectory_label.setToolTip("")

    def _update_doppler_details(self, payload: dict) -> None:
        doppler = payload.get("doppler") or {}
        spacecraft = payload.get("object_type") == "Spacecraft" and not payload.get("custom_source")
        if hasattr(self, "target_doppler_title"):
            self.target_doppler_title.setText(
                "Approx. Doppler" if payload.get("approximate") else
                "Observer – Spacecraft" if spacecraft else "Doppler factor"
            )
        for title, value in getattr(self, "_spacecraft_doppler_rows", ()):
            title.setVisible(spacecraft)
            value.setVisible(spacecraft)

        rows = (
            ("target_doppler_label", doppler),
            ("target_doppler_planet_label", doppler.get("planet") or {}),
            ("target_doppler_probe_label", doppler.get("spacecraft") or {}),
        )
        for attr, term in rows:
            label = getattr(self, attr, None)
            if label is None:
                continue
            factor = term.get("factor")
            if not isinstance(factor, (int, float)) or not isfinite(factor):
                label.setText("—")
                label.setToolTip(_DOPPLER_DETAILS.get(term.get("reason"), "Doppler unavailable."))
                continue
            label.setText(f"{factor:.10f}")
            source = term.get("source") or doppler.get("source")
            detail = [value for value in (term.get("body"), source, doppler.get("sample_utc")) if value]
            radial = term.get("radial_velocity_km_s")
            if isinstance(radial, (int, float)) and isfinite(radial):
                detail.insert(0, f"{radial:+.6f} km/s (positive away)")
            detail.insert(0, "One-way Doppler factor. Multiply it by the transmit frequency to estimate the received frequency."
                          if attr == "target_doppler_label" else "Doppler contribution along the observer–spacecraft line of sight.")
            label.setToolTip("\n".join(detail))

        radial_label = getattr(self, "target_radial_velocity_label", None)
        if radial_label is not None:
            radial = doppler.get("radial_velocity_km_s")
            if isinstance(radial, (int, float)) and isfinite(radial):
                radial_label.setText(f"{radial:+.6f} km/s")
                detail = ["Rate of change of the observer-to-target distance. Positive means moving away."]
                detail.extend(value for value in (doppler.get("source"), doppler.get("sample_utc")) if value)
                radial_label.setToolTip("\n".join(detail))
            else:
                radial_label.setText("—")
                radial_label.setToolTip(_DOPPLER_DETAILS.get(doppler.get("reason"), "Radial velocity unavailable."))

    def ui_update_tracked_display(self, payload: dict):
        """
        Update the Target tab with ephemeris worker data.
        """
        try:
            name = payload.get("name") or "Unknown"
            az = payload.get("az")
            el = payload.get("el")
            dist_km = _distance_or_none(payload.get("dist_km"))
            distance_km_text = f"{dist_km:,.0f}".replace(",", " ") if dist_km is not None else None
            ra_hms = payload.get("ra_hms")
            dec_dms = payload.get("dec_dms")
            dist_au = _distance_or_none(payload.get("dist_au"))
            distance_reference = ""
            if payload.get("object_type") == "Spacecraft":
                distance_reference = (
                    "Topocentric distance (observer site)" if payload.get("distance_reference") == "topocentric"
                    else "Geocentric distance (center of Earth)"
                )
            self._update_spacecraft_details(payload)
            self._update_doppler_details(payload)

            if hasattr(self, "label_tracked_object"):
                self.label_tracked_object.setText(str(name))
                self._apply_selected_target_header_style()

            if hasattr(self, "azimuth_label"):
                self.azimuth_label.setText(f"Azimuth: {az:.2f}°" if isinstance(az, (int, float)) else "Azimuth: N/A")
            if hasattr(self, "elevation_label"):
                self.elevation_label.setText(
                    f"Elevation: {el:.2f}°" if isinstance(el, (int, float)) else "Elevation: N/A"
                )
            if hasattr(self, "distance_label"):
                self.distance_label.setText(
                    f"Distance: {distance_km_text} km" if distance_km_text is not None else "Distance: N/A"
                )
                self.distance_label.setToolTip(distance_reference if dist_km is not None else "")
            if hasattr(self, "label_object_distance_km"):
                self.label_object_distance_km.setText(distance_km_text or "-")
                self.label_object_distance_km.setStyleSheet("")
                self.label_object_distance_km.setToolTip(distance_reference if dist_km is not None else "")

            running = self._motion_controller_running()
            if not running:
                if hasattr(self, "label_antenna_az_set_deg"):
                    self.label_antenna_az_set_deg.setText(
                        f"{az:.2f}°" if isinstance(az, (int, float)) else "---.--°"
                    )
                if hasattr(self, "label_antenna_el_set_deg"):
                    self.label_antenna_el_set_deg.setText(
                        f"{el:.2f}°" if isinstance(el, (int, float)) else "---.--°"
                    )

            if isinstance(ra_hms, tuple) and hasattr(self, "target_ra_label"):
                hour, minute, second = ra_hms
                self.target_ra_label.setText(f"{int(hour)}h {int(minute)}m {second:04.1f}s")
            if isinstance(dec_dms, tuple) and hasattr(self, "target_dec_label"):
                degree, minute, second = dec_dms
                sign = "-" if degree == 0 and payload.get("dec_degrees", 0) < 0 else ""
                self.target_dec_label.setText(f"{sign}{int(degree)}° {int(minute)}' {second:04.1f}\"")
            if hasattr(self, "target_dist_au_label"):
                self.target_dist_au_label.setText(f"{dist_au:.3f}" if dist_au is not None else "-")
                self.target_dist_au_label.setToolTip(distance_reference if dist_au is not None else "")

            if isinstance(ra_hms, tuple) and hasattr(self, "label_antenna_ra_set"):
                hour, minute, second = ra_hms
                self.label_antenna_ra_set.setText(f"{int(hour)}h {int(minute)}m {second:04.1f}s")
                self.label_antenna_ra_set.setStyleSheet("")
            if isinstance(dec_dms, tuple) and hasattr(self, "label_antenna_dec_set"):
                degree, minute, second = dec_dms
                sign = "-" if degree == 0 and payload.get("dec_degrees", 0) < 0 else ""
                self.label_antenna_dec_set.setText(f"{sign}{int(degree)}° {int(minute)}' {second:04.1f}\"")
                self.label_antenna_dec_set.setStyleSheet("")
            if hasattr(self, "label_object_distance_au"):
                self.label_object_distance_au.setText(f"{dist_au:.3f}" if dist_au is not None else "-")
                self.label_object_distance_au.setStyleSheet("")
                self.label_object_distance_au.setToolTip(distance_reference if dist_au is not None else "")

            visible = payload.get("visible_now", None)
            if hasattr(self, "target_visible_now_label"):
                horizon_elevation = payload.get("horizon_el_deg")
                self.target_visible_now_label.setToolTip(
                    f"Horizon at this azimuth: {horizon_elevation:.2f}°" if horizon_elevation is not None else ""
                )
                if visible is True:
                    self.target_visible_now_label.setText("YES")
                    self.target_visible_now_label.setStyleSheet(green_label_color)
                elif visible is False:
                    self.target_visible_now_label.setText("NO")
                    self.target_visible_now_label.setStyleSheet(red_label_color)
                else:
                    self.target_visible_now_label.setText("-")
                    self.target_visible_now_label.setStyleSheet("")

            aos_utc = payload.get("aos_utc")
            los_utc = payload.get("los_utc")
            max_el_time_utc = payload.get("max_el_time_utc")

            if hasattr(self, "target_aos_label"):
                self.target_aos_label.setText(self.format_event_time_for_ui(aos_utc) if aos_utc else "-")
                self.target_aos_label.setToolTip(self.format_event_tooltip_for_ui(aos_utc))
            if hasattr(self, "target_los_label"):
                self.target_los_label.setText(self.format_event_time_for_ui(los_utc) if los_utc else "-")
                self.target_los_label.setToolTip(self.format_event_tooltip_for_ui(los_utc))

            if hasattr(self, "target_dur_label"):
                duration = payload.get("dur_str")
                self.target_dur_label.setText(duration if duration else "-")
            if hasattr(self, "target_next_event_label"):
                self.target_next_event_label.setText(format_next_event_countdown(payload))
                self.target_next_event_label.setToolTip(next_event_tooltip(payload))

            if hasattr(self, "target_max_el_label"):
                max_el = payload.get("max_el_deg")
                self.target_max_el_label.setText(f"{max_el:.1f}°" if isinstance(max_el, (int, float)) else "-")
            if hasattr(self, "target_max_el_time_label"):
                self.target_max_el_time_label.setText(
                    self.format_event_time_for_ui(max_el_time_utc) if max_el_time_utc else "-"
                )
                self.target_max_el_time_label.setToolTip(self.format_event_tooltip_for_ui(max_el_time_utc))

            if hasattr(self, "target_el_now_label"):
                el_now = payload.get("el_now_deg", None)
                if not isinstance(el_now, (int, float)):
                    el_now = el if isinstance(el, (int, float)) else None
                self.target_el_now_label.setText(f"{el_now:.2f}°" if isinstance(el_now, (int, float)) else "-")

        except Exception as exc:
            self.logger.error(f"Erreur ui_update_tracked_display: {exc}")

    def start_tracking_ui_timer(self):
        try:
            if getattr(self, "_tracking_ui_timer", None) is None:
                self._tracking_ui_timer = QTimer(self)
                self._tracking_ui_timer.setInterval(100)
                self._tracking_ui_timer.timeout.connect(self._update_tracking_ui)
            if not self._tracking_ui_timer.isActive():
                self._tracking_ui_timer.start()
        except Exception as exc:
            self.logger.error(f"Erreur start_tracking_ui_timer: {exc}")

    def prime_axis_motion(self):
        """
        Reset controller-side motion state: axis stop plus speed reapplication.
        """
        try:
            antenna_settings = {}
            if isinstance(self.settings, dict):
                antenna_settings = self.settings.get("ANTENNA", self.settings.get("antenna", {}))
            az_far = float(antenna_settings.get("az_speed_far_tracking", 500))
            el_far = float(antenna_settings.get("el_speed_far_tracking", 500))

            try:
                self.axis_client.stop_az()
            except Exception:
                pass
            try:
                self.axis_client.stop_el()
            except Exception:
                pass

            try:
                ack = self.axis_client.set_az_speed(az_far)
                try:
                    if ack is not None:
                        self.axis_client.antenna.az_setrate = az_far
                except Exception:
                    pass
            except Exception as exc:
                self.logger.debug(f"prime_axis_motion: set_az_speed erreur: {exc}")
            try:
                ack = self.axis_client.set_el_speed(el_far)
                try:
                    if ack is not None:
                        self.axis_client.antenna.el_setrate = el_far
                except Exception:
                    pass
            except Exception as exc:
                self.logger.debug(f"prime_axis_motion: set_el_speed erreur: {exc}")

        except Exception as exc:
            self.logger.error(f"Erreur prime_axis_motion: {exc}")

    def on_antenna_telemetry_ready(self, payload: dict):
        """Mark telemetry_ready when az/el are numeric."""
        try:
            if isinstance(payload, dict):
                az = payload.get("az")
                el = payload.get("el")
                if isinstance(az, (int, float)) and isinstance(el, (int, float)):
                    self.telemetry_ready = True
        except Exception:
            pass

    def stop_tracking_ui_timer(self):
        try:
            if getattr(self, "_tracking_ui_timer", None) and self._tracking_ui_timer.isActive():
                self._tracking_ui_timer.stop()
        except Exception as exc:
            self.logger.error(f"Erreur stop_tracking_ui_timer: {exc}")

    def _ui_show_tracking_stopped(self):
        """Display the stopped state while preserving selected-target visuals."""
        self._set_manual_control_mode(True)
        try:
            if hasattr(self, "label_antenna_status"):
                self.label_antenna_status.setText("Stopped")
                self.label_antenna_status.setStyleSheet(red_label_color)
            self._update_tracking_ui()
        except Exception:
            pass

    def _start_tracker_when_ready(self, attempts_left: int = 20, request: object | None = None):
        """
        Wait until telemetry and setpoints are ready, then start the tracker.
        """
        if not getattr(self, "_auto_restart_tracking", False):
            return
        if request is None:
            request = object()
            self._tracking_start_request = request
        elif request is not getattr(self, "_tracking_start_request", None):
            return
        try:
            if not self.validate_tracking_start(show_message=False):
                self._cancel_tracking_start()
                return
            absolute_backend = bool(
                getattr(getattr(self, "axis_client", None), "supports_absolute_targets", lambda: False)()
            )
            tel_ok = bool(self.telemetry_ready or absolute_backend)
            az_set = getattr(self.tracked_object, "az_set", None)
            el_set = getattr(self.tracked_object, "el_set", None)
            set_ok = isinstance(az_set, (int, float)) and isinstance(el_set, (int, float))

            if set_ok and not automatic_tracking_elevation_allowed(el_set):
                self._cancel_tracking_start()
                self._show_tracking_below_horizon_message(dialog=True)
                return

            if tel_ok and set_ok:
                try:
                    self.thread_manager.stop_thread("TrackingLoop")
                except Exception:
                    pass

                try:
                    self.prime_axis_motion()
                except Exception as exc:
                    self.logger.warning(f"[Tracking] prime_axis_motion before start failed: {exc}")

                self.tracker.start()
                if not self.tracker.is_running():
                    self._cancel_tracking_start()
                    return
                self._tracking_start_request = None
                self._set_manual_control_mode(False)

                try:
                    if hasattr(self, "label_antenna_az_set_deg"):
                        self.label_antenna_az_set_deg.setText(f"{az_set:.2f}°")
                    if hasattr(self, "label_antenna_el_set_deg"):
                        self.label_antenna_el_set_deg.setText(f"{el_set:.2f}°")
                    self.g1.set_setpoint(az_set)
                    self.g2.set_setpoint(el_set)
                except Exception:
                    pass

                try:
                    self._update_tracking_ui()
                except Exception:
                    pass
                self.start_tracking_ui_timer()
                set_tracking_button_state(getattr(self, "pushButton_antenna_track", None), tracking=True)
            else:
                if attempts_left > 0:
                    if attempts_left == 20:
                        self.logger.info(
                            f"[Tracking] Waiting for readiness (telemetry_ready={self.telemetry_ready}, "
                            f"az_set={az_set}, el_set={el_set})"
                        )
                    set_tracking_button_state(getattr(self, "pushButton_antenna_track", None), pending=True)
                    QTimer.singleShot(250, lambda: self._start_tracker_when_ready(attempts_left - 1, request))
                else:
                    self._cancel_tracking_start()
                    self.logger.warning("[Tracking] Abandon start: telemetry or setpoints still not ready")
                    QMessageBox.information(
                        self,
                        "Tracking",
                        "Tracking could not start because telemetry or target angles are unavailable.",
                    )
        except Exception as exc:
            self._cancel_tracking_start()
            self.logger.error(f"_start_tracker_when_ready error: {exc}")

    def _scan_gauge_readouts(
        self,
        az_set: float | None,
        el_set: float | None,
        az_actual: float | None,
        el_actual: float | None,
    ) -> tuple[ScanAxisReadout | None, ScanAxisReadout | None]:
        scan = getattr(self, "scan_session", None)
        if scan is None or not scan.is_running():
            return None, None
        config = getattr(self, "_scan_active_config", None) or {}
        if config.get("center_mode") == "tracking_relative":
            reference = self._tracking_theoretical_pointing()
        else:
            reference = config.get("center_az_deg"), config.get("center_el_deg")
        if reference is None or not all(
            isinstance(angle, (int, float)) and isfinite(angle) for angle in (*reference, az_set, el_set)
        ):
            return None, None

        az_reference, el_reference = reference
        az_offset = _short_azimuth_delta(az_set, az_reference)
        el_offset = el_set - el_reference
        az_observed = az_actual if isinstance(az_actual, (int, float)) and isfinite(az_actual) else None
        el_observed = el_actual if isinstance(el_actual, (int, float)) and isfinite(el_actual) else None
        return (
            ScanAxisReadout(
                az_reference % 360.0, az_observed % 360.0 if az_observed is not None else None, az_offset,
                _short_azimuth_delta(az_observed, az_reference) if az_observed is not None else None,
                _short_azimuth_delta(az_observed, az_set) if az_observed is not None else None,
            ),
            ScanAxisReadout(
                el_reference, el_observed, el_offset,
                el_observed - el_reference if el_observed is not None else None,
                el_observed - el_set if el_observed is not None else None,
            ),
        )

    def _update_tracking_ui(self):
        """
        Update tracking status, errors, and gauges from telemetry and setpoints.
        """
        try:
            if getattr(self, "tracked_object", None) is None:
                return
            if not hasattr(self, "_ui_tick"):
                self._ui_tick = 0
            self._ui_tick += 1

            tracker_running = bool(getattr(self, "tracker", None) and self.tracker.is_running())
            positioner_running = bool(getattr(self, "positioner", None) and self.positioner.is_running())
            set_tracking_button_state(
                getattr(self, "pushButton_antenna_track", None),
                tracking=tracker_running,
                positioning=positioner_running,
                pending=getattr(self, "_tracking_start_request", None) is not None,
            )
            running = tracker_running or positioner_running
            table = getattr(self, "target_table", None)
            if table is not None:
                table.set_motion_active(running)
            if (
                getattr(self, "_positioning_motion_expected", False)
                and not positioner_running
                and not tracker_running
            ):
                self._positioning_motion_expected = False
                reason = getattr(getattr(self, "positioner", None), "last_error", None)
                if not reason:
                    reason = getattr(getattr(self, "positioner", None), "last_stop_reason", None)
                label = getattr(self, "_pending_positioning_label", "Positioning")
                if reason == "position reached":
                    self.status_bar.showMessage(f"{label} position reached", 5000)
                else:
                    detail = reason or "Positioning ended without a result"
                    self.logger.warning("[Positioning] %s stopped: %s", label, detail)
                    self.status_bar.showMessage(f"{label} interrupted: {detail}", 8000)
            manual_mode = not tracker_running
            if bool(getattr(self, "_manual_control_mode", True)) != manual_mode:
                self._set_manual_control_mode(manual_mode)
            suspended = tracker_running and self._tracking_target_below_horizon()
            if hasattr(self, "label_antenna_status"):
                if suspended:
                    self.label_antenna_status.setText("Tracking suspended: below horizon")
                    self.label_antenna_status.setStyleSheet(red_label_color)
                elif tracker_running:
                    self.label_antenna_status.setText("Tracking")
                    self.label_antenna_status.setStyleSheet(green_label_color)
                elif positioner_running:
                    self.label_antenna_status.setText("Positioning")
                    self.label_antenna_status.setStyleSheet(orange_label_color)
                else:
                    self.label_antenna_status.setText("Stopped")
                    self.label_antenna_status.setStyleSheet(red_label_color)

            telemetry = getattr(self, "telemetry", None)
            antenna_sample = telemetry.latest("antenna") if telemetry is not None else None
            if telemetry is not None:
                position = antenna_sample.payload if antenna_sample is not None and antenna_sample.valid else {}
                az_cur, el_cur = position.get("az"), position.get("el")
            else:
                antenna = getattr(getattr(self, "axis_client", None), "antenna", None)
                az_cur = getattr(antenna, "az", None)
                el_cur = getattr(antenna, "el", None)
                if az_cur is None:
                    az_cur = getattr(self, "_last_tel_az", None)
                if el_cur is None:
                    el_cur = getattr(self, "_last_tel_el", None)

            az_set = getattr(self.tracked_object, "az_set", None)
            el_set = getattr(self.tracked_object, "el_set", None)
            scan_az, scan_el = self._scan_gauge_readouts(az_set, el_set, az_cur, el_cur)
            az_err = el_err = None

            if isinstance(az_set, (int, float)) and isinstance(el_set, (int, float)):
                if hasattr(self, "label_antenna_az_set_deg"):
                    self.label_antenna_az_set_deg.setText(f"{(scan_az.set_deg if scan_az else az_set):.2f}°")
                if hasattr(self, "label_antenna_el_set_deg"):
                    self.label_antenna_el_set_deg.setText(f"{(scan_el.set_deg if scan_el else el_set):.2f}°")
                try:
                    self.g1.set_setpoint(az_set)
                    self.g2.set_setpoint(el_set)
                except Exception:
                    pass

                if isinstance(az_cur, (int, float)):
                    az_err = scan_az.residual_deg if scan_az else az_cur - az_set
                    self.tracked_object.az_error = az_err
                    if az_err is not None and hasattr(self, "label_antenna_az_error"):
                        self.label_antenna_az_error.setText(f"{az_err:.2f} °")
                        threshold = self.settings.get("ANTENNA", {}).get(
                            "az_tracking_error_threshold",
                            self.settings.get("ANTENNA", {}).get("az_error_threshold", 0.05),
                        )
                        color = green_label_color if abs(az_err) <= float(threshold) else red_label_color
                        self.label_antenna_az_error.setStyleSheet(color)
                    self.g1.set_error(az_err)
                else:
                    self.g1.set_error(None)
                if isinstance(el_cur, (int, float)):
                    el_err = scan_el.residual_deg if scan_el else el_cur - el_set
                    self.tracked_object.el_error = el_err
                    if el_err is not None and hasattr(self, "label_antenna_el_error"):
                        self.label_antenna_el_error.setText(f"{el_err:.2f} °")
                        threshold = self.settings.get("ANTENNA", {}).get(
                            "el_tracking_error_threshold",
                            self.settings.get("ANTENNA", {}).get("el_error_threshold", 0.05),
                        )
                        color = green_label_color if abs(el_err) <= float(threshold) else red_label_color
                        self.label_antenna_el_error.setStyleSheet(color)
                    self.g2.set_error(el_err)
                else:
                    self.g2.set_error(None)
            else:
                try:
                    self.g1.set_setpoint(None)
                    self.g2.set_setpoint(None)
                    self.g1.set_error(None)
                    self.g2.set_error(None)
                except Exception:
                    pass

            self.g1.set_scan_readout(scan_az)
            self.g2.set_scan_readout(scan_el)
            if telemetry is not None:
                if suspended:
                    state = "suspended"
                elif tracker_running:
                    state = "tracking"
                elif positioner_running:
                    state = "positioning"
                else:
                    state = "stopped"
                target_sample = telemetry.latest("target")
                snapshot = {
                    "state": state,
                    "az_set_deg": az_set,
                    "el_set_deg": el_set,
                    "az_error_deg": az_err,
                    "el_error_deg": el_err,
                    "antenna_sequence": antenna_sample.sequence if antenna_sample is not None else None,
                    "target_sequence": target_sample.sequence if target_sample is not None else None,
                    "static_setpoint": bool(getattr(self, "_manual_setpoint_mode", False)),
                }
                if scan_az is not None and scan_el is not None:
                    snapshot["scan_pointing"] = {
                        "az": {
                            "set_deg": scan_az.set_deg,
                            "offset_deg": scan_az.offset_deg,
                            "error_deg": scan_az.error_deg,
                        },
                        "el": {
                            "set_deg": scan_el.set_deg,
                            "offset_deg": scan_el.offset_deg,
                            "error_deg": scan_el.error_deg,
                        },
                    }
                previous = telemetry.latest("tracking")
                if previous is None or previous.payload != snapshot:
                    telemetry.publish(
                        "tracking", "antrack", snapshot,
                        measured_at=datetime.now(UTC), measured_monotonic=time.monotonic(),
                    )

            if not running:
                try:
                    self.stop_tracking_ui_timer()
                except Exception:
                    pass

        except Exception as exc:
            self.logger.error(f"Erreur _update_tracking_ui: {exc}")

    def on_apply_target_clicked(self):
        """Compatibility entry point for activating the current table row."""
        try:
            table = getattr(self, "target_table", None)
            entry = table.current_entry() if table is not None else None
            if entry is None and table is None:
                object_type = self.object_dropdown.currentText().strip()
                name = self.specific_object_dropdown.currentText().strip()
                entry = TargetEntry(object_type, name, name)
            if entry is not None:
                self._activate_target(entry)
        except Exception as exc:
            self.logger.error(f"Erreur on_apply_target_clicked: {exc}")

    def on_track_button_clicked(self):
        """
        Start or stop the motor tracking loop and its associated UI updates.
        """
        try:
            tracker = getattr(self, "tracker", None)
            if getattr(self, "_tracking_start_request", None) is not None or (tracker and tracker.is_running()):
                self._stop_tracking_loop_from_ui()
                return
            if getattr(self, "positioner", None) and self.positioner.is_running():
                self._cancel_scan_for_motion_stop()
                if self.positioner.is_running():
                    self._stop_positioning_loop_from_ui()
                return
            if block_live_command_during_replay(self):
                return
            if not self.has_connection():
                QMessageBox.warning(self, "Tracking", "Connect to Axis first.")
                return
            if self.tracker is None:
                try:
                    self.tracker = Tracker(
                        self.axis_client,
                        self.settings,
                        self.thread_manager,
                        self.tracked_object,
                        telemetry=getattr(self, "telemetry", None),
                    )
                except Exception as exc:
                    self.logger.error(f"Impossible d'initialiser le tracker: {exc}")
                    QMessageBox.warning(self, "Tracking", "Unable to initialize tracking.")
                    return

            if not self.tracker.is_running():
                az_set = getattr(self.tracked_object, "az_set", None)
                el_set = getattr(self.tracked_object, "el_set", None)

                if not self.has_setpoints():
                    QMessageBox.information(
                        self,
                        "Tracking",
                        "Select a target in the Target tab and wait for its angles.",
                    )
                    return
                if self._tracking_target_below_horizon():
                    self._auto_restart_tracking = False
                    self._show_tracking_below_horizon_message(dialog=True)
                    return
                if not self.validate_tracking_start(show_message=True):
                    self._auto_restart_tracking = False
                    return

                try:
                    active = getattr(self, "_active_catalog_target", None)
                    selected_type = active.object_type if active is not None else "?"
                    selected_object = getattr(self, "_selected_target_name", "?")
                    az_cur = getattr(getattr(self, "axis_client", None), "antenna", None)
                    az_cur = getattr(az_cur, "az", None)
                    el_cur = (
                        getattr(getattr(self.axis_client, "antenna", None), "el", None)
                        if hasattr(self, "axis_client")
                        else None
                    )
                    self.logger.info(
                        f"[Tracking] Selection type='{selected_type}' object='{selected_object}' | "
                        f"tel az={az_cur} el={el_cur} | set az={az_set} el={el_set}"
                    )
                except Exception:
                    pass

                try:
                    self.thread_manager.stop_thread("TrackingLoop")
                except Exception:
                    pass

                try:
                    if hasattr(self.tracker, "mark_speeds_dirty"):
                        self.tracker.mark_speeds_dirty()
                except Exception:
                    pass
                try:
                    diag_cfg = load_tracking_diagnostics_config(self.settings)
                    if diag_cfg.enabled:
                        self.status_bar.showMessage("Tracking diagnostics: ON", 3000)
                except Exception:
                    pass
                self._auto_restart_tracking = True
                self._start_tracker_when_ready(attempts_left=20)

            else:
                self._stop_tracking_loop_from_ui()

        except Exception as exc:
            self.logger.error(f"Erreur on_track_button_clicked: {exc}")

    def on_park_button_clicked(self):
        """Toggle out of target tracking and drive the antenna toward park setpoints."""
        if block_live_command_during_replay(self):
            return
        try:
            if not self.has_connection():
                QMessageBox.warning(self, "Park", "Connect to Axis first.")
                return

            antenna_settings = self._antenna_settings()
            park_az = antenna_settings.get("PARK_AZ", antenna_settings.get("park_az"))
            park_el = antenna_settings.get("PARK_EL", antenna_settings.get("park_el"))
            if park_az is None or park_el is None:
                QMessageBox.warning(
                    self,
                    "Park",
                    "PARK_AZ or PARK_EL is missing from the ANTENNA settings.",
                )
                return

            try:
                park_az = float(park_az)
                park_el = float(park_el)
                if not isfinite(park_az) or not isfinite(park_el):
                    raise ValueError("Parking angles must be finite")
            except Exception:
                QMessageBox.warning(
                    self,
                    "Park",
                    "Enter valid PARK_AZ and PARK_EL values in the ANTENNA settings.",
                )
                return

            self.start_fixed_positioning(park_az, park_el, label="Park")

        except Exception as exc:
            self.logger.error(f"Erreur on_park_button_clicked: {exc}")
            QMessageBox.warning(self, "Park", f"Unable to start parking:\n{exc}")

    def setup_multi_tracking_tab_in_tabwidget3(self):
        """
        Add the MultiTrack strip to tabWidget_3 -> 'Solar System'.
        """
        tw = getattr(self, "tabWidget_3", None)
        if tw is None:
            self.logger.warning("tabWidget_3 introuvable dans l'UI.")
            return

        page = None
        for index in range(tw.count()):
            if tw.tabText(index).strip().lower() == "solar system":
                page = tw.widget(index)
                break
        if page is None:
            self.logger.warning("Onglet 'Solar System' introuvable dans tabWidget_3.")
            return

        from PyQt5.QtWidgets import QGridLayout as _QGridLayout, QVBoxLayout as _QVBoxLayout

        layout = page.layout()
        if layout is None:
            layout = _QVBoxLayout(page)
            page.setLayout(layout)

        self.multi_strip = MultiTrackStrip(self.ephem, on_pick=self._on_multitrack_pick, parent=page)

        if isinstance(layout, _QGridLayout):
            row = layout.rowCount()
            col_span = max(1, layout.columnCount())
            layout.addWidget(self.multi_strip, row, 0, 1, col_span)
        else:
            layout.addWidget(self.multi_strip)

    def _on_multitrack_pick(self, obj_type: str, name: str):
        try:
            self._select_target_from_card(obj_type, name)
        except Exception as exc:
            self.logger.error(f"_on_multitrack_pick error: {exc}")

    def _on_multi_pick(self, obj_type: str, name: str):
        try:
            if obj_type == "Reference":
                if self._target_selection_blocked():
                    return
                reference = getattr(self, "_fixed_references_by_name", {}).get(str(name).casefold())
                if not isinstance(reference, dict):
                    raise ValueError(f"Reference fixe introuvable: {name}")
                self.ephem.stop_object("primary")
                self._manual_setpoint_mode = True
                self._auto_restart_tracking = False
                self._mark_fixed_target(str(reference["name"]), obj_type)
                azimuth = float(reference["azimuth"])
                elevation = float(reference["elevation"])
                self.tracked_object.az_theoretical_deg = azimuth
                self.tracked_object.el_theoretical_deg = elevation
                self._apply_manual_setpoints(azimuth, elevation)
                payload = {
                    "name": reference["name"],
                    "object_type": obj_type,
                    "az": azimuth,
                    "el": elevation,
                    "el_now_deg": elevation,
                    "visible_now": elevation > 0.0,
                }
                telemetry = getattr(self, "telemetry", None)
                if telemetry is not None:
                    telemetry.publish("target", "reference", payload)
                self.ui_update_tracked_display(payload)
                self._update_tracking_ui()
                self.status_bar.showMessage(
                    f"Reference selected: {reference['name']} · AZ {azimuth:.1f}° · EL {elevation:.1f}°",
                    4000,
                )
                return
            self._select_target_from_card(obj_type, name)
        except Exception as exc:
            self.logger.error(f"_on_multi_pick error: {exc}")
