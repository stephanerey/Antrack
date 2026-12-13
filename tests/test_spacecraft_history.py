from datetime import UTC, datetime
import math

import pytest
from skyfield.api import load

from antrack.tracking.horizons import HorizonsSpacecraftClient
from antrack.tracking.spacecraft_history import SpacecraftHistory


def test_history_keeps_the_launch_separate_from_the_bounded_archive_and_preserves_gaps(tmp_path, monkeypatch):
    client = HorizonsSpacecraftClient(tmp_path)
    timescale = load.timescale(builtin=True)
    launch = datetime(2005, 8, 12, 11, 43, tzinfo=UTC)
    when = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)
    requests = []

    def request(params):
        requests.append(params)
        assert params["EPHEM_TYPE"] == "VECTORS"
        assert params["CENTER"] == "500@10"
        assert params["REF_PLANE"] == "ECLIPTIC"
        assert params["TIME_TYPE"] == "TDB"
        assert params["OUT_UNITS"] == "AU-D"
        assert params["VEC_CORR"] == "NONE"
        if len(requests) == 1:
            return 'No ephemeris for target "MRO" prior to A.D. 2005-AUG-12 12:41:56.0000 TDB'
        if len(requests) == 2:
            return 'No ephemeris for target "MRO" after A.D. 2026-DEC-07 00:00:00.0000 TDB'
        start = float(params["START_TIME"][2:])
        stop = float(params["STOP_TIME"][2:])
        intervals = int(params["STEP_SIZE"])
        assert start > timescale.from_datetime(launch).tdb
        assert stop < timescale.from_datetime(when).tdb
        assert intervals <= 400
        rows = [f"{start + (stop - start) * i / intervals:.9f}, calendar, {i}, 1, 2,"
                for i in range(intervals + 1) if i != 23]
        return "\n".join(["Center body name: Sun (10)", "$$SOE", *rows, "$$EOE"])

    monkeypatch.setattr(client, "_request", request)
    history = SpacecraftHistory(client, timescale).trajectory("-74", when)
    assert history.launch_utc == launch
    assert history.start_utc.date() == launch.date()
    assert history.start_utc > launch
    assert history.end_utc < when
    assert history.points_au[22] == (22.0, 1.0, 2.0)
    assert all(math.isnan(value) for value in history.points_au[23])
    assert history.points_au[24] == (24.0, 1.0, 2.0)

    from_disk = SpacecraftHistory(client, timescale).trajectory("-74", when)
    assert from_disk.start_utc == history.start_utc
    assert from_disk.end_utc == history.end_utc
    assert from_disk.points_au == history.points_au
    assert len(requests) == 3


def test_history_refuses_vectors_with_a_non_solar_center(tmp_path, monkeypatch):
    client = HorizonsSpacecraftClient(tmp_path)
    when = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)
    monkeypatch.setattr(client, "_request", lambda _: "\n".join([
        "Center body name: Earth (399)", "$$SOE", "$EOE", "$$EOE",
    ]))
    with pytest.raises(ValueError, match="Sun center"):
        SpacecraftHistory(client, load.timescale(builtin=True)).trajectory("-99", when)
    assert not (client.cache_dir / "spacecraft_history_vectors").exists()
