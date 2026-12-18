from concurrent.futures import Future
from types import SimpleNamespace

import pytest
from PyQt5.QtCore import QObject, QSettings, Qt, pyqtSignal
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QTabWidget

from antrack.gui.favorites import FavoriteTargets
from antrack.gui.target_table import PREVIEW_LIMIT, TargetEntry, TargetTable
from antrack.gui.tracking_ui import TrackingUiMixin
from antrack.gui.widgets.multi_track_card import FavoriteTrackStrip, MultiTrackTabsManager


class FakeEphemeris(QObject):
    pose_updated = pyqtSignal(str, dict)

    def __init__(self):
        super().__init__()
        self.satellites = [(f"Satellite {index:02d}", 1000 + index) for index in range(35)]
        self.started = []
        self.stopped = []
        self.browsed = []
        self.star_catalog_calls = 0
        self.context_id = 1

    def tle_groups(self, *, cached_only=False):
        assert cached_only
        return ["test"]

    def tle_list_satellites(self, group, *, cached_only=False):
        assert group == "test"
        assert cached_only
        return self.satellites

    def sc_groups(self):
        return ["Active", "Archived"]

    def sc_list_spacecrafts(self, group):
        return ["Voyager 1", "JUNO"] if group == "Active" else ["Cassini"]

    def star_catalog_entries(self):
        self.star_catalog_calls += 1
        return [("Polaris", "Polaris (HIP 11767)"), ("HIP 118322", "HIP 118322")]

    def rs_groups(self):
        return ["Calibrators"]

    def rs_list_sources(self, group):
        assert group == "Calibrators"
        return ["Cassiopeia A"]

    def data_status(self, _object_type, _group):
        return {"source": "Fixture"}

    def start_object(self, key, object_type, query, interval):
        self.started.append((key, object_type, query, interval))

    def stop_object(self, key):
        self.stopped.append(key)

    def browse_context_id(self):
        return self.context_id

    def browse_pose(self, object_type, query, *, include_pass=False):
        self.browsed.append((object_type, query, include_pass))
        return {"az": 34.0, "el": 12.5, "visible_now": True}


def _complete_task(func, *args):
    future = Future()
    future.set_result(func(*args))
    return future


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def browser(app):
    service = FakeEphemeris()
    table = TargetTable(submit_task=_complete_task, format_time=lambda stamp: stamp)
    table.resize(1100, 640)
    table.show()
    table.bind_ephemeris(service)
    table._finish_catalog()
    app.processEvents()
    yield table, service
    table.close()


def test_table_mouse_and_keyboard_request_one_selection_each_without_programmatic_activation(browser, app):
    table, _ = browser
    requested = []
    table.target_requested.connect(requested.append)
    second = next(table.model.index(row, 1) for row, entry in enumerate(table.model.rows) if entry.query == "Venus")

    table.view.setCurrentIndex(second)
    app.processEvents()
    assert requested == []

    QTest.mouseClick(table.view.viewport(), Qt.LeftButton, pos=table.view.visualRect(second).center())
    QTest.keyClick(table.view, Qt.Key_Return)
    QTest.keyClick(table.view, Qt.Key_Space)
    assert [entry.query for entry in requested] == ["Venus", "Venus", "Venus"]


