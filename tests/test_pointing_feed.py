from datetime import UTC, datetime, timedelta
from time import monotonic

import pytest

from antrack.core.pointing_feed import PointingFeed
from antrack.core.telemetry import TelemetryJournal


@pytest.fixture
def feed_and_journal(tmp_path):
    journal = TelemetryJournal(tmp_path)
    try:
        yield PointingFeed(journal), journal
    finally:
        journal.close()


def test_pointing_feed_has_distinct_samples_and_wraps_az_error(feed_and_journal):
    feed, journal = feed_and_journal
    now = datetime.now(UTC)
    tick = monotonic()
    target_time = now - timedelta(milliseconds=100)
    antenna_time = now - timedelta(milliseconds=200)
    stop_time = now + timedelta(hours=2)
    target = journal.publish(
        "target", "ephemeris", {
            "name": "Sonde α",
            "object_type": "Spacecraft",
            "az": 359.0,
            "el": 30.0,
            "visible_now": True,
            "horizon_el_deg": 9.0,
            "dist_km": 450_000.0,
            "distance_reference": "topocentric",
            "los_utc": stop_time.strftime("%Y-%m-%d %H:%M:%S"),
            "occultation_state": "occulted",
            "occulting_body": "Mars",
            "doppler": {
                "factor": 0.99999, "radial_velocity_km_s": 2.998,
                "source": "JPL Horizons · topocentric · 10 s",
                "sample_utc": target_time.isoformat(),
                "quality": "interpolated",
                "planet": {
                    "body": "Mars", "factor": 0.999996, "radial_velocity_km_s": 1.199,
                    "source": "JPL Horizons · ICRF vectors",
                },
                "spacecraft": {
                    "factor": 0.999994, "radial_velocity_km_s": 1.799,
                    "source": "JPL Horizons · ICRF vectors",
                },
            },
        },
        measured_at=target_time, measured_monotonic=tick - 0.1,
    )
    journal.publish("antenna_connection", "AxisDriver", {"state": "CONNECTED"})
    position = journal.publish(
        "antenna", "AxisDriver", {"az": 1.0, "el": 31.0},
        measured_at=antenna_time, measured_monotonic=tick - 0.2,
    )
    tracking = journal.publish(
        "tracking", "antrack", {
            "state": "stopped", "az_set_deg": 359.0, "el_set_deg": 30.0, "target_sequence": target.sequence,
        }, measured_at=now,
    )

    frame = feed.snapshot(now=now, tick=monotonic())

    assert frame["version"] == 1 and frame["type"] == "pointing"
    assert frame["session_id"] == target.session_id and frame["sequence"] == 1
    assert frame["stream"] == "live"
    assert frame["tracking_state"] == "stopped"
    assert frame["target"]["sample_at"] == target_time.isoformat()
    assert frame["target"]["above_horizon"] is True and frame["target"]["visible"] is False
    assert frame["target"]["visibility_reason"] == "occulted"
    assert frame["target"]["next_event"]["kind"] == "LOS"
    assert frame["target"]["doppler"]["planet"]["body"] == "Mars"
    assert frame["target"]["doppler"]["planet"]["source"] == "JPL Horizons · ICRF vectors"
    assert frame["target"]["doppler"]["factor"] == 0.99999
    assert frame["antenna"]["sample_at"] == antenna_time.isoformat()
    assert frame["antenna"]["age_s"] >= 0.199
    assert frame["setpoint"]["sample_at"] == now.isoformat()
    assert frame["error"] == dict(
        az_deg=2.0, el_deg=1.0, antenna_sequence=position.sequence,
        setpoint_sequence=tracking.sequence, reason=None,
    )


def test_pointing_feed_invalidates_old_target_and_disconnected_or_stale_positions(feed_and_journal):
    feed, journal = feed_and_journal
    now = datetime.now(UTC)
    tick = monotonic()
    initial = journal.publish("target", "ephemeris", {"name": "Sun", "az": 0.1, "el": 5.0})
    journal.publish("tracking", "antrack", {
        "state": "tracking", "az_set_deg": 0.1, "el_set_deg": 5.0, "target_sequence": initial.sequence,
    })
    journal.publish("target", "ephemeris", {"name": "Moon", "object_type": "Solar System"}, valid=False)
    journal.publish("antenna_connection", "AxisDriver", {"state": "CONNECTED"})
    journal.publish("antenna", "AxisDriver", {"az": 359.9, "el": 20.0}, measured_monotonic=tick - 5)

    frame = feed.snapshot(now=now, tick=tick)
    assert frame["target"]["name"] == "Moon"
    assert frame["target"]["az_deg"] is None
    assert frame["setpoint"]["reason"] == "target_changed"
    assert frame["antenna"]["reason"] == "stale_antenna"
    assert frame["error"]["az_deg"] is None
    assert frame["target"]["doppler"]["factor"] is None

    journal.publish("antenna_connection", "AxisDriver", {"state": "DISCONNECTED"})
    assert feed.snapshot()["antenna"]["reason"] == "antenna_disconnected"
    journal.publish("antenna_connection", "AxisDriver", {"state": "CONNECTED"})
    assert feed.snapshot()["antenna"]["reason"] == "antenna_position_unavailable"
    journal.publish("antenna", "AxisDriver", {"az": 0.0, "el": 20.0})
    assert feed.snapshot()["antenna"]["reason"] == "antenna_sample_time_unavailable"
    assert feed.snapshot(now=now, tick=tick + 5)["tracking_state_reason"] == "stale_tracking_state"


def test_pointing_feed_marks_simulation_and_indeterminate_occultation(feed_and_journal):
    feed, journal = feed_and_journal
    journal.publish("session", "antrack", {"state": "opened", "simulated": True})
    journal.publish("target", "ephemeris", {
        "name": "Probe", "az": 30.0, "el": 20.0, "object_type": "Spacecraft", "visible_now": True,
        "occultation_state": "unknown", "occultation_reason": "No Mars coverage",
        "doppler": {"factor": 1.00001, "radial_velocity_km_s": -3.0, "quality": "interpolated"},
    })
    journal.publish("replay", "simulation", {"az": 120.0})
    frame = feed.snapshot()
    assert frame["stream"] == "simulation"
    assert frame["target"]["az_deg"] == 30.0
    assert frame["target"]["visible"] is None
    assert frame["target"]["visibility_reason"] == "occultation_indeterminate"
    assert frame["target"]["doppler"]["planet"]["factor"] is None
    assert frame["target"]["doppler"]["planet"]["reason"] == "decomposition_unavailable"
    assert frame["sequence"] + 1 == feed.snapshot()["sequence"]
