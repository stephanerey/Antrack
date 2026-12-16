"""Scan orchestration driven by ThreadManager-compatible background execution."""

from __future__ import annotations

import csv
import inspect
import logging
import math
import threading
import time
from copy import deepcopy
from pathlib import Path
from typing import Callable, Optional

from PyQt5.QtCore import QObject, pyqtSignal, pyqtSlot

from antrack.core.instruments.scan_measurement import RETRYABLE_SCAN_READ_ERRORS, ScanAcquisitionError
from antrack.tracking.scan_cross import generate_cross_points, generate_elevation_cut
from antrack.tracking.scan_grid import generate_grid_elevation_refinement, generate_grid_points
from antrack.tracking.scan_peak import (
    build_raster_heatmap,
    estimate_cross_peak,
    estimate_cut_peak,
    estimate_grid_peak,
)
from antrack.tracking.scan_results import make_scan_result, make_scan_sample, scan_result_points
from antrack.tracking.scan_spiral import generate_spiral_points, spiral_samples_to_grid
from antrack.tracking.solar_beam import fit_solar_beam


_MAX_POINT_ATTEMPTS = 3


class _ScanPointError(RuntimeError):
    code = "invalid_measurement"


class ScanSession(QObject):
    """Coordinate antenna moves and SDR measurements for a scan strategy."""

    progress_updated = pyqtSignal(dict)
    point_measured = pyqtSignal(dict)
    completed = pyqtSignal(dict)
    state_changed = pyqtSignal(str)
    error = pyqtSignal(str)
    _run_event = pyqtSignal(int, str, object)

    def __init__(
        self,
        *,
        thread_manager=None,
        move_to: Optional[Callable[[float, float], None]] = None,
        measure: Optional[Callable[[dict], float | dict]] = None,
        wait_for_settle: Optional[Callable[..., dict | None]] = None,
        center_provider: Optional[Callable[[], object]] = None,
        telemetry_provider: Optional[Callable[[], object]] = None,
        logger: Optional[logging.Logger] = None,
        export_dir: Optional[Path] = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.thread_manager = thread_manager
        self.move_to = move_to
        self.measure = measure
        self.wait_for_settle = wait_for_settle
        self.center_provider = center_provider
        self.telemetry_provider = telemetry_provider
        self.logger = logger or logging.getLogger("ScanSession")
        self.export_dir = export_dir
        self._thread_name = "ScanSession"
        self._pause_event = threading.Event()
        self._pause_event.set()
        self._stop_event = threading.Event()
        self._run_generation = 0
        self._active = False
        self._latest_result = None
        self.latest_failure: dict | None = None
        self._run_event.connect(self._deliver_run_event)

    @property
    def latest_result(self):
        return self._latest_result

    def start(self, config: dict) -> None:
        # Private values can bind this run to live controllers and an SDR stream.
        config = {key: value if key.startswith("_scan_") else deepcopy(value) for key, value in config.items()}
        self._run_generation += 1
        run_id = self._run_generation
        config["_scan_run_id"] = run_id
        config["_scan_cancelled"] = lambda: not self.accepts_run(run_id)
        self.latest_failure = None
        self._active = True
        self._pause_event.set()
        self._stop_event.clear()
        self.state_changed.emit("running")
        thread_name = f"{self._thread_name}-{run_id}"
        try:
            if self.thread_manager is not None:
                self.thread_manager.start_thread(thread_name, self._run, config)
            else:
                thread = threading.Thread(target=self._run, args=(config,), name=thread_name, daemon=True)
                thread.start()
        except Exception as exc:
            self._report_failure(run_id, exc)

    def pause(self) -> None:
        if self._active:
            self._pause_event.clear()
            self.state_changed.emit("paused")

    def resume(self) -> None:
        if self._active:
            self._pause_event.set()
            self.state_changed.emit("running")

    def stop(self) -> None:
        self._run_generation += 1
        self._active = False
        self._stop_event.set()
        self._pause_event.set()
        # The worker can be waiting for a queued motion request on this thread.
        # Invalidate it without blocking the UI or letting it reuse a new run's thread.
        self.state_changed.emit("stopped")

    def is_running(self) -> bool:
        return self._active

    def accepts_run(self, run_id: int | None) -> bool:
        """Check whether a worker or queued UI request still belongs to this run."""
        return not self._stop_event.is_set() and (run_id is None or run_id == self._run_generation)

    @pyqtSlot(int, str, object)
    def _deliver_run_event(self, run_id: int, kind: str, payload: object) -> None:
        # A worker can enqueue a valid event immediately before Stop or a new scan.
        # Check again on the owning thread before that event can affect the UI.
        if not self.accepts_run(run_id):
            return
        if kind == "progress":
            self.progress_updated.emit(payload)
        elif kind == "point":
            self.point_measured.emit(payload)
        elif kind == "completed":
            self._latest_result = payload
            self.completed.emit(payload)
        elif kind == "error":
            self.latest_failure = payload
            self.error.emit(payload["message"])
        elif kind == "state":
            self._active = False
            self.state_changed.emit(payload)

    def _report_failure(self, run_id: int, exc: Exception) -> None:
        if self.accepts_run(run_id):
            self.logger.exception("Scan session failed: %s", exc)
            code = getattr(exc, "code", "timeout" if isinstance(exc, TimeoutError) else "error")
            self._run_event.emit(run_id, "error", {"code": str(code), "message": str(exc)})
            self._run_event.emit(run_id, "state", "error")

    def export_csv(self, samples: list[dict], path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(
                handle,
                fieldnames=[
                    "az",
                    "el",
                    "value",
                    "timestamp",
                    "phase",
                    "theoretical_az",
                    "theoretical_el",
                    "offset_az",
                    "offset_el",
                    "iq_time_source",
                    "status",
                    "attempts",
                    "failure_code",
                    "failure_message",
                ],
            )
            writer.writeheader()
            for sample in samples:
                writer.writerow(
                    {
                        "az": sample.get("az"),
                        "el": sample.get("el"),
                        "value": sample.get("value"),
                        "timestamp": sample.get("timestamp"),
                        "phase": sample.get("phase"),
                        "theoretical_az": sample.get("theoretical_az"),
                        "theoretical_el": sample.get("theoretical_el"),
                        "offset_az": sample.get("offset_az"),
                        "offset_el": sample.get("offset_el"),
                        "iq_time_source": (sample.get("iq_evidence") or {}).get("time_source"),
                        "status": sample.get("status", "measured"),
                        "attempts": sample.get("attempts", 1),
                        "failure_code": (sample.get("failure") or {}).get("code"),
                        "failure_message": (sample.get("failure") or {}).get("message"),
                    }
                )
        return path

    def _require_current_run(self, run_id: int) -> None:
        if not self.accepts_run(run_id):
            raise InterruptedError("Scan stop requested.")

    def _wait_if_paused_or_stopped(self, run_id: int) -> None:
        while not self._pause_event.wait(timeout=0.05):
            self._require_current_run(run_id)
        self._require_current_run(run_id)

    @staticmethod
    def _uses_dynamic_center(config: dict) -> bool:
        mode = str(config.get("center_mode", "")).strip().lower()
        return bool(config.get("follow_theoretical_center")) or mode in {
            "dynamic",
            "follow",
            "orbit",
            "theoretical",
            "tracking",
            "tracking_relative",
        }

    @staticmethod
    def _coerce_center(value: object, fallback_az: float, fallback_el: float) -> tuple[float, float]:
        if isinstance(value, dict):
            az = value.get("az", value.get("az_deg", value.get("az_set", fallback_az)))
            el = value.get("el", value.get("el_deg", value.get("el_set", fallback_el)))
            return float(az), float(el)
        if isinstance(value, (tuple, list)) and len(value) >= 2:
            return float(value[0]), float(value[1])
        return float(fallback_az), float(fallback_el)

    def _current_theoretical_center(self, config: dict, fallback_az: float, fallback_el: float) -> tuple[float, float]:
        if not self._uses_dynamic_center(config) or self.center_provider is None:
            return float(fallback_az), float(fallback_el)
        try:
            return self._coerce_center(self.center_provider(), fallback_az, fallback_el)
        except Exception as exc:
            self.logger.warning("Unable to read dynamic scan center: %s", exc)
            return float(fallback_az), float(fallback_el)

    def _materialize_point(self, point: dict, config: dict) -> dict:
        fallback_az = float(config.get("center_az_deg", point.get("az", 0.0)))
        fallback_el = float(config.get("center_el_deg", point.get("el", 0.0)))
        theoretical_az, theoretical_el = self._current_theoretical_center(config, fallback_az, fallback_el)
        materialized = dict(point)
        if self._uses_dynamic_center(config) and "relative_az_deg" in point and "relative_el_deg" in point:
            materialized["az"] = theoretical_az + float(point["relative_az_deg"])
            materialized["el"] = theoretical_el + float(point["relative_el_deg"])
        materialized["theoretical_az"] = theoretical_az
        materialized["theoretical_el"] = theoretical_el
        return materialized

    def _telemetry_snapshot(self) -> dict:
        if self.telemetry_provider is None:
            return {}
        try:
            snapshot = self.telemetry_provider()
        except Exception as exc:
            self.logger.debug("Unable to read scan telemetry snapshot: %s", exc)
            return {}
        if not isinstance(snapshot, dict):
            return {}
        return dict(snapshot)

    @staticmethod
    def _signed_az_delta_deg(value_deg: float, reference_deg: float) -> float:
        return float(((float(value_deg) - float(reference_deg) + 180.0) % 360.0) - 180.0)

    def _settle_point(self, point: dict, config: dict, settle_s: float, progress: dict) -> dict | None:
        if self.wait_for_settle is None:
            time.sleep(settle_s)
            return None
        run_id = progress["_scan_run_id"]
        self._run_event.emit(run_id, "progress", {**progress, "stage": "settle"})
        self._require_current_run(run_id)
        try:
            return self.wait_for_settle(point=point, config=config, settle_s=settle_s)
        except TypeError:
            try:
                signature = inspect.signature(self.wait_for_settle)
                signature.bind_partial(point=point, config=config, settle_s=settle_s)
            except Exception:
                return self.wait_for_settle(float(point["az"]), float(point["el"]), settle_s)
            raise

    def _measure_point(self, point: dict, config: dict) -> dict:
        run_id = int(config.get("_scan_run_id", self._run_generation))
        self._wait_if_paused_or_stopped(run_id)
        point = self._materialize_point(point, config)
        az = float(point["az"])
        el = float(point["el"])
        current = int(config.get("_progress_current", 0))
        total = int(config.get("_progress_total", 0))
        progress = {"current": current, "total": total, "point": dict(point), "_scan_run_id": run_id}
        move_progress = {**progress, "stage": "move"}
        if planned_segment := config.get("_progress_plan"):
            move_progress["planned_segment"] = planned_segment
        self._run_event.emit(run_id, "progress", move_progress)
        self.logger.debug(
            "[ScanPoint] idx=%d/%d target_az=%.3f target_el=%.3f theo_az=%.3f theo_el=%.3f offset_az=%.3f offset_el=%.3f phase=move",
            current,
            total,
            az,
            el,
            float(point.get("theoretical_az", az)),
            float(point.get("theoretical_el", el)),
            float(point.get("relative_az_deg", point.get("offset_az", 0.0))),
            float(point.get("relative_el_deg", point.get("offset_el", 0.0))),
        )
        if self.move_to is not None:
            self._require_current_run(run_id)
            try:
                self.move_to(point=point, config=config)
            except TypeError as exc:
                try:
                    signature = inspect.signature(self.move_to)
                    signature.bind_partial(point=point, config=config)
                except Exception:
                    self.move_to(az, el)
                else:
                    raise exc
        self._require_current_run(run_id)
        settle_s = float(config.get("settle_s", 0.2))
        if self.measure is None:
            raise RuntimeError("No measure callback configured for ScanSession.")

        failure = None
        pose_retry_used = False
        for attempt in range(1, _MAX_POINT_ATTEMPTS + 1):
            pose_evidence = self._settle_point(point, config, settle_s, progress)
            settled_monotonic_s = time.monotonic()
            self._require_current_run(run_id)
            config["_scan_settled_monotonic_s"] = settled_monotonic_s
            config["_scan_pose_evidence"] = pose_evidence
            self._run_event.emit(run_id, "progress", {**progress, "stage": "measure", "attempt": attempt})
            self._require_current_run(run_id)
            telemetry = self._telemetry_snapshot()
            self._require_current_run(run_id)
            try:
                measurement = self.measure(config)
            except Exception as exc:
                code = getattr(exc, "code", None)
                read_failure = isinstance(exc, ScanAcquisitionError) and code in RETRYABLE_SCAN_READ_ERRORS
                if read_failure and attempt == _MAX_POINT_ATTEMPTS:
                    failure = {"code": code, "message": str(exc)}
                    measurement = None
                    self.logger.warning("Scan point %d/%d lost after %d attempts: %s", current, total, attempt, exc)
                    break
                retry_pose = (code == "pose_stale" and self.wait_for_settle is not None
                              and not pose_retry_used and attempt < _MAX_POINT_ATTEMPTS)
                if not (read_failure or retry_pose):
                    raise
                pose_retry_used |= retry_pose
                self._wait_if_paused_or_stopped(run_id)
                config["_scan_retry_not_before_monotonic_s"] = time.monotonic()
                config.pop("_scan_settled_monotonic_s")
                config.pop("_scan_pose_evidence")
                self.logger.warning(
                    "Settling again before retrying scan point %d/%d after attempt %d: %s", current, total, attempt, exc,
                )
            else:
                break

        self._require_current_run(run_id)
        requested_offset_az = float(point.get("relative_az_deg", point.get("offset_az", 0.0)))
        requested_offset_el = float(point.get("relative_el_deg", point.get("offset_el", 0.0)))
        actual_offset_az = None
        actual_offset_el = None
        offset_error_az = None
        offset_error_el = None
        actual_az = telemetry.get("actual_az")
        actual_el = telemetry.get("actual_el")
        theoretical_az_live = telemetry.get("theoretical_az_live", point.get("theoretical_az"))
        theoretical_el_live = telemetry.get("theoretical_el_live", point.get("theoretical_el"))
        if all(isinstance(value, (int, float)) for value in (actual_az, theoretical_az_live)):
            actual_offset_az = self._signed_az_delta_deg(float(actual_az), float(theoretical_az_live))
            offset_error_az = float(actual_offset_az) - requested_offset_az
        if all(isinstance(value, (int, float)) for value in (actual_el, theoretical_el_live)):
            actual_offset_el = float(actual_el) - float(theoretical_el_live)
            offset_error_el = float(actual_offset_el) - requested_offset_el
        self.logger.debug(
            "[ScanPoint] idx=%d/%d target_az=%.3f target_el=%.3f theo_az=%.3f theo_el=%.3f offset_az=%.3f offset_el=%.3f actual_az=%s actual_el=%s set_az=%s set_el=%s actual_offset_az=%s actual_offset_el=%s offset_error_az=%s offset_error_el=%s phase=accepted_pose",
            current,
            total,
            az,
            el,
            float(point.get("theoretical_az", az)),
            float(point.get("theoretical_el", el)),
            float(point.get("relative_az_deg", point.get("offset_az", 0.0))),
            float(point.get("relative_el_deg", point.get("offset_el", 0.0))),
            telemetry.get("actual_az"),
            telemetry.get("actual_el"),
            telemetry.get("set_az"),
            telemetry.get("set_el"),
            actual_offset_az,
            actual_offset_el,
            offset_error_az,
            offset_error_el,
        )
        iq_evidence = None
        if failure is not None:
            value = None
        elif isinstance(measurement, dict):
            iq_evidence = dict(measurement)
            value = float(iq_evidence.pop("value"))
            if iq_evidence.get("started_monotonic") is not None:
                iq_start = float(iq_evidence["started_monotonic"])
                if not math.isfinite(iq_start) or iq_start < settled_monotonic_s:
                    raise _ScanPointError("The IQ measurement started before the antenna settled.")
        else:
            value = float(measurement)
        if value is not None and not math.isfinite(value):
            raise _ScanPointError("The SDR did not return a finite measurement.")
        sample = make_scan_sample(
            point,
            value,
            theoretical_az_deg=float(point.get("theoretical_az", config.get("center_az_deg", az))),
            theoretical_el_deg=float(point.get("theoretical_el", config.get("center_el_deg", el))),
        )
        sample.update(telemetry)
        sample["requested_offset_az"] = requested_offset_az
        sample["requested_offset_el"] = requested_offset_el
        sample["actual_offset_az"] = actual_offset_az
        sample["actual_offset_el"] = actual_offset_el
        sample["offset_error_az"] = offset_error_az
        sample["offset_error_el"] = offset_error_el
        sample["_scan_run_id"] = run_id
        if current > 0:
            sample["point_index"] = current
        if failure is not None:
            sample.update(status="lost", failure=failure, attempts=attempt)
        elif attempt > 1:
            sample["attempts"] = attempt
        sample["settled_monotonic_s"] = settled_monotonic_s
        if isinstance(pose_evidence, dict):
            sample["pose_evidence"] = dict(pose_evidence)
        if iq_evidence is not None:
            sample["iq_evidence"] = iq_evidence
        self._require_current_run(run_id)
        self._run_event.emit(run_id, "point", sample)
        self.logger.debug(
            "[ScanPoint] idx=%d/%d value=%s target_az=%.3f target_el=%.3f theo_az=%.3f theo_el=%.3f offset_az=%.3f offset_el=%.3f actual_az=%s actual_el=%s actual_offset_az=%s actual_offset_el=%s offset_error_az=%s offset_error_el=%s",
            current,
            total,
            value,
            az,
            el,
            float(point.get("theoretical_az", az)),
            float(point.get("theoretical_el", el)),
            float(point.get("relative_az_deg", point.get("offset_az", 0.0))),
            float(point.get("relative_el_deg", point.get("offset_el", 0.0))),
            telemetry.get("actual_az"),
            telemetry.get("actual_el"),
            actual_offset_az,
            actual_offset_el,
            offset_error_az,
            offset_error_el,
        )
        self._run_event.emit(run_id, "progress", {**progress, "point": sample, "stage": "lost" if failure else "done"})
        return sample

    def _measure_scan_points(
        self,
        points: list[dict],
        config: dict,
        samples: list[dict],
        *,
        total: int,
        announce_plan: bool = False,
    ) -> None:
        for index, point in enumerate(points, start=1):
            point_config = {
                **config,
                "_progress_current": len(samples) + 1,
                "_progress_total": total,
            }
            if index == 1 and announce_plan:
                point_config["_progress_plan"] = points
            samples.append(self._measure_point(point, point_config))
        self._require_current_run(int(config.get("_scan_run_id", self._run_generation)))

    def _run_grid(self, config: dict, center_az: float, center_el: float) -> dict:
        span_az = float(config.get("span_az_deg", config.get("span_deg", 2.0)))
        span_el = float(config.get("span_el_deg", config.get("span_deg", 2.0)))
        step = float(config.get("step_deg", 0.5))
        order = str(config.get("order", "zigzag"))
        relative = self._uses_dynamic_center(config)
        method = str(config.get("peak_estimator", "auto")).strip().lower()
        points = generate_grid_points(center_az, center_el, span_az, span_el, step, order=order)
        nominal_refinement = generate_grid_elevation_refinement(
            center_az, center_el, span_el, step, peak_az_offset_deg=0.0, peak_el_offset_deg=0.0,
        )
        samples: list[dict] = []
        self._measure_scan_points(points, config, samples, total=len(points) + len(nominal_refinement))
        raster_samples = list(samples)

        coarse_peak = estimate_grid_peak(raster_samples, relative=relative, method=method)
        refinement_points: list[dict] = []
        if coarse_peak is not None:
            peak_az_offset = coarse_peak["az_error_deg"] if relative else coarse_peak["az"] - center_az
            peak_el_offset = coarse_peak["el_error_deg"] if relative else coarse_peak["el"] - center_el
            refinement_points = generate_grid_elevation_refinement(
                center_az,
                center_el,
                span_el,
                step,
                peak_az_offset_deg=peak_az_offset,
                peak_el_offset_deg=peak_el_offset,
            )
        self._measure_scan_points(
            refinement_points,
            config,
            samples,
            total=len(raster_samples) + len(refinement_points),
            announce_plan=True,
        )
        elevation_samples = samples[len(raster_samples):]
        result = make_scan_result(
            strategy="grid",
            samples=samples,
            center_az_deg=center_az,
            center_el_deg=center_el,
            peak_estimate=(
                estimate_grid_peak(raster_samples, elevation_samples, relative=relative, method=method)
                if elevation_samples else coarse_peak
            ),
        )
        result.update(
            raster_samples=[point for point in raster_samples if point.get("value") is not None],
            elevation_samples=[point for point in elevation_samples if point.get("value") is not None],
            heatmap=build_raster_heatmap(raster_samples, relative=relative),
            refinement_az_deg=(
                refinement_points[0]["relative_az_deg" if relative else "az"] if refinement_points else None
            ),
        )
        return result

    def _run_cross(self, config: dict, center_az: float, center_el: float) -> dict:
        curves = generate_cross_points(
            center_az, center_el, float(config.get("span_deg", 2.0)), float(config.get("step_deg", 0.5)),
        )
        total = len(curves["azimuth"]) + len(curves["elevation"])
        samples: list[dict] = []
        self._measure_scan_points(curves["azimuth"], config, samples, total=total)
        az_samples = list(samples)
        relative = self._uses_dynamic_center(config)
        measured_only = str(config.get("peak_estimator", "auto")).strip().lower() == "best_sample"
        best_az_point = max((point for point in az_samples if point.get("value") is not None),
                            key=lambda point: point["value"], default=None)
        az_peak = estimate_cut_peak(az_samples, "az", relative=relative)
        if best_az_point is None:
            refinement_az = 0.0 if relative else center_az
        elif az_peak is None or measured_only:
            refinement_az = best_az_point["relative_az_deg" if relative else "az"]
        else:
            refinement_az = az_peak["interpolated_position"]
        elevation_points = generate_elevation_cut(
            center_az,
            center_el,
            refinement_az if relative else refinement_az - center_az,
            [point["relative_el_deg"] for point in curves["elevation"]],
            phase="cross_el",
        )
        self._measure_scan_points(elevation_points, config, samples, total=total, announce_plan=True)
        el_samples = samples[len(az_samples):]
        result = make_scan_result(
            strategy="cross",
            samples=samples,
            center_az_deg=center_az,
            center_el_deg=center_el,
            peak_estimate=None if measured_only else estimate_cross_peak(az_samples, el_samples, relative=relative),
        )
        result.update(
            best_az_point=best_az_point,
            best_el_point=max((point for point in el_samples if point.get("value") is not None),
                              key=lambda point: point["value"], default=None),
            refinement_az_deg=refinement_az,
        )
        return result

    def _run_adaptive(self, config: dict, center_az: float, center_el: float) -> dict:
        coarse_span = float(config.get("coarse_span_deg", config.get("span_deg", 2.0)))
        order = str(config.get("order", "zigzag"))
        coarse_points = generate_grid_points(
            center_az, center_el, coarse_span, coarse_span,
            float(config.get("coarse_step_deg", config.get("step_deg", 0.5))), order=order, phase="coarse",
        )
        samples: list[dict] = []
        self._measure_scan_points(coarse_points, config, samples, total=len(coarse_points))
        coarse_best = max((point for point in samples if point.get("value") is not None),
                          key=lambda point: point["value"], default={})
        fine_span = float(config.get("fine_span_deg", max(0.2, float(config.get("span_deg", 2.0)) / 5.0)))
        fine_center_az = center_az + float(coarse_best.get("relative_az_deg", 0.0))
        fine_center_el = center_el + float(coarse_best.get("relative_el_deg", 0.0))
        fine_points = generate_grid_points(
            fine_center_az, fine_center_el, fine_span, fine_span,
            float(config.get("fine_step_deg", max(0.05, float(config.get("step_deg", 0.5)) / 5.0))),
            order=order, phase="fine",
        )
        for point in fine_points:
            relative_az = float(point["az"]) - center_az
            relative_el = float(point["el"]) - center_el
            point.update(
                relative_az_deg=relative_az,
                relative_el_deg=relative_el,
                scan_offset_az_deg=relative_az,
                scan_offset_el_deg=relative_el,
            )
        self._measure_scan_points(
            fine_points, config, samples, total=len(coarse_points) + len(fine_points), announce_plan=True,
        )
        relative = self._uses_dynamic_center(config)
        method = str(config.get("peak_estimator", "auto")).strip().lower()
        peak = estimate_grid_peak(samples[len(coarse_points):], relative=relative, method=method)
        best_sample = max((point for point in samples if point.get("value") is not None),
                          key=lambda point: point["value"], default=None)
        result = make_scan_result(
            strategy="adaptive",
            samples=samples,
            center_az_deg=center_az,
            center_el_deg=center_el,
            best_point=best_sample,
            peak_estimate=peak if peak is not None and best_sample is not None and peak["value"] >= best_sample["value"] else None,
        )
        raster_samples = samples[:len(coarse_points)]
        result["raster_samples"] = [point for point in raster_samples if point.get("value") is not None]
        result["heatmap"] = build_raster_heatmap(raster_samples, relative=relative)
        return result

    def _run_spiral(self, config: dict, center_az: float, center_el: float) -> dict:
        points = generate_spiral_points(
            center_az,
            center_el,
            float(config.get("span_deg", 2.0)),
            float(config.get("radial_step_deg", config.get("step_deg", 0.25))),
            turns=int(config.get("turns", 0) or 0) or None,
        )
        samples: list[dict] = []
        self._measure_scan_points(points, config, samples, total=len(points))
        result = make_scan_result(
            strategy="spiral", samples=samples, center_az_deg=center_az, center_el_deg=center_el,
        )
        heatmap_samples = samples
        if self._uses_dynamic_center(config):
            heatmap_samples = [
                {"az": sample["relative_az_deg"], "el": sample["relative_el_deg"], "value": sample["value"]}
                for sample in samples
            ]
        result["heatmap"] = spiral_samples_to_grid(
            heatmap_samples, float(config.get("grid_step_deg", config.get("step_deg", 0.25))),
        )
        return result

    def _run(self, config: dict) -> None:
        run_id = int(config.get("_scan_run_id", self._run_generation))
        try:
            self._require_current_run(run_id)
            strategy = str(config.get("strategy", "grid")).strip().lower()
            center_az = float(config.get("center_az_deg", 0.0))
            center_el = float(config.get("center_el_deg", 0.0))
            if strategy == "grid":
                result = self._run_grid(config, center_az, center_el)
            elif strategy == "cross":
                result = self._run_cross(config, center_az, center_el)
            elif strategy == "adaptive":
                result = self._run_adaptive(config, center_az, center_el)
            elif strategy == "spiral":
                result = self._run_spiral(config, center_az, center_el)
            else:
                raise ValueError(f"Unsupported scan strategy: {strategy}")

            self._require_current_run(run_id)
            if strategy == "grid" and (solar_disk := config.get("_scan_solar_disk")) is not None:
                diameter, disk_source = solar_disk
                fit = fit_solar_beam(result["raster_samples"], solar_diameter_deg=diameter)
                result["solar_beam"] = {**fit, "disk_source": disk_source}
            if self.export_dir is not None and config.get("export_name"):
                export_path = self.export_csv(scan_result_points(result), Path(self.export_dir) / str(config["export_name"]))
                result["export_path"] = str(export_path)

            self._require_current_run(run_id)
            result["_scan_run_id"] = run_id
            self._run_event.emit(run_id, "completed", result)
            self._run_event.emit(run_id, "state", "completed")
        except InterruptedError:
            self._run_event.emit(run_id, "state", "stopped")
        except Exception as exc:
            self._report_failure(run_id, exc)
