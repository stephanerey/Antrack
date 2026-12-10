"""Helpers to format the next AOS/LOS event countdown for GUI widgets."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from antrack.tracking.pass_events import select_next_event


_NO_CROSSING = {
    "below_horizon_all_day": ("No rise in 24 h", "The forecast stays below the geometric horizon for the next 24 hours."),
    "above_horizon_all_day": ("No set in 24 h", "The forecast stays above the geometric horizon for the next 24 hours."),
}


def format_next_event_countdown(payload: dict, now_utc: Optional[datetime] = None) -> str:
    """Return a compact label like 'AOS 00:12:34' for the next pass event."""
    if not isinstance(payload, dict):
        return "-"

    now_utc = now_utc or datetime.now(timezone.utc)
    event_name, event_time = select_next_event(payload, now_utc)
    if event_name is None or event_time is None:
        return _NO_CROSSING.get(payload.get("pass_status"), ("-", "-"))[0]

    total_seconds = max(0, int(round((event_time - now_utc).total_seconds())))
    days, rem = divmod(total_seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)

    if days > 0:
        return f"{event_name} +{days}d {hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{event_name} {hours:02d}:{minutes:02d}:{seconds:02d}"


def next_event_tooltip(payload: dict) -> str:
    """Return the full UTC timestamp of the next event for tooltip display."""
    if not isinstance(payload, dict):
        return "-"
    event_name, event_time = select_next_event(payload, datetime.now(timezone.utc))
    if event_name is None or event_time is None:
        return _NO_CROSSING.get(payload.get("pass_status"), ("-", "-"))[1]
    return f"{event_name}: {event_time.strftime('%Y-%m-%d %H:%M:%S')} UTC"