def test_catalog_category_order_and_favorites_follow_the_same_tiles(browser, tmp_path):
    table, service = browser
    tabs = QTabWidget()
    tabs.resize(1500, 210)
    favorites = FavoriteTargets(QSettings(str(tmp_path / "favorites.ini"), QSettings.IniFormat))
    manager = MultiTrackTabsManager(service, lambda *_: None, tabs)
    manager.bind_favorites(favorites)
    table.bind_favorites(favorites)
    categories = ["Solar System", "Satellites", "Spacecrafts (DSN)", "Stars", "Radiosources"]
    assert [table.type_combo.itemText(i) for i in range(table.type_combo.count())] == categories
    assert [tabs.tabText(i) for i in range(tabs.count())] == [*categories, "User References"]

    def toggle(query, checked):
        row = next(i for i, entry in enumerate(table.model.rows) if entry.query == query)
        assert table.model.setData(table.model.index(row, 0), checked, Qt.CheckStateRole)

    solar = tabs.widget(0).findChild(FavoriteTrackStrip)
    assert any(card.target_query == "Sun" for card in solar.cards.values())
    toggle("Sun", Qt.Unchecked)
    assert all(card.target_query != "Sun" for card in solar.cards.values())

    table.type_combo.setCurrentText("Stars")
    table._finish_catalog()
    table.search.setText("HIP118322")
    assert [row.query for row in table.model.rows] == ["HIP 118322"]
    toggle("HIP 118322", Qt.Checked)
    stars = tabs.widget(3).findChild(FavoriteTrackStrip)
    expected_stars = ["Sirius", "Polaris", "Betelgeuse", "HIP 118322"]
    assert [card.target_query for card in stars.cards.values()] == expected_stars

    table.type_combo.setCurrentText("Radiosources")
    table._finish_catalog()
    toggle("Cassiopeia A", Qt.Checked)
    radiosources = tabs.widget(4).findChild(FavoriteTrackStrip)
    assert [card.target_query for card in radiosources.cards.values()] == ["Cassiopeia A"]
    assert [card.target_query for card in stars.cards.values()] == expected_stars

    table.type_combo.setCurrentText("Stars")
    table.refresh_catalog()
    assert service.star_catalog_calls == 1
    assert table.entry_for("Star", "11767").query == "Polaris"
    manager.stop_all()
    tabs.close()


def test_satellite_identity_survives_catalog_rename_and_refresh_without_applying(browser):
    table, _ = browser
    service = table._ephem
    table.type_combo.setCurrentText("Satellites")
    table._finish_catalog()
    requested = []
    table.target_requested.connect(requested.append)
    selected = table.model.index(2, 1)
    table.view.setCurrentIndex(selected)
    table.set_active(table.current_entry())

    service.satellites[2] = ("Renamed spacecraft", 1002)
    service.satellites.reverse()
    table.refresh_catalog()
    table._finish_catalog()

    assert table.current_entry().query == "1002"
    assert table.current_entry().name == "Renamed spacecraft"
    assert table.model.data(table.view.currentIndex()) == "Renamed spacecraft · Active"
    assert requested == []


def test_viewport_is_bounded_and_never_uses_live_subscriptions(browser, app):
    table, service = browser
    table.type_combo.setCurrentText("Satellites")
    table._finish_catalog()
    app.processEvents()
    table._poll_browse()
    first = {query for _, query, _ in service.browsed}
    assert 0 < len(first) <= PREVIEW_LIMIT

    table.view.scrollToBottom()
    table._poll_browse()
    assert {query for _, query, _ in service.browsed} - first
    assert service.started == service.stopped == []
    table.hide()
    count = len(service.browsed)
    table._poll_browse()
    assert len(service.browsed) == count


def test_positions_fill_the_viewport_before_a_single_forecast(browser):
    table, service = browser
    assert len(table.model.rows) == 10
    table._poll_browse()
    assert len(service.browsed) == PREVIEW_LIMIT
    assert not any(forecast for _, _, forecast in service.browsed)

    table._poll_browse()
    assert "Sun" in {query for _, query, _ in service.browsed}
    assert not any(forecast for _, _, forecast in service.browsed)
    table._poll_browse()
    assert sum(forecast for _, _, forecast in service.browsed) == 1
    assert len(table.model.poses) == 10


