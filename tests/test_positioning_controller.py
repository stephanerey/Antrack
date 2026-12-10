import time
from types import SimpleNamespace

from antrack.tracking.pass_trackability import PreviewLimits
from antrack.tracking.positioning import PositioningController
from antrack.tracking.reacquisition import MotionEnvelope


class ThreadManagerStub:
    def __init__(self):
        self.worker = SimpleNamespace(abort=False)

    def get_worker(self, name):
        return self.worker

    def stop_thread(self, name):
        self.worker.abort = True


class AxisClientStub:
    def __init__(self):
        self.antenna = SimpleNamespace(
            az=330.0,
            el=20.0,
            az_setrate=0.0,
            el_setrate=0.0,
            endstop_az=0,
            endstop_el=0,
            last_update_monotonic=None,
        )
        self.axis_status = {}
        self.stops = []
        self.polling_intervals = (0.2, 1.0)

    def current_mode(self):
        return "axis_driver"

    def supports_absolute_targets(self):
        return False

    def stop_az(self):
        self.stops.append("az")

    def stop_el(self):
        self.stops.append("el")


def test_positioning_aborts_with_explicit_reason_when_route_is_forbidden():
    client = AxisClientStub()
    tracked = SimpleNamespace(az_set=183.36, el_set=0.5, az_error=0.0, el_error=0.0)
    controller = PositioningController(
        client,
        {
            "ANTENNA": {
                "az_forbidden_ranges": "325-352",
                "el_forbidden_ranges": "-10-0, 85-100",
            }
        },
        ThreadManagerStub(),
        tracked,
    )

    controller._loop(interval=0.001)

    assert controller.last_stop_reason == "forbidden route on AZ"
    assert client.stops


def test_positioning_firmware_return_never_sends_automatic_stop_to_recovering_axis():
    client = AxisClientStub()
    client.antenna.endstop_el = 3
    controller = PositioningController(client, {}, ThreadManagerStub(), SimpleNamespace(az_set=15.0, el_set=40.0))
    controller._loop(interval=0.001)

    assert controller.last_stop_reason == "firmware endstop forced return on EL"
    assert client.stops == ["az"]
    controller.stop()
    assert client.stops == ["az", "az", "el"]


def test_positioning_holds_when_confirmed_axis_limits_exclude_target():
    client = AxisClientStub()
    client.antenna.az_uncorrected = client.antenna.az
    client.antenna.el_uncorrected = client.antenna.el
    client.antenna.last_update_monotonic = time.monotonic()
    envelope = MotionEnvelope(0.0, 360.0, el_min_deg=5.0, el_max_deg=40.0)
    client.get_effective_axis_limits = lambda _settings: (PreviewLimits(), envelope, "axis")
    controller = PositioningController(client, {}, ThreadManagerStub(), SimpleNamespace(az_set=15.0, el_set=45.0))
    controller._loop(interval=0.001)

    assert controller.last_stop_reason == "forbidden route on AZ, EL"
    assert client.stops == ["az", "el"]
