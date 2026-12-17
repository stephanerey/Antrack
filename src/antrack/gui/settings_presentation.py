"""Stable route and display metadata for configuration fields."""

from __future__ import annotations

from dataclasses import dataclass

from antrack.utils.settings_activation import activation_group


@dataclass(frozen=True, slots=True)
class Page:
    name: str
    title: str
    description: str = ""


PAGES = (
    ("General", (
        Page("startup", "Startup & behavior", "Manage startup and find or reload the active configuration file."),
        Page("favorites", "Favorite targets", "Choose the targets available on the quick-pick cards."),
        Page("diagnostics", "Diagnostics & resources", "Configure tracking diagnostics and the shared worker pool."),
        Page("extensions", "Configuration extensions", "Preserved options from earlier versions and external tools."),
    )),
    ("Antenna Connection", (
        Page("connection_method", "Connection method", "Choose which profile Antrack will use on the next connection."),
        Page("axis_driver", "AxisDriver", "Configure the direct serial connection and Modbus devices."),
        Page("axis_server", "AxisServer", "Configure the network connection to AxisServer."),
        Page("pst_rotator", "PstRotator", "Configure the network connection to PstRotator."),
    )),
    ("Observer", (Page("observer", "Observing site", "Use north-positive latitude and east-positive longitude."),)),
    ("Antenna Controller", (
        Page("speeds", "Speeds & tolerances", "Enter speeds in controller units and angular tolerances in degrees."),
        Page("calibration", "Calibration & parking", "Configure position offsets and the parking position."),
        Page("travel", "Travel & repositioning", "Control travel limits and the policy for choosing them."),
        Page("positioning", "Positioning & scans", "Configure stability, settling allowances and the motion performance profile."),
        Page("references", "Reference positions", "Name fixed pointing references. An empty name disables the reference."),
        Page("axis_readback", "Axis readback", "Read verified Axis registers without changing the controller configuration."),
    )),
    ("Ephemeris", (
        Page("tle", "Satellites & TLE", "Set refresh rules for orbital elements and manage catalog groups."),
        Page("stars", "Stars", "Antrack uses the bundled Hipparcos catalog for stellar positions."),
        Page("radio_sources", "Radio sources", "Configure the cached ATNF pulsar catalog."),
        Page("spacecraft", "Spacecraft", "Configure Horizons catalog and spacecraft trajectory caching."),
        Page("flyby_precision", "Flyby Precision", "Configure and inspect the precomputed topocentric trajectory."),
    )),
    ("SDR", (
        Page("sdr_input", "Input & SDRbridge", "Select an IQ input and configure device or UDP options."),
        Page("sdr_receiver", "Receiver & gain", "Configure receiver tuning, gain and filters."),
        Page("sdr_spectrum", "Spectrum & waterfall", "Adjust the spectrum and waterfall display."),
        Page("noise_monitor", "Noise Monitor", "Configure noise measurements, audio output and graph scales."),
        Page("sdr_performance", "Performance", "Set DSP and display limits. Motion controls are under Positioning & scans."),
    )),
    ("Artificial Horizon", (Page("horizon", "Site horizon", "Use an observing-site profile to mask obstructions."),)),
    ("Time Sync", (
        Page("time_schedule", "Clock & schedule", "Choose when time is measured and how clock correction is authorized."),
        Page("time_servers", "Servers & LAN", "Manage time servers and the optional LAN listener."),
    )),
    ("Pointing Server", (Page("pointing_server", "Pointing Server", "Configure the read-only TCP pointing feed."),)),
)

PAGE_BY_ID = {page.name: (category, page) for category, pages in PAGES for page in pages}

_SECTION_PAGES = {
    "APPLICATION": "startup", "TRACKING_DIAGNOSTICS": "diagnostics", "ANTENNA_CONNECTION": "connection_method",
    "AXIS_DRIVER": "axis_driver", "AXIS_SERVER": "axis_server", "PST_ROTATOR": "pst_rotator",
    "OBSERVER": "observer", "AXIS_REPOSITIONING": "travel", "SCAN": "positioning", "REFERENCES": "references",
    "TLE": "tle", "TLE_GROUPS": "tle", "SPACECRAFT_PRECISION": "flyby_precision",
    "ARTIFICIAL_HORIZON": "horizon", "POINTING_SERVER": "pointing_server",
    "FAVORITES": "favorites", "NOISE_MONITOR": "noise_monitor",
}

SPEED_MATRIX = (
    ("Manual movement", "AZ_SPEED_MANUAL", "EL_SPEED_MANUAL"),
    ("Far from target", "AZ_SPEED_FAR_TRACKING", "EL_SPEED_FAR_TRACKING"),
    ("Approaching target", "AZ_SPEED_APPROACH_TRACKING", "EL_SPEED_APPROACH_TRACKING"),
    ("Fine tracking", "AZ_SPEED_CLOSE_TRACKING", "EL_SPEED_CLOSE_TRACKING"),
)
TOLERANCE_MATRIX = (
    ("Switch to approach speed below", "AZ_APPROACH_ERROR_THRESHOLD", "EL_APPROACH_ERROR_THRESHOLD"),
    ("Switch to fine tracking below", "AZ_CLOSE_ERROR_THRESHOLD", "EL_CLOSE_ERROR_THRESHOLD"),
    ("Correct tracking errors above", "AZ_TRACKING_ERROR_THRESHOLD", "EL_TRACKING_ERROR_THRESHOLD"),
    ("Accept final position within", "POSITIONING_AZ_ERROR_THRESHOLD", "POSITIONING_EL_ERROR_THRESHOLD"),
)
_MATRIX_KEYS = {key for row in (*SPEED_MATRIX, *TOLERANCE_MATRIX) for key in row[1:]}
_TIME_SERVERS = {"SERVERS", "FIXED_SERVER", "LAN_ENABLED", "LAN_ADDRESS", "LAN_PORT"}