def test_selection_filter_and_return_keep_valid_poses_without_resetting_scroll(browser, app):
    table, _ = browser
    table.type_combo.setCurrentText("Satellites")
    table._finish_catalog()
    app.processEvents()
    table.view.scrollToBottom()
    table._poll_browse()
    table._poll_browse()
    entry = next(entry for entry in table._visible_entries() if entry.identity in table.model.poses)
    scroll = table.view.verticalScrollBar().value()
    resets = []
    table.model.modelReset.connect(lambda: resets.append(True))
    table.set_active(entry)

    assert resets == []
    assert table.view.verticalScrollBar().value() == scroll
    assert table.model.poses[entry.identity]["az"] == 34.0

    table.search.setText(entry.name)
    table.search.clear()
    assert table.model.poses[entry.identity]["az"] == 34.0


def test_spacecraft_browsing_uses_local_previews_and_shows_primary_pose(browser):
    table, service = browser
    table.type_combo.setCurrentText("Spacecrafts (DSN)")
    table._finish_catalog()
    table._poll_browse()
    table._poll_browse()
    assert service.started == []
    assert {query for kind, query, _ in service.browsed if kind == "Spacecraft"} == {"Voyager 1", "JUNO"}
    entry = table.model.rows[0]
    table.set_active(entry)
    service.pose_updated.emit(
        "primary",
        {"object_type": "Spacecraft", "name": entry.query, "az": 35.0, "el": 27.0, "visible_now": True},
    )

    assert table.model.data(table.model.index(0, 2)) == "35.00°"
    assert table.model.data(table.model.index(0, 4)) == "Visible"


def test_visible_spacecraft_requests_refresh_and_shows_download_progress(browser, monkeypatch):
    table, service = browser
    queued = []
    service.queue_spacecraft_refresh = lambda names: queued.append(tuple(names))
    service.spacecraft_refresh_status = lambda _name: "queued"
    service.browse_pose = lambda *_args, **_kwargs: {"az": None, "el": None, "data_error": "No local trajectory"}

    table.type_combo.setCurrentText("Spacecrafts (DSN)")
    table._finish_catalog()
    table._poll_browse()
    table._poll_browse()
    assert set(queued[0]) == {"Voyager 1", "JUNO"}
    assert table.model.index(0, 4).data() == "Fetching…"
    assert "Horizons" in table.model.index(0, 4).data(Qt.ToolTipRole)
    assert service.started == []

    service.spacecraft_refresh_status = lambda _name: "ready"
    service.browse_pose = lambda *_args, **_kwargs: {"az": 34.0, "el": 12.5, "visible_now": True, "data_error": None}
    table._pose_times.clear()
    table._poll_browse()
    table._poll_browse()
    assert table.model.index(0, 2).data() == "34.00°"
    assert table.model.index(0, 4).data() == "Visible"
    assert "Waiting" not in (table.model.index(0, 4).data(Qt.ToolTipRole) or "")

    queued.clear()
    service.spacecraft_refresh_status = lambda _name: "unavailable"
    service.browse_pose = lambda *_args, **_kwargs: {"az": None, "el": None, "data_error": "No local trajectory"}
    table.group_combo.setCurrentText("Archived")
    table._finish_catalog()
    table._poll_browse()
    table._poll_browse()
    assert not queued
    assert table.model.index(0, 4).data() == "No data"


def test_observer_change_drops_an_old_batch_without_using_live_subscriptions(browser):
    table, service = browser
    table._poll_browse()
    service.context_id += 1
    table._poll_browse()
    assert table.model.poses == {}
    table._poll_browse()
    assert table.model.poses


def test_live_motion_pauses_the_browse_worker_and_stop_resumes_it(browser):
    table, service = browser
    entry = table.model.rows[0]
    table.set_active(entry)
    table._poll_browse()
    initial = len(service.browsed)
    assert initial

    table.set_motion_active(True)
    table._poll_browse()
    assert len(service.browsed) == initial
    service.pose_updated.emit(
        "primary",
        {"object_type": entry.object_type, "name": entry.query, "az": 24.0, "el": 30.0, "visible_now": True},
    )
    assert table.model.data(table.model.index(0, 2)) == "24.00°"

    table.set_motion_active(False)
    table._poll_browse()
    assert len(service.browsed) > initial


