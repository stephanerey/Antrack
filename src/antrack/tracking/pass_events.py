"""Pick the next horizon crossing from an observer-specific forecast."""

from datetime import UTC, datetime


def parse_forecast_utc(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def select_next_event(payload: dict, now_utc: datetime) -> tuple[str | None, datetime | None]:
    visible = payload.get("visible_now")
    aos = parse_forecast_utc(payload.get("aos_utc"))
    los = parse_forecast_utc(payload.get("los_utc"))
    next_aos = parse_forecast_utc(payload.get("next_aos_utc"))
    if visible is True and los is not None and los > now_utc:
        return "LOS", los
    if visible is False and aos is not None and aos > now_utc:
        return "AOS", aos
    future = [(at, kind) for at, kind in ((aos, "AOS"), (next_aos, "AOS"), (los, "LOS")) if at is not None and at > now_utc]
    if not future:
        return None, None
    at, kind = min(future)
    return kind, at
