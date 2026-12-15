from concurrent.futures import Future
from types import SimpleNamespace

import pytest
from PyQt5.QtWidgets import QApplication

from antrack.core.axis.axis_driver_constants import ENDSTOP_REGISTER, MOTION_STATE_REGISTER, RELEASE_REGISTER
from antrack.gui.axis_parameters_ui import AxisParametersPage
from antrack.gui.connection_ui import ConnectionUiMixin


def test_axis_parameters_tab_reports_cached_values_and_ignores_replaced_controller():
    app = QApplication.instance() or QApplication([])
    future = Future()
    reads = []
    snapshot = {
        "connected": True,
        "axes": {
            "AZ": {"firmware": "1.24", "registers": {RELEASE_REGISTER: {"value": 124, "age_s": 0.3},
                                                     ENDSTOP_REGISTER: {"value": 1, "age_s": 0.5}}},
            "EL": {"firmware": "1.26", "registers": {RELEASE_REGISTER: {"value": 126, "age_s": 0.2},
                                                     ENDSTOP_REGISTER: {"value": 2, "age_s": 0.6}}},
        },
        "limits": None,
    }

    def refresh():
        reads.append(True)
        return future

    controller = SimpleNamespace(get_axis_driver_parameters=lambda: snapshot, refresh_axis_driver_parameters=refresh)
    state = SimpleNamespace(controller=controller, reason="Cached values")
    page = AxisParametersPage(lambda: (state.controller, state.reason), {"AXIS_REPOSITIONING": {"limits_source": "axis"}})
    try:
        def values_for(name):
            row = next(index for index in range(page.table.rowCount()) if page.table.item(index, 0).text() == name)
            return tuple(page.table.item(row, column).text() for column in range(1, page.table.columnCount()))

        assert not page.read_button.isEnabled()
        assert values_for("Firmware")[:2] == ("1.24", "1.26")
        assert values_for("Endstop")[:2] == ("Monitoring", "Reached")
        assert values_for("Endstop")[-1] == "0.5 s / 0.6 s"
        assert values_for("Effective limits source")[0] == "Local settings"

        state.reason = ""
        page._update_table()
        page.read_button.click()
        assert reads == [True]
        assert not page.read_button.isEnabled()

        future.set_result({"status": "refreshed", "detail": "", "snapshot": snapshot})
        snapshot["limits"] = {
            "AZ": {"cw_deg": 328.5, "ccw_deg": -20.0, "cw_raw": 32850, "ccw_raw": 63536, "endstop_raw": 1},
            "EL": {"cw_deg": 82.0, "ccw_deg": 4.5, "cw_raw": 8200, "ccw_raw": 450, "endstop_raw": 1},
            "measured_at": 1_700_000_000.0, "age_s": 0.4,
        }
        page._update_table()
        assert "Both axes responded" in page.status.text()
        assert values_for("Effective limits source")[0] == "Axis RS485"
        assert values_for("CW soft limit")[:2] == ("328.50", "82.00")
        assert values_for("CCW soft limit")[:2] == ("-20.00", "4.50")
        assert values_for("Active forbidden sectors")[:2] == ("328.5…340", "0…4.5, 82…90")
        assert values_for("Mechanical travel for preview")[:2] == ("-20…328.5", "4.5…82")

        future = Future()
        page.read_button.click()
        assert reads == [True, True]

        state.controller = None
        page._update_table()
        assert future.cancelled()
        assert values_for("Firmware")[:2] == ("—", "—")
        assert values_for("Effective limits source")[0] == "Local settings"
    finally:
        page.close()
        app.processEvents()


@pytest.mark.parametrize(("selection", "source", "active", "travel"), [
    ("auto", "Axis RS485", ("326…351", "85…90"), ("-9…326", "0…85")),
    ("local", "Local settings", ("325…352", "-10…0, 85…100"), ("—", "—")),
])
def test_axis_parameters_distinguishes_wrapped_readback_from_effective_limits(selection, source, active, travel):
    app = QApplication.instance() or QApplication([])
    snapshot = {
        "connected": True,
        "limits": {
            "AZ": {"cw_deg": 326.0, "ccw_deg": -304.36, "cw_raw": 32600, "ccw_raw": 35100, "endstop_raw": 1},
            "EL": {"cw_deg": 85.0, "ccw_deg": 0.0, "cw_raw": 8500, "ccw_raw": 0, "endstop_raw": 1},
            "measured_at": 1_700_000_000.0,
            "age_s": 0.4,
        },
    }
    settings = {
        "AXIS_REPOSITIONING": {"limits_source": selection},
        "ANTENNA": {"az_forbidden_ranges": "325-352", "el_forbidden_ranges": "-10-0, 85-100"},
    }
    controller = SimpleNamespace(get_axis_driver_parameters=lambda: snapshot)
    page = AxisParametersPage(lambda: (controller, ""), settings)
    try:
        rows = {
            page.table.item(row, 0).text(): tuple(
                page.table.item(row, column).text() for column in range(1, page.table.columnCount())
            )
            for row in range(page.table.rowCount())
        }
        assert rows["Effective limits source"][:2] == (source, source)
        assert rows["CW soft limit"][:2] == ("326.00", "85.00")
        assert rows["CCW soft limit"][:4] == ("351.00", "0.00", "°", "RS485 · FC03 · 109 (wrapped AZ)")
        assert rows["Active forbidden sectors"][:2] == active
        assert rows["Local forbidden sectors"][:2] == ("325…352", "-10…0, 85…100")
        assert rows["Mechanical travel for preview"][:2] == travel
        assert snapshot["limits"]["AZ"]["ccw_deg"] == -304.36
    finally:
        page.close()
        app.processEvents()


def test_preview_stationary_check_rejects_stale_or_moving_readback():
    az = {"value": 10, "age_s": 0.2}
    el = {"value": 10, "age_s": 0.8}
    snapshot = {
        "connected": True,
        "axes": {axis: {"registers": {MOTION_STATE_REGISTER: sample}} for axis, sample in (("AZ", az), ("EL", el))},
    }
    owner = SimpleNamespace(
        axis_client=SimpleNamespace(get_axis_driver_parameters=lambda: snapshot),
        _axis_status_stale_timeout=lambda: 2.0,
    )
    stationary = ConnectionUiMixin.preview_axes_stationary
    assert stationary(owner)
    el["age_s"] = 3.0
    assert not stationary(owner)
    el.update(value=100, age_s=0.2)
    assert not stationary(owner)