def test_visibility_and_upcoming_aos_sort_qualified_values_before_unknowns(browser):
    table, _ = browser
    entries = table.model.rows[:4]
    table.model.update_pose(entries[0].identity, {"visible_now": True, "aos_utc": "2000-01-01 01:00:00"})
    table.model.update_pose(entries[1].identity, {"visible_now": False, "aos_utc": "2099-01-01 03:00:00"})
    table.model.update_pose(entries[2].identity, {"visible_now": True, "aos_utc": "2099-01-01 02:00:00"})
    table._sort_by(4)
    assert table.model.rows[:3] == [entries[0], entries[2], entries[1]]
    table._sort_by(4)
    assert table.model.rows[:3] == [entries[1], entries[0], entries[2]]
    table._sort_by(6)
    assert table.model.rows[:2] == [entries[2], entries[1]]
    table._sort_by(6)
    assert table.model.rows[:2] == [entries[1], entries[2]]

    table.model.update_pose(
        entries[0].identity, {
            "visible_now": True, "aos_utc": "2000-01-01 01:00:00", "next_aos_utc": "2099-01-01 01:30:00",
        },
    )
    table._sort_by(6)
    assert table.model.rows[:3] == [entries[0], entries[2], entries[1]]
    assert table.model.data(table.model.index(0, 6)) == "2099-01-01 01:30:00"


def test_favorite_checkbox_does_not_select_or_reorder_targets(browser, app):
    class Favorites(QObject):
        changed = pyqtSignal(str, str, bool)

        @staticmethod
        def supports(kind):
            return kind == "Artificial Satellite"

        def contains(self, kind, query, *, label):
            return (kind, query, label) in selected

        def set_favorite(self, kind, query, enabled, *, label):
            item = kind, query, label
            selected.add(item) if enabled else selected.discard(item)
            self.changed.emit(kind, query, enabled)

    table, _ = browser
    table.type_combo.setCurrentText("Satellites")
    table._finish_catalog()
    app.processEvents()
    selected = set()
    requested = []
    table.target_requested.connect(requested.append)
    favorites = Favorites()
    table.bind_favorites(favorites)
    entry = table.model.rows[0]
    index = table.model.index(0, 0)
    table.view.setCurrentIndex(index)
    QTest.keyClick(table.view, Qt.Key_Space)

    assert selected == {(entry.object_type, entry.query, entry.name)}
    assert requested == []
    assert table.model.index(0, 0).data(Qt.CheckStateRole) == Qt.Checked


@pytest.mark.parametrize("busy", [None, "tracker", "positioner", "scan", "pending", "jog"])
def test_activation_only_changes_primary_when_idle(busy):
    calls = []
    owner = TrackingUiMixin()
    owner._auto_restart_tracking = True
    owner.tracker = SimpleNamespace(is_running=lambda: busy == "tracker")
    owner.positioner = SimpleNamespace(is_running=lambda: busy == "positioner")
    owner._scan_current_stage = "settle" if busy == "scan" else "idle"
    owner._tracking_start_request = object() if busy == "pending" else None
    owner._manual_jog_state = {"az": "CW"} if busy == "jog" else {}
    owner.status_bar = SimpleNamespace(showMessage=lambda *_: None)
    owner.ephem = SimpleNamespace(start_object=lambda *args, **kw: calls.append((args, kw)))
    owner._prime_selected_target_display = lambda name, kind: calls.append((kind, name))
    owner.request_calibration_plot_refresh = lambda **kw: calls.append(kw)
    entry = TargetEntry("Artificial Satellite", "25544", "ISS")

    assert owner._activate_target(entry) is (busy is None)

    if busy is None:
        assert calls == [
            ("Artificial Satellite", "ISS"),
            (("primary", "Artificial Satellite", "25544"), {"interval": 0.1}),
            {"step_s": 2.0, "target": ("Artificial Satellite", "25544")},
        ]
        assert owner._auto_restart_tracking is False
    else:
        assert calls == []
        assert owner._auto_restart_tracking is True
