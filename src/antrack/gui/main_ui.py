"""Main application window composition root."""

from __future__ import annotations

import logging
from pathlib import Path

from PyQt5.QtCore import QEvent, Qt, QTimer
from PyQt5.uic import loadUi
from PyQt5.QtWidgets import QHBoxLayout, QMainWindow, QMessageBox, QStatusBar, QToolButton

from antrack.app_info import APP_NAME, display_version
from antrack.core.telemetry import TelemetryJournal
from antrack.gui.application_settings_integration import ApplicationSettingsMixin
from antrack.gui.custom_object_actions import install_custom_objects
from antrack.gui.calibration_ui import CalibrationUiMixin
from antrack.gui.compact_ui import CompactView
from antrack.gui.connection_ui import ConnectionUiMixin
from antrack.gui.diagnostics_ui import DiagnosticsUiMixin
from antrack.gui.favorites import FavoriteTargets
from antrack.gui.instruments.sdr_ui import SdrUiMixin
from antrack.gui.noise_measurement_ui import NoiseMeasurementUiMixin
from antrack.gui.replay_ui import ReplayTargetPanel, ReplayView
from antrack.gui.reference_actions import delete_user_reference, save_current_reference
from antrack.gui.motion_diagnostics_ui import MotionDiagnosticsPage
from antrack.gui.solar_system_ui import SolarSystemPage
from antrack.gui.scan_ui import ScanUiMixin
from antrack.gui.settings_integration import SettingsUiMixin
from antrack.gui.settings_runtime import SettingsRuntimeMixin
from antrack.gui.motion_settings import MotionSettingsMixin
from antrack.gui.time_sync_integration import TimeSyncUiMixin
from antrack.gui.time_ui import TimeUiMixin
from antrack.gui.tracking_ui import TrackingUiMixin
from antrack.gui.ephemeris_qt import EphemerisQtAdapter
from antrack.gui.widgets.angle_gauge_widget import AngleGauge
from antrack.gui.widgets.multi_track_card import MultiTrackTabsManager, load_fixed_references
from antrack.tracking.axis_limits import ELEVATION_DISPLAY_MAX_DEG, ELEVATION_DISPLAY_MIN_DEG
from antrack.tracking.ephemeris_service import EphemerisService, load_planets
from antrack.tracking.satellites import DEFAULT_TLE_DOWNLOAD_TIMEOUT_S, DEFAULT_TLE_REFRESH_HOURS
from antrack.tracking.horizon import HorizonFormatError, load_artificial_horizon
from antrack.tracking.horizons_precision import load_precision_window
from antrack.tracking.motion_constraints import parse_forbidden_ranges
from antrack.tracking.observer import Observer
from antrack.tracking.tracking import TrackedObject
from antrack.utils.paths import get_logs_dir, get_tle_dir
from antrack.utils.settings_schema import observer_site_config, pointing_server_settings


