"""Site horizon profiles and import from explicit angles or GNSS observations."""

from __future__ import annotations

import csv
import math
from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Mapping

import numpy as np
from numpy.typing import ArrayLike, NDArray


HORIZON_SECTION = "ARTIFICIAL_HORIZON"
HorizonSource = Literal["profile", "lady_heather"]
Point = tuple[float, float]
_MAX_IMPORT_BYTES = 4 * 1024 * 1024
_AZIMUTH_HEADERS = frozenset({"az", "azimuth", "azimuth_deg", "az_deg", "azimuth (°)"})
_ELEVATION_HEADERS = frozenset({"el", "alt", "elevation", "altitude", "elevation_deg", "el_deg", "elevation (°)"})


class HorizonFormatError(ValueError):
    """A horizon setting or import cannot be interpreted."""


def _wrap_azimuth(azimuth: float) -> float:
    wrapped = azimuth % 360.0
    return 0.0 if wrapped == 360.0 else wrapped


def _point(azimuth: object, elevation: object) -> Point:
    try:
        az = float(azimuth)
        el = float(elevation)
    except (TypeError, ValueError, OverflowError) as exc:
        raise HorizonFormatError("Enter numeric azimuth and elevation angles.") from exc
    if not math.isfinite(az):
        raise HorizonFormatError("Azimuth must be a finite angle.")
    if not -90 <= el <= 90:
        raise HorizonFormatError("Elevation must be between −90° and +90°.")
    return _wrap_azimuth(az), el


