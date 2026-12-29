from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta
import json
import math
from uuid import uuid4

import pytest

from antrack.gui.target_categories import TARGET_CATEGORIES
from antrack.tracking import custom_objects
from antrack.tracking.custom_objects import (
    CustomObject, CustomObjectStore, format_angle, format_ra, parse_angle, parse_ra, store_path,
)


def test_coordinate_formats_and_sign():
    assert parse_ra("13:17:25.0") == pytest.approx(13 + 17 / 60 + 25 / 3600)
    assert parse_ra("13h17m25.0s") == parse_ra("13 17 25")
    assert parse_ra("13,75") == 13.75
    assert parse_angle("−00:30:00.0") == -0.5
    assert parse_angle("+27°53′57.7″") == parse_angle("27 53 57.7")
    assert parse_angle("-90:00:00.0") == -90
    assert parse_angle("181,5°", azimuth=True) == 181.5
    assert format_angle(-0.5) == "-00:30:00.0"
    assert format_angle(-0.0) == "-00:00:00.0"
    assert format_ra(parse_ra("23:59:59.99")) == "00:00:00.0"
    assert format_angle(parse_angle("89:59:59.99")) == "+90:00:00.0"
    assert format_angle(359.999999, azimuth=True) == "000:00:00.0"
    assert format_ra(parse_ra("07:00:00.1")) == "07:00:00.1"


@pytest.mark.parametrize("value", ["", "nan", "inf", "12:60:00", "12:00:60", "12:00:-2", "1:2", "+-5", "1h2m"])
def test_invalid_sexagesimal_coordinates(value):
    with pytest.raises(ValueError):
        parse_ra(value)
    with pytest.raises(ValueError):
        parse_angle(value)


def test_coordinate_boundaries():
    for text in ("24:00:00", "-00:00:01", "360"):
        with pytest.raises(ValueError):
            parse_ra(text)
    for text in ("+90:00:00.1", "−90:01:00", "91"):
        with pytest.raises(ValueError):
            parse_angle(text)
    for text in ("360:00:00", "-1"):
        with pytest.raises(ValueError):
            parse_angle(text, azimuth=True)


def test_custom_source_validation_and_utc_expiry(tmp_path):
    target = CustomObject("Moonlet", "Spacecraft", "horizons", target_id="469219;", approximate=True,
                          expires_utc="2027-04-01T00:00:00Z")
    target.validate()
    replace(target, target_id="-31").validate()
    replace(target, source="norad", target_id="25544").validate()
    replace(target, source="csv", csv_path=str(tmp_path / "table.csv")).validate()
    replace(target, source="csv", url="https://example.org/trajectory.csv").validate()
    with pytest.raises(FrozenInstanceError):
        target.name = "Changed"
    end = datetime(2027, 4, 1, tzinfo=UTC)
    assert target.expired(end)
    assert not target.expired(end - timedelta(microseconds=1))
    assert not replace(target, expires_utc="").expired(end)
    for kwargs in (
        {"created_utc": "2027-01-01"}, {"expires_utc": "not a date"}, {"category": "Reference"},
        {"name": "  "}, {"source": "other"}, {"source": "norad", "target_id": "0"},
        {"source": "norad", "target_id": "-31"}, {"target_id": "1;25"}, {"target_id": ""},
        {"source": "radec", "ra_hours": 5.0, "dec_deg": math.nan},
        {"source": "azel", "az_deg": True, "el_deg": 0.0},
        {"source": "csv", "csv_path": "relative.csv"},
        {"source": "csv", "url": "http://example.org/example.csv"},
        {"source": "csv", "url": "https://127.0.0.1/example.csv"},
        {"source": "csv", "url": "https://me:password@example.org/table.csv"},
        {"source": "csv", "url": "https://example.org/t.csv", "csv_path": str(tmp_path / "table.csv")},
    ):
        with pytest.raises(ValueError):
            replace(target, **kwargs).validate()


def test_profiles_are_isolated_and_queries_survive_edits(tmp_path):
    profile = tmp_path / "settings.json"
    path = store_path(profile)
    assert path == tmp_path / "custom_objects.json"
    other_path = store_path(tmp_path / "other.json")
    assert other_path == tmp_path / "other.custom_objects.json"
    store = CustomObjectStore(path)
    assert not path.exists()
    for category, _ in TARGET_CATEGORIES:
        store.save(CustomObject("Étoile", category, "radec", ra_hours=2.5, dec_deg=-0.5))
    assert not profile.exists()
    assert CustomObjectStore(other_path).all() == ()
    original = store.all()[0]
    with pytest.raises(ValueError, match="already exists"):
        store.save(replace(original, uid=str(uuid4()), name="étoile"))
    renamed = replace(original, name="Renamed", source="azel", az_deg=15, el_deg=22)
    store.save(renamed)
    assert renamed.query.startswith("user:")
    assert CustomObjectStore(path).get(original.query) == renamed
    store.delete(renamed.query)
    assert CustomObjectStore(path).get(renamed.query) is None


def test_invalid_catalogue_is_not_overwritten(tmp_path):
    path = tmp_path / "catalogue.json"
    for content in (
        b"{", b'{"version":2,"objects":[]}', b'{"version":1,"objects":[{}]}',
        b'{"version":1,"objects":[{"uid":false,"created_utc":12}]}',
    ):
        path.write_bytes(content)
        with pytest.raises(ValueError, match="Cannot load"):
            CustomObjectStore(path)
        assert path.read_bytes() == content


def test_stale_writes_and_io_failures_leave_snapshot_unchanged(tmp_path, monkeypatch):
    path = tmp_path / "catalogue.json"
    current, other = CustomObjectStore(path), CustomObjectStore(path)
    target = CustomObject("Dish", "Radio Source", "azel", az_deg=355, el_deg=0)
    current.save(target)
    with pytest.raises(ValueError, match="changed on disk"):
        other.save(replace(target, name="Old version"))
    assert other.all() == ()

    def fail_write(*args, **kwargs):
        raise OSError("No space left")

    monkeypatch.setattr(custom_objects, "_atomic_replace", fail_write)
    with pytest.raises(OSError):
        current.delete(target.query)
    assert current.all() == CustomObjectStore(path).all() == (target,)


def test_parallel_updates_keep_consistent_snapshots(tmp_path):
    store = CustomObjectStore(tmp_path / "catalogue.json")
    objects = [CustomObject(f"Target {i}", "Star", "radec", ra_hours=i, dec_deg=30) for i in range(6)]
    with ThreadPoolExecutor(max_workers=3) as executor:
        list(executor.map(store.save, objects))
    assert set(CustomObjectStore(store.path).all()) == set(objects)
    assert len(json.loads(store.path.read_bytes())["objects"]) == len(objects)
