"""Measurement records shared by scan journals and solar result exports."""

from __future__ import annotations

from hashlib import sha256
import json
from math import isfinite
from pathlib import Path

from antrack.core.instruments.iq_sources import ESTIMATED_SCAN_CLOCKS


def _number(value) -> float | None:
    return float(value) if type(value) in (int, float) and isfinite(value) else None


def pointing_context(observer, axis_client) -> str | None:
    """Identify a comparable pointing frame across application sessions."""
    position = tuple(_number(getattr(observer, key, None)) for key in ("latitude", "longitude", "altitude"))
    offsets = tuple(_number(getattr(axis_client, key, None)) for key in ("az_position_offset", "el_position_offset"))
    backend = getattr(axis_client, "backend_name", None)
    config = getattr(getattr(axis_client, "backend", None), "config", None)
    if not isinstance(backend, str) or not backend or config is None or None in (*position, *offsets):
        return None
    keys = ("host", "port", "udp_port", "comport", "baudrate", "az_slave_address", "el_slave_address")
    endpoint = {key: value for key in keys if type(value := getattr(config, key, None)) in (str, int)}
    if not endpoint:
        return None
    identity = json.dumps([backend, endpoint, position, offsets], sort_keys=True, separators=(",", ":"))
    return sha256(identity.encode("utf-8")).hexdigest()


def point_approach(before: dict | None, after: dict, *, az_tolerance: float, el_tolerance: float) -> dict:
    """Describe the observed net move into a point, using the mechanical frame."""
    if before is None:
        return {}
    before_az, before_el = before.get("mechanical_az_deg"), before.get("mechanical_el_deg")
    after_az, after_el = after.get("mechanical_az_deg"), after.get("mechanical_el_deg")
    if any(_number(value) is None for value in (before_az, before_el, after_az, after_el)):
        return {}
    delta_az = (after_az - before_az + 180.0) % 360.0 - 180.0
    delta_el = after_el - before_el
    return {
        "basis": "net_mechanical_position_change",
        "start_monotonic_s": before.get("sample_monotonic_s"),
        "az": (1 if delta_az > 0 else -1) if az_tolerance < abs(delta_az) < 180.0 else None,
        "el": (1 if delta_el > 0 else -1) if abs(delta_el) > el_tolerance else None,
        "delta_az_deg": delta_az,
        "delta_el_deg": delta_el,
    }


def scan_point_record(sample: dict, *, scan_id: str | None, index: int, metric: str, unit: str) -> dict:
    iq = sample.get("iq_evidence") or {}
    last_pose = iq.get("last_pose") or {}
    settled = _number(sample.get("settled_monotonic_s"))
    started = _number(iq.get("started_monotonic"))
    ended = _number(iq.get("ended_monotonic"))
    final_position_time = _number(last_pose.get("sample_monotonic_s"))
    actual_az = _number(last_pose.get("az_deg"))
    actual_el = _number(last_pose.get("el_deg"))
    reference_az = _number(last_pose.get("theoretical_az_deg"))
    reference_el = _number(last_pose.get("theoretical_el_deg"))
    valid_count = iq.get("sample_count")
    windows = iq.get("fft_windows")
    time_source = iq.get("time_source")
    signal = _number(sample.get("value"))
    qualified = (
        None not in (settled, started, ended, final_position_time, actual_az, actual_el, signal)
        and settled <= started < ended <= final_position_time
        and type(valid_count) is int and valid_count > 0
        and type(windows) is int and windows >= 3
        and isinstance(time_source, str) and bool(time_source) and time_source not in ESTIMATED_SCAN_CLOCKS
    )
    approach = iq.get("approach") or {}
    return {
        "point_id": f"{scan_id}:{index}" if scan_id else None,
        "sample_index": index,
        "phase": sample.get("phase"),
        "requested_metric": metric,
        "unit": unit,
        "value": signal,
        "status": sample.get("status", "measured"),
        "attempts": sample.get("attempts", 1),
        "failure": sample.get("failure"),
        "target_az_deg": _number(sample.get("az")),
        "target_el_deg": _number(sample.get("el")),
        "pre_measurement_actual_az_deg": _number(sample.get("actual_az")),
        "pre_measurement_actual_el_deg": _number(sample.get("actual_el")),
        "actual_az_deg": actual_az,
        "actual_el_deg": actual_el,
        "theoretical_az_deg": reference_az if reference_az is not None else _number(
            sample.get("theoretical_az_live", sample.get("theoretical_az"))
        ),
        "theoretical_el_deg": reference_el if reference_el is not None else _number(
            sample.get("theoretical_el_live", sample.get("theoretical_el"))
        ),
        "settled_monotonic_s": settled,
        "integration_started_monotonic_s": started,
        "integration_ended_monotonic_s": ended,
        "iq_time_source": time_source,
        "valid_iq_samples": valid_count if qualified else None,
        "qualified_iq": qualified,
        "time_basis": "iq_capture_monotonic" if qualified else "point_completion_wall_clock",
        "approach_az": approach.get("az"),
        "approach_el": approach.get("el"),
        "approach_evidence": approach,
        "pose_evidence": sample.get("pose_evidence"),
        "iq_evidence": sample.get("iq_evidence"),
        "completed_at_unix_s": _number(sample.get("timestamp")),
    }


def scan_result_record(
    result: dict, *, scan_id: str | None, context: dict, metric: str, unit: str,
) -> dict:
    samples = result.get("samples") or ()
    lost_count = len(result.get("lost_points") or ())
    sources = set()
    qualified_count = valid_iq_samples = 0
    for index, sample in enumerate(samples, 1):
        point = scan_point_record(sample, scan_id=scan_id, index=index, metric=metric, unit=unit)
        if isinstance(point["iq_time_source"], str) and point["iq_time_source"]:
            sources.add(point["iq_time_source"])
        if point["qualified_iq"]:
            qualified_count += 1
            valid_iq_samples += point["valid_iq_samples"]
    qualified = bool(samples) and not lost_count and len(sources) == 1 and qualified_count == len(samples)
    peak = result.get("peak_estimate") or {}
    summary = {
        "scan_id": scan_id,
        **context,
        "strategy": result.get("strategy"),
        "center_mode": (result.get("config") or {}).get("center_mode"),
        "requested_metric": metric,
        "unit": unit,
        "sample_count": len(samples),
        "lost_count": lost_count,
        "qualified_iq": qualified,
        "iq_time_source": next(iter(sources), None) if len(sources) == 1 else None,
        "valid_iq_samples": valid_iq_samples if qualified else None,
        "completed_at_unix_s": _number(result.get("completed_at")),
        "peak": {key: peak.get(key) for key in (
            "az", "el", "value", "theoretical_az", "theoretical_el",
            "az_error_deg", "el_error_deg", "method", "fit_quality",
        )},
    }
    if (solar_beam := result.get("solar_beam")) is not None:
        summary["solar_beam"] = solar_beam
    return summary


def write_solar_result(path: Path, summary: dict, samples: list[dict]) -> Path:
    """Write a new result file without replacing a previous export."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as handle:
        try:
            records = [
                scan_point_record(
                    sample, scan_id=summary["scan_id"], index=index,
                    metric=summary["requested_metric"], unit=summary["unit"],
                )
                for index, sample in enumerate(samples, 1)
            ]
            json.dump(
                {"version": 1, "kind": "solar_calibration", "result": summary, "samples": records},
                handle, indent=2, allow_nan=False,
            )
            handle.write("\n")
            handle.flush()
        except Exception:
            handle.close()
            path.unlink(missing_ok=True)
            raise
    return path
