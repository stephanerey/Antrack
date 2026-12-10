"""Bind time synchronization to the running Qt application."""

from datetime import UTC, datetime
from time import monotonic, time

from PyQt5.QtCore import QTimer

from antrack.core.time_config import TIME_SYNC_SECTION, TimeSettingsError, load_time_settings
from antrack.core.time_history import TimeHistory
from antrack.core.time_lan import LanTimeReference, LanTimeServer
from antrack.core.time_sync import TimeSyncController, TimeSyncResult
from antrack.core.windows_time import WindowsClock
from antrack.gui.time_sync_ui import TimeSyncPage
from antrack.utils.paths import get_logs_dir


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
        self._time_sync_preview_disabled = False
        self._time_clock_anchor = (time(), monotonic())
        self._apply_time_sync_configuration(self.settings)
        self._time_sync_timer = QTimer(self)
        self._time_sync_timer.setInterval(250)
        self._time_sync_timer.timeout.connect(self._time_sync_tick)
        self._time_sync_timer.start()

    def create_time_sync_page(self) -> TimeSyncPage | None:
        if getattr(self, "_time_sync", None) is None:
            return None
        page = TimeSyncPage(self._time_sync, self._time_history, listener_status=self._time_lan_status)
        page.enabled_preview.connect(self._preview_time_sync_enabled)
        return page

    def show_time_sync_settings(self) -> None:
        self.show_settings()
        dialog = getattr(self, "_settings_dialog", None)
        if dialog is not None and dialog.time_sync_page is not None:
            dialog.tabs.setCurrentWidget(dialog.time_sync_page)

    def _preview_time_sync_enabled(self, enabled: bool) -> None:
        if enabled:
            self._restore_saved_time_sync()
        elif self._time_sync.options.enabled:
            self._time_sync_preview_disabled = True
            self._time_sync.stop()
            self._update_time_lan()

    def _restore_saved_time_sync(self) -> None:
        if getattr(self, "_time_sync_preview_disabled", False):
            self._time_sync_preview_disabled = False
            self._time_sync.configure(self._time_settings.options)
            self._update_time_lan()

    def _apply_time_sync_configuration(self, settings) -> None:
        try:
            configuration = load_time_settings(settings)
        except TimeSettingsError as exc:
            self._time_sync.stop()
            self._update_time_lan()
            self.logger.warning("Time sync disabled: %s/%s · %s", TIME_SYNC_SECTION, exc.field, exc)
            return

        reference_still_valid = configuration.options == self._time_sync.options
        self._time_settings = configuration
        self._time_sync_preview_disabled = False
        self._time_sync.configure(configuration.options)
        if not reference_still_valid:
            self._time_lan_ref = None
        self._update_time_lan()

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

    def _update_time_lan(self) -> None:
        settings = self._time_settings
        key = (settings.lan_address, settings.lan_port) if self._time_sync.options.enabled and settings.lan_enabled else None
        if key == self._time_lan_key:
            return
        if self._time_lan is not None:
            self._time_lan.close(timeout=0.25)
        self._time_lan = None
        self._time_lan_key = key
        self._time_lan_ref = None
        if key is not None:
            self._time_lan = LanTimeServer(*key, reference=lambda: self._time_lan_ref)
            self._time_lan.start()

    def _time_lan_status(self) -> str:
        if self._time_lan is None:
            return "Disabled"
        status = self._time_lan.status
        if status.error:
            return status.error
        if status.address is None:
            return status.state.capitalize()
        host, port = status.address
        address = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        if self._time_lan_ref is None or monotonic() - self._time_lan_ref.corrected_monotonic > 3600:
            return f"Listening on {address} · awaiting a fresh correction"
        return f"Listening on {address}"

    def close_time_sync(self) -> None:
        self._time_sync_timer.stop()
        self._time_sync.close()
        self._time_history.close()
        self._update_time_lan()
