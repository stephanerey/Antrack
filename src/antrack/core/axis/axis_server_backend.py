"""Backend wrapper for the legacy Axis TCP server transport."""

from __future__ import annotations

import time

from antrack.core.antenna.backend import BaseAntennaBackend
from antrack.core.antenna.config import AxisServerConnectionConfig
from antrack.core.antenna.rate_estimator import PositionRateEstimator
from antrack.core.antenna.types import AntennaConnectionState, AntennaVersions
from antrack.core.axis.axis_client import Axis, ServerStatus


class AxisServerBackend(BaseAntennaBackend):
    """Expose the current Axis TCP client through the backend abstraction."""

    def __init__(self, config: AxisServerConnectionConfig) -> None:
        super().__init__("Axis Server")
        self.config = config
        self.axis = Axis(config.host, config.port)
        self._position_last_update_monotonic: float | None = None
        self._status_last_update_monotonic: float | None = None
        self._diag_counts: dict[str, int] = {}
        self._diag_last_latency_s: dict[str, float | None] = {}
        self._diag_total_latency_s: dict[str, float] = {}
        self._diag_min_latency_s: dict[str, float | None] = {}
        self._diag_max_latency_s: dict[str, float | None] = {}
        self._rate_estimator = PositionRateEstimator(
            window_s=float(getattr(config, "rate_estimation_window_s", 2.0)),
            smoothing_alpha=float(getattr(config, "rate_estimation_smoothing_alpha", 0.35)),
        )

    async def _measure_call(self, name: str, func):
        start = time.monotonic()
        try:
            return await func()
        finally:
            end = time.monotonic()
            latency = max(0.0, end - start)
            self._diag_counts[name] = self._diag_counts.get(name, 0) + 1
            self._diag_last_latency_s[name] = latency
            self._diag_total_latency_s[name] = self._diag_total_latency_s.get(name, 0.0) + latency
            cur_min = self._diag_min_latency_s.get(name)
            cur_max = self._diag_max_latency_s.get(name)
            self._diag_min_latency_s[name] = latency if cur_min is None else min(cur_min, latency)
            self._diag_max_latency_s[name] = latency if cur_max is None else max(cur_max, latency)

    @property
    def axis_status(self) -> dict:
        return self.axis.axis_status

    @property
    def server_status(self):
        return self.axis.server_status

    def is_connected(self) -> bool:
        return self.axis.server_status == ServerStatus.CONNECTED

    async def connect(self) -> None:
        self.telemetry.stamp_position_sample(None, None)
        self.telemetry.status_update_monotonic = None
        self.telemetry.status_update_timestamp = None
        self.state = AntennaConnectionState.CONNECTING
        self.last_error = None
        self.axis.set_disconnect_callback(self._handle_core_disconnect)
        await self._measure_call("connect", self.axis.connect)
        self._sync_from_axis()
        if not self.is_connected():
            self.state = AntennaConnectionState.ERROR
            self.last_error = f"Unable to connect to Axis Server {self.config.host}:{self.config.port}"
            raise ConnectionError(self.last_error)
        await self._measure_call("get_versions", self.axis.get_versions)
        self._sync_from_axis()

    async def disconnect(self) -> None:
        self.state = AntennaConnectionState.DISCONNECTING
        try:
            self.axis.clear_disconnect_callbacks()
        except Exception:
            pass
        try:
            await self.axis.stop_keep_alive()
        except Exception:
            pass
        await self._measure_call("disconnect", self.axis.disconnect)
        self._sync_from_axis(force_state=AntennaConnectionState.DISCONNECTED)
        self.telemetry.status_update_monotonic = None
        self.telemetry.status_update_timestamp = None

    async def set_az_speed(self, speed: float) -> int | None:
        ack = await self._measure_call("set_az_speed", lambda: self.axis.set_az_speed(speed))
        if ack is not None:
            self.telemetry.az_setrate = float(speed)
        self._sync_from_axis()
        return ack

    async def set_el_speed(self, speed: float) -> int | None:
        ack = await self._measure_call("set_el_speed", lambda: self.axis.set_el_speed(speed))
        if ack is not None:
            self.telemetry.el_setrate = float(speed)
        self._sync_from_axis()
        return ack

    async def move_cw(self) -> int | None:
        ack = await self._measure_call("move_cw", self.axis.move_cw)
        self._sync_from_axis()
        return ack

    async def move_ccw(self) -> int | None:
        ack = await self._measure_call("move_ccw", self.axis.move_ccw)
        self._sync_from_axis()
        return ack

    async def move_up(self) -> int | None:
        ack = await self._measure_call("move_up", self.axis.move_up)
        self._sync_from_axis()
        return ack

    async def move_down(self) -> int | None:
        ack = await self._measure_call("move_down", self.axis.move_down)
        self._sync_from_axis()
        return ack

    async def stop_az(self) -> int | None:
        ack = await self._measure_call("stop_az", self.axis.stop_az)
        self._sync_from_axis()
        return ack

    async def stop_el(self) -> int | None:
        ack = await self._measure_call("stop_el", self.axis.stop_el)
        self._sync_from_axis()
        return ack

    async def get_position(self) -> tuple[float | None, float | None]:
        result = await self._measure_call("get_position", self.axis.get_position)
        now_monotonic = time.monotonic()
        self._position_last_update_monotonic = now_monotonic
        self._sync_from_axis()
        if all(value is not None for value in result):
            self.telemetry.stamp_position_sample(now_monotonic, time.time())
        elif any(value is not None for value in result):
            self.telemetry.stamp_position_sample(None, None)
        self._update_rate_estimate(now_monotonic)
        return result

    async def get_status(self) -> dict:
        status = await self._measure_call("get_status", self.axis.get_status)
        self._status_last_update_monotonic = time.monotonic()
        self._sync_from_axis()
        self.telemetry.status_update_monotonic = self._status_last_update_monotonic
        self.telemetry.status_update_timestamp = time.time()
        return status

    async def get_versions(self) -> AntennaVersions:
        await self._measure_call("get_versions", self.axis.get_versions)
        self._sync_from_axis()
        return self.versions

    def get_diagnostics_snapshot(self) -> dict:
        call_latency_avg = {}
        for name, count in self._diag_counts.items():
            total = self._diag_total_latency_s.get(name, 0.0)
            call_latency_avg[name] = (total / count) if count else None
        return {
            "position_last_update_monotonic_s": self._position_last_update_monotonic,
            "status_last_update_monotonic_s": self._status_last_update_monotonic,
            "call_counts": dict(self._diag_counts),
            "call_last_latency_s": dict(self._diag_last_latency_s),
            "call_min_latency_s": dict(self._diag_min_latency_s),
            "call_max_latency_s": dict(self._diag_max_latency_s),
            "call_avg_latency_s": call_latency_avg,
            "last_error": self.last_error,
            "backend_state": self.state.value if hasattr(self.state, "value") else str(self.state),
        }

    def _handle_core_disconnect(self) -> None:
        self._sync_from_axis(force_state=AntennaConnectionState.DISCONNECTED)
        self._notify_disconnect()

    def _sync_from_axis(self, force_state: AntennaConnectionState | None = None) -> None:
        antenna = getattr(self.axis, "antenna", None)
        if antenna is not None:
            self.telemetry.az = getattr(antenna, "az", None)
            self.telemetry.el = getattr(antenna, "el", None)
            self.telemetry.az_setrate = float(getattr(antenna, "az_setrate", 0.0) or 0.0)
            self.telemetry.el_setrate = float(getattr(antenna, "el_setrate", 0.0) or 0.0)
            self.telemetry.endstop_az = getattr(antenna, "endstop_az", None)
            self.telemetry.endstop_el = getattr(antenna, "endstop_el", None)
            self.telemetry.modbus_status_az = getattr(antenna, "modbus_status_az", None)
            self.telemetry.modbus_status_el = getattr(antenna, "modbus_status_el", None)
            self.telemetry.index_az = getattr(antenna, "index_az", None)
            self.telemetry.index_el = getattr(antenna, "index_el", None)
            self.telemetry.motor_alarm_az = getattr(antenna, "motor_alarm_az", None)
            self.telemetry.motor_alarm_el = getattr(antenna, "motor_alarm_el", None)
            self.telemetry.signal = getattr(antenna, "signal", None)
            self.telemetry.last_update_monotonic = time.monotonic()

        info = getattr(self.axis, "server_info", None)
        if info is not None:
            self.versions.server_version = getattr(info, "server_version", None)
            self.versions.driver_version_az = getattr(info, "driver_version_az", None)
            self.versions.driver_version_el = getattr(info, "driver_version_el", None)

        if force_state is not None:
            self.state = force_state
        elif self.axis.server_status == ServerStatus.CONNECTED:
            self.state = AntennaConnectionState.CONNECTED
        elif self.axis.server_status == ServerStatus.CONNECTING:
            self.state = AntennaConnectionState.CONNECTING
        elif self.axis.server_status == ServerStatus.DISCONNECTING:
            self.state = AntennaConnectionState.DISCONNECTING
        elif self.axis.server_status == ServerStatus.ERROR:
            self.state = AntennaConnectionState.ERROR
        else:
            self.state = AntennaConnectionState.DISCONNECTED

    def _update_rate_estimate(self, timestamp_s: float) -> None:
        az_rate, el_rate = self._rate_estimator.add(timestamp_s, self.telemetry.az, self.telemetry.el)
        self.telemetry.az_rate = float(az_rate)
        self.telemetry.el_rate = float(el_rate)
