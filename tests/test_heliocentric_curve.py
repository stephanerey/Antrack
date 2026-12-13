from math import cos, sin, sqrt

import numpy as np
import pytest
from skyfield.constants import AU_KM, DAY_S

from antrack.tracking.heliocentric_curve import osculating_ellipse


_GM = 132712440041.279419 * DAY_S**2 / AU_KM**3


def test_circular_orbit_stays_in_the_plane_of_the_state():
    position = (1.0, 0.0, 0.0)
    points = osculating_ellipse(position, (0.0, 0.0, sqrt(_GM)))
    assert points is not None
    assert points[0] == points[-1] == position
    assert points[1][2] > 0.0
    curve = np.array(points)
    assert np.allclose(curve[:, 1], 0.0)
    assert np.allclose(np.linalg.norm(curve, axis=1), 1.0)


def test_eccentric_ellipse_uses_the_sun_as_the_focus():
    a, eccentricity, phase = 2.0, 0.45, 0.8
    b = a * sqrt(1.0 - eccentricity**2)
    angular_rate = sqrt(_GM / a**3) / (1.0 - eccentricity * cos(phase))
    position = (a * (cos(phase) - eccentricity), b * sin(phase), 0.0)
    velocity = (-a * sin(phase) * angular_rate, b * cos(phase) * angular_rate, 0.0)

    points = osculating_ellipse(position, velocity)
    assert points is not None
    assert points[0] == points[-1] == position
    x, y, z = np.array(points).T
    assert np.allclose(((x + a * eccentricity) / a)**2 + (y / b)**2, 1.0)
    assert np.allclose(z, 0.0)


@pytest.mark.parametrize("position, velocity", [
    ((1.0, 0.0, 0.0), (0.0, sqrt(2.1 * _GM), 0.0)),
    ((1.0, 0.0, 0.0), (sqrt(_GM), 0.0, 0.0)),
    ((0.0, 0.0, 0.0), (0.0, sqrt(_GM), 0.0)),
    ((1.0, 0.0, float("nan")), (0.0, sqrt(_GM), 0.0)),
])
def test_non_elliptic_states_do_not_produce_a_curve(position, velocity):
    assert osculating_ellipse(position, velocity) is None
