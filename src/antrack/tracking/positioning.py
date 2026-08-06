"""Fixed-target positioning controller for park/goto operations."""

from __future__ import annotations

import logging
import time
from typing import Optional

from antrack.core.antenna.operational_status import is_axis_endstop_active
from antrack.core.antenna.types import AntennaConnectionMode
from antrack.core.axis.axis_client import AxisStatus
from antrack.tracking.motion_constraints import (
    constrained_azimuth_error,
    constrained_elevation_error,
    parse_forbidden_ranges,
)
from antrack.tracking.motion_refresh import (
    configured_move_refresh_interval,
    effective_motion_refresh_interval,
    should_emit_move,
    should_emit_stop,
)


class PositioningController:
    """Drive the antenna toward fixed AZ/EL setpoints and stop on arrival."""

    def __init__(self, axis_client_qt, settings, thread_manager, tracked_object) -> None:
        self.axis_client_qt = axis_client_qt
        self.settings = settings or {}
        self.thread_manager = thread_manager
        self.tracked_object = tracked_object
        self._thread_name = "PositioningLoop"
        self._move_refresh_interval = 1.0
        self._last_az_cmd = "STOP"
        self._last_el_cmd = "STOP"
        self._last_az_cmd_ts = 0.0
        self._last_el_cmd_ts = 0.0
        self._last_target_command = (None, None)
        self._last_target_command_ts = 0.0
        self.last_stop_reason: str | None = None
        self.last_error: str | None = None

    def _is_axis_driver_mode(self) -> bool:
        getter = getattr(self.axis_client_qt, "current_mode", None)
        if not callable(getter):
            return False
        try:
            mode = getter()
        except Exception:
            return False
        return str(getattr(mode, "value", mode)).strip().lower() == AntennaConnectionMode.AXIS_DRIVER.value

    @staticmethod
    def _endstop_active(value) -> bool:
        return is_axis_endstop_active(value)

    def _axis_is_moving(self, axis: str) -> bool:
        if axis == "azimuth":
            return str(self._last_az_cmd).upper() != "STOP"
        return str(self._last_el_cmd).upper() != "STOP"

    def _refresh_runtime_tuning(self) -> None:
        self._move_refresh_interval = configured_move_refresh_interval(
            self.settings,
            default_s=self._move_refresh_interval,
        )

    def _effective_motion_refresh_interval(self) -> float:
        return effective_motion_refresh_interval(
            self.axis_client_qt,
            self.settings,
            default_s=self._move_refresh_interval,
        )

    def is_running(self) -> bool:
        if not self.thread_manager:
            return False
        worker = self.thread_manager.get_worker(self._thread_name)
        thread = getattr(self.thread_manager, "threads", {}).get(self._thread_name)
        return bool(worker and thread and getattr(thread, "isRunning", lambda: False)() and not getattr(worker, "abort", False))

    def start(self) -> None:
        if not self.thread_manager:
            return
        self.last_stop_reason = None
        self.last_error = None
        worker = self.thread_manager.get_worker(self._thread_name)
        thread = getattr(self.thread_manager, "threads", {}).get(self._thread_name)
        if worker and (getattr(worker, "abort", False) or not (thread and getattr(thread, "isRunning", lambda: False)())):
            try:
                self.thread_manager.stop_thread(self._thread_name)
            except Exception:
                pass
        if self.is_running():
            return
        self.thread_manager.start_thread(self._thread_name, self._loop)

    def stop(self) -> None:
        try:
            self.thread_manager.stop_thread(self._thread_name)
        finally:
            try:
                self._stop_motors(force=True)
            except Exception:
                pass

    def _loop(self, interval: Optional[float] = None) -> None:
        worker = self.thread_manager.get_worker(self._thread_name)
        ant = {}
        if isinstance(self.settings, dict):
            ant = self.settings.get("ANTENNA", self.settings.get("antenna", {}))

        az_err_th = float(
            ant.get(
                "positioning_az_error_threshold",
                ant.get("az_tracking_error_threshold", ant.get("az_error_threshold", 0.05)),
            )
        )
        el_err_th = float(
            ant.get(
                "positioning_el_error_threshold",
                ant.get("el_tracking_error_threshold", ant.get("el_error_threshold", 0.05)),
            )
        )
        az_approach_deg = float(ant.get("az_approach_error_threshold", ant.get("approach_tracking_degrees", 10)))
        el_approach_deg = float(ant.get("el_approach_error_threshold", ant.get("approach_tracking_degrees", 10)))
        az_close_deg = float(ant.get("az_close_error_threshold", ant.get("close_tracking_degrees", 2)))
        el_close_deg = float(ant.get("el_close_error_threshold", ant.get("close_tracking_degrees", 2)))
        min_move_duration = float(ant.get("min_move_duration", 0.1))
        stable_cycles_required = max(2, int(ant.get("positioning_stable_cycles", 3)))

        az_speed_far = float(ant.get("az_speed_far_tracking", 500))
        az_speed_approach = float(ant.get("az_speed_approach_tracking", 100))
        az_speed_close = float(ant.get("az_speed_close_tracking", 20))
        el_speed_far = float(ant.get("el_speed_far_tracking", 500))
        el_speed_approach = float(ant.get("el_speed_approach_tracking", 100))
        el_speed_close = float(ant.get("el_speed_close_tracking", 20))
        az_forbidden = parse_forbidden_ranges(
            ant.get("az_forbidden_ranges"),
            default=[(45.0, 90.0), (270.0, 300.0)],
        )
        el_forbidden = parse_forbidden_ranges(
            ant.get("el_forbidden_ranges"),
            default=[(-10.0, 0.0), (95.0, 100.0)],
        )

        interval = float(interval or min_move_duration)
        stable_cycles = 0
        log = logging.getLogger("Positioning")
        telemetry_missing_since = None

        while worker and not worker.abort:
            self._refresh_runtime_tuning()
            move_refresh_interval_s = self._effective_motion_refresh_interval()
            az_cur = getattr(getattr(self.axis_client_qt, "antenna", None), "az", None)
            el_cur = getattr(getattr(self.axis_client_qt, "antenna", None), "el", None)
            az_set = getattr(self.tracked_object, "az_set", None)
            el_set = getattr(self.tracked_object, "el_set", None)
            antenna_state = getattr(self.axis_client_qt, "antenna", None)
            last_update = getattr(antenna_state, "last_update_monotonic", None)
            telemetry_age_s = None if last_update is None else max(0.0, time.monotonic() - float(last_update))
            axis_driver_mode = self._is_axis_driver_mode()

            if not isinstance(az_set, (int, float)) or not isinstance(el_set, (int, float)):
                self.last_stop_reason = "setpoints unavailable"
                time.sleep(interval)
                worker = self.thread_manager.get_worker(self._thread_name)
                continue
            if getattr(self.axis_client_qt, "supports_absolute_targets", lambda: False)():
                target = (round(float(az_set), 3), round(float(el_set), 3))
                now_ts = time.monotonic()
                if (
                    target != self._last_target_command
                    or (now_ts - self._last_target_command_ts) >= move_refresh_interval_s
                ):
                    try:
                        self.axis_client_qt.set_target_position(az_set, el_set)
                        self._last_target_command = target
                        self._last_target_command_ts = now_ts
                    except Exception as exc:
                        self.last_error = f"absolute target command failed: {exc}"
                        log.exception("Positioning aborted: %s", self.last_error)
                        break
                time.sleep(interval)
                worker = self.thread_manager.get_worker(self._thread_name)
                continue
            if not isinstance(az_cur, (int, float)) or not isinstance(el_cur, (int, float)):
                if telemetry_missing_since is None:
                    telemetry_missing_since = time.monotonic()
                elif time.monotonic() - telemetry_missing_since >= 5.0:
                    self.last_stop_reason = "position telemetry unavailable for 5 seconds"
                    log.error("Positioning aborted: %s", self.last_stop_reason)
                    break
                time.sleep(interval)
                worker = self.thread_manager.get_worker(self._thread_name)
                continue
            telemetry_missing_since = None

            polling_intervals = getattr(self.axis_client_qt, "polling_intervals", (None, None))
            position_interval_s = polling_intervals[0] if isinstance(polling_intervals, tuple) else None
            stale_threshold_s = max(0.5, 3.0 * float(position_interval_s)) if isinstance(position_interval_s, (int, float)) else max(0.5, 3.0 * float(interval))
            if (
                axis_driver_mode
                and telemetry_age_s is not None
                and telemetry_age_s > stale_threshold_s
                and (self._axis_is_moving("azimuth") or self._axis_is_moving("elevation"))
            ):
                log.warning(
                    "AxisDriver safety stop: stale position telemetry while moving (age=%.3fs threshold=%.3fs)",
                    telemetry_age_s,
                    stale_threshold_s,
                )
                self._stop_motors(force=False)
                time.sleep(interval)
                worker = self.thread_manager.get_worker(self._thread_name)
                continue

            mechanical_az = getattr(antenna_state, "az_uncorrected", az_cur)
            mechanical_el = getattr(antenna_state, "el_uncorrected", el_cur)
            target_converter = getattr(self.axis_client_qt, "to_hardware_position", None)
            if callable(target_converter):
                mechanical_target_az, mechanical_target_el = target_converter(az_set, el_set)
            else:
                mechanical_target_az, mechanical_target_el = az_set, el_set
            az_route_error = constrained_azimuth_error(mechanical_az, mechanical_target_az, az_forbidden)
            el_route_error = constrained_elevation_error(mechanical_el, mechanical_target_el, el_forbidden)
            az_blocked = az_route_error is None
            el_blocked = el_route_error is None

            self.tracked_object.az_error = float(az_route_error or 0.0)
            self.tracked_object.el_error = float(el_route_error or 0.0)

            need_az = (not az_blocked) and abs(self.tracked_object.az_error) > az_err_th
            need_el = (not el_blocked) and abs(self.tracked_object.el_error) > el_err_th

            endstop_az = getattr(antenna_state, "endstop_az", None)
            endstop_el = getattr(antenna_state, "endstop_el", None)
            if axis_driver_mode and self._endstop_active(endstop_az) and self._axis_is_moving("azimuth"):
                log.warning("AxisDriver endstop active while moving: stopping AZ")
                self.axis_client_qt.stop_az()
                self.axis_client_qt.axis_status["azimuth"] = AxisStatus.MOTION_AZ_STOP
                self._last_az_cmd = "STOP"
                self._last_az_cmd_ts = time.monotonic()
                need_az = False
            if axis_driver_mode and self._endstop_active(endstop_el) and self._axis_is_moving("elevation"):
                log.warning("AxisDriver endstop active while moving: stopping EL")
                self.axis_client_qt.stop_el()
                self.axis_client_qt.axis_status["elevation"] = AxisStatus.MOTION_EL_STOP
                self._last_el_cmd = "STOP"
                self._last_el_cmd_ts = time.monotonic()
                need_el = False

            if az_blocked or el_blocked:
                stable_cycles = 0
                blocked_axes = ", ".join(
                    axis for axis, blocked in (("AZ", az_blocked), ("EL", el_blocked)) if blocked
                )
                self.last_stop_reason = f"forbidden route on {blocked_axes}"
                log.error(
                    "Positioning aborted: %s current=(%.3f, %.3f) target=(%.3f, %.3f)",
                    self.last_stop_reason,
                    az_cur,
                    el_cur,
                    az_set,
                    el_set,
                )
                self._stop_motors(force=False)
                break
            elif not need_az and not need_el:
                stable_cycles += 1
                self._stop_motors(force=False)
                if stable_cycles >= stable_cycles_required:
                    log.info(
                        "Position reached: az=%.3f el=%.3f set=(%.3f, %.3f)",
                        az_cur,
                        el_cur,
                        az_set,
                        el_set,
                    )
                    self.last_stop_reason = "position reached"
                    break
            else:
                stable_cycles = 0
                self._apply_axis_motion(
                    move_refresh_interval_s=move_refresh_interval_s,
                    az_error=self.tracked_object.az_error,
                    el_error=self.tracked_object.el_error,
                    need_az=need_az,
                    need_el=need_el,
                    az_approach_deg=az_approach_deg,
                    az_close_deg=az_close_deg,
                    el_approach_deg=el_approach_deg,
                    el_close_deg=el_close_deg,
                    az_speed_far=az_speed_far,
                    az_speed_approach=az_speed_approach,
                    az_speed_close=az_speed_close,
                    el_speed_far=el_speed_far,
                    el_speed_approach=el_speed_approach,
                    el_speed_close=el_speed_close,
                )

            time.sleep(interval)
            worker = self.thread_manager.get_worker(self._thread_name)

        self._stop_motors()

    def _apply_axis_motion(
        self,
        *,
        move_refresh_interval_s: float,
        az_error: float,
        el_error: float,
        need_az: bool,
        need_el: bool,
        az_approach_deg: float,
        az_close_deg: float,
        el_approach_deg: float,
        el_close_deg: float,
        az_speed_far: float,
        az_speed_approach: float,
        az_speed_close: float,
        el_speed_far: float,
        el_speed_approach: float,
        el_speed_close: float,
    ) -> None:
        now_ts = time.monotonic()

        try:
            if abs(az_error) > az_approach_deg:
                rate_az = az_speed_far
            elif abs(az_error) > az_close_deg:
                rate_az = az_speed_approach
            else:
                rate_az = az_speed_close
            if getattr(self.axis_client_qt.antenna, "az_setrate", None) != rate_az:
                self.axis_client_qt.antenna.az_setrate = rate_az
                self.axis_client_qt.set_az_speed(rate_az)
        except Exception as exc:
            self.last_error = f"AZ speed command failed: {exc}"
            log = logging.getLogger("Positioning")
            log.exception(self.last_error)
            self._stop_motors(force=True)
            raise

        try:
            if abs(el_error) > el_approach_deg:
                rate_el = el_speed_far
            elif abs(el_error) > el_close_deg:
                rate_el = el_speed_approach
            else:
                rate_el = el_speed_close
            if getattr(self.axis_client_qt.antenna, "el_setrate", None) != rate_el:
                self.axis_client_qt.antenna.el_setrate = rate_el
                self.axis_client_qt.set_el_speed(rate_el)
        except Exception as exc:
            self.last_error = f"EL speed command failed: {exc}"
            log = logging.getLogger("Positioning")
            log.exception(self.last_error)
            self._stop_motors(force=True)
            raise

        try:
            if need_az:
                if az_error > 0:
                    emit_move, _decision, _reason = should_emit_move(
                        self.axis_client_qt,
                        self.settings,
                        last_cmd=self._last_az_cmd,
                        desired_cmd="CCW",
                        elapsed_s=max(0.0, now_ts - self._last_az_cmd_ts),
                        default_refresh_interval_s=self._move_refresh_interval,
                    )
                    if emit_move:
                        self.axis_client_qt.move_ccw()
                        self.axis_client_qt.axis_status["azimuth"] = AxisStatus.MOTION_AZ_CCW
                        self._last_az_cmd = "CCW"
                        self._last_az_cmd_ts = now_ts
                else:
                    emit_move, _decision, _reason = should_emit_move(
                        self.axis_client_qt,
                        self.settings,
                        last_cmd=self._last_az_cmd,
                        desired_cmd="CW",
                        elapsed_s=max(0.0, now_ts - self._last_az_cmd_ts),
                        default_refresh_interval_s=self._move_refresh_interval,
                    )
                    if emit_move:
                        self.axis_client_qt.move_cw()
                        self.axis_client_qt.axis_status["azimuth"] = AxisStatus.MOTION_AZ_CW
                        self._last_az_cmd = "CW"
                        self._last_az_cmd_ts = now_ts
            else:
                emit_stop, _decision, _reason = should_emit_stop(
                    self.axis_client_qt,
                    self.settings,
                    last_cmd=self._last_az_cmd,
                    elapsed_s=max(0.0, now_ts - self._last_az_cmd_ts),
                    default_refresh_interval_s=self._move_refresh_interval,
                )
                if emit_stop:
                    self.axis_client_qt.stop_az()
                    self.axis_client_qt.axis_status["azimuth"] = AxisStatus.MOTION_AZ_STOP
                    self._last_az_cmd = "STOP"
                    self._last_az_cmd_ts = now_ts
        except Exception as exc:
            self.last_error = f"AZ motion command failed: {exc}"
            log = logging.getLogger("Positioning")
            log.exception(self.last_error)
            self._stop_motors(force=True)
            raise

        try:
            if need_el:
                if el_error > 0:
                    emit_move, _decision, _reason = should_emit_move(
                        self.axis_client_qt,
                        self.settings,
                        last_cmd=self._last_el_cmd,
                        desired_cmd="DOWN",
                        elapsed_s=max(0.0, now_ts - self._last_el_cmd_ts),
                        default_refresh_interval_s=self._move_refresh_interval,
                    )
                    if emit_move:
                        self.axis_client_qt.move_down()
                        self.axis_client_qt.axis_status["elevation"] = AxisStatus.MOTION_EL_DOWN
                        self._last_el_cmd = "DOWN"
                        self._last_el_cmd_ts = now_ts
                else:
                    emit_move, _decision, _reason = should_emit_move(
                        self.axis_client_qt,
                        self.settings,
                        last_cmd=self._last_el_cmd,
                        desired_cmd="UP",
                        elapsed_s=max(0.0, now_ts - self._last_el_cmd_ts),
                        default_refresh_interval_s=self._move_refresh_interval,
                    )
                    if emit_move:
                        self.axis_client_qt.move_up()
                        self.axis_client_qt.axis_status["elevation"] = AxisStatus.MOTION_EL_UP
                        self._last_el_cmd = "UP"
                        self._last_el_cmd_ts = now_ts
            else:
                emit_stop, _decision, _reason = should_emit_stop(
                    self.axis_client_qt,
                    self.settings,
                    last_cmd=self._last_el_cmd,
                    elapsed_s=max(0.0, now_ts - self._last_el_cmd_ts),
                    default_refresh_interval_s=self._move_refresh_interval,
                )
                if emit_stop:
                    self.axis_client_qt.stop_el()
                    self.axis_client_qt.axis_status["elevation"] = AxisStatus.MOTION_EL_STOP
                    self._last_el_cmd = "STOP"
                    self._last_el_cmd_ts = now_ts
        except Exception as exc:
            self.last_error = f"EL motion command failed: {exc}"
            log = logging.getLogger("Positioning")
            log.exception(self.last_error)
            self._stop_motors(force=True)
            raise

    def _stop_motors(self, *, force: bool = True) -> None:
        try:
            now_ts = time.monotonic()
            emit_az = force
            emit_el = force
            if not force:
                emit_az, _decision, _reason = should_emit_stop(
                    self.axis_client_qt,
                    self.settings,
                    last_cmd=self._last_az_cmd,
                    elapsed_s=max(0.0, now_ts - self._last_az_cmd_ts),
                    default_refresh_interval_s=self._move_refresh_interval,
                )
                emit_el, _decision, _reason = should_emit_stop(
                    self.axis_client_qt,
                    self.settings,
                    last_cmd=self._last_el_cmd,
                    elapsed_s=max(0.0, now_ts - self._last_el_cmd_ts),
                    default_refresh_interval_s=self._move_refresh_interval,
                )
            if emit_az:
                self.axis_client_qt.stop_az()
                self.axis_client_qt.axis_status["azimuth"] = AxisStatus.MOTION_AZ_STOP
                self._last_az_cmd = "STOP"
                self._last_az_cmd_ts = now_ts
            if emit_el:
                self.axis_client_qt.stop_el()
                self.axis_client_qt.axis_status["elevation"] = AxisStatus.MOTION_EL_STOP
                self._last_el_cmd = "STOP"
                self._last_el_cmd_ts = now_ts
        except Exception:
            pass
