"""Two-body osculating ellipses from geometric heliocentric states."""

from math import atan2, hypot, isfinite, sqrt, tau

import numpy as np
from skyfield.constants import AU_KM, DAY_S


# DE440 solar GM in km³/s², converted to AU³/day² for the map vectors.
# https://ssd.jpl.nasa.gov/astro_par.html
_SUN_GM = 132712440041.279419 * DAY_S**2 / AU_KM**3
_SAMPLES_PER_ORBIT = 360

_Vector3 = tuple[float, float, float]


def osculating_ellipse(position_au: _Vector3, velocity_au_day: _Vector3) -> tuple[_Vector3, ...] | None:
    """Sample the bound Kepler ellipse through the state, in its original frame.

    The position and velocity must be geometric and Sun-centered. The curve is
    a two-body snapshot of the orbit at the given state.
    """
    position = np.asarray(position_au, dtype=float)
    velocity = np.asarray(velocity_au_day, dtype=float)
    if position.shape != (3,) or velocity.shape != (3,):
        return None
    if not np.isfinite(position).all() or not np.isfinite(velocity).all():
        return None

    distance = hypot(*position)
    if distance == 0.0 or not isfinite(distance):
        return None
    speed = hypot(*velocity)
    energy = 0.5 * speed * speed - _SUN_GM / distance
    if not isfinite(energy) or energy >= 0.0:
        return None

    momentum = np.cross(position, velocity)
    momentum_size = hypot(*momentum)
    if momentum_size == 0.0 or not isfinite(momentum_size):
        return None

    eccentricity_vector = np.cross(velocity, momentum) / _SUN_GM - position / distance
    eccentricity = hypot(*eccentricity_vector)
    if not isfinite(eccentricity) or eccentricity >= 1.0:
        return None

    major_axis = eccentricity_vector / eccentricity if eccentricity > 1e-12 else position / distance
    minor_axis = np.cross(momentum / momentum_size, major_axis)
    semi_major = -_SUN_GM / (2.0 * energy)
    semi_minor = semi_major * sqrt((1.0 - eccentricity) * (1.0 + eccentricity))
    phase = atan2(float(position @ minor_axis) / semi_minor,
                  float(position @ major_axis) / semi_major + eccentricity)
    anomaly = phase + np.arange(_SAMPLES_PER_ORBIT) * (tau / _SAMPLES_PER_ORBIT)
    x = semi_major * (np.cos(anomaly) - eccentricity)
    y = semi_minor * np.sin(anomaly)
    points = x[:, None] * major_axis + y[:, None] * minor_axis
    if not np.isfinite(points).all():
        return None
    first = tuple(position.tolist())
    return first, *(tuple(point) for point in points[1:].tolist()), first