class MainUi(
    QMainWindow,
    ApplicationSettingsMixin,
    DiagnosticsUiMixin,
    TrackingUiMixin,
    CalibrationUiMixin,
    SdrUiMixin,
    NoiseMeasurementUiMixin,
    ScanUiMixin,
    TimeUiMixin,
    TimeSyncUiMixin,
    ConnectionUiMixin,
    SettingsUiMixin,
    SettingsRuntimeMixin,
    MotionSettingsMixin,
):
    def __init__(self, thread_manager, settings, parent=None, *, settings_snapshot=None):
        super().__init__(parent)
        ui_path = Path(__file__).with_name("main_3.ui")
        loadUi(str(ui_path), self)
        self.setWindowTitle(f"{APP_NAME} {display_version()}")

        self.settings = settings
        self.setup_settings_runtime(settings_snapshot)
        self.thread_manager = thread_manager
        self.logger = logging.getLogger("MainUi")
        self.task_manager = self.thread_manager
        self._replay_target_panel = None
        self._replay_display_active = False
        self.setup_menu()

        self.connection_ready = False
        self.axis_client = None
        self.axis_polling = None
        self.calib_plots = None

        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage("Ready")

        antenna_settings = {}
        if isinstance(self.settings, dict):
            antenna_settings = self.settings.get("ANTENNA", self.settings.get("antenna", {})) or {}
        az_forbidden = parse_forbidden_ranges(
            antenna_settings.get("az_forbidden_ranges"),
            default=[(45.0, 90.0), (270.0, 300.0)],
        )
        el_forbidden = parse_forbidden_ranges(
            antenna_settings.get("el_forbidden_ranges"),
            default=[(-10.0, 0.0), (95.0, 100.0)],
        )
        az_error_threshold = float(
            antenna_settings.get(
                "az_tracking_error_threshold",
                antenna_settings.get("az_error_threshold", antenna_settings.get("AZ_ERROR_THRESHOLD", 0.05)),
            )
        )
        el_error_threshold = float(
            antenna_settings.get(
                "el_tracking_error_threshold",
                antenna_settings.get("el_error_threshold", antenna_settings.get("EL_ERROR_THRESHOLD", 0.05)),
            )
        )

        self.g1 = AngleGauge(
            span_angle=360,
            forbidden_ranges=az_forbidden,
            decimals=2,
            origin_screen_deg=90,
            clockwise=True,
            show_cardinal_labels=True,
            major_anchor_deg=0,
            gradient_angle_deg=315,
            set_value_y_ratio=-0.52,
            actual_value_y_ratio=0.00,
            error_value_y_ratio=0.52,
            set_label_y_ratio=-0.75,
            actual_label_y_ratio=-0.25,
            error_label_y_ratio=0.32,
        )
        self.g2 = AngleGauge(
            start_angle_deg=ELEVATION_DISPLAY_MIN_DEG,
            span_angle=ELEVATION_DISPLAY_MAX_DEG - ELEVATION_DISPLAY_MIN_DEG,
            minor_step_deg=10,
            major_step_deg=30,
            forbidden_ranges=el_forbidden,
            decimals=2,
            origin_screen_deg=0,
            clockwise=False,
            show_cardinal_labels=True,
            major_anchor_deg=0,
            gradient_angle_deg=315,
            set_value_y_ratio=-0.55,
            actual_value_y_ratio=0.00,
            error_value_y_ratio=0.50,
            set_label_y_ratio=-0.75,
            actual_label_y_ratio=-0.25,
            error_label_y_ratio=0.30,
        )
        self.g1.set_error_threshold(az_error_threshold)
        self.g2.set_error_threshold(el_error_threshold)
        self.verticalLayout_gauges.layout().addWidget(self.g1)
        self.verticalLayout_gauges.layout().addWidget(self.g2)

        self.pushButton_server_connect.clicked.connect(self.on_connect_button_clicked)
        self.pushButton_antenna_track.clicked.connect(self.on_track_button_clicked)
        if hasattr(self, "pushButton_antenna_park"):
            self.pushButton_antenna_park.clicked.connect(self.on_park_button_clicked)
        self.pushButton_antenna_track.setEnabled(False)

        self.ui_set_default_state()
        self._user_requested_disconnect = False
        self._connect_toggle_in_progress = False
        self.setup_time_ui()
        self.setup_connection_mode_selector()

        self.tracked_object = TrackedObject()
        self.tracker = None
        self.positioner = None
        self.telemetry_ready = False
        self._auto_restart_tracking = False
        self._last_tel_az = None
        self._last_tel_el = None

        self.setup_manual_antenna_controls()
        try:
            self.setup_tracker_tab()
            self._setup_calibration_tab()
        except Exception as exc:
            self.logger.error(f"setup_tracker_tab ou calibration a echoue: {exc}")

        self._compact_view = CompactView(
            self,
            self.verticalLayout_gauges.layout(),
            (self.g1, self.g2),
            self.pushButton_antenna_manual,
            status_labels=(self.label_antenna_server_status, self.label_antenna_status),
            axis_labels=(
                (
                    self.label_antenna_az_status, self.label_antenna_az_setrate, self.label_antenna_az_rate,
                    self.label_antenna_endstop_az, self.label_antenna_index_az, self.label_antenna_status_az,
                ),
                (
                    self.label_antenna_el_status, self.label_antenna_el_setrate, self.label_antenna_el_rate,
                    self.label_antenna_endstop_el, self.label_antenna_index_el, self.label_antenna_status_el,
                ),
            ),
            target_label=getattr(self, "label_tracked_object", None),
            is_connected=self.has_connection,
        )
        self.menuBar().addMenu("View").addAction(self._compact_view.action)
        self._compact_view.action.toggled.connect(self._schedule_calibration_preview)

        self.logger.info("Interface principale initialisee")

        try:
            self.planets = load_planets(logger=self.logger)
            earth = self.planets["earth"]
            self.logger.info("Ephemerides chargees")
        except Exception as exc:
            self.planets = None
            earth = None
            self.logger.exception("Impossible de charger les ephemerides: %s", exc)
            QMessageBox.warning(
                self,
                "Ephemeris",
                f"Ephemeris loading failed:\n{exc}",
            )

        try:
            self.tle_dir = get_tle_dir()
            self.tle_dir.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            self.tle_dir = None
            self.logger.error(f"Impossible d'initialiser le dossier TLE: {exc}")

        self.observer = Observer()
        try:
            site = observer_site_config(self.settings)
            if site is not None:
                latitude, longitude, altitude = site
                name = self.settings.get("OBSERVER", {}).get("name")
                self.observer.create_observer(name, longitude, latitude, altitude, earth)
                self.logger.info("Observing site: %s (%s, %s, %s m)", name, latitude, longitude, altitude)
        except ValueError as exc:
            self.logger.warning("Site not configured: %s", exc)
        if not self.observer.configured:
            self.status_bar.showMessage("Site not configured. Enter coordinates in Settings → Observer.")

        horizon_profile = None
        try:
            horizon_profile = load_artificial_horizon(self.settings)
        except HorizonFormatError as exc:
            self.logger.warning("Invalid artificial horizon: %s", exc)
            self.status_bar.showMessage("Invalid artificial horizon. Using the 0° horizon.")

        precision_window = None
        try:
            precision_window = load_precision_window(self.settings)
        except ValueError as exc:
            self.logger.warning("Invalid spacecraft flyby window: %s", exc)
            self.status_bar.showMessage("Invalid spacecraft flyby window. Using the regular ephemerides.")

        tle_groups = None
        tle_refresh_hours = DEFAULT_TLE_REFRESH_HOURS
        tle_download_timeout_s = DEFAULT_TLE_DOWNLOAD_TIMEOUT_S
        atnf_refresh_days = 7.0
        catalog_download_timeout_s = 60.0
        horizons_catalog_refresh_hours = 24.0
        horizons_track_refresh_hours = 6.0
        horizons_download_timeout_s = 20.0
        try:
            tle_groups = self.settings.get("TLE_GROUPS", None) if isinstance(self.settings, dict) else None
            tle_settings = self.settings.get("TLE", self.settings.get("tle", {})) if isinstance(self.settings, dict) else {}
            if isinstance(tle_settings, dict):
                tle_refresh_hours = float(tle_settings.get("refresh_hours", tle_refresh_hours))
                tle_download_timeout_s = float(tle_settings.get("download_timeout_s", tle_download_timeout_s))
            data_settings = self.settings.get("EPHEMERIS_DATA", {}) if isinstance(self.settings, dict) else {}
            if isinstance(data_settings, dict):
                atnf_refresh_days = float(data_settings.get("atnf_refresh_days", atnf_refresh_days))
                catalog_download_timeout_s = float(
                    data_settings.get("catalog_download_timeout_s", catalog_download_timeout_s)
                )
                horizons_catalog_refresh_hours = float(
                    data_settings.get("horizons_catalog_refresh_hours", horizons_catalog_refresh_hours)
                )
                horizons_track_refresh_hours = float(
                    data_settings.get("horizons_track_refresh_hours", horizons_track_refresh_hours)
                )
                horizons_download_timeout_s = float(
                    data_settings.get("horizons_download_timeout_s", horizons_download_timeout_s)
                )
        except Exception:
            pass

        base_ephem = EphemerisService(
            self.thread_manager,
            self.observer,
            self.planets,
            horizon_profile=horizon_profile,
            precision_window=precision_window,
            logger=self.logger,
            tle_dir=self.tle_dir,
            tle_groups=tle_groups,
            tle_refresh_hours=tle_refresh_hours,
            tle_download_timeout_s=tle_download_timeout_s,
            atnf_refresh_days=atnf_refresh_days,
            catalog_download_timeout_s=catalog_download_timeout_s,
            horizons_catalog_refresh_hours=horizons_catalog_refresh_hours,
            horizons_track_refresh_hours=horizons_track_refresh_hours,
            horizons_download_timeout_s=horizons_download_timeout_s,
        )
        install_custom_objects(self, base_ephem)
        self.ephem = EphemerisQtAdapter(base_ephem)
        self.ephem.pose_updated.connect(self._on_pose_updated)

        self.multi_cards = MultiTrackTabsManager(
            ephem=self.ephem,
            on_pick=self._on_multi_pick,
            tab_widget=self.tabWidget_3,
            time_formatter=self.format_event_time_for_ui,
            time_tooltip_formatter=self.format_event_tooltip_for_ui,
            az_forbidden_ranges=az_forbidden,
            el_forbidden_ranges=el_forbidden,
        )

        fixed_references = load_fixed_references(self.settings, max_references=9)
        self._fixed_references_by_name = {
            reference["name"].casefold(): reference for reference in fixed_references
        }
        self.favorites = FavoriteTargets(
            settings=self._profile_preferences,
            defaults={"Reference": [ref["name"] for ref in fixed_references]}, parent=self,
        )
        self.favorites.save_failed.connect(lambda message: self.status_bar.showMessage(f"Unable to save favorites · {message}", 7000))
        self.multi_cards.bind_favorites(
            self.favorites, fixed_references=fixed_references, submit_task=self.thread_manager.submit_task,
            save_reference=lambda: save_current_reference(self), delete_reference=lambda: delete_user_reference(self),
        )
        if hasattr(self, "target_table"):
            self.target_table.bind_favorites(self.favorites)

        self.setup_sdr_ui()
        self._setup_compact_view_button()
        self.setup_noise_measurement_ui()
        self.setup_scan_ui()
        self.scan_session.state_changed.connect(self._refresh_tracking_after_scan)
        self.telemetry = TelemetryJournal(get_logs_dir() / "sessions", logger=self.logger)
        self.telemetry.publish("session", "antrack", {"state": "opened", "app_version": display_version()})
        self.solar_system = SolarSystemPage(
            base_ephem.solar_system_ephemeris(), base_ephem.sc_list_spacecrafts, self.favorites, parent=self.tabWidget,
        )
        self.tabWidget.addTab(self.solar_system, "Solar System")
        self.motion_diagnostics = MotionDiagnosticsPage(
            journal=self.telemetry, sessions_directory=self.telemetry.path.parent, parent=self.tabWidget,
        )
        self.tabWidget.addTab(self.motion_diagnostics, "Motion Diagnostics")
        self.set_server_status("DISCONNECTED")
        self.setup_application_settings()
        self.setup_time_sync()
        self._start_pointing_server()
        self._refresh_ephemeris_data_info()
        screen = self.screen()
        if screen is not None:
            available = screen.availableGeometry()
            frame = self.frameGeometry().size() - self.size()
            self.resize(min(self.width(), available.width() - frame.width()),
                        min(self.height(), available.height() - frame.height()))

    def _start_pointing_server(self) -> None:
        config = pointing_server_settings(self.settings)
        self._pointing_server = None
        self._pointing_server_error = config.error
        if config.error:
            self.logger.warning("Pointing server disabled: %s", config.error)
        if config.enabled:
            self._pointing_server = self._start_configured_pointing_server(config)

    def _setup_compact_view_button(self) -> None:
        button = QToolButton(self.frame_top_bar)
        button.setObjectName("compactViewButton")
        button.setToolButtonStyle(Qt.ToolButtonTextOnly)
        button.setFocusPolicy(Qt.StrongFocus)
        button.setDefaultAction(self._compact_view.action)

        # The existing banner controls use fixed positions. Reserve their width in the layout.
        last_control = getattr(self, "sdr_run_toggle_button", self.groupBox_Time)
        margin = 8
        layout = QHBoxLayout(self.frame_top_bar)
        layout.setContentsMargins(last_control.geometry().right() + 1 + margin, 0, margin, 0)
        layout.addStretch()
        layout.addWidget(button, 0, Qt.AlignVCenter)

    def _refresh_tracking_after_scan(self, state: str) -> None:
        if state in {"completed", "stopped", "error"}:
            self._update_tracking_ui()

    def _display_replay_view(self, view: ReplayView | None) -> None:
        active = view is not None
        if not active and not self._replay_display_active:
            return
        if active and not self._replay_display_active:
            self._cancel_scan_for_motion_stop()
        if self._replay_target_panel is None:
            self._replay_target_panel = ReplayTargetPanel(self.label_tracked_object, self._selected_target_info_panel)

        if view is not None:
            self._replay_target_panel.display(view)
            for gauge, measured, setpoint, target_angle, error, scan_readout in (
                (self.g1, view.az_measured_deg, view.az_set_deg, view.target_az_deg, view.az_error_deg, view.scan_az),
                (self.g2, view.el_measured_deg, view.el_set_deg, view.target_el_deg, view.el_error_deg, view.scan_el),
            ):
                if scan_readout is not None:
                    gauge.set_replay_values(measured, setpoint, error, scan_readout=scan_readout)
                elif setpoint is None and target_angle is not None:
                    gauge.set_replay_values(measured, target_angle, error, setpoint_label="Target")
                else:
                    gauge.set_replay_values(measured, setpoint, error)
        else:
            self.g1.clear_replay_values()
            self.g2.clear_replay_values()

        if active != self._replay_display_active:
            self._replay_display_active = active
            self.label_tracked_object.setVisible(not active)
            self._selected_target_info_panel.setVisible(not active)
            self._replay_target_panel.set_replay_visible(active)
            suffix = " · Replay" if active else ""
            self.groupBox_SelectedTarget.setTitle(f"Selected Target{suffix}")
            self.groupBox_5.setTitle(f"Antenna Position{suffix}")
        if hasattr(self, "_compact_view"):
            self._compact_view.set_replay_active(
                active,
                tracking_state=view.tracking_state if view is not None else None,
                target_name=view.target_name if view is not None else None,
            )

    def changeEvent(self, event):
        super().changeEvent(event)
        configuration = getattr(self, "_application_settings", None)
        if event.type() == QEvent.WindowStateChange and configuration is not None and configuration.minimize_to_tray:
            QTimer.singleShot(0, self._hide_application_minimized_window)

    def closeEvent(self, event):
        solar_system = getattr(self, "solar_system", None)
        if solar_system is not None:
            solar_system.dispose()
        diagnostics = getattr(self, "motion_diagnostics", None)
        if diagnostics is not None:
            diagnostics.close_diagnostics()
        pointing_server = getattr(self, "_pointing_server", None)
        if pointing_server is not None:
            pointing_server.close(timeout=0.25)
        self.close_settings_runtime()
        self.close_settings()
        self.close_time_sync()
        self.close_application_settings()
        self.close_calibration_preview()
        ephem = getattr(self, "ephem", None)
        if ephem is not None:
            ephem.close_spacecraft_refresh()
        target_table = getattr(self, "target_table", None)
        if target_table is not None:
            target_table.close_browser()
        compact = getattr(self, "_compact_view", None)
        if compact is not None:
            compact.close()
        try:
            self.stop_polling_threads()
        except Exception:
            pass
        replay = getattr(self, "_session_replay", None)
        if replay is not None:
            replay.close()
        try:
            if hasattr(self, "multi_cards"):
                self.multi_cards.stop_all()
        except Exception:
            pass
        try:
            self.close_sdr_ui()
        except Exception:
            pass
        try:
            self.close_noise_measurement_ui()
        except Exception:
            pass
        try:
            self.close_scan_ui()
        except Exception:
            pass
        try:
            if getattr(self, "thread_manager", None):
                self.thread_manager.shutdown(graceful=True, timeout_s=0.75)
        except Exception:
            pass
        telemetry = getattr(self, "telemetry", None)
        if telemetry is not None:
            telemetry.publish("session", "antrack", {"state": "closed"})
            if not telemetry.close(timeout=0.5):
                self.logger.warning("Telemetry journal still draining at shutdown")
            status = telemetry.status()
            if status.dropped_events:
                self.logger.warning("Telemetry session %s lost %d events", telemetry.path.name, status.dropped_events)
        super().closeEvent(event)
