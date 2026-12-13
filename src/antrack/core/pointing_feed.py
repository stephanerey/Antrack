"""Project the latest live journal events into a versioned pointing snapshot."""

from datetime import UTC, datetime
from itertools import count
from math import isfinite
from time import monotonic

from antrack.core.telemetry import TelemetryEvent, TelemetryJournal
from antrack.tracking.pass_events import parse_forecast_utc, select_next_event


POINTING_VERSION = 1
_EPHEMERIS_MAX_AGE_S = 3.0
_RUNNING_STATES = {"tracking", "suspended", "positioning", "waiting_target"}


def _number(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value):
        return float(value)
    return None


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _utc_text(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _payload(event: TelemetryEvent | None) -> dict:
    return event.payload if event is not None else {}


def _sample_info(event: TelemetryEvent | None, now: float) -> dict:
    if event is None:
        return dict(sequence=None, received_at=None, sample_at=None, age_s=None, source=None)
    stamp = event.measured_monotonic if event.measured_monotonic is not None else event.received_monotonic
    return dict(
        sequence=event.sequence,
        received_at=_utc_text(event.received_at),
        sample_at=_utc_text(event.measured_at),
        age_s=max(0.0, now - stamp),
        source=event.source,
    )


def _doppler(data: dict, reason: str | None) -> dict:
    values = data.get("doppler")
    if not isinstance(values, dict) or reason:
        values = {}

    def term(fields: object, fallback: str) -> dict:
        fields = fields if isinstance(fields, dict) else {}
        factor = _number(fields.get("factor"))
        radial = _number(fields.get("radial_velocity_km_s"))
        if factor is None or radial is None:
            return dict(factor=None, radial_velocity_km_s=None, reason=_text(fields.get("reason")) or fallback)
        valid = dict(factor=factor, radial_velocity_km_s=radial, reason=None)
        if term_source := _text(fields.get("source")):
            valid["source"] = term_source
        return valid

    total = term(values, reason or "range_rate_unavailable")
    planet = values.get("planet")
    planet_term = term(planet, reason or "decomposition_unavailable")
    planet_term["body"] = _text(planet.get("body")) if isinstance(planet, dict) else None
    return {
        **total,
        "source": _text(values.get("source")),
        "sample_utc": _utc_text(parse_forecast_utc(values.get("sample_utc"))),
        "quality": _text(values.get("quality")) or "unavailable",
        "planet": planet_term,
        "spacecraft": term(values.get("spacecraft"), reason or "decomposition_unavailable"),
    }


def _target(event: TelemetryEvent | None, now: datetime, tick: float) -> dict:
    info = _sample_info(event, tick)
    data = _payload(event)
    static = event is not None and event.source in {"reference", "fixed_position"}
    reason = None
    if event is None:
        reason = "no_target"
    elif not event.valid or _number(data.get("az")) is None or _number(data.get("el")) is None:
        reason = _text(data.get("data_error")) or "target_position_unavailable"
    elif not static and info["age_s"] > _EPHEMERIS_MAX_AGE_S:
        reason = "stale_target"

    current = data if reason is None else {}
    distance = _number(current.get("dist_km"))
    above = current.get("visible_now")
    above = above if isinstance(above, bool) else None
    spacecraft = data.get("object_type") == "Spacecraft"
    occulted = _text(current.get("occultation_state")) if spacecraft else None
    visible, visibility_reason = None, reason or "horizon_unavailable"
    if above is False:
        visible, visibility_reason = False, "below_horizon"
    elif occulted == "occulted":
        visible, visibility_reason = False, "occulted"
    elif above is True:
        if not spacecraft or occulted == "clear":
            visible, visibility_reason = True, None
        else:
            visibility_reason = "occultation_indeterminate"

    kind, at = select_next_event(current, now)
    occultation_at = parse_forecast_utc(current.get("occultation_next_utc"))
    transition = None
    if occultation_at is not None and occultation_at > now:
        transition = {
            "kind": _text(current.get("occultation_next_kind")),
            "at": _utc_text(occultation_at),
            "earliest_at": _utc_text(parse_forecast_utc(current.get("occultation_next_start_utc"))),
            "latest_at": _utc_text(parse_forecast_utc(current.get("occultation_next_end_utc"))),
        }
    return {
        **info,
        "name": _text(data.get("name")),
        "object_type": _text(data.get("object_type")),
        "az_deg": _number(current.get("az")),
        "el_deg": _number(current.get("el")),
        "distance_km": distance,
        "distance_reference": _text(current.get("distance_reference")),
        "distance_reason": None if distance is not None else (reason or "distance_unavailable"),
        "ephemeris_source": _text(current.get("ephemeris_source")) or info["source"],
        "reason": reason,
        "above_horizon": above,
        "horizon_el_deg": _number(current.get("horizon_el_deg")),
        "visible": visible,
        "visibility_reason": visibility_reason,
        "next_event": {
            "kind": kind,
            "at": _utc_text(at),
            "reason": None if at else (reason or _text(current.get("pass_status")) or "next_event_unavailable"),
        },
        "occultation": {
            "state": occulted,
            "body": _text(current.get("occulting_body")),
            "source": _text(current.get("occultation_source")),
            "reason": _text(current.get("occultation_reason")) or (
                "not_applicable" if not spacecraft else (reason or ("occultation_unavailable" if occulted is None else None))
            ),
            "next_transition": transition,
        },
        "doppler": _doppler(current, reason or ("static_target" if static else None)),
    }


def _antenna(event: TelemetryEvent | None, connection: TelemetryEvent | None, tick: float) -> dict:
    info = _sample_info(event, tick)
    data = _payload(event)
    state = _text(_payload(connection).get("state"))
    reason = None
    if state != "CONNECTED":
        reason = "antenna_disconnected" if state is not None else "connection_unavailable"
    elif event is None or not event.valid or event.sequence < connection.sequence:
        reason = "antenna_position_unavailable"
    elif event.measured_monotonic is None:
        reason = "antenna_sample_time_unavailable"
    elif info["age_s"] > max(2.0, 3 * (_number(data.get("position_poll_interval_s")) or 0.0)):
        reason = "stale_antenna"
    elif _number(data.get("az")) is None or _number(data.get("el")) is None:
        reason = "antenna_position_unavailable"
    return {
        **info,
        "connection": state,
        "backend": connection.source if connection is not None else info["source"],
        "az_deg": _number(data.get("az")) if reason is None else None,
        "el_deg": _number(data.get("el")) if reason is None else None,
        "reason": reason,
    }


def _setpoint(event: TelemetryEvent | None, target: dict, tick: float) -> tuple[dict, str | None, str | None]:
    info = _sample_info(event, tick)
    data = _payload(event)
    state = _text(data.get("state"))
    target_sequence = data.get("target_sequence")
    stale = info["age_s"] is not None and info["age_s"] > _EPHEMERIS_MAX_AGE_S
    state_reason = None
    if state is None:
        state_reason = "tracking_state_unavailable"
    elif state in _RUNNING_STATES and stale:
        state, state_reason = None, "stale_tracking_state"

    reason = None
    if event is None or not event.valid:
        reason = "setpoint_unavailable"
    elif target_sequence != target["sequence"]:
        reason = "target_changed"
    elif target["reason"] not in {None, "no_target"}:
        reason = target["reason"]
    elif stale and not data.get("static_setpoint"):
        reason = "stale_setpoint"
    elif _number(data.get("az_set_deg")) is None or _number(data.get("el_set_deg")) is None:
        reason = "setpoint_unavailable"
    return {
        **info,
        "target_sequence": target_sequence,
        "az_deg": _number(data.get("az_set_deg")) if reason is None else None,
        "el_deg": _number(data.get("el_set_deg")) if reason is None else None,
        "reason": reason,
    }, state, state_reason


def _error(antenna: dict, setpoint: dict) -> dict:
    reason = antenna["reason"] or setpoint["reason"]
    return {
        "az_deg": (antenna["az_deg"] - setpoint["az_deg"] + 180) % 360 - 180 if reason is None else None,
        "el_deg": antenna["el_deg"] - setpoint["el_deg"] if reason is None else None,
        "antenna_sequence": antenna["sequence"],
        "setpoint_sequence": setpoint["sequence"],
        "reason": reason,
    }


class PointingFeed:
    """Use in-memory live events only, even if the UI displays a recorded session."""

    def __init__(self, journal: TelemetryJournal) -> None:
        self._journal = journal
        self._sequence = count(1)

    def snapshot(self, *, now: datetime | None = None, tick: float | None = None) -> dict:
        events = self._journal.latest_many("target", "antenna", "antenna_connection", "tracking", "session")
        now = datetime.now(UTC) if now is None else now.astimezone(UTC)
        tick = monotonic() if tick is None else tick
        target = _target(events.get("target"), now, tick)
        antenna = _antenna(events.get("antenna"), events.get("antenna_connection"), tick)
        setpoint, state, state_reason = _setpoint(events.get("tracking"), target, tick)
        simulated = any(
            event.payload.get("simulated") is True or event.source.casefold() in {"simulation", "simulated"}
            for event in events.values()
        )
        return {
            "version": POINTING_VERSION,
            "type": "pointing",
            "sequence": next(self._sequence),
            "session_id": self._journal.session_id,
            "stream": "simulation" if simulated else "live",
            "published_at": _utc_text(now),
            "target": target,
            "antenna": antenna,
            "setpoint": setpoint,
            "tracking_state": state,
            "tracking_state_reason": state_reason,
            "error": _error(antenna, setpoint),
        }
