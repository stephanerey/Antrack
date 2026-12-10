import math
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
import spiceypy as spice

from antrack.tracking.occultation import (
    HORIZONS_VISIBILITY_SOURCE,
    SPICE_VISIBILITY_SOURCE,
    Sightline,
    classify_horizons_visibility,
    classify_occultation,
    primary_occulting_body,
    spice_site_occultation,
)
from antrack.tracking.spacecrafts import SpacecraftRepo


_MARS = primary_occulting_body(-74)
_RECEIVED = datetime(2026, 12, 9, 0, 20, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("O", "occulted"), (" /P ", "occulted"), ("U", "occulted"),
        ("t", "clear"), ("p", "clear"), ("u", "clear"), ("*", "clear"),
        ("-", "indeterminate"), ("n.a.", "indeterminate"), (None, "indeterminate"),
    ],
)
def test_horizons_eclipse_and_occultation_codes_are_distinct(code, expected):
    result = classify_horizons_visibility(code, _MARS, separation_arcsec=4.53)

    assert result.state == expected
    assert result.body == "Mars"
    assert result.source == HORIZONS_VISIBILITY_SOURCE
    assert result.separation_deg == pytest.approx(4.53 / 3600)


def test_orbital_primary_is_known_by_mission_id_and_missing_body_is_indeterminate():
    assert _MARS.id == "499"
    assert primary_occulting_body("-85").name == "Moon"
    assert primary_occulting_body("-31") is None
    assert classify_horizons_visibility("*", None).state == "indeterminate"


def _sightline(*, ra=0.0, distance=150_000_000.0):
    return Sightline(ra, 0.0, distance, "test site", _RECEIVED)


def test_matched_sightlines_distinguish_back_side_from_foreground_transit():
    primary = _sightline(ra=359.9999)
    foreground = _sightline(ra=0.0, distance=primary.range_km - 4000)
    background = _sightline(ra=0.0, distance=primary.range_km + 4000)

    assert classify_occultation(foreground, primary, _MARS).state == "clear"
    result = classify_occultation(background, primary, _MARS)
    assert result.state == "occulted"
    assert result.separation_deg == pytest.approx(0.0001)
    assert result.limb_radius_deg == pytest.approx(math.degrees(math.asin(max(_MARS.radii_km) / primary.range_km)))


def test_near_limb_uncertainty_companion_mismatch_and_missing_ranges_are_explicit():
    primary = _sightline()
    limb_impact = (min(_MARS.radii_km) + max(_MARS.radii_km)) / 2
    limb_ra = math.degrees(math.asin(limb_impact / primary.range_km))
    background = _sightline(ra=limb_ra, distance=primary.range_km + 4000)

    assert classify_occultation(background, primary, _MARS, angular_margin_deg=0).state == "indeterminate"
    assert classify_occultation(replace(background, ra_deg=2 * limb_ra), primary, _MARS).state == "clear"
    for mismatch in (
        replace(primary, observer="another site"),
        replace(primary, observed_at=_RECEIVED + timedelta(seconds=1)),
        replace(primary, frame="apparent of date"),
        replace(primary, range_km=math.nan),
        None,
    ):
        assert classify_occultation(background, mismatch, _MARS).state == "indeterminate"


def test_local_spice_site_solution_uses_one_epoch_and_light_time():
    calls = []

    def positioner(target, et, outref, locus, correction, offset, origin, site_frame):
        calls.append((target, et, outref, locus, correction, offset, origin, site_frame))
        distance = 150_004_000 if target == "-74" else 150_000_000
        return (distance, 0, 0, 0, 0, 0), distance / 299792.458

    site = (1234.0, 2345.0, 5678.0)
    result = spice_site_occultation(
        positioner, "-74", _MARS, et=3141.5, observed_at=_RECEIVED, observer="test site", site_offset_km=site,
    )
    assert result.source == SPICE_VISIBILITY_SOURCE
    assert result.state == "occulted"
    assert calls == [
        ("-74", 3141.5, "J2000", "OBSERVER", "CN", site, "EARTH", "J2000"),
        ("499", 3141.5, "J2000", "OBSERVER", "CN", site, "EARTH", "J2000"),
    ]


def test_repository_native_spice_site_position_and_occultation_with_synthetic_kernel(tmp_path):
    pathname = str(tmp_path / "line-of-sight.bsp")
    handle = spice.spkopn(pathname, "Synthetic occultation regression", 0)
    try:
        for body_id, distance in ((399, 0.0), (499, 150_000_000.0), (-74, 150_004_000.0)):
            state = [distance, 0, 0, 0, 0, 0]
            spice.spkw08(handle, body_id, 0, "J2000", -1000.0, 1000.0, str(body_id),
                         1, 2, [state, state], -1000.0, 2000.0)
    finally:
        spice.spkcls(handle)

    (tmp_path / "spacecrafts.txt").write_text(
        "Name,RA_hms,Dec_dms,Horizons_ID\nExample MRO,00:00:00,+00:00:00,-74\n", encoding="utf-8",
    )
    repo = SpacecraftRepo(str(tmp_path))
    when = datetime(2000, 1, 1, 11, 58, 56, tzinfo=timezone.utc)
    same_when = when.astimezone(timezone(timedelta(hours=-5)))
    later = when + timedelta(hours=2)
    offset = (6378.0, 0.0, 0.0)
    other_offset = (6378.0, 1.0, 0.0)
    assert repo.has_spice_kernels()
    try:
        positions = repo.cached_spice_site_positions(
            "Example MRO", [when, same_when, later], [offset, other_offset, offset],
        )
        result = repo.cached_spice_site_occultation("Example MRO", when, offset)
        unavailable = repo.cached_spice_site_occultation("Example MRO", later, offset)
    finally:
        spice.unload(pathname)

    assert positions[0] == pytest.approx((150_004_000.0 - 6378.0, 0.0, 0.0))
    assert positions[1] == pytest.approx((150_004_000.0 - 6378.0, -1.0, 0.0))
    assert positions[2] is None
    assert result.state == "occulted"
    assert unavailable is None


def test_spice_site_batch_rejects_unpaired_offsets(tmp_path):
    repo = SpacecraftRepo(str(tmp_path))

    with pytest.raises(ValueError, match="matching Earth-centered site offset"):
        repo.cached_spice_site_positions("MRO", [_RECEIVED], [])