_SDR_INPUT = {"SOURCE_MODE", "UDP_BIND_HOST", "UDP_BIND_PORT", "UDP_PEER_HOST", "SOURCE_INDEX", "SOURCE_KEY"}
_SDR_PERFORMANCE = {"SAMPLE_RATE_HZ", "FFT_SIZE", "FFT_SIZE_MODE", "FFT_FPS", "BUFFER_SIZE", "PLOT_REFRESH_FPS"}
_SDR_DISPLAY = {
    "DISPLAY_OFFSET_HZ", "SMOOTHING", "SPECTRUM_Y_RANGE_DB", "SPECTRUM_Y_MIN_DB", "WATERFALL_BASELINE_DB",
    "WATERFALL_TIME_STRIDE", "HISTORY_SIZE", "VIEW_MODE", "POWER_UNIT", "LEVEL_UNIT", "DISPLAY_DECIMATION",
}
_SDR_NOISE = {"SNR_INTEGRATION_S", "SNR_MODE", "NOISE_FLOOR_REF_DB", "RELATIVE_SCALE_MODE"}

LABELS = {
    ("SCAN", "SETTLE_TIMEOUT_MARGIN_S"): "Extra time to reach each scan point",
    ("TLE", "REFRESH_HOURS"): "Refresh orbital elements older than",
    ("AXIS_DRIVER", "COMMAND_APPLY_CONFIRMATION_ENABLED"): "Verify that the drive applied each command",
}

CHOICE_LABELS = {
    "axis_driver": "AxisDriver", "axis_server": "AxisServer", "pst_rotator": "PstRotator",
    "sdrbridge_udp": "SDRbridge (UDP)", "soapy": "SoapySDR", "simulation": "Simulation",
    "db_per_bin": "dB per bin", "db_per_hz": "dB/Hz", "dbm": "dBm", "s_meter": "S meter",
    "auto": "Automatic", "zero_if": "Zero IF", "fix": "Fixed center", "center": "Follow receiver",
}


def page_for(section: str, key: str) -> str:
    section, key = section.upper(), key.upper()
    if section == "ANTENNA":
        if key in _MATRIX_KEYS:
            return "speeds"
        if key.startswith(("PARK_", "AZ_POSITION_OFFSET", "EL_POSITION_OFFSET")):
            return "calibration"
        return "travel" if key.endswith("FORBIDDEN_RANGES") else "positioning"
    if section == "EPHEMERIS_DATA":
        return "spacecraft" if key.startswith("HORIZONS_") else "radio_sources"
    if section == "SDR":
        for keys, page in ((_SDR_INPUT, "sdr_input"), (_SDR_PERFORMANCE, "sdr_performance"),
                           (_SDR_DISPLAY, "sdr_spectrum"), (_SDR_NOISE, "noise_monitor")):
            if key in keys:
                return page
        return "sdr_receiver"
    if section == "PERFORMANCE":
        if key == "MAX_WORKERS":
            return "diagnostics"
        return "positioning" if key in {"CPU_OPTIMIZED", "MIN_MOVE_DURATION", "MOVE_REFRESH_INTERVAL"} else "sdr_performance"
    if section == "TIME_SYNC":
        return "time_servers" if key in _TIME_SERVERS else "time_schedule"
    return _SECTION_PAGES.get(section, "extensions")


def group_for(section: str, key: str) -> str:
    section, key = section.upper(), key.upper()
    if section == "AXIS_DRIVER":
        if any(token in key for token in ("INTERVAL", "TIMEOUT", "PERIOD", "DELAY")):
            return "Timing and polling"
        if any(token in key for token in ("REPEAT", "REFRESH", "ATTEMPT")):
            return "Move and Stop repetition"
        if key.startswith(("STATUS_", "MODBUS_", "VERSION_")):
            return "Modbus advanced"
    return {
        "AXIS_DRIVER": "Serial link and devices", "TLE_GROUPS": "Catalog groups",
        "SCAN": "Scan settings", "NOISE_MONITOR": "Audio and display",
        "PERFORMANCE": "Performance profile", "TRACKING_DIAGNOSTICS": "Tracking diagnostics",
    }.get(section, "Settings")


def activation_label(section: str, key: str) -> str:
    return {
        "tracking": "Next tracking cycle or when idle", "connection": "Next connection", "launch": "Next launch",
        "mechanical": "When idle", "geometry": "When idle", "references": "When idle",
        "catalogues": "Next catalog check", "next_motion": "Next operation", "sdr": "When acquisition allows",
        "sdr_input": "When the SDR is stopped", "sdr_rf": "When local RF controls are available",
        "performance": "When acquisition and motion allow", None: "Stored extension",
    }.get(activation_group(section, key), "On Apply")
