"""Host-body occultation of a spacecraft at the observer's receive epoch."""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal


OccultationState = Literal["clear", "occulted", "indeterminate"]
HORIZONS_VISIBILITY_SOURCE = "JPL Horizons · primary-body visibility"
ASTROMETRIC_GEOMETRY_SOURCE = "Light-time-corrected astrometric sightlines"
SPICE_VISIBILITY_SOURCE = "Local SPICE · topocentric light-time geometry"
SpiceSitePositioner = Callable[
    [str, float, str, str, str, Sequence[float], str, str], tuple[Sequence[float], float],
]
SitePosition = tuple[float, float, float]


@dataclass(frozen=True, slots=True)
class OccultingBody:
    id: str
    name: str
    radii_km: tuple[float, float, float]


# Radii from NAIF's generic pck00011.tpc. IDs are NAIF/Horizons target codes.
_MARS = OccultingBody("499", "Mars", (3396.19, 3396.19, 3376.20))
_MOON = OccultingBody("301", "Moon", (1737.4, 1737.4, 1737.4))
_JUPITER = OccultingBody("599", "Jupiter", (71492.0, 71492.0, 66854.0))
_PRIMARY_BY_TARGET = {
    "-41": _MARS,  # Mars Express
    "-53": _MARS,  # Mars Odyssey
    "-62": _MARS,  # Emirates Mars Mission (Hope)
    "-74": _MARS,  # Mars Reconnaissance Orbiter
    "-143": _MARS,  # ExoMars Trace Gas Orbiter
    "-202": _MARS,  # MAVEN
    "-85": _MOON,  # Lunar Reconnaissance Orbiter
    "-152": _MOON,  # Chandrayaan-2 orbiter
    "-155": _MOON,  # Danuri
    "-61": _JUPITER,  # Juno
}


def primary_occulting_body(target_id: str | int | None) -> OccultingBody | None:
    """Return the known orbital primary. Validate it against the queried ephemeris."""
    return _PRIMARY_BY_TARGET.get(str(target_id).strip())


@dataclass(frozen=True, slots=True)
class SpacecraftVisibility:
    state: OccultationState
    body: str | None
    reason: str
    source: str
    separation_deg: float | None = None
    limb_radius_deg: float | None = None
    primary_code: str | None = None

    @property
    def provenance(self) -> str:
        return self.source


def classify_horizons_visibility(
    code: str | None,
    body: OccultingBody | str | None,
    *,
    separation_arcsec: float | None = None,
) -> SpacecraftVisibility:
    """Interpret a documented JPL Horizons quantity-12 primary visibility code."""
    primary = body.name if isinstance(body, OccultingBody) else body
    token = (code or "").strip().removeprefix("/")
    separation_deg = (
        separation_arcsec / 3600.0
        if separation_arcsec is not None and math.isfinite(separation_arcsec) and 0 <= separation_arcsec <= 648000
        else None
    )
    if not primary:
        state, reason = "indeterminate", "The spacecraft's occulting body is not established."
    elif token in {"O", "P", "U"}:
        state, reason = "occulted", f"The line of sight passes behind {primary}'s modeled disk."
    elif token == "t":
        state, reason = "clear", f"The spacecraft passes in front of {primary}'s modeled disk."
    elif token in {"p", "u"}:
        state, reason = "clear", f"Solar eclipse by {primary}. The observer's line of sight is clear of its modeled disk."
    elif token == "*":
        state, reason = "clear", f"The line of sight is clear of {primary}'s modeled disk."
    else:
        state, reason = "indeterminate", "A primary-body visibility code is unavailable at this epoch."
    return SpacecraftVisibility(state, primary, reason, HORIZONS_VISIBILITY_SOURCE, separation_deg, primary_code=token or None)


@dataclass(frozen=True, slots=True)
class Sightline:
    """Direction and down-leg range from one site in a matched astrometric frame."""

    ra_deg: float
    dec_deg: float
    range_km: float
    observer: str
    observed_at: datetime
    frame: str = "ICRF astrometric"

    def usable(self) -> bool:
        return (
            math.isfinite(self.ra_deg)
            and -90 <= self.dec_deg <= 90
            and math.isfinite(self.range_km)
            and self.range_km > 0
            and self.observed_at.utcoffset() is not None
            and bool(self.observer)
            and bool(self.frame)
        )


def _angular_separation(spacecraft: Sightline, body: Sightline) -> float:
    # Haversine retains resolution near conjunction and wraps right ascension.
    ra_offset = math.radians(math.remainder(spacecraft.ra_deg % 360.0 - body.ra_deg % 360.0, 360.0))
    dec_target = math.radians(spacecraft.dec_deg)
    dec_body = math.radians(body.dec_deg)
    haversine = (
        math.sin((dec_target - dec_body) / 2) ** 2
        + math.cos(dec_target) * math.cos(dec_body) * math.sin(ra_offset / 2) ** 2
    )
    return 2 * math.asin(math.sqrt(max(0.0, min(1.0, haversine))))


