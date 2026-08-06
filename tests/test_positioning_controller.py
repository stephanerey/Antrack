from types import SimpleNamespace

from antrack.tracking.positioning import PositioningController


class ThreadManagerStub:
    def __init__(self):
        self.worker = SimpleNamespace(abort=False)

    def get_worker(self, name):
        return self.worker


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
