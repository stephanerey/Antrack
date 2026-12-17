"""Qt-facing antenna controller facade."""

from __future__ import annotations

import asyncio
from concurrent.futures import TimeoutError as FutureTimeoutError
import logging
from threading import RLock
from time import monotonic
from types import SimpleNamespace

from PyQt5.QtCore import QObject, pyqtSignal

from antrack.core.antenna.backend import AntennaBackend
from antrack.core.antenna.config import AntennaConnectionConfig, load_antenna_connection_config
from antrack.core.antenna.position_offsets import corrected_position, hardware_position, load_position_offsets
from antrack.core.antenna.rate_estimator import PositionRateEstimator
from antrack.core.antenna.types import (
    AntennaConnectionMode,
    AntennaConnectionState,
    AntennaTelemetry,
    AntennaVersions,
)
from antrack.core.axis.axis_server_backend import AxisServerBackend
from antrack.core.axis.axis_driver_backend import AxisDriverBackend
from antrack.core.pstrotator.pstrotator_backend import PstRotatorBackend
from antrack.core.telemetry import TelemetryJournal, publish_motion_command
from antrack.tracking.axis_limits import effective_axis_limits


class AntennaControllerQt(QObject):
    """UI-friendly facade for backend-neutral antenna operations."""

    antenna_position_updated = pyqtSignal(float, float)
    connection_failed = pyqtSignal(str)
    connection_succeeded = pyqtSignal()
    status_updated = pyqtSignal(dict)
    connection_state_changed = pyqtSignal(str)
    antenna_telemetry_updated = pyqtSignal(dict)
    versions_updated = pyqtSignal(dict)
    telemetry_updated = pyqtSignal(object)
    manual_command_finished = pyqtSignal(str, bool, str)

    def __init__(
        self,
        backend: AntennaBackend,
        *,
        thread_manager,
        loop_name: str = "AntennaCoreLoop",
        polling_intervals: tuple[float, float] = (0.2, 1.0),
        position_offsets: tuple[float, float] = (0.0, 0.0),
        telemetry: TelemetryJournal | None = None,
    ) -> None:
        super().__init__()
        self.backend = backend
        self.thread_manager = thread_manager
        self._telemetry = telemetry
        self.loop_name = loop_name
        self.logger = logging.getLogger("AntennaController")
        self.polling_intervals = polling_intervals
        self._position_frame_lock = RLock()
        self._position_offsets = tuple(map(float, position_offsets))
        self.connection_state = AntennaConnectionState.DISCONNECTED
        self.server_status = self.connection_state
        self.tracking_permission_allowed = False
        self.tracking_permission_reasons: tuple[str, ...] = ("antenna status unknown",)
        self.axis_status = {
            "antenna": "STOPPED",
            "azimuth": "STOP",
            "elevation": "STOP",
        }
        self.antenna = SimpleNamespace(
            az=None,
            el=None,
            az_uncorrected=None,
            el_uncorrected=None,
            az_rate=0.0,
            el_rate=0.0,
            az_setrate=0.0,
            el_setrate=0.0,
            endstop_az=None,
            endstop_el=None,
            modbus_status_az=None,
            modbus_status_el=None,
            index_az=None,
            index_el=None,
            motor_alarm_az=None,
            motor_alarm_el=None,
            status_update_monotonic=None,
            status_update_timestamp=None,
            signal=None,
        )
        self.axisClient = self
        self.backend.set_disconnect_callback(self._on_backend_disconnected)

    @classmethod
    def from_settings(
        cls,
        settings,
        thread_manager,
        *,
        mode: str | AntennaConnectionMode | None = None,
        telemetry: TelemetryJournal | None = None,
    ) -> "AntennaControllerQt":
        config = load_antenna_connection_config(settings)
        if mode is not None:
            config.mode = AntennaConnectionMode.from_value(mode)
        backend = _make_backend_from_config(config)
        polling = _polling_intervals_for_config(config)
        return cls(
            backend,
            thread_manager=thread_manager,
            polling_intervals=polling,
            position_offsets=load_position_offsets(settings),
            telemetry=telemetry,
        )

    @property
    def backend_name(self) -> str:
        return self.backend.name

    @property
    def az_position_offset(self) -> float:
        return self._position_offsets[0]

    @property
    def el_position_offset(self) -> float:
        return self._position_offsets[1]

    @property
    def position_offsets(self) -> tuple[float, float]:
        return self._position_offsets

    def set_position_offsets(self, offsets: tuple[float, float]) -> None:
        """Replace both calibration offsets and reproject cached feedback at rest."""
        with self._position_frame_lock:
            self._position_offsets = tuple(map(float, offsets))
            self.antenna.az, self.antenna.el = corrected_position(
                self.antenna.az_uncorrected, self.antenna.el_uncorrected, *self._position_offsets,
            )

    def configure_rate_estimation(self, window_s: float, smoothing_alpha: float) -> None:
        """Activate an estimator configuration at a sample boundary on supported backends."""
        estimator = getattr(self.backend, "_rate_estimator", None)
        if estimator is not None:
            self.backend._rate_estimator = PositionRateEstimator(
                window_s=window_s, min_dt_s=estimator.min_dt_s, smoothing_alpha=smoothing_alpha,
            )

    def current_mode(self) -> AntennaConnectionMode:
        if isinstance(self.backend, AxisServerBackend):
            return AntennaConnectionMode.AXIS_SERVER
        if isinstance(self.backend, AxisDriverBackend):
            return AntennaConnectionMode.AXIS_DRIVER
        return AntennaConnectionMode.PST_ROTATOR

    def is_connected(self) -> bool:
        return self.backend.is_connected()

    def supports_manual_jog(self) -> bool:
        return self.backend.supports_manual_jog()

    def manual_jog_block_reason(self, axis: str, direction: str) -> str | None:
        if isinstance(self.backend, AxisDriverBackend):
            return self.backend.manual_jog_block_reason(axis, direction)
        return None

    def supports_absolute_targets(self) -> bool:
        return self.backend.supports_absolute_targets()

    def set_tracking_permission_state(self, allowed: bool, reasons=()) -> None:
        """Cache the GUI-decoded safety state for tracking workers."""
        self.tracking_permission_allowed = bool(allowed)
        self.tracking_permission_reasons = tuple(str(reason) for reason in reasons)

    def connect(self) -> bool:
        try:
            self.connection_state = AntennaConnectionState.CONNECTING
            self.server_status = self.connection_state
            self.connection_state_changed.emit(self.connection_state.value)
            self._run_backend_call(self.backend.connect)
            self._refresh_from_backend()
            if self.backend.is_connected():
                self.connection_succeeded.emit()
                self.connection_state_changed.emit(self.connection_state.value)
                return True
            raise ConnectionError(self.backend.get_last_error() or "Antenna connection failed")
        except Exception as exc:
            self.connection_state = AntennaConnectionState.ERROR
            self.server_status = self.connection_state
            message = str(exc)
            self.logger.error("Antenna connect failed: %s", message)
            self.connection_failed.emit(message)
            self.connection_state_changed.emit(self.connection_state.value)
            return False

    def disconnect(self) -> None:
        try:
            self.connection_state = AntennaConnectionState.DISCONNECTING
            self.server_status = self.connection_state
            self.connection_state_changed.emit(self.connection_state.value)
            self._run_backend_call(self.backend.disconnect)
        finally:
            self._refresh_from_backend()
            self.connection_state_changed.emit(self.connection_state.value)

    def snapshot(self) -> dict:
        self._refresh_from_backend()
        payload = self.backend.snapshot().to_dict()
        payload["antenna"] = self.get_antenna_telemetry()
        return payload

    def get_axis_driver_parameters(self) -> dict | None:
        """Return the current AxisDriver parameter cache without bus traffic."""
        if isinstance(self.backend, AxisDriverBackend):
            return self.backend.get_parameter_snapshot()
        return None

    def get_effective_axis_limits(self, settings):
        """Return the selected travel and forbidden sectors without consulting the bus."""
        return effective_axis_limits(settings, self.get_axis_driver_parameters())

    def refresh_axis_driver_parameters(self):
        """Queue a read-only AxisDriver parameter refresh on the antenna loop."""
        if isinstance(self.backend, AxisDriverBackend):
            return self.thread_manager.submit_coro(self.loop_name, self.backend.refresh_parameter_snapshot)
        return None

    def get_antenna_telemetry(self) -> dict:
        self._refresh_from_backend()
        payload = self.backend.get_telemetry().to_dict()
        with self._position_frame_lock:
            payload.update(
                {
                    "az": self.antenna.az,
                    "el": self.antenna.el,
                    "az_uncorrected": self.antenna.az_uncorrected,
                    "el_uncorrected": self.antenna.el_uncorrected,
                    "az_position_offset": self.az_position_offset,
                    "el_position_offset": self.el_position_offset,
                }
            )
        return payload

    def emit_versions(self) -> None:
        try:
            versions = self._run_backend_call(self.backend.get_versions)
        except Exception as exc:
            self.logger.error("Version query failed: %s", exc)
            return
        self._refresh_versions(versions)
        self.versions_updated.emit(self._versions_to_dict(versions))

    def get_position(self):
        result = self._run_backend_call(
            self.backend.get_position,
            timeout=self._position_timeout(),
        )
        self._refresh_from_backend()
        az, el = self.antenna.az, self.antenna.el
        if az is not None and el is not None:
            try:
                self.antenna_position_updated.emit(float(az), float(el))
            except Exception:
                pass
        try:
            self.antenna_telemetry_updated.emit(self.get_antenna_telemetry())
        except Exception:
            pass
        return az, el

    def get_status(self):
        result = self._run_backend_call(
            self.backend.get_status,
            timeout=self._status_timeout(),
        )
        self._refresh_from_backend()
        try:
            if isinstance(result, dict):
                self.status_updated.emit(result)
        except Exception:
            pass
        try:
            self.telemetry_updated.emit(self.snapshot())
        except Exception:
            pass
        return result

    def poll_position(self):
        backend_call = getattr(self.backend, "poll_position", None) or self.backend.get_position
        result = self._run_backend_call(
            backend_call,
            timeout=self._position_timeout(),
        )
        self._refresh_from_backend()
        return self.antenna.az, self.antenna.el

    def poll_status(self):
        backend_call = getattr(self.backend, "poll_status", None) or self.backend.get_status
        result = self._run_backend_call(
            backend_call,
            timeout=self._status_timeout(),
        )
        self._refresh_from_backend()
        return result

    def set_target_position(self, azimuth: float, elevation: float, timeout: float | None = None) -> None:
        hardware_az, hardware_el = self.to_hardware_position(azimuth, elevation)
        self._run_backend_call(
            lambda: self.backend.set_target_position(hardware_az, hardware_el),
            timeout=timeout or self._target_command_timeout(),
        )
        self._refresh_from_backend()

    def to_hardware_position(self, azimuth: float, elevation: float) -> tuple[float, float]:
        """Convert corrected coordinates to mechanical antenna coordinates."""
        return hardware_position(azimuth, elevation, *self._position_offsets)

    def set_az_speed(self, speed: float, timeout: float | None = None):
        result = self._run_backend_call(
            lambda: self.backend.set_az_speed(speed),
            timeout=timeout or self._motion_command_timeout(),
        )
        self._refresh_from_backend()
        return result

    def set_el_speed(self, speed: float, timeout: float | None = None):
        result = self._run_backend_call(
            lambda: self.backend.set_el_speed(speed),
            timeout=timeout or self._motion_command_timeout(),
        )
        self._refresh_from_backend()
        return result

    def move_cw(self, timeout: float | None = None):
        result = self._run_backend_call(self.backend.move_cw, timeout=timeout or self._motion_command_timeout())
        self.axis_status["azimuth"] = "CW"
        self._refresh_from_backend()
        return result

    def move_ccw(self, timeout: float | None = None):
        result = self._run_backend_call(self.backend.move_ccw, timeout=timeout or self._motion_command_timeout())
        self.axis_status["azimuth"] = "CCW"
        self._refresh_from_backend()
        return result

    def move_up(self, timeout: float | None = None):
        result = self._run_backend_call(self.backend.move_up, timeout=timeout or self._motion_command_timeout())
        self.axis_status["elevation"] = "UP"
        self._refresh_from_backend()
        return result

    def move_down(self, timeout: float | None = None):
        result = self._run_backend_call(self.backend.move_down, timeout=timeout or self._motion_command_timeout())
        self.axis_status["elevation"] = "DOWN"
        self._refresh_from_backend()
        return result

    def stop_az(self, timeout: float | None = None):
        result = self._run_backend_call(self.backend.stop_az, timeout=timeout or self._motion_command_timeout())
        self.axis_status["azimuth"] = "STOP"
        self._refresh_from_backend()
        return result

    def stop_el(self, timeout: float | None = None):
        result = self._run_backend_call(self.backend.stop_el, timeout=timeout or self._motion_command_timeout())
        self.axis_status["elevation"] = "STOP"
        self._refresh_from_backend()
        return result

    def manual_jog_async(self, axis: str, direction: str, speed: float):
        """Queue a manual jog without blocking the Qt event loop."""
        axis_name = str(axis).strip().lower()
        direction_name = str(direction).strip().upper()
        if axis_name == "az":
            if direction_name not in {"CW", "CCW"}:
                raise ValueError(f"Unsupported azimuth direction: {direction!r}")
            self.antenna.az_setrate = float(speed)
            self.axis_status["azimuth"] = direction_name
        elif axis_name == "el":
            if direction_name not in {"UP", "DOWN"}:
                raise ValueError(f"Unsupported elevation direction: {direction!r}")
            self.antenna.el_setrate = float(speed)
            self.axis_status["elevation"] = direction_name
        else:
            raise ValueError(f"Unsupported manual axis: {axis!r}")
        return self._submit_manual_command(
            f"jog_{axis_name}_{direction_name.lower()}",
            lambda: self.backend.manual_jog(axis_name, direction_name, speed),
            axis=axis_name,
            requested_speed=speed,
        )

    def stop_manual_axis_async(self, axis: str):
        """Queue a manual stop without blocking the Qt event loop."""
        axis_name = str(axis).strip().lower()
        if axis_name == "az":
            coro_factory = self.backend.stop_az
            self.axis_status["azimuth"] = "STOP"
        elif axis_name == "el":
            coro_factory = self.backend.stop_el
            self.axis_status["elevation"] = "STOP"
        else:
            raise ValueError(f"Unsupported manual axis: {axis!r}")
        return self._submit_manual_command(f"stop_{axis_name}", coro_factory, axis=axis_name)

    def emergency_stop_async(self):
        """Queue an unconditional stop request for both antenna axes."""
        self.axis_status["antenna"] = "STOPPED"
        self.axis_status["azimuth"] = "STOP"
        self.axis_status["elevation"] = "STOP"
        return self._submit_manual_command("emergency_stop", self.backend.stop_all)

    def _submit_manual_command(self, command_name: str, coro_factory, *, axis=None, requested_speed=None):
        if not getattr(self, "thread_manager", None):
            raise RuntimeError("ThreadManager is required for antenna controller operations")
        journal = self._telemetry

        async def record_command():
            started = monotonic()
            result = None
            error_type = None
            try:
                result = await coro_factory()
                return result
            except BaseException as exc:
                error_type = type(exc).__name__
                raise
            finally:
                publish_motion_command(
                    journal, "manual", command_name,
                    backend=self.backend_name, started_monotonic_s=started,
                    result=result, error_type=error_type, axis=axis, requested_speed=requested_speed,
                )

        future = self.thread_manager.submit_coro(self.loop_name, record_command if journal is not None else coro_factory)

        def command_done(completed_future) -> None:
            try:
                completed_future.result()
            except Exception as exc:
                message = str(exc)
                self.logger.error("Manual antenna command %s failed: %s", command_name, message)
                self.manual_command_finished.emit(command_name, False, message)
            else:
                self.manual_command_finished.emit(command_name, True, "")

        future.add_done_callback(command_done)
        return future

    def _run_backend_call(self, coro_factory, timeout: float | None = None):
        if not getattr(self, "thread_manager", None):
            raise RuntimeError("ThreadManager is required for antenna controller operations")
        try:
            return self.thread_manager.run_coro(self.loop_name, coro_factory, timeout=timeout)
        except FutureTimeoutError as exc:
            op_name = getattr(coro_factory, "__name__", None) or getattr(getattr(coro_factory, "func", None), "__name__", None) or "backend_call"
            if timeout is None:
                raise TimeoutError(f"{op_name} timed out") from exc
            raise TimeoutError(f"{op_name} timed out after {float(timeout):.2f}s") from exc

    def _default_timeout(self) -> float:
        command_timeout = float(getattr(getattr(self.backend, "config", None), "command_timeout_s", 0.5))
        serial_timeout = float(getattr(getattr(self.backend, "config", None), "serial_timeout_s", 0.0))
        return max(1.0, (2.0 * command_timeout) + serial_timeout + 0.25)

    def _position_timeout(self) -> float:
        if isinstance(self.backend, AxisDriverBackend):
            command_timeout = float(getattr(self.backend.config, "command_timeout_s", 0.5))
            serial_timeout = float(getattr(self.backend.config, "serial_timeout_s", 0.15))
            return max(2.0, (4.0 * command_timeout) + (2.0 * serial_timeout) + 0.5)
        return self._default_timeout()

    def _status_timeout(self) -> float:
        if isinstance(self.backend, AxisDriverBackend):
            command_timeout = float(getattr(self.backend.config, "command_timeout_s", 0.5))
            serial_timeout = float(getattr(self.backend.config, "serial_timeout_s", 0.15))
            return max(5.0, (10.0 * command_timeout) + (8.0 * serial_timeout) + 0.5)
        return self._default_timeout()

    def _motion_command_timeout(self) -> float:
        if isinstance(self.backend, AxisDriverBackend):
            command_timeout = float(getattr(self.backend.config, "command_timeout_s", 0.5))
            serial_timeout = float(getattr(self.backend.config, "serial_timeout_s", 0.15))
            return max(6.0, self._status_timeout() + command_timeout + serial_timeout + 0.5)
        return self._default_timeout()

    def _target_command_timeout(self) -> float:
        if isinstance(self.backend, AxisDriverBackend):
            return self._motion_command_timeout()
        return self._default_timeout()

    def _on_backend_disconnected(self) -> None:
        self._refresh_from_backend()
        self.connection_failed.emit(self.backend.get_last_error() or "Antenna connection interrupted")
        self.connection_state_changed.emit(self.connection_state.value)

    def _refresh_from_backend(self) -> None:
        telemetry = self.backend.get_telemetry()
        self._refresh_telemetry(telemetry)
        self._refresh_versions(self.backend.snapshot().versions)
        self.connection_state = self.backend.get_connection_state()
        self.server_status = self.connection_state
        backend_axis_status = getattr(self.backend, "axis_status", None)
        if isinstance(backend_axis_status, dict):
            self.axis_status.update(backend_axis_status)

    def _refresh_telemetry(self, telemetry: AntennaTelemetry) -> None:
        with self._position_frame_lock:
            for key, value in telemetry.to_dict().items():
                setattr(self.antenna, key, value)
            self.antenna.az_uncorrected = telemetry.az
            self.antenna.el_uncorrected = telemetry.el
            self.antenna.az, self.antenna.el = corrected_position(
                telemetry.az, telemetry.el, *self._position_offsets,
            )

    def _refresh_versions(self, versions: AntennaVersions) -> None:
        self._versions = versions

    @staticmethod
    def _versions_to_dict(versions: AntennaVersions) -> dict:
        return {
            "server_version": versions.server_version,
            "driver_version_az": versions.driver_version_az,
            "driver_version_el": versions.driver_version_el,
        }


def _make_backend_from_config(config: AntennaConnectionConfig) -> AntennaBackend:
    if config.mode == AntennaConnectionMode.AXIS_SERVER:
        return AxisServerBackend(config.axis_server)
    if config.mode == AntennaConnectionMode.AXIS_DRIVER:
        return AxisDriverBackend(config.axis_driver)
    return PstRotatorBackend(config.pst_rotator)


def _polling_intervals_for_config(config: AntennaConnectionConfig) -> tuple[float, float]:
    selected = config.selected_config
    position_interval = float(getattr(selected, "position_interval_s", 0.2))
    status_interval = float(getattr(selected, "status_interval_s", 1.0))
    if config.mode == AntennaConnectionMode.AXIS_DRIVER:
        position_interval = max(0.10, position_interval)
        status_interval = max(0.10, status_interval)
    return position_interval, status_interval
