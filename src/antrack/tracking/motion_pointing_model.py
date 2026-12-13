"""Read-only azimuth/elevation pointing analysis from qualified RF scans."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
import math

import numpy as np

from antrack.core.instruments.iq_sources import ESTIMATED_SCAN_CLOCKS
from antrack.core.telemetry import TelemetryEvent


_MIN_CELLS = 12
_MIN_AZ_SPAN_DEG = 180.0
_MIN_EL_SPAN_DEG = 35.0
_MAX_CONDITION = 150.0
_MATCH_RADIUS_DEG = 0.5
_MAX_SCANS_PER_CONTEXT = 1024
_MODEL_TERMS = (
    ("AZ zero", "Constant azimuth coordinate offset."),
    ("EL zero", "Constant elevation offset. Feed alignment can produce the same shift."),
    ("Cross-elevation collimation", "Constant cross-elevation offset of the RF beam."),
    ("AZ/EL non-orthogonality", "Cross-elevation component proportional to sine of elevation."),
    ("AZ axis tilt north", "Positive component tilts the AZ axis toward north."),
    ("AZ axis tilt east", "Positive component tilts the AZ axis toward east."),
    ("Gravity-like flexure", "Elevation component proportional to cosine of elevation."),
)


@dataclass(frozen=True, slots=True)
class PointingFinding:
    name: str
    value: float | None
    unit: str
    status: str
    detail: str


@dataclass(frozen=True, slots=True)
class PointingResidual:
    scan_id: str
    session_id: str
    target: str
    captured_at: datetime
    az_deg: float
    el_deg: float
    before_deg: float
    after_deg: float

    @property
    def sector_start_deg(self) -> int:
        return int(self.az_deg // 90) * 90


@dataclass(frozen=True, slots=True)
class PointingPreview:
    pointing_context: str
    rf_frequency_hz: int
    before_rmse_deg: float
    after_rmse_deg: float
    residuals: tuple[PointingResidual, ...]


@dataclass(frozen=True, slots=True)
class PointingValidation:
    scan_count: int
    session_count: int
    comparison: PointingPreview | None
    notes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PointingAnalysis:
    scan_count: int
    eligible_scan_count: int
    excluded_scan_count: int
    context_count: int
    azimuth_coverage_deg: float
    elevation_coverage_deg: float
    fit_rmse_deg: float | None
    rows: tuple[PointingFinding, ...]
    notes: tuple[str, ...]
    preview: PointingPreview | None = None
    validation: PointingValidation | None = None


@dataclass(frozen=True, slots=True)
class _Observation:
    context: tuple[str, int]
    captured_at: datetime
    session: str
    scan_id: str
    target: str
    az: float
    el: float
    delta_az: float
    delta_el: float
    approach_az: int | None
    approach_el: int | None

    @property
    def cell(self) -> tuple[int, int]:
        return round(self.az / 15.0) % 24, round(self.el / 10.0)


def _number(value: object) -> float | None:
    if type(value) in (int, float):
        try:
            if math.isfinite(value):
                return float(value)
        except OverflowError:
            pass
    return None


def _az_delta(actual: float, reference: float) -> float:
    return (actual - reference + 180.0) % 360.0 - 180.0


def _direction(value: object) -> int | None:
    return value if type(value) is int and abs(value) == 1 else None


def _observation(event: TelemetryEvent) -> tuple[_Observation | None, str | None]:
    payload = event.payload
    clock = payload.get("iq_time_source")
    if isinstance(clock, str) and "simulat" in clock.casefold():
        return None, "simulated"
    valid_iq_samples = payload.get("valid_iq_samples")
    if (
        not event.valid
        or payload.get("qualified_iq") is not True
        or not isinstance(clock, str) or not clock.strip()
        or clock in ESTIMATED_SCAN_CLOCKS
        or "replay" in clock.casefold()
        or type(valid_iq_samples) is not int or valid_iq_samples <= 0
        or payload.get("center_mode") != "tracking_relative"
    ):
        return None, "unqualified IQ or fixed-center scan"

    peak = payload.get("peak")
    quality = peak.get("fit_quality") if isinstance(peak, Mapping) else None
    count = payload.get("sample_count")
    if not isinstance(quality, Mapping) or quality.get("status") != "accepted" or type(count) is not int or count < 6:
        return None, "unresolved RF peak"

    context = payload.get("pointing_context")
    frequency = _number(payload.get("rf_frequency_hz"))
    target = payload.get("target_name")
    if not isinstance(context, str) or not context.strip() or frequency is None or frequency <= 0:
        return None, "missing pointing context or RF frequency"
    if not isinstance(target, str) or not target.strip():
        return None, "missing target identity"

    az = _number(peak.get("theoretical_az"))
    el = _number(peak.get("theoretical_el"))
    az_error = _number(peak.get("az_error_deg"))
    el_error = _number(peak.get("el_error_deg"))
    if az is None or el is None or az_error is None or el_error is None:
        return None, "missing pointing geometry"
    az_error = _az_delta(az_error, 0.0)
    if not 5.0 <= el <= 85.0 or max(abs(az_error), abs(el_error)) > 10.0:
        return None, "outside model geometry"

    return _Observation(
        (context, round(frequency)),
        event.measured_at or event.received_at,
        event.session_id,
        payload["scan_id"],
        target,
        az % 360.0,
        el,
        az_error,
        el_error,
        _direction(payload.get("approach_az")),
        _direction(payload.get("approach_el")),
    ), None


def _circular_span(angles: np.ndarray) -> float:
    if angles.size == 0:
        return 0.0
    ordered = np.sort(angles)
    return float(360.0 - np.diff(np.r_[ordered, ordered[0] + 360.0]).max())


def _design(az: np.ndarray, el: np.ndarray) -> np.ndarray:
    """Linear correction in cross-elevation and elevation with AZ clockwise from north.

    AZ axis tilt represents the horizontal displacement of the mount pole. The
    two tilt columns predict the additive command correction for a small
    rotation of that pole away from the zenith.
    """
    az, el = np.deg2rad(az), np.deg2rad(el)
    sa, ca, se, ce = np.sin(az), np.cos(az), np.sin(el), np.cos(el)
    zero, one = np.zeros(az.size), np.ones(az.size)
    cross_el = np.column_stack((ce, zero, one, se, se * sa, -se * ca, zero))
    elevation = np.column_stack((zero, one, zero, zero, ca, sa, ce))
    return np.stack((cross_el, elevation), axis=1)


def _least_squares(design: np.ndarray, data: np.ndarray, weights: np.ndarray) -> tuple | None:
    weighted = (design * weights[:, None, None]).reshape(-1, design.shape[-1])
    norm = np.linalg.norm(weighted, axis=0)
    if np.any(norm <= 1e-12):
        return None
    scaled = weighted / norm
    coefficients, _, rank, singular = np.linalg.lstsq(scaled, (data * weights[:, None]).ravel(), rcond=None)
    if rank < design.shape[-1] or singular[0] / singular[-1] > _MAX_CONDITION:
        return None
    return coefficients / norm, weighted


def _rmse(residual: np.ndarray, weights: np.ndarray) -> float:
    return float(np.sqrt(np.average(np.sum(residual ** 2, axis=1), weights=weights ** 2)))


@dataclass(frozen=True, slots=True)
class _GeometryFit:
    coefficients: np.ndarray
    uncertainty: np.ndarray
    held_out_offsets: np.ndarray


def _fit_geometry(
    az: np.ndarray, el: np.ndarray, offsets: np.ndarray, weights: np.ndarray, cell_count: int,
) -> tuple[_GeometryFit | None, float | None, str]:
    if cell_count < _MIN_CELLS or _circular_span(az) < _MIN_AZ_SPAN_DEG or np.ptp(el) < _MIN_EL_SPAN_DEG:
        return None, None, (
            "Need qualified peaks in at least 12 independent sky positions spanning "
            "180° in azimuth and 35° in elevation."
        )
    model = _design(az, el)
    fit = _least_squares(model, offsets, weights)
    if fit is None:
        return None, None, "Sky coverage does not separate the geometry terms."
    coefficients, weighted = fit

    # Hold out AZ quadrants to prevent repeated nearby points from validating
    # a model calibrated at the same sky positions.
    sectors = (az // 90).astype(int)
    fits = []
    held_out = np.empty_like(offsets)
    for sector in np.unique(sectors):
        test = sectors == sector
        train = ~test
        fold = _least_squares(model[train], offsets[train], weights[train])
        if fold is None:
            return None, None, "Need more elevation diversity in each azimuth sector."
        fits.append(fold[0])
        held_out[test] = model[test] @ fold[0]
    validation = _rmse(offsets - held_out, weights)
    baseline = _rmse(offsets, weights)
    if validation >= baseline * 0.90:
        return None, validation, "The model did not improve pointing residuals in held-out azimuth sectors."
    residual = (offsets - model @ coefficients) * weights[:, None]
    variance = float(np.sum(residual ** 2) / max(1, 2 * cell_count - coefficients.size))
    covariance_diagonal = np.diag(np.linalg.pinv(weighted.T @ weighted))
    fit_error = np.sqrt(np.maximum(0.0, variance * covariance_diagonal))
    sector_spread = np.max(np.abs(np.asarray(fits) - coefficients), axis=0)
    return _GeometryFit(coefficients, np.maximum(fit_error, sector_spread), held_out), validation, ""


def _paired_readings(rows: list[_Observation]) -> tuple[list[float], list[float], list[float]]:
    repeatability, backlash_az, backlash_el = [], [], []
    previous: dict[str, list[_Observation]] = {}
    for row in rows:
        candidates = previous.setdefault(row.target, [])
        for index in range(len(candidates) - 1, -1, -1):
            other = candidates[index]
            sky_distance = math.hypot(
                _az_delta(row.az, other.az) * math.cos(math.radians(row.el)),
                row.el - other.el,
            )
            if sky_distance > _MATCH_RADIUS_DEG:
                continue
            delta_az = row.delta_az - other.delta_az
            delta_el = row.delta_el - other.delta_el
            opposite_az = row.approach_az is not None and other.approach_az == -row.approach_az
            opposite_el = row.approach_el is not None and other.approach_el == -row.approach_el
            if opposite_az and row.approach_el is not None and other.approach_el == row.approach_el:
                backlash_az.append(delta_az * row.approach_az)
            elif opposite_el and row.approach_az is not None and other.approach_az == row.approach_az:
                backlash_el.append(delta_el * row.approach_el)
            elif not opposite_az and not opposite_el:
                repeatability.append(math.hypot(delta_az * math.cos(math.radians(row.el)), delta_el))
            else:
                continue
            candidates.pop(index)
            break
        else:
            candidates.append(row)
    return repeatability, backlash_az, backlash_el


def _periodic_signature(
    observations: list[_Observation], az: np.ndarray, el: np.ndarray, residual: np.ndarray,
) -> PointingFinding:
    name = "Position-linked periodic signature"
    session = np.array([scan.session for scan in observations])
    qualified = []
    for key in dict.fromkeys(reversed(session)):
        mask = session == key
        if np.unique((az[mask] / 20.0).astype(int)).size >= 12 and _circular_span(az[mask]) >= 240.0:
            qualified.append(mask)
        if len(qualified) == 2:
            break
    if len(qualified) < 2:
        return PointingFinding(
            name, None, "deg", "Needs evidence", "Need two broad, independent azimuth sweeps with qualified RF peaks.",
        )
    first, second = qualified
    for harmonic in (2, 3, 4):
        phase = np.deg2rad(az * harmonic)
        signals = np.column_stack((np.cos(phase), np.sin(phase))) * np.cos(np.deg2rad(el))[:, None]
        profiles = (
            np.linalg.lstsq(signals[first], residual[first], rcond=None)[0],
            np.linalg.lstsq(signals[second], residual[second], rcond=None)[0],
        )
        sizes = np.linalg.norm(profiles, axis=1)
        if sizes.min() < 0.05 or sizes.max() > 2.0 * sizes.min():
            continue
        if np.dot(*profiles) / np.prod(sizes) < math.cos(math.radians(35.0)):
            continue
        # A pattern seen in one session must predict residuals in the other.
        if not all(
            np.linalg.norm(residual[mask] - signals[mask] @ profile) < 0.8 * np.linalg.norm(residual[mask])
            for mask, profile in ((first, profiles[1]), (second, profiles[0]))
        ):
            continue
        return PointingFinding(
            name, float(sizes.mean()), "deg", "Repeatable pattern",
            f"AZ amplitude for a {360.0 / harmonic:g}° period across two sessions. Its mechanical source is unresolved.",
        )
    return PointingFinding(name, None, "deg", "No resolved pattern", "No replicated AZ harmonic at 180°, 120° or 90°.")


@dataclass(slots=True)
class _ScanEvidence:
    scans: set[tuple[str, str]]
    sessions: set[str]
    observations: list[_Observation]
    excluded: Counter[str]
    completed_count: int


def _scan_evidence(events: Iterable[TelemetryEvent]) -> _ScanEvidence:
    scans: set[tuple[str, str]] = set()
    sessions: set[str] = set()
    completed: dict[tuple[str, str], TelemetryEvent] = {}
    for event in events:
        sessions.add(event.session_id)
        if event.kind not in {"scan_measurement", "scan_result"}:
            continue
        scan_id = event.payload.get("scan_id")
        if not isinstance(scan_id, str) or not scan_id:
            continue
        key = event.session_id, scan_id
        scans.add(key)
        if event.kind == "scan_result" and (key not in completed or completed[key].sequence < event.sequence):
            completed[key] = event

    observations = []
    excluded = Counter()
    for event in completed.values():
        point, reason = _observation(event)
        if point is None:
            excluded[reason] += 1
        else:
            observations.append(point)
    observations.sort(key=lambda row: row.captured_at)
    return _ScanEvidence(scans, sessions, observations, excluded, len(completed))


def _scan_weights(rows: list[_Observation]) -> np.ndarray:
    cells = Counter(row.cell for row in rows)
    return np.array([1.0 / math.sqrt(cells[row.cell]) for row in rows])


def _scan_offsets(rows: list[_Observation]) -> np.ndarray:
    return np.column_stack((
        [row.delta_az * math.cos(math.radians(row.el)) for row in rows],
        [row.delta_el for row in rows],
    ))


def _compare_residuals(
    rows: list[_Observation], offsets: np.ndarray, residual: np.ndarray, weights: np.ndarray,
) -> PointingPreview:
    context, frequency = rows[0].context
    return PointingPreview(
        context, frequency, _rmse(offsets, weights), _rmse(residual, weights),
        tuple(
            PointingResidual(
                row.scan_id, row.session, row.target, row.captured_at, row.az, row.el,
                math.hypot(*before), math.hypot(*after),
            )
            for row, before, after in zip(rows, offsets, residual, strict=True)
        ),
    )


def _turn(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _training_envelopes(rows: list[_Observation]) -> Iterable[tuple[float, tuple[tuple[float, float], ...]]]:
    """Build the measured envelopes by unwrapping AZ at the largest unsampled gap."""
    az = sorted({row.az for row in rows})
    gaps = [second - first for first, second in zip(az, (*az[1:], az[0] + 360))]
    largest = max(gaps)

    def boundary(points: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
        edge: list[tuple[float, float]] = []
        for point in points:
            while len(edge) >= 2 and _turn(edge[-2], edge[-1], point) <= 0:
                edge.pop()
            edge.append(point)
        return edge[:-1]

    for index, gap in enumerate(gaps):
        if math.isclose(gap, largest, rel_tol=0.0, abs_tol=1e-8):
            origin = az[(index + 1) % len(az)]
            points = sorted({((row.az - origin) % 360, row.el) for row in rows})
            envelope = boundary(points) + boundary(reversed(points))
            if len(envelope) >= 3:
                yield origin, (*envelope, envelope[0])


def _inside_envelope(row: _Observation, origin: float, envelope: tuple[tuple[float, float], ...]) -> bool:
    point = ((row.az - origin) % 360, row.el)
    return all(_turn(a, b, point) >= -1e-8 for a, b in zip(envelope, envelope[1:]))


def _validate_independent(
    events: Iterable[TelemetryEvent], training: _ScanEvidence,
    selected: list[_Observation], fit: _GeometryFit | None,
) -> PointingValidation:
    check = _scan_evidence(events)
    scan_count, session_count = len(check.scans), len(check.sessions)
    if training.sessions & check.sessions or (
        {scan_id for _, scan_id in training.scans} & {scan_id for _, scan_id in check.scans}
    ):
        return PointingValidation(scan_count, session_count, None, (
            "Validation and training share a session or scan ID. Choose separate recordings.",
        ))
    if fit is None:
        return PointingValidation(scan_count, session_count, None, (
            "A training fit that passes the held-out azimuth-sector check is required.",
        ))
    envelopes = tuple(_training_envelopes(selected))
    context = selected[0].context
    usable = []
    rejected = check.excluded
    if incomplete := scan_count - check.completed_count:
        rejected["missing completed scan"] += incomplete
    for row in check.observations:
        if row.context != context:
            rejected["different pointing context or RF frequency"] += 1
            continue
        if not any(_inside_envelope(row, origin, boundary) for origin, boundary in envelopes):
            rejected["outside the measured training sky envelope"] += 1
            continue
        usable.append(row)
    if len(usable) > _MAX_SCANS_PER_CONTEXT:
        rejected["older usable scan beyond the analysis limit"] = len(usable) - _MAX_SCANS_PER_CONTEXT
        usable = usable[-_MAX_SCANS_PER_CONTEXT:]
    notes = []
    if rejected:
        notes.append("Excluded scans include " + ", ".join(f"{count} {reason}" for reason, count in rejected.items()) + ".")
    if not usable:
        return PointingValidation(scan_count, session_count, None, (
            "No compatible validation scans within the measured training sky envelope.", *notes,
        ))
    az = np.array([row.az for row in usable])
    el = np.array([row.el for row in usable])
    offsets = _scan_offsets(usable)
    residual = offsets - _design(az, el) @ fit.coefficients
    comparison = _compare_residuals(usable, offsets, residual, _scan_weights(usable))
    return PointingValidation(scan_count, session_count, comparison, tuple(notes))


def analyze_pointing(
    events: Iterable[TelemetryEvent], *, validation_events: Iterable[TelemetryEvent] | None = None,
) -> PointingAnalysis:
    """Analyze the latest comparable RF setup and optionally evaluate separate sessions."""
    evidence = _scan_evidence(events)
    observations = evidence.observations
    contexts = {row.context for row in observations}
    context = observations[-1].context if observations else None
    selected = [row for row in observations if row.context == context][-_MAX_SCANS_PER_CONTEXT:]

    az = np.array([row.az for row in selected])
    el = np.array([row.el for row in selected])
    az_span = _circular_span(az)
    el_span = float(np.ptp(el)) if el.size else 0.0
    cells = {row.cell for row in selected}
    weights = _scan_weights(selected)
    offsets = _scan_offsets(selected)
    fit, rmse, reason = _fit_geometry(az, el, offsets, weights, len(cells))
    findings = []
    for index, (name, detail) in enumerate(_MODEL_TERMS):
        if fit is None:
            findings.append(PointingFinding(name, None, "deg", "Needs evidence", reason))
        else:
            value = float(fit.coefficients[index])
            if abs(value) <= max(0.01, 2.0 * fit.uncertainty[index]):
                findings.append(PointingFinding(name, None, "deg", "Unresolved term", "The coefficient is smaller than its resolution or varies across sectors."))
            else:
                findings.append(PointingFinding(name, value, "deg", "Exploratory", detail))

    repeated, az_pairs, el_pairs = _paired_readings(selected)
    if len(repeated) >= 3:
        findings.append(PointingFinding(
            "Repeatability", float(np.median(repeated)), "deg", "Observed",
            f"Median separation of {len(repeated)} pairs of peaks for the same target within {_MATCH_RADIUS_DEG:g}°.",
        ))
    else:
        findings.append(PointingFinding(
            "Repeatability", None, "deg", "Needs evidence", "Repeat qualified scans of the same target at similar pointing.",
        ))
    for axis, pairs in (("AZ", az_pairs), ("EL", el_pairs)):
        value = abs(float(np.median(pairs))) if len(pairs) >= 3 else None
        detail = (
            f"Median signed difference across {len(pairs)} controlled opposite-approach pairs."
            if value is not None else "Repeat scans with controlled opposite approaches on this axis and keep the other axis direction fixed."
        )
        findings.append(PointingFinding(f"{axis} backlash", value, "deg", "Exploratory" if value is not None else "Needs evidence", detail))

    preview = None
    if fit is not None:
        residual = offsets - _design(az, el) @ fit.coefficients
        findings.append(_periodic_signature(selected, az, el, residual[:, 0]))
        held_out_residual = offsets - fit.held_out_offsets
        preview = _compare_residuals(selected, offsets, held_out_residual, weights)
    else:
        findings.append(PointingFinding(
            "Position-linked periodic signature", None, "deg", "Needs evidence",
            "Need a qualified geometry fit and independent repeated sweeps before testing residual patterns.",
        ))
    findings.append(PointingFinding(
        "Electrical periodic signature", None, "", "Needs evidence",
        "Correlate time-based residuals with synchronized drive or electrical measurements at different speeds.",
    ))
    notes = [
        "Coefficients describe additive pointing corrections for this RF setup. Correlated physical causes need independent checks."
    ]
    if legacy := len(evidence.scans) - evidence.completed_count:
        notes.append(f"{legacy} scans have point records only. A qualified result is required for pointing analysis.")
    if evidence.excluded:
        notes.append(
            "Excluded scan results include "
            + ", ".join(f"{count} {reason}" for reason, count in evidence.excluded.items()) + "."
        )
    if len(contexts) > 1:
        notes.append("Only the latest comparable antenna/site/calibration frame and RF tuning are analyzed together.")
    validation = (
        _validate_independent(validation_events, evidence, selected, fit)
        if validation_events is not None else None
    )
    return PointingAnalysis(
        len(evidence.scans), len(selected), len(evidence.scans) - len(selected), len(contexts),
        az_span, el_span, rmse, tuple(findings), tuple(notes), preview, validation,
    )
