"""Legacy AxisDriver Modbus constants."""

from __future__ import annotations

MOTION_STATE_REGISTER = 101
MOTION_DIRECTION_REGISTER = 102
RAW_POSITION_REGISTER = 103
ENDSTOP_REGISTER = 104
RELEASE_REGISTER = 105
INDEX_REGISTER = 106
MOTOR_ALARM_REGISTER = 107
CW_LIMIT_REGISTER = 108
CCW_LIMIT_REGISTER = 109

COMMAND_REGISTER = 201
SPEED_REGISTER = 202
ENDSTOP_ENABLE_REGISTER = 203
COMMAND_TRIGGER_REGISTER = 301
PARAMETER_TRIGGER_REGISTER = 302
OFFSET_REGISTER = 303

MOTION_STOP = 10
MOTION_CW = 100
MOTION_CCW = 101
STOPPED_MOTION_STATES = frozenset({0, 1, MOTION_STOP})

MODBUS_NOT_CONNECTED = 0
MODBUS_OK = 1
MODBUS_FAIL = 2


def decode_axis_limit_degrees(raw: int, *, signed: bool) -> float:
    """Decode a Modbus limit word expressed in hundredths of a degree."""
    if type(raw) is not int or not 0 <= raw <= 0xFFFF:
        raise ValueError("AxisDriver limit word is outside the 16-bit register range.")
    value = raw - 0x10000 if signed and raw >= 0x8000 else raw
    return value / 100.0


def decode_axis_azimuth_ccw_degrees(cw_raw: int, ccw_raw: int) -> float:
    """Unwrap a circular AZ lower limit when the signed range is impossible."""
    signed_lower = decode_axis_limit_degrees(ccw_raw, signed=True)
    if 0x8000 <= ccw_raw <= 36_000:
        signed_span = cw_raw - (ccw_raw - 0x10000)
        # Equal circular endpoints don't distinguish zero travel from a full turn.
        if signed_span > 36_000 and cw_raw < ccw_raw:
            return (ccw_raw - 36_000) / 100.0
    return signed_lower


def format_release(value: int | None) -> str | None:
    if value is None:
        return None
    return f"{float(value) / 100.0:.2f}"