def _sphere_entry(distance_km: float, separation: float, radius_km: float, *, tangent_counts: bool) -> float:
    if separation >= math.pi / 2:
        return math.inf
    impact = distance_km * math.sin(separation)
    chord_squared = (radius_km - impact) * (radius_km + impact)
    if chord_squared < 0 or (chord_squared == 0 and not tangent_counts):
        return math.inf
    return distance_km * math.cos(separation) - math.sqrt(chord_squared)


def classify_occultation(
    spacecraft: Sightline | None,
    primary: Sightline | None,
    body: OccultingBody,
    *,
    angular_margin_deg: float = 0.00002,
    range_margin_km: float = 0.001,
    source: str = ASTROMETRIC_GEOMETRY_SOURCE,
) -> SpacecraftVisibility:
    """Classify a point target using the body's inscribed/circumscribed spheres.

    An unresolved limb/depth result stays indeterminate. The supplied margins
    cover angle/range precision and can be increased for trajectory uncertainty.
    """
    if spacecraft is None or primary is None or not spacecraft.usable() or not primary.usable():
        return SpacecraftVisibility("indeterminate", body.name, "Required direction or range is unavailable.", source)
    if (spacecraft.observer, spacecraft.observed_at, spacecraft.frame) != (
        primary.observer, primary.observed_at, primary.frame,
    ):
        return SpacecraftVisibility(
            "indeterminate", body.name, "Sightlines must share the same observer, epoch and astrometric frame.", source,
        )
    if not (
        math.isfinite(angular_margin_deg) and 0 <= angular_margin_deg <= 180
        and math.isfinite(range_margin_km) and range_margin_km >= 0
    ):
        return SpacecraftVisibility("indeterminate", body.name, "Geometry uncertainty is invalid.", source)
    if len(body.radii_km) != 3 or not all(math.isfinite(radius) and radius > 0 for radius in body.radii_km):
        return SpacecraftVisibility("indeterminate", body.name, "The body's reference radii are unavailable.", source)
    inner_radius, outer_radius = min(body.radii_km), max(body.radii_km)
    distance = primary.range_km
    if distance <= outer_radius + range_margin_km:
        return SpacecraftVisibility("indeterminate", body.name, "The observer lies within the possible body volume.", source)

    separation = _angular_separation(spacecraft, primary)
    angular_margin = math.radians(angular_margin_deg)
    outer_entry = _sphere_entry(
        distance - range_margin_km, max(0.0, separation - angular_margin), outer_radius, tangent_counts=True,
    )
    inner_entry = _sphere_entry(
        distance + range_margin_km, min(math.pi, separation + angular_margin), inner_radius, tangent_counts=False,
    )
    position_from_body = math.hypot(
        spacecraft.range_km - distance * math.cos(separation), distance * math.sin(separation),
    )
    if position_from_body < inner_radius - 2 * range_margin_km:
        state, reason = "indeterminate", "The spacecraft position lies inside the modeled solid body."
    elif spacecraft.range_km + range_margin_km < outer_entry:
        state, reason = "clear", f"The line segment to the spacecraft is clear of {body.name}'s modeled disk."
    elif spacecraft.range_km - range_margin_km > inner_entry:
        state, reason = "occulted", f"The line segment to the spacecraft crosses {body.name}'s modeled disk."
    else:
        state, reason = "indeterminate", "The spacecraft position is too close to the modeled limb or near surface."
    return SpacecraftVisibility(
        state, body.name, reason, source, math.degrees(separation), math.degrees(math.asin(outer_radius / distance)),
    )


def spice_site_position(
    positioner: SpiceSitePositioner,
    target_id: str,
    et: float,
    site_offset_km: Sequence[float],
) -> SitePosition | None:
    """Read a topocentric J2000 position with converged reception light time."""
    from spiceypy.utils.exceptions import SpiceyError

    if len(site_offset_km) != 3 or not all(math.isfinite(value) for value in site_offset_km) or not math.isfinite(et):
        return None
    try:
        state, _ = positioner(target_id, et, "J2000", "OBSERVER", "CN", site_offset_km, "EARTH", "J2000")
        x, y, z = map(float, state[:3])
    except (SpiceyError, ValueError, TypeError):
        return None
    distance = math.hypot(x, y, z)
    return (x, y, z) if math.isfinite(distance) and distance > 0 else None


def spice_site_occultation(
    positioner: SpiceSitePositioner,
    target_id: str,
    body: OccultingBody,
    *,
    et: float,
    observed_at: datetime,
    observer: str,
    site_offset_km: Sequence[float],
) -> SpacecraftVisibility | None:
    """Evaluate local kernels through an already-serialized SPICE spkcpo call.

    Supply the Earth-centered J2000 site offset at the receive epoch. Only
    position enters the test, so the observer's rotational velocity is unused.
    The caller owns kernel loading and the shared SPICE lock.
    """
    sightlines = []
    for identifier in (target_id, body.id):
        position = spice_site_position(positioner, identifier, et, site_offset_km)
        if position is None:
            return None
        x, y, z = position
        sightlines.append(Sightline(
            math.degrees(math.atan2(y, x)),
            math.degrees(math.atan2(z, math.hypot(x, y))),
            math.hypot(x, y, z),
            observer,
            observed_at,
            "J2000 astrometric",
        ))

    spacecraft, primary = sightlines
    return classify_occultation(spacecraft, primary, body, source=SPICE_VISIBILITY_SOURCE)
