"""Compact labels for separately reported spacecraft occultation and coverage."""

from __future__ import annotations

from antrack.gui.ui_styles import green_label_color, orange_label_color, red_label_color


def occultation_label(payload: dict, *, with_body: bool = False) -> tuple[str, str]:
    state = payload.get("occultation_state")
    body = payload.get("occulting_body")
    if state == "occulted":
        label = f"Occulted by {body}" if body and with_body else "Occulted"
        return label, red_label_color
    if state == "clear":
        return "Clear", green_label_color
    if state == "transition":
        return "Transition", orange_label_color
    if state == "unknown":
        return "Unknown", orange_label_color
    if state == "unsupported":
        return "Unmodeled", ""
    return "—", ""


def occultation_tooltip(payload: dict) -> str:
    lines = []
    if body := payload.get("occulting_body"):
        lines.append(f"Primary body: {body}")
    for key in ("occultation_reason", "occultation_source", "occultation_orbit_source"):
        if value := payload.get(key):
            lines.append(str(value))
    if start := payload.get("occultation_next_start_utc"):
        end = payload.get("occultation_next_end_utc")
        kind = str(payload.get("occultation_next_kind", "transition")).capitalize()
        lines.append(f"{kind} bracket: {start} – {end} UTC")
    return "\n".join(lines)
