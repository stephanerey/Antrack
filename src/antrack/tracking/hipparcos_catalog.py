"""Stable identifiers and display names for the local Hipparcos catalogue."""

import re
from collections.abc import Collection


HIPPARCOS_FILENAME = "hip_main.dat"
_STAR_NAMES = {11767: "Polaris", 32349: "Sirius", 27989: "Betelgeuse"}
_STAR_IDS = {name.casefold(): hip for hip, name in _STAR_NAMES.items()}


def hipparcos_star_id(query: str) -> int | None:
    """Resolve a historical star name, bare HIP number or prefixed identifier."""
    name = str(query).strip().casefold()
    if name in _STAR_IDS:
        return _STAR_IDS[name]
    match = re.fullmatch(r"(?:hip\s*)?([0-9]+)", name)
    if match is not None:
        try:
            return int(match[1])
        except ValueError:
            pass
    return None


def hipparcos_entries(identifiers: Collection[int]) -> tuple[tuple[str, str], ...]:
    """List the available HIP identifiers with stable historical queries for named stars."""
    entries = [(name, f"{name} (HIP {hip})") for hip, name in _STAR_NAMES.items() if hip in identifiers]
    for hip in identifiers:
        if hip not in _STAR_NAMES:
            label = f"HIP {hip}"
            entries.append((label, label))
    return tuple(entries)
