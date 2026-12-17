from __future__ import annotations

from antrack.core.antenna.types import AntennaConnectionMode

DEFAULT_MOVE_REFRESH_INTERVAL_S = 1.0
_MOTION_DEFAULTS = {
    "approach_tracking_degrees": 10.0,
    "close_tracking_degrees": 2.0,
    "min_move_duration": 0.1,
    "positioning_stable_cycles": 3,
    **{f"{axis}_error_threshold": 0.05 for axis in ("az", "el")},
    **{
        f"{axis}_speed_{phase}": value
        for axis in ("az", "el")
        for phase, value in (("manual", 150.0), ("far_tracking", 500.0), ("approach_tracking", 100.0), ("close_tracking", 20.0))
    },
}
_MOTION_FALLBACKS = {
    key: fallback
    for axis in ("az", "el")
    for key, fallback in (
        (f"{axis}_approach_error_threshold", "approach_tracking_degrees"),
        (f"{axis}_close_error_threshold", "close_tracking_degrees"),
        (f"{axis}_tracking_error_threshold", f"{axis}_error_threshold"),
        (f"positioning_{axis}_error_threshold", f"{axis}_tracking_error_threshold"),
    )
}


def motion_setting_value(antenna, key: str):
    """Resolve an antenna setting using the same defaults as the motion controllers."""
    if key in antenna:
        return antenna[key]
    fallback = _MOTION_FALLBACKS.get(key)
    return motion_setting_value(antenna, fallback) if fallback else _MOTION_DEFAULTS.get(key)


def tracking_speed_ranges(antenna, axis: str) -> tuple[str, str | None]:
    """Describe the controller's effective speed bands, in order of priority."""
    tolerance, approach, fine = (
        float(motion_setting_value(antenna, f"{axis}_{band}_error_threshold"))
        for band in ("tracking", "approach", "close")
    )
    speeds = [float(motion_setting_value(antenna, f"{axis}_speed_{band}_tracking"))
              for band in ("far", "approach", "close")]
    middle_min = max(tolerance, fine)
    fine_max = min(fine, approach)
    middle = f"{middle_min:g}° < error ≤ {approach:g}°" if middle_min < approach else "unreachable"
    fine_band = f"{tolerance:g}° < error ≤ {fine_max:g}°" if tolerance < fine_max else "unreachable"
    bands = (f"{axis.upper()} · Fine {fine_band} · Approach {middle} · "
             f"Far error > {max(tolerance, approach):g}°")
    warning = None
    if middle_min >= approach and len(set(speeds)) == 3:
        warning = f"{axis.upper()} approach speed is unreachable. Its lower bound ({middle_min:g}°) meets or exceeds the upper bound ({approach:g}°)."
    return bands, warning


def _section(settings: dict | None, *names: str) -> dict:
    if not isinstance(settings, dict):
        return {}
    for name in names:
        value = settings.get(name)
        if isinstance(value, dict):
            return value
    return {}


def _to_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def configured_move_refresh_interval(settings: dict | None, default_s: float = DEFAULT_MOVE_REFRESH_INTERVAL_S) -> float:
    perf = _section(settings, "PERFORMANCE", "performance")
    interval_s = float(default_s)
    if _to_bool(perf.get("cpu_optimized", perf.get("CPU_OPTIMIZED", False))):
        configured = perf.get("move_refresh_interval", perf.get("MOVE_REFRESH_INTERVAL", interval_s))
        interval_s = float(configured)
    return float(max(0.0, interval_s))


def _connection_mode_value(axis_client_qt) -> str | None:
    getter = getattr(axis_client_qt, "current_mode", None)
    if callable(getter):
        try:
            mode = getter()
        except Exception:
            mode = None
        raw_value = getattr(mode, "value", mode)
        if raw_value is not None:
            return str(raw_value).strip().lower()
    return None


def axis_driver_motion_refresh_policy(settings: dict | None) -> tuple[str, float | None]:
    axis_driver = _section(settings, "AXIS_DRIVER", "axis_driver")
    mode = str(axis_driver.get("move_refresh_mode", axis_driver.get("MOVE_REFRESH_MODE", "edge_only"))).strip().lower()
    if mode not in {"edge_only", "interval"}:
        mode = "edge_only"
    refresh_value = axis_driver.get("move_refresh_interval_s", axis_driver.get("MOVE_REFRESH_INTERVAL_S", 0.0))
    try:
        refresh_interval_s = float(refresh_value)
    except (TypeError, ValueError):
        refresh_interval_s = 0.0
    if mode == "edge_only" or refresh_interval_s <= 0.0:
        return mode, None
    return mode, float(max(0.05, refresh_interval_s))


def effective_motion_refresh_interval(
    axis_client_qt,
    settings: dict | None,
    default_s: float = DEFAULT_MOVE_REFRESH_INTERVAL_S,
) -> float | None:
    interval_s = configured_move_refresh_interval(settings, default_s=default_s)
    if getattr(axis_client_qt, "supports_absolute_targets", lambda: False)():
        return interval_s

    mode_value = _connection_mode_value(axis_client_qt)
    if mode_value != AntennaConnectionMode.AXIS_DRIVER.value:
        return interval_s

    _mode, axis_driver_interval_s = axis_driver_motion_refresh_policy(settings)
    return axis_driver_interval_s


def _axis_driver_edge_only(axis_client_qt, settings: dict | None) -> bool:
    mode_value = _connection_mode_value(axis_client_qt)
    if mode_value != AntennaConnectionMode.AXIS_DRIVER.value:
        return False
    mode, interval_s = axis_driver_motion_refresh_policy(settings)
    return mode == "edge_only" or interval_s is None


def should_emit_move(
    axis_client_qt,
    settings: dict | None,
    *,
    last_cmd: str,
    desired_cmd: str,
    elapsed_s: float,
    default_refresh_interval_s: float,
) -> tuple[bool, str, str]:
    if desired_cmd == "STOP":
        return False, "HOLD", "desired motion is STOP"
    if _axis_driver_edge_only(axis_client_qt, settings):
        if last_cmd == desired_cmd:
            return False, "HOLD_EDGE_ONLY", "same AxisDriver motion state, MOVE refresh disabled"
        return True, "MOVE", "AxisDriver motion state transition"

    refresh_interval_s = effective_motion_refresh_interval(
        axis_client_qt,
        settings,
        default_s=default_refresh_interval_s,
    )
    if last_cmd != desired_cmd or refresh_interval_s is None or elapsed_s >= refresh_interval_s:
        return True, "MOVE", "motion changed or refresh interval reached"
    return False, "HOLD", "same motion state and refresh interval not reached"


def should_emit_stop(
    axis_client_qt,
    settings: dict | None,
    *,
    last_cmd: str,
    elapsed_s: float,
    default_refresh_interval_s: float,
) -> tuple[bool, str, str]:
    if _axis_driver_edge_only(axis_client_qt, settings):
        if last_cmd == "STOP":
            return False, "HOLD_EDGE_ONLY", "same AxisDriver STOP state, STOP refresh disabled"
        return True, "STOP", "AxisDriver STOP transition"

    refresh_interval_s = effective_motion_refresh_interval(
        axis_client_qt,
        settings,
        default_s=default_refresh_interval_s,
    )
    if last_cmd != "STOP" or refresh_interval_s is None or elapsed_s >= refresh_interval_s:
        return True, "STOP", "within threshold or blocked"
    return False, "HOLD", "same STOP state and refresh interval not reached"