@dataclass(frozen=True, slots=True)
class ArtificialHorizon:
    """Minimum visible elevation in degrees, indexed by azimuth east of north."""

    points: tuple[Point, ...]
    largest_gap_deg: float = field(init=False, compare=False)
    largest_gap_bounds: Point = field(init=False, compare=False)
    _azimuths: tuple[float, ...] = field(init=False, repr=False, compare=False)
    _elevations: tuple[float, ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        unique: dict[float, float] = {}
        for azimuth, elevation in self.points:
            azimuth, elevation = _point(azimuth, elevation)
            if azimuth in unique and unique[azimuth] != elevation:
                raise HorizonFormatError(f"Conflicting elevations at azimuth {azimuth:g}°.")
            unique[azimuth] = elevation
        if not unique:
            raise HorizonFormatError("Enter at least one horizon point.")

        points = tuple(sorted(unique.items()))
        azimuths, elevations = zip(*points)
        wrapped_azimuths = (azimuths[-1] - 360.0, *azimuths, azimuths[0] + 360.0)
        wrapped_elevations = (elevations[-1], *elevations, elevations[0])
        gap_start, gap_end = max(
            zip(wrapped_azimuths[1:-1], wrapped_azimuths[2:]),
            key=lambda ends: ends[1] - ends[0],
        )
        object.__setattr__(self, "points", points)
        object.__setattr__(self, "largest_gap_deg", gap_end - gap_start)
        object.__setattr__(self, "largest_gap_bounds", (gap_start, gap_end % 360.0))
        object.__setattr__(self, "_azimuths", wrapped_azimuths)
        object.__setattr__(self, "_elevations", wrapped_elevations)

    def elevation_at(self, azimuth_deg: float) -> float:
        """Interpolate across the northern seam and return NaN for unavailable azimuth."""
        if not math.isfinite(azimuth_deg):
            return math.nan
        azimuth = _wrap_azimuth(azimuth_deg)
        index = bisect_right(self._azimuths, azimuth) - 1
        start, end = self._azimuths[index:index + 2]
        low, high = self._elevations[index:index + 2]
        return low + (high - low) * ((azimuth - start) / (end - start))

    def elevations_at(self, azimuths_deg: ArrayLike) -> NDArray[np.float64]:
        """Interpolate a batch of azimuths, with the same shape as the input."""
        with np.errstate(invalid="ignore"):
            azimuths = np.remainder(np.asarray(azimuths_deg, dtype=float), 360.0)
        return np.asarray(np.interp(azimuths, self._azimuths, self._elevations))

    def to_text(self) -> str:
        """Render normalized angles using a lossless two-column text format."""
        return "\n".join(f"{azimuth!r}, {elevation!r}" for azimuth, elevation in self.points)


def _data_lines(text: str) -> Iterator[tuple[int, str]]:
    for line_number, line in enumerate(text.lstrip("\ufeff").splitlines(), 1):
        content = line.strip()
        if content and not content.startswith(("#", ";", "/", "*")):
            yield line_number, content.split("#", 1)[0].strip()


def _profile_columns(line: str) -> list[str]:
    for delimiter in ("\t", ";", ","):
        if delimiter in line:
            columns = next(csv.reader((line,), delimiter=delimiter, skipinitialspace=True, strict=True))
            return [
                column.strip().replace(",", ".") if delimiter != "," else column.strip()
                for column in columns
            ]
    return line.split()


def parse_horizon_points(text: str) -> ArtificialHorizon:
    """Parse two-column text, a CSV/TSV table or an XEphem-style horizon."""
    points: dict[float, float] = {}
    first_row = True
    for line_number, content in _data_lines(text):
        try:
            columns = _profile_columns(content)
            if len(columns) != 2:
                raise HorizonFormatError("Expected two columns: azimuth and elevation.")
            azimuth, elevation = columns
            if first_row and azimuth.casefold() in _AZIMUTH_HEADERS and elevation.casefold() in _ELEVATION_HEADERS:
                first_row = False
                continue
            az, el = _point(azimuth, elevation)
            if az in points and points[az] != el:
                raise HorizonFormatError(f"Conflicting elevations at azimuth {az:g}°.")
            points[az] = el
            first_row = False
        except (HorizonFormatError, csv.Error) as exc:
            raise HorizonFormatError(f"Line {line_number}: {exc}") from exc
    return ArtificialHorizon(tuple(points.items()))


def parse_lady_heather_signals(text: str) -> ArtificialHorizon:
    """Estimate a lower envelope from Lady Heather's documented WZ signal export."""
    lowest: dict[float, float] = {}
    for line_number, content in _data_lines(text):
        try:
            azimuth, elevation, amplitude = map(float, content.split())
            if not 0 <= azimuth <= 360 or not 0 <= elevation <= 90 or not math.isfinite(amplitude):
                raise ValueError
        except ValueError as exc:
            raise HorizonFormatError(f"Line {line_number}: expected azimuth, elevation and finite dBc.") from exc
        azimuth %= 360.0
        lowest[azimuth] = min(elevation, lowest.get(azimuth, elevation))

    if len(lowest) < 2:
        raise HorizonFormatError("Lady Heather data must cover at least two different azimuths.")
    return ArtificialHorizon(tuple(lowest.items()))


def import_horizon_file(path: Path) -> tuple[ArtificialHorizon, HorizonSource]:
    """Read a profile as UTF-8 or convert a Lady Heather .sig signal map."""
    with path.open("rb") as file:
        raw = file.read(_MAX_IMPORT_BYTES + 1)
    if len(raw) > _MAX_IMPORT_BYTES:
        raise HorizonFormatError("Horizon import files must be no larger than 4 MiB.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise HorizonFormatError("Save the horizon file as UTF-8 text before importing.") from exc
    if path.suffix.casefold() == ".sig":
        return parse_lady_heather_signals(text), "lady_heather"
    return parse_horizon_points(text), "profile"


def horizon_settings(settings: Mapping[str, Mapping[str, object]]) -> dict[str, object]:
    """Return the horizon section with normalized option names."""
    for section, values in settings.items():
        if section.upper() == HORIZON_SECTION:
            return {key.upper(): value for key, value in values.items()}
    return {}


def horizon_enabled(value: object) -> bool:
    """Parse the persisted toggle, with the default off when absent."""
    token = str(value).strip().casefold()
    if value is None or token in {"0", "0.0", "false", "no", "off"}:
        return False
    if token in {"1", "1.0", "true", "yes", "on"}:
        return True
    raise HorizonFormatError("Artificial horizon: choose true or false.")


def load_artificial_horizon(
    settings: Mapping[str, Mapping[str, object]],
) -> ArtificialHorizon | None:
    """Load the enabled site profile from settings, raising on an invalid enabled mask."""
    section = horizon_settings(settings)
    if not horizon_enabled(section.get("ENABLED")):
        return None
    return parse_horizon_points(str(section.get("POINTS", "")))
