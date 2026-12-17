"""Runtime boundaries and value selection for a settings revision."""

from dataclasses import dataclass

from antrack.core.instruments.sdr_profile import SDR_INPUT_FIELDS, SDR_RF_FIELDS


FIELD_LABELS = {
    "application": "Application",
    "preferences": "Favorites and Noise Monitor",
    "tracking": "Tracking speeds and tolerances",
    "next_motion": "Next movement or scan",
    "mechanical": "Antenna limits and calibration",
    "connection": "Antenna connection",
    "geometry": "Observing site and ephemerides",
    "references": "Reference positions",
    "catalogues": "Ephemeris catalogues",
    "sdr_display": "SDR display",
    "sdr": "SDR acquisition",
    "sdr_input": "SDR input",
    "sdr_rf": "Local SDR receiver",
    "performance": "Shared performance profile",
    "diagnostics": "Tracking diagnostics",
    "time_sync": "Time Sync",
    "pointing": "Pointing Server",
    "launch": "Next launch",
}

_TRACKING_FIELDS = frozenset({
    "APPROACH_TRACKING_DEGREES", "CLOSE_TRACKING_DEGREES",
    "AZ_ERROR_THRESHOLD", "EL_ERROR_THRESHOLD",
    *(f"{axis}_SPEED_{phase}_TRACKING" for axis in ("AZ", "EL") for phase in ("FAR", "APPROACH", "CLOSE")),
    *(f"{axis}_{phase}_ERROR_THRESHOLD" for axis in ("AZ", "EL") for phase in ("TRACKING", "APPROACH", "CLOSE")),
})
_MECHANICAL_FIELDS = frozenset({
    "PARK_AZ", "PARK_EL", "AZ_POSITION_OFFSET", "EL_POSITION_OFFSET", "AZ_FORBIDDEN_RANGES", "EL_FORBIDDEN_RANGES",
})
_DISPLAY_FIELDS = frozenset({
    "DISPLAY_OFFSET_HZ", "RELATIVE_SCALE_MODE", "SPECTRUM_Y_RANGE_DB", "SPECTRUM_Y_MIN_DB",
    "WATERFALL_BASELINE_DB", "WATERFALL_TIME_STRIDE", "VIEW_MODE", "POWER_UNIT", "LEVEL_UNIT",
    "DISPLAY_DECIMATION",
})
_BY_SECTION = {
    "ANTENNA_CONNECTION": "connection", "AXIS_DRIVER": "connection", "AXIS_SERVER": "connection",
    "PST_ROTATOR": "connection", "SCAN": "next_motion", "AXIS_REPOSITIONING": "mechanical",
    "OBSERVER": "geometry", "ARTIFICIAL_HORIZON": "geometry",
    "SPACECRAFT_PRECISION": "geometry", "REFERENCES": "references", "TLE": "catalogues",
    "TLE_GROUPS": "catalogues", "EPHEMERIS_DATA": "catalogues", "APPLICATION": "application",
    "FAVORITES": "preferences", "NOISE_MONITOR": "preferences", "TIME_SYNC": "time_sync",
    "POINTING_SERVER": "pointing", "TRACKING_DIAGNOSTICS": "diagnostics",
}


def activation_group(section: str, key: str) -> str | None:
    section, key = section.upper(), key.upper()
    if section == "ANTENNA":
        if key in _TRACKING_FIELDS:
            return "tracking"
        return "mechanical" if key in _MECHANICAL_FIELDS else "next_motion"
    if section == "SDR":
        if key in SDR_INPUT_FIELDS:
            return "sdr_input"
        if key in SDR_RF_FIELDS:
            return "sdr_rf"
        return "sdr_display" if key in _DISPLAY_FIELDS else "sdr"
    if (section, key) in {("PERFORMANCE", "MAX_WORKERS"), ("APPLICATION", "START_MINIMIZED")}:
        return "launch"
    if section == "PERFORMANCE":
        return "next_motion" if key in {"MIN_MOVE_DURATION", "MOVE_REFRESH_INTERVAL"} else "performance"
    return _BY_SECTION.get(section)


def activation_policy(section: str, key: str) -> str:
    group = activation_group(section, key)
    return {
        "tracking": "next_tracking_cycle", "next_motion": "next_operation", "mechanical": "idle",
        "geometry": "idle", "references": "idle", "diagnostics": "idle", "performance": "idle",
        "connection": "reconnect", "catalogues": "next_refresh", "sdr": "idle_sdr",
        "sdr_input": "idle_sdr", "sdr_rf": "idle_sdr",
        "launch": "next_launch", "pointing": "listener_confirmation", "time_sync": "service_update",
        "application": "immediate", "preferences": "immediate", "sdr_display": "immediate",
    }.get(group, "stored_only")


def setting_value(settings, field, default=None):
    section, key = field
    return settings.get(section, {}).get(key.lower(), default)


def replace_settings_fields(active, saved, fields) -> dict:
    """Build a new runtime map and replace only the edited sections."""
    updated = dict(active)
    for section, key in fields:
        if updated.get(section) is active.get(section):
            updated[section] = dict(active.get(section, {}))
        options = updated[section]
        key = key.lower()
        if key in saved.get(section, {}):
            options[key] = saved[section][key]
        else:
            options.pop(key, None)
    if updated.get("TLE_GROUPS") is not active.get("TLE_GROUPS"):
        groups = updated["TLE_GROUPS"]
        order = dict.fromkeys((*saved.get("TLE_GROUPS", ()), *groups))
        updated["TLE_GROUPS"] = {key: groups[key] for key in order if key in groups}
    return updated


@dataclass(frozen=True, slots=True)
class Activation:
    state: str
    reason: str = ""


APPLIED = Activation("active")
