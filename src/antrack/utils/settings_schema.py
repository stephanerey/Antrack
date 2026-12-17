"""Metadata and edit-time validation for Antrack's settings file."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from ipaddress import ip_address
from typing import Iterable, Literal, Mapping

from antrack.core.antenna.config import AxisDriverConnectionConfig
from antrack.core.antenna.types import AntennaConnectionMode
from antrack.core.application_config import APPLICATION_SECTION, ApplicationSettingsError, load_application_settings
from antrack.core.time_config import TIME_SYNC_SECTION, TimeSettingsError, load_time_settings
from antrack.tracking.horizon import HORIZON_SECTION, HorizonFormatError, horizon_enabled, parse_horizon_points
from antrack.tracking.axis_limits import REPOSITIONING_SECTION, repositioning_options
from antrack.tracking.horizons_precision import PRECISION_SECTION, load_precision_window
from antrack.tracking.motion_constraints import parse_forbidden_ranges
from antrack.utils.settings_activation import activation_policy


SettingKind = Literal["text", "bool", "int", "float", "enum", "ranges"]
FieldKey = tuple[str, str]
POINTING_SERVER_SECTION = "POINTING_SERVER"
SCAN_SECTION = "SCAN"
DEFAULT_SCAN_SETTLE_TIMEOUT_MARGIN_S = 20.0
_OBSERVER_COORDINATES = ("LATITUDE", "LONGITUDE", "ALTITUDE")


class ObserverSettingsError(ValueError):
    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


@dataclass(frozen=True, slots=True)
class PointingServerSettings:
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 8877
    interval_s: float = 0.5
    error: str | None = None


_POINTING_DEFAULTS = PointingServerSettings()


@dataclass(frozen=True, slots=True)
class SettingSpec:
    label: str
    description: str
    kind: SettingKind = "text"
    unit: str = ""
    minimum: int | float | None = None
    maximum: int | float | None = None
    options: tuple[str, ...] = ()
    activation: str = "stored_only"
    allow_empty: bool = False

    @property
    def restart_required(self) -> bool:
        return self.activation == "next_launch"


def _num(
    label: str,
    description: str,
    unit: str = "",
    minimum: int | float | None = None,
    maximum: int | float | None = None,
    *,
    whole: bool = False,
    allow_empty: bool = False,
) -> SettingSpec:
    return SettingSpec(
        label, description, "int" if whole else "float", unit, minimum, maximum, allow_empty=allow_empty,
    )


def _bool(label: str, description: str) -> SettingSpec:
    return SettingSpec(label, description, "bool")


def _pick(label: str, description: str, *options: str) -> SettingSpec:
    return SettingSpec(label, description, "enum", options=options)


def _seconds(label: str, description: str) -> SettingSpec:
    return _num(label, description, "s", 0)


def _port(label: str, description: str, minimum: int = 1) -> SettingSpec:
    return _num(label, description, minimum=minimum, maximum=65535, whole=True)


def _serial_port() -> SettingSpec:
    return SettingSpec("Serial port", "Operating system name of the serial port, such as COM3.")


def _baudrate() -> SettingSpec:
    return _num("Baud rate", "Serial link speed. Match the setting on the device.", "baud", 1, whole=True)


_STATUS_MODES = ("block", "single_register", "minimal_single_register", "block_101_107")
_POLLING_FIELDS = {
    "COMMAND_TIMEOUT_S": _seconds("Command timeout", "Time allowed for a command response."),
    "POSITION_INTERVAL_S": _seconds("Position polling interval", "Time between position reads."),
    "STATUS_INTERVAL_S": _seconds("Status polling interval", "Time between status reads."),
}
_CONNECTION_FIELDS = {
    "ANTENNA_CONNECTION": {
        "MODE": _pick("Connection mode", "Antenna controller to use when connecting.",
                      *(mode.value for mode in AntennaConnectionMode)),
    },
    "AXIS_SERVER": {
        "IP_ADDRESS": SettingSpec("Server address", "AxisServer host name or IP address."),
        "PORT": _port("Server port", "TCP port on the AxisServer host."),
        "CONNECT_TIMEOUT_S": _seconds("Connect timeout", "Time allowed to open the TCP connection."),
        "KEEPALIVE_INTERVAL_S": _seconds("Keepalive interval", "Time between keepalive requests."),
        **_POLLING_FIELDS,
    },
    "AXIS_DRIVER": {
        "COMPORT": _serial_port(),
        "BAUDRATE": _baudrate(),
        **{
            f"{axis}_SLAVE_ADDRESS": _num(f"{label} slave address", f"Modbus address of the {label.lower()} drive.",
                                         minimum=1, maximum=247, whole=True)
            for axis, label in (("AZ", "Azimuth"), ("EL", "Elevation"))
        },
        "SERIAL_TIMEOUT_S": _seconds("Serial read timeout", "Time allowed for a serial read."),
        "HEALTH_INTERVAL_S": _seconds("Health polling interval", "Time between drive health checks."),
        "INTER_REQUEST_GAP_S": _seconds("Request gap", "Minimum pause between Modbus requests."),
        "BACKGROUND_POSITION_DEFER_COMMANDS": _bool("Defer commands during position reads",
                                                    "Let background position reads complete before queued commands."),
        "STATUS_READ_MODE": _pick("Status read mode", "Modbus reads used to sample drive status.", *_STATUS_MODES),
        "STATUS_INCLUDE_POSITION": _bool("Include position in status", "Include position in applicable status reads."),
        "MOVE_REFRESH_MODE": _pick("Motion refresh mode", "Send moves on change or repeat them at an interval.",
                                   "edge_only", "interval"),
        "MOVE_REFRESH_INTERVAL_S": _seconds("Motion refresh interval", "Time between repeated moves in interval mode."),
        "STOP_REINFORCE_ENABLED": _bool("Repeat Stop", "Send follow-up Stop commands."),
        "STOP_REINFORCE_DELAY_S": _seconds("Stop repeat delay", "Delay before a follow-up Stop command."),
        "STOP_REINFORCE_COUNT": _num("Stop repeat count", "Number of follow-up Stop commands.", minimum=0, whole=True),
        "LEGACY_ACCEPT_SHORT_FC6_RESPONSE": _bool("Accept short FC6 responses",
                                                 "Allow the abbreviated register-write reply from legacy drives."),
        "SPEED_READBACK_ENABLED": _bool("Read back speed", "Read the speed register after writing it."),
        "COMMAND_APPLY_CONFIRMATION_ENABLED": _bool("Confirm applied commands",
                                                     "Read the drive status to confirm that a command took effect."),
        "COMMAND_MAX_TRANSMISSIONS": _num("Maximum command transmissions", "Attempts allowed for one command.",
                                          minimum=1, whole=True),
        "COMMAND_APPLY_CONFIRMATION_DELAY_S": _seconds("Confirmation delay",
                                                        "Wait after a command before confirming its effect."),
        "COMMAND_APPLY_CONFIRMATION_TIMEOUT_S": _seconds("Confirmation timeout",
                                                          "Time allowed to confirm that the command took effect."),
        "CONFIRM_UPDATE1_RESET": _bool("Confirm update flag reset", "Check that the drive resets its update flag."),
        "CONFIRM_MOVE_BY_MOTION_STATE": _bool("Confirm Move from motion state",
                                             "Use the reported motion state to confirm movement."),
        "CONFIRM_STOP_BY_MOTION_STATE": _bool("Confirm Stop from motion state",
                                             "Use the reported motion state to confirm stopping."),
        "USE_FC16_FOR_MOTION_SPEED": _bool("Write speed using FC16", "Use the Modbus multiple-register write command."),
        "COMMAND_CONFIRM_STATUS_READ_MODE": _pick("Confirmation read mode",
                                                   "Modbus reads used to confirm commands.", *_STATUS_MODES),
        "COMMAND_CONFIRM_STATUS_BLOCK_START": _num("Confirmation first register",
                                                   "First register read in block confirmation mode.",
                                                   minimum=0, maximum=65535, whole=True),
        "COMMAND_CONFIRM_STATUS_BLOCK_LENGTH": _num("Confirmation register count",
                                                    "Consecutive registers read in block confirmation mode.",
                                                    minimum=2, maximum=125, whole=True),
        **_POLLING_FIELDS,
    },
    "PST_ROTATOR": {
        "HOST": SettingSpec("PstRotator host", "PstRotator host name or IP address."),
        "UDP_PORT": _port("Command port", "UDP port used to send commands to PstRotator."),
        "RESPONSE_PORT": _port("Response port", "Local UDP port used to receive PstRotator replies.", 0),
        **_POLLING_FIELDS,
    },
}

_REFERENCE_FIELDS = {
    f"REFERENCE_{slot}_{key}": spec
    for slot in range(1, 10)
    for key, spec in {
        "NAME": SettingSpec(f"Reference {slot} name", "Display name. Leave empty to disable this reference.",
                            allow_empty=True),
        "DESCRIPTION": SettingSpec(f"Reference {slot} description", "Optional notes for this reference.",
                                   allow_empty=True),
        "AZIMUTH": _num(f"Reference {slot} azimuth", "Fixed azimuth in corrected antenna coordinates.",
                        "°", allow_empty=True),
        "ELEVATION": _num(f"Reference {slot} elevation", "Fixed elevation in corrected antenna coordinates.",
                          "°", allow_empty=True),
    }.items()
}

_SPEED_FIELDS = {
    f"{axis}_SPEED_{phase}": _num(
        f"{axis} {label} speed", f"Controller speed for {axis} {label.lower()} movement.",
        "controller units", 0,
    )
    for axis in ("AZ", "EL")
    for phase, label in (
        ("MANUAL", "manual"),
        ("FAR_TRACKING", "far tracking"),
        ("APPROACH_TRACKING", "approach"),
        ("CLOSE_TRACKING", "close tracking"),
    )
}
_THRESHOLD_FIELDS = {
    key: _num(label, description, "°", 0)
    for axis in ("AZ", "EL")
    for key, label, description in (
        (f"{axis}_TRACKING_ERROR_THRESHOLD", f"{axis} tracking tolerance",
         "Pointing error allowed before a tracking correction."),
        (f"{axis}_APPROACH_ERROR_THRESHOLD", f"{axis} approach threshold",
         "Error below which tracking uses the approach speed."),
        (f"{axis}_CLOSE_ERROR_THRESHOLD", f"{axis} close threshold",
         "Error below which tracking uses the close speed."),
        (f"POSITIONING_{axis}_ERROR_THRESHOLD", f"{axis} positioning tolerance",
         "Pointing error allowed when deciding that a position was reached."),
        (f"{axis}_ERROR_THRESHOLD", f"{axis} fallback tolerance",
         "Pointing tolerance used when a specific tracking or positioning tolerance is absent."),
    )
}
_TLE_GROUP = SettingSpec("TLE group", "The setting name is the catalog group ID. Its value is optional.",
                         allow_empty=True)
_PLOT_REFRESH = SettingSpec("Plot refresh rate", "Frame rate of at least 1 fps or auto for automatic refresh.",
                             unit="fps", allow_empty=True)

_DECLARED_SETTINGS: Mapping[str, Mapping[str, SettingSpec]] = {
    **{
        section: {key: replace(spec, activation="reconnect") for key, spec in fields.items()}
        for section, fields in _CONNECTION_FIELDS.items()
    },
    "OBSERVER": {
        "NAME": SettingSpec("Observer name", "Name of the observing station."),
        "LATITUDE": _num("Latitude", "Positive north and negative south.", "°", -90, 90),
        "LONGITUDE": _num("Longitude", "Positive east and negative west.", "°", -180, 180),
        "ALTITUDE": _num("Altitude", "Height of the observing station above sea level.", "m"),
    },
    HORIZON_SECTION: {
        "ENABLED": _bool("Enable artificial horizon", "Use this site profile once motion and scanning are idle."),
        "POINTS": SettingSpec("Horizon points", "Azimuth and elevation pairs, one per line.", unit="°", allow_empty=True),
        "SOURCE": _pick("Horizon data source", "Explicit profile or estimate from Lady Heather observations.",
                        "profile", "lady_heather"),
    },
    REPOSITIONING_SECTION: {
        "LIMITS_SOURCE": _pick("Travel limit source", "Auto prefers verified Axis limits and falls back to the configuration file. Local always uses the configuration file.",
                               "auto", "local", "axis"),
        "AZ_TRAVEL_MIN_DEG": _num("Minimum mechanical AZ", "Measured unwrapped lower travel bound before calibration offsets.", "°"),
        "AZ_TRAVEL_MAX_DEG": _num("Maximum mechanical AZ", "Measured unwrapped upper travel bound before calibration offsets.", "°"),
        "AZ_MIN_RATE_DEG_S": _num("Verified minimum AZ speed", "Conservative observed move speed for the preview timing estimate.", "°/s", 0),
        "EL_MIN_RATE_DEG_S": _num("Verified minimum EL speed", "Conservative observed move speed for the preview timing estimate.", "°/s", 0),
        "SETTLE_S": _seconds("Settling allowance", "Measured allowance for each move to settle before proceeding."),
    },
    "ANTENNA": {
        "PARK_AZ": _num("Park azimuth", "Azimuth to use when parking the antenna.", "°"),
        "PARK_EL": _num("Park elevation", "Elevation to use when parking the antenna.", "°"),
        "AZ_POSITION_OFFSET": _num("AZ position offset", "Calibration offset for raw azimuth readings.", "°"),
        "EL_POSITION_OFFSET": _num("EL position offset", "Calibration offset for raw elevation readings.", "°"),
        "AZ_FORBIDDEN_RANGES": SettingSpec(
            "AZ forbidden ranges", "Comma-separated angle ranges such as 325-352, 355-10. Empty uses the built-in range.",
            "ranges", "°", allow_empty=True,
        ),
        "EL_FORBIDDEN_RANGES": SettingSpec(
            "EL forbidden ranges", "Comma-separated angle ranges such as -10-0, 85-100. Empty uses the built-in range.",
            "ranges", "°", allow_empty=True,
        ),
        **_SPEED_FIELDS,
        **_THRESHOLD_FIELDS,
        "APPROACH_TRACKING_DEGREES": _num("Fallback approach threshold",
                                         "Used when an axis has no specific approach threshold.", "°", 0),
        "CLOSE_TRACKING_DEGREES": _num("Fallback close threshold",
                                      "Used when an axis has no specific close threshold.", "°", 0),
        "POSITIONING_STABLE_CYCLES": _num("Positioning stable cycles",
                                         "Consecutive in-tolerance readings used to finish positioning.",
                                         minimum=2, whole=True),
        "RATE_ESTIMATION_WINDOW_S": _seconds("Rate estimation window", "Position history used to estimate angular rate."),
        "RATE_ESTIMATION_SMOOTHING_ALPHA": _num("Rate smoothing factor", "Weight of the most recent estimate.", "", 0, 1),
        "RATE_DISPLAY_DECIMALS": _num("Rate display decimals", "Decimal places used to display measured angular rate.",
                                      minimum=0, maximum=5, whole=True),
        "MIN_MOVE_DURATION": _seconds("Minimum move duration", "Minimum duration of a positioning movement."),
    },
    SCAN_SECTION: {
        "SETTLE_TIMEOUT_MARGIN_S": replace(_seconds(
            "Settle timeout margin",
            "Extra time per point to reach the scan position. The scan adds Settle (s). Default is 20 seconds.",
        ), activation="immediate"),
    },
    "TLE": {
        "REFRESH_HOURS": _num("Catalog refresh interval", "Age after which cached orbital elements are refreshed.", "h", 0),
        "DOWNLOAD_TIMEOUT_S": _seconds("Download timeout", "Time allowed to download an orbital element catalog."),
    },
    "TLE_GROUPS": {key: replace(_TLE_GROUP, label=key.title()) for key in ("STATIONS", "ACTIVE", "AMATEUR", "WEATHER")},
    "EPHEMERIS_DATA": {
        "ATNF_REFRESH_DAYS": _num("Pulsar catalog refresh interval", "Age after which the ATNF catalog is refreshed.",
                                  "days", 0),
        "CATALOG_DOWNLOAD_TIMEOUT_S": _seconds("Catalog download timeout", "Time allowed to retrieve catalog data."),
        "HORIZONS_CATALOG_REFRESH_HOURS": _num("Horizons catalog refresh interval",
                                               "Age after which the spacecraft list is refreshed.", "h", 0),
        "HORIZONS_TRACK_REFRESH_HOURS": _num("Horizons track refresh interval",
                                             "Age after which a cached spacecraft track is refreshed.", "h", 0),
        "HORIZONS_DOWNLOAD_TIMEOUT_S": _seconds("Horizons download timeout", "Time allowed for a Horizons request."),
    },
    PRECISION_SECTION: {
        "ENABLED": _bool("Flyby precision", "Use a precomputed topocentric Horizons window with 10-second samples."),
        "TARGET": SettingSpec("Spacecraft target", "Horizons catalog name or numeric target ID."),
        "START_UTC": SettingSpec("Start UTC", "ISO 8601 UTC time such as 2030-01-01T12:00:00Z."),
        "END_UTC": SettingSpec("End UTC", "ISO 8601 UTC time up to 24 hours after the start."),
    },
    "REFERENCES": _REFERENCE_FIELDS,
    "SDR": {
        "SOURCE_MODE": replace(_pick("SDR input", "Choose the IQ acquisition source.", "soapy", "sdrbridge_udp", "simulation"),
                               activation="immediate"),
        "UDP_BIND_HOST": SettingSpec("UDP bind address", "Numeric local IPv4 or IPv6 address. Default: 127.0.0.1.",
                                     activation="immediate"),
        "UDP_BIND_PORT": replace(_port("UDP bind port", "SDBU v2 input port. Default: 7355."), activation="immediate"),
        "UDP_PEER_HOST": SettingSpec("UDP sender address", "Accept packets only from this numerical address when set.",
                                     activation="immediate", allow_empty=True),
        "CENTER_FREQ_HZ": _num("Center frequency", "Center frequency for SDR tuning.", "Hz", 1),
        "RECEIVER_FREQ_HZ": _num("Receiver frequency", "Initial frequency selected in the receiver band.", "Hz", 1),
        "SAMPLE_RATE_HZ": _num("Sample rate", "Requested SDR sampling rate.", "samples/s", 1),
        "BANDWIDTH_HZ": _num("Bandwidth", "Receiver measurement bandwidth.", "Hz", 0),
        "DISPLAY_OFFSET_HZ": _num("Display frequency offset", "Offset applied to the displayed frequency scale.", "Hz"),
        "ANTENNA": SettingSpec("Antenna input", "Input name reported by the SDR driver."),
        "SOURCE_INDEX": _num("Device index", "Zero-based index used to select an SDR when no matching key is found.",
                             minimum=0, whole=True),
        "SOURCE_KEY": SettingSpec("Device key", "Stable SDR device identifier. Empty uses the device index.",
                                  allow_empty=True),
        "PPM": _num("Frequency correction", "SDR oscillator correction.", "ppm"),
        "IF_GAIN": _num("IF gain", "Manual intermediate-frequency gain setting.", "dB", whole=True),
        "RF_GAIN": _num("RF gain", "Manual radio-frequency gain setting.", "dB", whole=True),
        "AUTO_TABLE": _bool("Automatic gain table", "Choose gain settings from the SDR gain table."),
        "AGC": _bool("Automatic gain control", "Enable automatic gain control on the SDR."),
        "FM_NOTCH": _bool("FM notch filter", "Enable the SDR FM broadcast rejection filter."),
        "DAB_NOTCH": _bool("DAB notch filter", "Enable the SDR DAB broadcast rejection filter."),
        "BIAS_TEE": _bool("Bias tee", "Enable DC power on the SDR antenna input."),
        "IF_MODE": _pick("IF mode", "Intermediate-frequency mode requested from the SDR.", "auto", "2048", "450", "zero_if"),
        "SNR_MODE": _pick("SNR mode", "SNR mode saved by the receiver. The main SDR view starts in Absolute mode.",
                          "absolute", "relative"),
        "SNR_INTEGRATION_S": _num(
            "Noise averaging", "Noise display averaging and scan measurement time per point. "
            "Use 0 for the latest display FFT and the minimum scan measurement.", "s", 0.0, 30.0,
        ),
        "NOISE_FLOOR_REF_DB": _num("Noise floor reference", "Default reference for relative measurements.", "dB"),
        "RELATIVE_SCALE_MODE": _pick("Relative display scale", "Vertical scale for relative measurements.",
                                     "full", "5db", "1db"),
        "SMOOTHING": _pick("Spectrum smoothing", "Amount of smoothing applied to spectrum data.",
                           "off", "light", "medium", "strong"),
        "SPECTRUM_Y_RANGE_DB": _num("Spectrum vertical range", "Span of the spectrum vertical axis.", "dB", 10),
        "SPECTRUM_Y_MIN_DB": _num("Spectrum minimum", "Lower bound of the spectrum vertical axis.", "dB"),
        "WATERFALL_BASELINE_DB": _num("Waterfall baseline", "Lower level used for waterfall colors.", "dB"),
        "WATERFALL_TIME_STRIDE": _num("Waterfall time stride", "Spectrum frames combined for each waterfall row.",
                                     "frames", 1, 20, whole=True),
        "FFT_WINDOW": _pick("FFT window", "Window function used to calculate the frequency spectrum.",
                            "rectangular", "hann", "blackman"),
        "FFT_SIZE_MODE": _pick("FFT sizing", "Choose an automatic or fixed transform size.", "auto", "manual"),
        "FFT_SIZE": _num("FFT size", "Number of samples in a manual transform.", "samples", 1, whole=True),
        "FFT_FPS": _num("FFT rate", "Requested spectrum calculation rate.", "fps", 1),
        "BUFFER_SIZE": _num("Sample buffer size", "Number of samples requested per acquisition block.",
                             "samples", 1, whole=True),
        "HISTORY_SIZE": _num("Waterfall history", "Maximum stored spectrum history.", "frames", 1, whole=True),
        "PLOT_REFRESH_FPS": _PLOT_REFRESH,
        "VIEW_MODE": _pick("Frequency view", "Keep the receiver centered or use a fixed spectrum center.",
                           "center", "fix"),
        "POWER_UNIT": _pick("Spectrum power unit", "Power normalization for the spectrum.", "db_per_bin", "db_per_hz"),
        "LEVEL_UNIT": _pick("Signal level unit", "Unit used to show the received level.", "dbm", "db_per_hz", "s_meter"),
        "DISPLAY_DECIMATION": SettingSpec("Display decimation (legacy)", "Stored for compatibility with older versions.",
                                           allow_empty=True),
    },
    "PERFORMANCE": {
        "CPU_OPTIMIZED": _bool("Reduce CPU load", "Use lower-cost performance defaults."),
        "MIN_MOVE_DURATION": _seconds("Default minimum move duration", "Default duration used for positioning movements."),
        "MOVE_REFRESH_INTERVAL": _seconds("Motion refresh interval", "Default interval for repeated tracking commands."),
        "FFT_FPS": _num("FFT rate", "Spectrum calculation rate used by the performance profile.", "fps", 1),
        "PLOT_REFRESH_FPS": replace(_PLOT_REFRESH, description="Display rate cap for reduced CPU load, or auto."),
        "MAX_FFT_SIZE": _num("Maximum FFT size", "Limit on transform length.", "samples", 1, whole=True),
        "MAX_WORKERS": _num("Maximum workers", "Maximum size of the shared worker pool.", minimum=1, whole=True),
    },
    "TRACKING_DIAGNOSTICS": {
        "ENABLED": _bool("Enable diagnostics", "Collect additional tracking and command diagnostics."),
        "LOG_TO_CSV": _bool("Write diagnostic CSV", "Write diagnostic records to a CSV file."),
        "LOG_TO_CONSOLE": _bool("Log to console", "Include diagnostic records in application logging."),
        "CSV_FLUSH_EVERY_ROWS": _num("CSV flush row count", "Rows buffered between flushes.", "rows", 1, whole=True),
        "CSV_FLUSH_INTERVAL_S": _seconds("CSV flush interval", "Maximum time between periodic CSV flushes."),
        "CSV_PREFIX": SettingSpec("CSV filename prefix", "Prefix for diagnostic CSV filenames.", allow_empty=True),
        "INCLUDE_BACKEND_TRANSACTIONS": _bool("Include backend transactions", "Collect details of hardware requests."),
        "RATE_LIMIT_WARNINGS_S": _seconds("Warning interval", "Minimum interval between repeated diagnostic warnings."),
    },
    POINTING_SERVER_SECTION: {
        "ENABLED": _bool("Enable pointing server", "Publish live pointing in read-only TCP JSON Lines. Default: off."),
        "HOST": SettingSpec(
            "Bind address",
            f"Numeric IPv4 or IPv6 address. Default: {_POINTING_DEFAULTS.host} (this computer only). "
            "A network address exposes the feed to clients that can reach this port.",
        ),
        "PORT": _port("TCP port", f"Port for pointing clients. Default: {_POINTING_DEFAULTS.port}."),
        "INTERVAL_S": _num(
            "Publish interval", f"Time between snapshots. Default: {_POINTING_DEFAULTS.interval_s} s.",
            "s", 0.1, 10,
        ),
    },
    APPLICATION_SECTION: {
        key: replace(spec, activation="restart" if key == "START_MINIMIZED" else "immediate")
        for key, spec in {
            "START_WITH_WINDOWS": _bool("Start Antrack when I sign in to Windows", "Register Antrack for the current Windows user."),
            "START_MINIMIZED": _bool("Start Antrack minimized", "Minimize the window at the next launch."),
            "TRAY_ICON": _bool("Show the Antrack notification-area icon", "Provide quick access to Antrack from the Windows notification area."),
            "MINIMIZE_TO_TRAY": _bool("Hide the window when minimized", "Use the notification-area icon to restore the window."),
        }.items()
    },
    TIME_SYNC_SECTION: {
        key: replace(spec, activation="immediate")
        for key, spec in {
            "ENABLED": _bool("Enable time synchronization", "Allow measurements and the configured correction policy."),
            "SERVERS": SettingSpec("Time servers", "Use the Time Sync tab to edit server addresses and protocols."),
            "FIXED_SERVER": SettingSpec("Fixed server", "Enter auto or the one-based index of an enabled server."),
            "MODE": _pick("Time sync mode", "Select how the application may correct the PC clock.", "measure", "manual", "automatic"),
            "SCHEDULE": _pick("Time sync schedule", "Select recurring or on-demand measurements.", "manual", "once", "periodic"),
            "INTERVAL_S": _num("Measurement interval", "Period between scheduled measurements.", "s", 10, 604800),
            "RETRY_S": _num("Retry interval", "Delay before retrying a temporary failure.", "s", 5, 86400),
            "NETWORK_CHECK_S": _num("Network check interval", "Retry delay during a network outage.", "s", 1, 3600),
            "TIMEOUT_S": _num("Response timeout", "Maximum wait for a time server.", "s", 0.1, 30),
            "MAXIMUM_CORRECTION_S": _num("Maximum correction", "Reject corrections beyond this absolute offset.", "s", 0.001, 86400),
            "WAIT_FOR_NETWORK": _bool("Wait for the network", "Continue retrying when network access is unavailable."),
            "NOTIFY": _bool("Time sync notifications", "Show the latest result in the application."),
            "LAN_ENABLED": _bool("Enable LAN time listener", "Allow other devices on the private network to query time."),
            "LAN_ADDRESS": SettingSpec("LAN bind address", "Choose a numeric loopback or private network address."),
            "LAN_PORT": _port("LAN UDP port", "Standard NTP port is 123."),
        }.items()
    },
}

SETTINGS_SCHEMA: Mapping[str, Mapping[str, SettingSpec]] = {
    section: {key: replace(spec, activation=activation_policy(section, key)) for key, spec in options.items()}
    for section, options in _DECLARED_SETTINGS.items()
}


def get_setting_spec(section: str, key: str) -> SettingSpec | None:
    """Return metadata for a recognized key in the current profile or a legacy file."""
    section, key = section.upper(), key.upper()
    if section == "TLE_GROUPS":
        return SETTINGS_SCHEMA[section].get(key, replace(_TLE_GROUP, label=key.lower(), activation="next_refresh"))
    return SETTINGS_SCHEMA.get(section, {}).get(key)


_BOOL_TOKENS = frozenset({"0", "1", "false", "true", "no", "yes", "off", "on"})
_TRUE_TOKENS = frozenset({"1", "true", "yes", "on"})
_CONNECTION_ENDPOINTS = {
    "axis_server": ("AXIS_SERVER", "IP_ADDRESS", "PORT"),
    "axis_driver": ("AXIS_DRIVER", "COMPORT", "BAUDRATE", "AZ_SLAVE_ADDRESS", "EL_SLAVE_ADDRESS"),
    "pst_rotator": ("PST_ROTATOR", "HOST", "UDP_PORT", "RESPONSE_PORT"),
}


def _as_text(value: object) -> str:
    return "" if value is None else str(value).strip()


def _numeric_error(text: str, spec: SettingSpec) -> str | None:
    try:
        number = Decimal(text)
    except InvalidOperation:
        number = Decimal("NaN")
    if not number.is_finite() or not math.isfinite(number):
        return "Enter a finite number."
    if spec.kind == "int" and number != number.to_integral_value():
        return "Enter a whole number."
    if spec.minimum is not None and number < Decimal(str(spec.minimum)):
        return f"Enter a value of at least {spec.minimum}."
    if spec.maximum is not None and number > Decimal(str(spec.maximum)):
        return f"Enter a value of at most {spec.maximum}."
    return None


def _field_error(section: str, key: str, value: object, spec: SettingSpec) -> str | None:
    text = _as_text(value)
    token = text.casefold()
    if not text:
        return None if spec.allow_empty else "Enter a value."
    if spec.kind in {"int", "float"}:
        return _numeric_error(text, spec)
    if spec.kind == "enum" and token not in {option.casefold() for option in spec.options}:
        return "Choose a supported value."
    if spec.kind == "bool" and token not in _BOOL_TOKENS:
        return "Choose true or false."
    if spec.kind == "ranges":
        raw = value if isinstance(value, (list, tuple)) else text
        ranges = parse_forbidden_ranges(raw)
        expected = len(raw) if isinstance(raw, (list, tuple)) else len(text.split(","))
        if len(ranges) != expected or any(not math.isfinite(bound) for bounds in ranges for bound in bounds):
            return "Enter comma-separated ranges such as -10-0, 85-100."
    if section in {"SDR", "PERFORMANCE"} and key == "PLOT_REFRESH_FPS" and token not in {"auto", "none"}:
        return _numeric_error(text, _num("", "", minimum=1))
    if (section, key) in {("AXIS_SERVER", "IP_ADDRESS"), ("PST_ROTATOR", "HOST")} and any(
        char.isspace() for char in text
    ):
        return "Enter a host name or IP address without spaces."
    if (section, key) == (POINTING_SERVER_SECTION, "HOST"):
        try:
            ip_address(text)
        except ValueError:
            return "Enter a numeric IPv4 or IPv6 address."
    if section == "SDR" and key in {"UDP_BIND_HOST", "UDP_PEER_HOST"}:
        try:
            ip_address(text)
        except ValueError:
            return "Enter a numeric IPv4 or IPv6 address."
    return None


def observer_site_config(settings: Mapping[str, Mapping[str, object]], *, required: bool = False) -> tuple[float, float, float] | None:
    """Read the effective latitude, longitude and altitude, or an unconfigured site."""
    options = {key.upper(): value for section, values in settings.items() if section.upper() == "OBSERVER"
               for key, value in values.items()}
    coordinates = []
    for key in _OBSERVER_COORDINATES:
        if key not in options and not required:
            continue
        text = _as_text(options.get(key))
        if not text:
            raise ObserverSettingsError(key, "Enter latitude, longitude and altitude for the observing site.")
        error = _numeric_error(text, SETTINGS_SCHEMA["OBSERVER"][key])
        if error:
            raise ObserverSettingsError(key, error)
        coordinates.append(float(text))
    if len(coordinates) != len(_OBSERVER_COORDINATES):
        return None
    latitude, longitude, altitude = coordinates
    return latitude, longitude, altitude


def scan_settle_timeout_margin_s(settings: Mapping[str, Mapping[str, object]]) -> float:
    options = settings.get(SCAN_SECTION)
    if options is None:
        options = next((values for section, values in settings.items() if section.upper() == SCAN_SECTION), {})
    values = {key.upper(): value for key, value in options.items()}
    default = DEFAULT_SCAN_SETTLE_TIMEOUT_MARGIN_S
    try:
        margin = float(_as_text(values.get("SETTLE_TIMEOUT_MARGIN_S", default)))
    except ValueError:
        return default
    return margin if math.isfinite(margin) and margin >= 0 else default


def pointing_server_settings(settings: Mapping[str, Mapping[str, object]]) -> PointingServerSettings:
    """Load optional pointing settings, keeping the listener disabled on invalid input."""
    defaults = _POINTING_DEFAULTS
    values = {
        key.upper(): value
        for section, options in settings.items() if section.upper() == POINTING_SERVER_SECTION
        for key, value in options.items()
    }
    for key, spec in SETTINGS_SCHEMA[POINTING_SERVER_SECTION].items():
        if key in values and (error := _field_error(POINTING_SERVER_SECTION, key, values[key], spec)):
            return replace(defaults, error=f"{POINTING_SERVER_SECTION}/{key}. {error}")

    return PointingServerSettings(
        enabled=_as_text(values.get("ENABLED", defaults.enabled)).casefold() in _TRUE_TOKENS,
        host=str(ip_address(_as_text(values.get("HOST", defaults.host)))),
        port=int(Decimal(_as_text(values.get("PORT", defaults.port)))),
        interval_s=float(_as_text(values.get("INTERVAL_S", defaults.interval_s))),
    )


def _extend_coupled_fields(settings: dict[str, dict[str, object]], fields: set[FieldKey]) -> None:
    if ("ANTENNA_CONNECTION", "MODE") in fields:
        mode = _as_text(settings.get("ANTENNA_CONNECTION", {}).get("MODE")).casefold()
        endpoint = _CONNECTION_ENDPOINTS.get(mode)
        if endpoint is not None:
            section, *keys = endpoint
            fields.update((section, key) for key in keys)
    if (POINTING_SERVER_SECTION, "ENABLED") in fields:
        options = settings.get(POINTING_SERVER_SECTION, {})
        if _as_text(options.get("ENABLED")).casefold() in _TRUE_TOKENS:
            fields.update((POINTING_SERVER_SECTION, key) for key in SETTINGS_SCHEMA[POINTING_SERVER_SECTION])


def _axis_integer(settings: dict[str, object], key: str, default: int) -> int | None:
    text = _as_text(settings.get(key, default))
    if _numeric_error(text, SETTINGS_SCHEMA["AXIS_DRIVER"][key]):
        return None
    return int(Decimal(text))


def _validate_axis_pairs(
    settings: dict[str, object], fields: set[FieldKey], errors: dict[FieldKey, str],
) -> None:
    defaults = AxisDriverConnectionConfig()
    az_key, el_key = "AZ_SLAVE_ADDRESS", "EL_SLAVE_ADDRESS"
    start_key, length_key = "COMMAND_CONFIRM_STATUS_BLOCK_START", "COMMAND_CONFIRM_STATUS_BLOCK_LENGTH"
    pairs = (
        (az_key, defaults.az_slave_address, el_key, defaults.el_slave_address),
        (start_key, defaults.command_confirm_status_block_start, length_key, defaults.command_confirm_status_block_length),
    )
    for first_key, first_default, second_key, second_default in pairs:
        affected = {("AXIS_DRIVER", first_key), ("AXIS_DRIVER", second_key)} & fields
        if not affected:
            continue
        first = _axis_integer(settings, first_key, first_default)
        second = _axis_integer(settings, second_key, second_default)
        if first is None or second is None:
            continue
        message = None
        if first_key == az_key and first == second:
            message = "Azimuth and elevation must use different slave addresses."
        if first_key == start_key and first + second > 65536:
            message = "The block extends past Modbus register 65535."
        if message is not None:
            for field_key in affected:
                errors.setdefault(field_key, message)


def _validate_references(
    settings: dict[str, object], fields: set[FieldKey], errors: dict[FieldKey, str],
) -> None:
    for slot in range(1, 10):
        prefix = f"REFERENCE_{slot}"
        name_key, az_key, el_key = f"{prefix}_NAME", f"{prefix}_AZIMUTH", f"{prefix}_ELEVATION"
        coordinates = (az_key, el_key)
        if not any(("REFERENCES", key) in fields for key in (name_key, *coordinates)):
            continue
        if not _as_text(settings.get(name_key)):
            continue
        for key in coordinates:
            text = _as_text(settings.get(key))
            message = (
                _numeric_error(text, _REFERENCE_FIELDS[key]) if text
                else "Enter an angle for this named reference."
            )
            if message is not None:
                errors.setdefault(("REFERENCES", key), message)


def _validate_artificial_horizon(
    settings: dict[str, object], fields: set[FieldKey], errors: dict[FieldKey, str],
) -> None:
    enabled_key = (HORIZON_SECTION, "ENABLED")
    points_key = (HORIZON_SECTION, "POINTS")
    if not fields.intersection((enabled_key, points_key)):
        return

    try:
        enabled = horizon_enabled(settings.get("ENABLED"))
    except HorizonFormatError as exc:
        errors[enabled_key] = str(exc)
        return
    points = _as_text(settings.get("POINTS"))
    if enabled or (points and points_key in fields):
        try:
            parse_horizon_points(points)
        except HorizonFormatError as exc:
            errors[points_key] = str(exc)


def validate_settings(
    settings: Mapping[str, Mapping[str, object]],
    changed: Iterable[FieldKey],
) -> dict[FieldKey, str]:
    """Validate changed fields and coupled settings; return errors by upper-case key."""
    normalized = {
        section.upper(): {key.upper(): value for key, value in values.items()}
        for section, values in settings.items()
    }
    fields = {(section.upper(), key.upper()) for section, key in changed}
    _extend_coupled_fields(normalized, fields)
    errors = {}
    for section, key in sorted(fields):
        values = normalized.get(section, {})
        spec = get_setting_spec(section, key)
        if spec is not None and key in values:
            message = _field_error(section, key, values[key], spec)
            if message is not None:
                errors[(section, key)] = message
    _validate_axis_pairs(normalized.get("AXIS_DRIVER", {}), fields, errors)
    _validate_references(normalized.get("REFERENCES", {}), fields, errors)
    _validate_artificial_horizon(normalized.get(HORIZON_SECTION, {}), fields, errors)
    if any(("OBSERVER", key) in fields for key in _OBSERVER_COORDINATES):
        try:
            observer_site_config(normalized, required=True)
        except ObserverSettingsError as exc:
            errors.setdefault(("OBSERVER", exc.field), str(exc))
    precision_fields = sorted(field for field in fields if field[0] == PRECISION_SECTION)
    if precision_fields:
        try:
            load_precision_window(normalized)
        except ValueError as exc:
            errors.setdefault(precision_fields[0], str(exc))
    if any(section == TIME_SYNC_SECTION for section, _ in fields):
        try:
            load_time_settings(normalized)
        except TimeSettingsError as exc:
            errors.setdefault((TIME_SYNC_SECTION, exc.field), str(exc))
    if any(section == APPLICATION_SECTION for section, _ in fields):
        try:
            load_application_settings(normalized)
        except ApplicationSettingsError as exc:
            errors.setdefault((APPLICATION_SECTION, exc.field), str(exc))
    if any(section == REPOSITIONING_SECTION for section, _key in fields):
        options = repositioning_options(normalized)
        lower = options.get("az_travel_min_deg")
        upper = options.get("az_travel_max_deg")
        bound = (REPOSITIONING_SECTION, "AZ_TRAVEL_MAX_DEG")
        if lower is not None and upper is not None and not errors.keys() & {
            (REPOSITIONING_SECTION, "AZ_TRAVEL_MIN_DEG"), bound,
        }:
            try:
                span = float(upper) - float(lower)
            except (TypeError, ValueError):
                span = math.nan
            if not 0.0 < span <= 360.0:
                errors[bound] = "The measured azimuth travel must be positive and at most 360°."
        for key in ("AZ_MIN_RATE_DEG_S", "EL_MIN_RATE_DEG_S"):
            field = (REPOSITIONING_SECTION, key)
            if field in fields and field not in errors and key.lower() in options and float(options[key.lower()]) == 0.0:
                errors[field] = "Enter a positive speed."
    return errors


def validate_settings_document(
    settings: Mapping[str, Mapping[str, object]],
    *,
    quarantined: Mapping[str, Mapping[str, str]] | None = None,
    require_site: bool = False,
) -> dict[FieldKey, str]:
    """Validate the effective JSON profile before it can become active or be saved."""
    fields = {(section.upper(), key.upper()) for section, options in settings.items() for key in options}
    errors = validate_settings(settings, fields - {("OBSERVER", key) for key in _OBSERVER_COORDINATES})
    try:
        observer_site_config(settings, required=require_site)
    except ObserverSettingsError as exc:
        errors.setdefault(("OBSERVER", exc.field), str(exc))

    # These services already fail safe on an isolated legacy field. Startup-critical
    # motion, SDR and site settings must pass regardless of their source.
    safe_legacy = {TIME_SYNC_SECTION, APPLICATION_SECTION, HORIZON_SECTION, POINTING_SERVER_SECTION}
    for section, values in (quarantined or {}).items():
        if section.upper() in safe_legacy:
            for key in values:
                errors.pop((section.upper(), key.upper()), None)

    for section, options in settings.items():
        for key, value in options.items():
            field = section.upper(), key.upper()
            spec = get_setting_spec(*field)
            if spec is not None and spec.kind == "text" and isinstance(value, (dict, list)):
                errors.setdefault(field, "Enter text.")
    favorites = settings.get("FAVORITES", {})
    if "targets" in favorites and not isinstance(favorites["targets"], Mapping):
        errors[("FAVORITES", "TARGETS")] = "Enter a JSON object containing favorite target groups."
    monitor = settings.get("NOISE_MONITOR", {})
    for key in ("audio_device_id", "audio_device_label"):
        if key in monitor and not isinstance(monitor[key], str):
            errors[("NOISE_MONITOR", key.upper())] = "Enter text."
    if "auto_scale_y" in monitor and not isinstance(monitor["auto_scale_y"], bool):
        errors[("NOISE_MONITOR", "AUTO_SCALE_Y")] = "Choose true or false."
    for key in ("y_min", "y_max"):
        if key in monitor and (error := _numeric_error(_as_text(monitor[key]), _num("", ""))):
            errors[("NOISE_MONITOR", key.upper())] = error
    if not any(field[0] == "NOISE_MONITOR" and field[1] in {"Y_MIN", "Y_MAX"} for field in errors):
        if float(monitor.get("y_min", -120.0)) >= float(monitor.get("y_max", -20.0)):
            errors[("NOISE_MONITOR", "Y_MAX")] = "Enter an upper limit greater than the lower limit."
    return errors
