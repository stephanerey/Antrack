from antrack.gui.tracking_ui import TrackingUiMixin


class WidgetStub:
    def __init__(self):
        self.enabled = None
        self.value = ""

    def setEnabled(self, enabled):
        self.enabled = bool(enabled)

    def setText(self, value):
        self.value = str(value)

    def setStyleSheet(self, value):
        self.style = str(value)


class GaugeStub:
    def set_setpoint(self, value):
        self.setpoint = value

    def set_error(self, value):
        self.error = value


class TrackingUiStub(TrackingUiMixin):
    def __init__(self):
        self._manual_jog_state = {"az": None, "el": None}
        self.lineEdit_azimuth_goto_rate = WidgetStub()
        self.lineEdit_elevation_goto_rate = WidgetStub()
        self.pushButton_antenna_manual_left = WidgetStub()
        self.pushButton_antenna_manual_right = WidgetStub()
        self.pushButton_antenna_manual_up = WidgetStub()
        self.pushButton_antenna_manual_bottom = WidgetStub()

    def _stop_manual_jog(self, axis):
        self._manual_jog_state[axis] = None


def test_manual_mode_enables_controls_and_sets_default_rates():
    ui = TrackingUiStub()

    ui._set_manual_control_mode(True)

    assert ui._manual_control_mode is True
    assert ui.lineEdit_azimuth_goto_rate.value == "150"
    assert ui.lineEdit_elevation_goto_rate.value == "150"
    assert ui.pushButton_antenna_manual_left.enabled is True
    assert ui.pushButton_antenna_manual_up.enabled is True


def test_manual_mode_uses_axis_rates_from_settings():
    ui = TrackingUiStub()
    ui.settings = {
        "ANTENNA": {
            "az_speed_manual": 125,
            "el_speed_manual": 80,
        }
    }

    ui._set_manual_control_mode(True)

    assert ui.lineEdit_azimuth_goto_rate.value == "125"
    assert ui.lineEdit_elevation_goto_rate.value == "80"


def test_auto_mode_disables_manual_controls():
    ui = TrackingUiStub()

    ui._set_manual_control_mode(False)

    assert ui._manual_control_mode is False
    assert ui.lineEdit_azimuth_goto_rate.enabled is False
    assert ui.lineEdit_elevation_goto_rate.enabled is False
    assert ui.pushButton_antenna_manual_right.enabled is False
    assert ui.pushButton_antenna_manual_bottom.enabled is False


def test_emergency_stop_stops_controllers_and_both_antenna_axes():
    ui = TrackingUiStub()
    ui._auto_restart_tracking = True
    ui.tracker = type("Controller", (), {"stop": lambda self: setattr(self, "stopped", True)})()
    ui.positioner = type("Controller", (), {"stop": lambda self: setattr(self, "stopped", True)})()
    ui.axis_client = type(
        "AxisClient",
        (),
        {"emergency_stop_async": lambda self: setattr(self, "emergency_stop_requested", True)},
    )()
    ui.logger = type("Logger", (), {"error": lambda self, message: None})()
    ui.stop_tracking_ui_timer = lambda: setattr(ui, "timer_stopped", True)
    ui._ui_show_tracking_stopped = lambda: setattr(ui, "stopped_ui_shown", True)

    ui.on_emergency_stop_clicked()

    assert ui._auto_restart_tracking is False
    assert ui.tracker.stopped is True
    assert ui.positioner.stopped is True
    assert ui.axis_client.emergency_stop_requested is True
    assert ui.timer_stopped is True
    assert ui.stopped_ui_shown is True


def test_ensure_positioner_replaces_controller_bound_to_previous_connection():
    ui = TrackingUiStub()
    old_client = object()
    new_client = object()
    old_positioner = type(
        "OldPositioner",
        (),
        {
            "axis_client_qt": old_client,
            "stop": lambda self: setattr(self, "stopped", True),
        },
    )()
    ui.positioner = old_positioner
    ui.axis_client = new_client
    ui.settings = {}
    ui.thread_manager = object()
    ui.tracked_object = object()
    ui.logger = type("Logger", (), {"error": lambda self, message: None})()

    assert ui._ensure_positioner() is True

    assert old_positioner.stopped is True
    assert ui.positioner is not old_positioner
    assert ui.positioner.axis_client_qt is new_client


def test_stopped_tracking_still_displays_selected_target_setpoints_and_errors():
    ui = TrackingUiStub()
    ui._manual_control_mode = True
    ui._positioning_motion_expected = False
    ui.tracker = None
    ui.positioner = None
    ui.tracked_object = type("Target", (), {"az_set": 125.0, "el_set": 35.0})()
    antenna = type("Antenna", (), {"az": 123.5, "el": 36.0})()
    ui.axis_client = type("AxisClient", (), {"antenna": antenna})()
    ui.settings = {"ANTENNA": {"az_error_threshold": 0.05, "el_error_threshold": 0.05}}
    ui.logger = type("Logger", (), {"error": lambda self, message: None})()
    ui.label_antenna_status = WidgetStub()
    ui.label_antenna_az_set_deg = WidgetStub()
    ui.label_antenna_el_set_deg = WidgetStub()
    ui.label_antenna_az_error = WidgetStub()
    ui.label_antenna_el_error = WidgetStub()
    ui.pushButton_antenna_track = WidgetStub()
    ui.g1 = GaugeStub()
    ui.g2 = GaugeStub()
    ui.stop_tracking_ui_timer = lambda: None

    ui._update_tracking_ui()

    assert ui.g1.setpoint == 125.0
    assert ui.g2.setpoint == 35.0
    assert ui.g1.error == -1.5
    assert ui.g2.error == 1.0


def test_fixed_reference_pick_loads_static_setpoints_without_ephemeris_start():
    ui = TrackingUiStub()
    ui._fixed_references_by_name = {
        "cold sky": {
            "name": "Cold Sky",
            "description": "Known quiet direction",
            "azimuth": 120.0,
            "elevation": 45.0,
        }
    }
    ui.positioner = None
    ui.tracked_object = type("Target", (), {})()
    ui.ephem = type(
        "Ephem",
        (),
        {
            "stop_object": lambda self, key: setattr(self, "stopped_key", key),
            "start_object": lambda self, *args, **kwargs: (_ for _ in ()).throw(AssertionError("unexpected start")),
        },
    )()
    ui.ui_update_tracked_display = lambda payload: setattr(ui, "display_payload", payload)
    ui._update_tracking_ui = lambda: setattr(ui, "gauges_updated", True)
    ui.status_bar = type("StatusBar", (), {"showMessage": lambda self, *args: None})()
    ui.logger = type("Logger", (), {"error": lambda self, message: None})()

    ui._on_multi_pick("Reference", "Cold Sky")

    assert ui.ephem.stopped_key == "primary"
    assert ui.tracked_object.az_set == 120.0
    assert ui.tracked_object.el_set == 45.0
    assert ui.display_payload["name"] == "Cold Sky"
    assert ui.gauges_updated is True
