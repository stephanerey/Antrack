import pytest

from antrack.tracking.pass_trackability import PreviewLimits, assess_pass_track


def test_mechanical_assessment_splits_a_sector_crossed_between_samples():
    track = {"minutes": [0.0, 3.0], "az": [335.0, 35.0], "el": [20.0, 20.0]}

    windows = assess_pass_track(track, PreviewLimits(az_forbidden=((350, 10),), az_offset=5))

    assert [window.state for window in windows] == ["Feasible", "Blocked", "Feasible"]
    assert windows[1].reason == "Forbidden azimuth sector"
    assert windows[1].start_min == pytest.approx(1.0)
    assert windows[1].end_min == pytest.approx(2.0)


def test_continuous_motion_uses_at_most_one_turn_and_retains_local_limits():
    track = {
        "minutes": [0, 1, 2, 3, 4], "az": [0, 100, 200, 300, 40], "el": [20] * 5,
    }

    feasible, blocked = assess_pass_track(track, PreviewLimits())
    assert feasible.end_min == pytest.approx(3.6)
    assert blocked.start_min == pytest.approx(3.6)
    assert blocked.reason == "One-turn azimuth travel"

    track["az"][-1] = 0
    track["minutes"].append(5)
    track["az"].append(350)
    track["el"].append(20)
    assert [window.state for window in assess_pass_track(track, PreviewLimits())] == ["Feasible"]


def test_mechanical_elevation_and_occultation_have_explicit_states():
    track = {
        "minutes": [0, 1, 2, 3], "az": [0, 0, 0, 0], "el": [88, 90, 90, 86],
        "occulted": [False, False, True, True],
    }

    feasible, high, occulted = assess_pass_track(track, PreviewLimits(el_offset=-1))
    assert feasible.end_min == pytest.approx(0.5)
    assert high.reason == "Elevation travel limit"
    assert occulted.reason == "Occulted"

    track["el"] = [5, 5, 5, 5]
    assert [window.state for window in assess_pass_track(track, PreviewLimits())] == ["Feasible", "Unknown", "Blocked"]
