"""Bind time synchronization to the running Qt application."""

from datetime import UTC, datetime
from ipaddress import ip_address
from time import monotonic, time

from PyQt5.QtCore import QTimer

from antrack.core.time_config import TIME_SYNC_SECTION, TimeSettingsError, load_time_settings
from antrack.core.time_history import TimeHistory
from antrack.core.time_lan import LanTimeReference, LanTimeServer
from antrack.core.time_sync import TimeSyncController, TimeSyncResult
from antrack.core.windows_time import WindowsClock
from antrack.gui.time_sync_ui import TimeSyncPage
from antrack.utils.paths import get_logs_dir
from antrack.utils.settings_activation import APPLIED, Activation


_CLOCK_STEP_S = 0.1
_ACTIVE_SCAN_STAGES = {"queued", "running", "paused", "move", "settle", "measure"}


class TimeSyncUiMixin:
    def setup_time_sync(self) -> None:
        self._time_history = TimeHistory(get_logs_dir() / "time-sync.sqlite3")
        self._time_sync = TimeSyncController(
            self._time_history,
            correction_allowed=self._clock_correction_blocker,
            apply_correction=WindowsClock().apply,
            on_result=self._on_time_sync_result,
        )
        self._time_settings = load_time_settings({})
        self._time_lan = None
        self._time_lan_ref = None
        self._time_lan_key = None
        self._time_lan_candidate = None
        self._time_lan_retiring = None
        self._time_lan_error = None
        self._time_resume_settings = self.settings
        self._time_resume_waiting = True
        self._time_sync_preview_disabled = False
        self._time_clock_anchor = (time(), monotonic())
        self._advance_time_sync_resume()
        self._time_sync_timer = QTimer(self)
        self._time_sync_timer.setInterval(250)
        self._time_sync_timer.timeout.connect(self._time_sync_tick)
        self._time_sync_timer.start()

    def create_time_sync_page(self) -> TimeSyncPage | None:
        if getattr(self, "_time_sync", None) is None:
            return None
        page = TimeSyncPage(
            self._time_sync, self._time_history, listener_status=self._time_lan_status,
            retry_listener=self._retry_time_sync_resume,
            can_retry_listener=self._can_retry_time_sync_resume,
        )
        page.enabled_preview.connect(self._preview_time_sync_enabled)
        return page

    def show_time_sync_settings(self) -> None:
        self.show_settings()
        dialog = getattr(self, "_settings_dialog", None)
        if dialog is not None:
            dialog.open_page("time_schedule")

    def _preview_time_sync_enabled(self, enabled: bool) -> None:
        if enabled:
            self._restore_saved_time_sync()
        elif self._time_sync.options.enabled or self._time_resume_waiting:
            self._time_sync_preview_disabled = True
            self._time_sync.stop()
            self._time_lan_ref = None
            if self._time_lan is not None:
                self._time_lan.close(timeout=0)
            if self._time_lan_candidate is not None:
                self._time_lan_candidate[1].close(timeout=0)

    def _restore_saved_time_sync(self) -> None:
        if getattr(self, "_time_sync_preview_disabled", False):
            self._time_sync_preview_disabled = False
            if "time_sync" not in getattr(self, "_settings_pending", {}):
                self._time_resume_settings = self.settings
                self._time_resume_waiting = True
                self._advance_time_sync_resume()

    def _advance_time_sync_resume(self) -> None:
        if not self._time_resume_waiting or self._time_sync_preview_disabled:
            return
        outcome = self._activate_time_sync_settings(self._time_resume_settings)
        self._time_resume_waiting = outcome.state == "waiting"
        if outcome == APPLIED:
            self._time_resume_settings = None
        elif outcome.state == "error":
            self.logger.warning("Time sync configuration: %s", outcome.reason)

    def _can_retry_time_sync_resume(self) -> bool:
        return self._time_resume_settings is not None and not self._time_resume_waiting

    def _retry_time_sync_resume(self) -> None:
        if self._can_retry_time_sync_resume():
            self._time_resume_waiting = True
            self._advance_time_sync_resume()

    def _time_configuration_pending(self) -> bool:
        active = self._time_lan
        return (
            self._time_lan_candidate is not None or self._time_lan_retiring is not None
            or active is not None and active.status.state == "stopping"
        )

    def _apply_time_sync_configuration(self, settings) -> Activation:
        self._time_resume_settings = None
        self._time_resume_waiting = False
        return self._activate_time_sync_settings(settings)

    def _activate_time_sync_settings(self, settings) -> Activation:
        try:
            configuration = load_time_settings(settings)
        except TimeSettingsError as exc:
            self._time_lan_error = f"{TIME_SYNC_SECTION}/{exc.field} · {exc}"
            return Activation("error", self._time_lan_error)

        endpoint = None
        if configuration.options.enabled and configuration.lan_enabled:
            endpoint = str(ip_address(configuration.lan_address)), configuration.lan_port
        if not configuration.options.enabled and self._time_sync.options.enabled:
            self._time_sync.stop()
        reference_still_valid = configuration.options == self._time_sync.options
        outcome = self._activate_time_lan_endpoint(endpoint, retain_reference=reference_still_valid)
        if outcome != APPLIED:
            return outcome
        self._time_settings = configuration
        self._time_sync_preview_disabled = False
        self._time_sync.configure(configuration.options)
        if not reference_still_valid:
            self._time_lan_ref = None
        return APPLIED

    def _activate_time_lan_endpoint(self, endpoint: tuple[str, int] | None, *, retain_reference: bool) -> Activation:
        if self._time_lan_retiring is not None:
            if self._time_lan_retiring.status.state not in {"stopped", "error"}:
                return Activation("waiting", "Waiting for the previous UDP listener to close.")
            self._time_lan_retiring = None

        pending = self._time_lan_candidate
        if pending is not None:
            requested, candidate = pending
            if requested != endpoint or candidate.status.state in {"stopping", "stopped"}:
                candidate.close(timeout=0)
                if candidate.status.state not in {"stopped", "error"}:
                    return Activation("waiting", "Waiting for the previous UDP bind attempt to close.")
                self._time_lan_candidate = None
                pending = None

        active = self._time_lan
        if active is not None and active.status.state == "stopping":
            return Activation("waiting", "Waiting for the UDP listener to close.")

        if endpoint is None:
            self._time_lan_ref = None
            if active is not None:
                active.close(timeout=0)
                if active.status.state not in {"stopped", "error"}:
                    return Activation("waiting", "Waiting for the UDP listener to close.")
            self._time_lan = self._time_lan_key = self._time_lan_error = None
            return APPLIED

        if active is not None and self._time_lan_key == endpoint and active.status.state == "listening":
            self._time_lan_error = None
            return APPLIED

        if pending is None:
            self._time_lan_error = None
            candidate = LanTimeServer(*endpoint, reference=lambda: self._time_lan_ref if self._time_lan_key == endpoint else None)
            self._time_lan_candidate = endpoint, candidate
            candidate.start()
            return Activation("waiting", "Opening the UDP listener.")
        status = candidate.status
        if status.state == "error":
            self._time_lan_candidate = None
            host, port = endpoint
            error = f"Unable to listen on {host}:{port} · {status.error}"
            if active is not None and active.status.state == "error":
                error += f" · Previous listener is unavailable: {active.status.error}"
            self._time_lan_error = error
            return Activation("error", error)
        if status.state != "listening":
            return Activation("waiting", "Opening the UDP listener.")
        self._time_lan_candidate = None
        if not retain_reference:
            self._time_lan_ref = None
        self._time_lan, self._time_lan_key = candidate, endpoint
        if active is not None:
            active.close(timeout=0)
            if active.status.state not in {"stopped", "error"}:
                self._time_lan_retiring = active
                return Activation("waiting", "Waiting for the previous UDP listener to close.")
        return APPLIED

    def _clock_correction_blocker(self) -> str | None:
        if (
            getattr(self, "_scan_current_stage", None) in _ACTIVE_SCAN_STAGES
            or getattr(self, "_scan_repeat_pending", False)
        ):
            return "Clock correction is deferred while a scan is active."
        if (
            self._motion_controller_running()
            or getattr(self, "_tracking_start_request", None) is not None
            or any(getattr(self, "_manual_jog_state", {}).values())
        ):
            return "Clock correction is deferred while antenna motion is active."
        if getattr(self, "_replay_display_active", False):
            return "Clock correction is deferred during session replay."
        return None

    def _time_sync_tick(self) -> None:
        wall, tick = time(), monotonic()
        previous_wall, previous_tick = self._time_clock_anchor
        self._time_clock_anchor = (wall, tick)
        difference = (wall - previous_wall) - (tick - previous_tick)
        if abs(difference) >= _CLOCK_STEP_S:
            self._time_lan_ref = None
            self._on_clock_step(difference, "system", datetime.fromtimestamp(wall, UTC), tick)
        self._advance_time_sync_resume()
        self._time_sync.tick()

    def _on_time_sync_result(self, result: TimeSyncResult) -> None:
        sample, correction = result.sample, result.correction
        self.telemetry.publish("time_sync", "ntp", {
            "state": result.status,
            "server": result.server.address if result.server else None,
            "protocol": result.server.protocol if result.server else None,
            "offset_s": sample.offset_s if sample else None,
            "rtt_s": sample.rtt_s if sample else None,
            "uncertainty_s": sample.uncertainty_s if sample else None,
            "applied_offset_s": correction.applied_offset_s if correction else None,
            "reason": result.code,
            "detail": result.detail,
        }, measured_at=sample.measured_at if sample else result.recorded_at,
           measured_monotonic=sample.measured_monotonic if sample else None,
           valid=sample is not None)
        if correction is not None:
            wall, tick = time(), monotonic()
            self._time_clock_anchor = (wall, tick)
            self._on_clock_step(correction.applied_offset_s, "antrack", correction.measured_at_utc, tick)
            if sample is not None and sample.stratum is not None:
                self._time_lan_ref = LanTimeReference(
                    datetime.fromtimestamp(wall, UTC), tick, sample.stratum, sample.uncertainty_s, sample.rtt_s,
                )
        if self._time_settings.notify:
            message = " · ".join(filter(None, (result.status.capitalize(), result.detail)))
            self.status_bar.showMessage(f"Time sync · {message}", 5000)
            self._show_application_notification("Antrack Time Sync", message)

    def _on_clock_step(self, offset_s: float, source: str, at: datetime, tick: float) -> None:
        self.telemetry.publish("clock_step", source, {"wall_change_s": offset_s},
                               measured_at=at, measured_monotonic=tick)
        self.ephem.invalidate_clock()
        self.refresh_time_display()
        if getattr(self, "_calibration_target", None) is not None:
            self._queue_pass_forecast()

    def _time_lan_status(self) -> str:
        if self._time_lan is None:
            if self._time_lan_error:
                return f"Error · {self._time_lan_error}"
            if self._time_lan_candidate is not None:
                return "Opening the UDP listener"
            return "Disabled"
        status = self._time_lan.status
        if status.error:
            return f"Error · {self._time_lan_error or status.error}"
        if status.state != "listening" or status.address is None:
            if self._time_lan_error:
                return f"Error · {self._time_lan_error}"
            return status.state.capitalize()
        host, port = status.address
        address = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        reference = "reference ready" if self._time_lan.has_fresh_reference() else "awaiting a fresh correction"
        text = f"Listening on {address} · {reference}"
        if self._time_lan_error:
            return f"Error · {self._time_lan_error} · {text}"
        if self._time_lan_candidate is not None:
            return f"{text} · opening the new UDP listener"
        return text

    def close_time_sync(self) -> None:
        self._time_sync_timer.stop()
        self._time_sync.close()
        self._time_history.close()
        candidate = self._time_lan_candidate
        for listener in (self._time_lan, self._time_lan_retiring, candidate[1] if candidate is not None else None):
            if listener is not None:
                listener.close(timeout=0)
