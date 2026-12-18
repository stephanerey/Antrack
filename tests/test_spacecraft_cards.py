from concurrent.futures import Future
from datetime import datetime, timedelta, timezone

import pytest
from PyQt5.QtCore import QObject, QSettings, pyqtSignal
from PyQt5.QtWidgets import QApplication, QScrollBar, QTabWidget, QToolButton, QWidget

from antrack.gui.favorites import FavoriteTargets
from antrack.gui.widgets.multi_track_card import (
    CARD_IDLE, PASTEL_GREEN, FavoriteTrackStrip, MultiTrackStrip, MultiTrackTabsManager,
)


class CardEphemeris(QObject):
    pose_updated = pyqtSignal(str, dict)

    def __init__(self):
        super().__init__()
        self.starts = []
        self.stops = []
        self.refreshes = []
        self.refresh_states = {}

    def start_object(self, *args, **kwargs):
        self.starts.append((args, kwargs))

    def stop_object(self, key):
        self.stops.append(key)

    def browse_pose(self, *_args, **_kwargs):
        raise AssertionError("The test supplies the worker result asynchronously")

    def queue_spacecraft_refresh(self, names, *, priority):
        self.refreshes.append((tuple(names), priority))

    def spacecraft_refresh_status(self, name):
        return self.refresh_states.get(name, "idle")


@pytest.fixture
def application(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    instance = QApplication.instance() or QApplication([])
    yield instance


def test_spacecraft_cards_page_saved_targets_and_keep_full_titles(application, tmp_path):
    ephem = CardEphemeris()
    tabs = QTabWidget()
    tabs.addTab(QWidget(), "Solar System")
    picks = []
    manager = MultiTrackTabsManager(ephem, lambda *target: picks.append(target), tabs)
    title = "BepiColombo (Mercury Planetary Orbiter)"
    favorites = FavoriteTargets(
        QSettings(str(tmp_path / "favorites.ini"), QSettings.IniFormat),
        defaults={"Spacecraft": [title] + [f"Probe {index}" for index in range(1, 28)]},
    )
    manager.bind_favorites(favorites)

    page = tabs.findChild(QWidget, "tab_spacecraft")
    tabs.setCurrentWidget(page)
    strip = page.findChild(FavoriteTrackStrip)
    assert len(strip.cards) == 9
    first_card = next(iter(strip.cards.values()))
    assert first_card.title() != title
    assert title in first_card.toolTip()
    assert first_card.lbl_next.text() == "-"
    assert CARD_IDLE in first_card.styleSheet()

    strip.next_button.click()
    assert len(strip.cards) == 9
    assert next(iter(strip.cards.values())).target_name == "Probe 9"
    strip.next_button.click()
    assert len(strip.cards) == 9
    strip.next_button.click()
    assert len(strip.cards) == 1
    assert not strip.next_button.isEnabled()

    favorite = next(iter(strip.cards.values()))
    favorite.clicked.emit("Spacecraft", favorite.target_query)
    assert picks == [("Spacecraft", "Probe 27")]
    favorites.set_favorite("Spacecraft", "Probe 27", False)
    assert len(strip.cards) == 9
    assert next(iter(strip.cards.values())).target_name == "Probe 18"
    assert not strip.next_button.isEnabled()
    manager.stop_all()
    assert not ephem.starts
    assert not ephem.stops
    tabs.close()


def test_solar_cards_page_without_horizontal_scroll_on_wide_or_narrow_tabs(application, tmp_path):
    tabs = QTabWidget()
    page = QWidget()
    tabs.addTab(page, "Solar System")
    manager = MultiTrackTabsManager(CardEphemeris(), lambda *_: None, tabs)
    names = ("Sun", "Moon", "Mercury", "Venus", "Mars", "Jupiter", "Saturn", "Uranus", "Neptune", "Pluto")
    favorites = FavoriteTargets(QSettings(str(tmp_path / "favorites.ini"), QSettings.IniFormat))
    manager.bind_favorites(favorites)
    strip = page.findChild(MultiTrackStrip)

    def visible_names():
        application.processEvents()
        visible = [card for card in strip.cards.values() if card.isVisible()]
        assert strip.findChild(QScrollBar) is None
        assert all(card.geometry().right() < strip.row.parentWidget().width() for card in visible)
        return tuple(card.target_name for card in visible)

    try:
        tabs.resize(1480, 220)
        tabs.show()
        assert visible_names() == names[:9]
        strip.next_button.click()
        assert visible_names() == ("Pluto",)
        strip.previous_button.click()
        assert visible_names() == names[:9]

        tabs.resize(1000, 220)
        first = visible_names()
        assert 1 < len(first) < 9
        strip.next_button.click()
        assert first + visible_names() == names
    finally:
        tabs.close()


def test_spacecraft_cards_only_show_current_matching_primary_pose(application, tmp_path):
    ephem = CardEphemeris()
    tabs = QTabWidget()
    manager = MultiTrackTabsManager(ephem, lambda *_: None, tabs, time_formatter=lambda utc, **_: utc)
    favorites = FavoriteTargets(
        QSettings(str(tmp_path / "favorites.ini"), QSettings.IniFormat),
        defaults={"Spacecraft": ["Voyager 1", "Voyager 2"]},
    )
    manager.bind_favorites(favorites)
    strip = tabs.findChild(QWidget, "tab_spacecraft").findChild(FavoriteTrackStrip)
    cards = {card.target_name: card for card in strip.cards.values()}
    pose = {
        "object_type": "Spacecraft",
        "name": "Voyager 1",
        "az": 193.2,
        "el": 28.2,
        "max_el_deg": 42.0,
        "aos_utc": "2026-12-08 10:00:00",
        "los_utc": "2026-12-08 13:00:00",
    }

    ephem.pose_updated.emit("other", pose)
    ephem.pose_updated.emit("primary", {**pose, "object_type": "Star"})
    assert cards["Voyager 1"].lbl_now.text() == "-"

    ephem.pose_updated.emit("primary", pose)
    assert cards["Voyager 1"].lbl_now.text() == "193.2°"
    assert cards["Voyager 1"].lbl_maxel.text() == "28.2° / max: 42.0°"
    assert cards["Voyager 1"].lbl_aos.text() == pose["aos_utc"]
    assert cards["Voyager 1"].lbl_los.text() == pose["los_utc"]
    assert PASTEL_GREEN in cards["Voyager 1"].styleSheet()
    assert cards["Voyager 2"].lbl_now.text() == "-"
    cards["Voyager 2"].clicked.emit("Spacecraft", "Voyager 2")
    assert cards["Voyager 1"].lbl_now.text() == "193.2°"

    ephem.pose_updated.emit("primary", {**pose, "name": "Voyager 2", "data_error": "No cached track"})
    assert cards["Voyager 1"].lbl_now.text() == "-"
    assert cards["Voyager 1"].lbl_aos.text() == "-"
    assert cards["Voyager 2"].lbl_next.text() == "Unavailable"
    assert "No cached track" in cards["Voyager 2"].lbl_next.toolTip()
    assert cards["Voyager 2"].lbl_now.text() == "-"

    ephem.pose_updated.emit("primary", {**pose, "name": "Voyager 2"})
    manager.clear_spacecraft_pose()
    assert cards["Voyager 2"].lbl_now.text() == "-"
    assert cards["Voyager 2"].lbl_next.text() == "-"

    voyager = cards["Voyager 2"]
    below_horizon = {"object_type": "Spacecraft", "name": "Voyager 2", "az": 152.5, "el": -25.0}
    ephem.pose_updated.emit("primary", below_horizon)
    assert voyager.lbl_next.text() == "-"
    ephem.pose_updated.emit("primary", {**below_horizon, "pass_status": "below_horizon_all_day"})
    assert voyager.lbl_aos.text() == "-"
    assert voyager.lbl_next.text() == "No rise in 24 h"
    assert "horizon" in voyager.lbl_next.toolTip().lower()
    assert voyager.lbl_now.text() == "152.5°"
    assert voyager.lbl_maxel.text().startswith("-25.0°")

    aos = datetime.now(timezone.utc) + timedelta(hours=1)
    ephem.pose_updated.emit(
        "primary",
        {**below_horizon, "pass_status": "below_horizon_all_day", "aos_utc": aos.strftime("%Y-%m-%d %H:%M:%S")},
    )
    assert voyager.lbl_next.text().startswith("AOS ")
    assert not ephem.starts
    tabs.close()


def test_reference_menu_adds_configured_favorite_without_selecting_it(application, tmp_path):
    ephem = CardEphemeris()
    tabs = QTabWidget()
    selected = []
    deletion_requests = []
    manager = MultiTrackTabsManager(ephem, lambda *target: selected.append(target), tabs)
    favorites = FavoriteTargets(QSettings(str(tmp_path / "favorites.ini"), QSettings.IniFormat))
    references = [{"name": "Check", "description": "Calibration", "azimuth": 170.0, "elevation": 25.0}]
    manager.bind_favorites(favorites, fixed_references=references, delete_reference=lambda: deletion_requests.append(True))

    page = tabs.findChild(QWidget, "tab_references")
    strip = page.findChild(FavoriteTrackStrip)
    action = strip._reference_actions["check"]
    assert not strip.cards and not action.isChecked()
    action.trigger()
    assert favorites.contains("Reference", "Check")
    assert not selected
    card = next(iter(strip.cards.values()))
    assert card.azimuth == 170 and card.elevation == 25
    card.clicked.emit("Reference", "Check")
    assert selected == [("Reference", "Check")]
    action.trigger()
    assert not strip.cards
    assert not favorites.contains("Reference", "Check")
    delete = strip.findChild(QToolButton, "deleteUserReference")
    assert delete.isEnabled()
    delete.click()
    assert deletion_requests == [True]
    manager.update_references({})
    assert not delete.isEnabled()
    tabs.close()


def test_visible_cards_use_one_cache_job_without_overwriting_primary(application, tmp_path):
    ephem = CardEphemeris()
    tabs = QTabWidget()
    tabs.addTab(QWidget(), "Solar System")
    manager = MultiTrackTabsManager(ephem, lambda *_: None, tabs)
    favorites = FavoriteTargets(
        QSettings(str(tmp_path / "favorites.ini"), QSettings.IniFormat),
        defaults={"Solar System": ["Sun"], "Spacecraft": ["Voyager 1"]},
    )
    submissions = []

    def submit_task(method, kind, query, *, include_pass):
        assert method == ephem.browse_pose
        future = Future()
        submissions.append((kind, query, include_pass, future))
        return future

    manager.bind_favorites(favorites, submit_task=submit_task)
    manager._browse_timer.stop()
    tabs.resize(800, 220)
    tabs.show()
    application.processEvents()
    sun = next(iter(tabs.currentWidget().findChild(FavoriteTrackStrip).cards.values()))
    manager._browse_tick()
    manager._browse_tick()
    assert [job[:3] for job in submissions] == [("Solar System", "Sun", False)]
    submissions[0][-1].set_result({"az": 100.0, "el": 30.0})
    manager._browse_tick()
    assert sun.lbl_now.text() == "100.0°"
    assert submissions[1][:3] == ("Solar System", "Sun", True)

    page = tabs.findChild(QWidget, "tab_spacecraft")
    tabs.setCurrentWidget(page)
    application.processEvents()
    submissions[1][-1].set_result({"az": 101.0, "el": 30.0})
    manager._browse_tick()
    assert sun.lbl_now.text() == "100.0°"
    assert submissions[-1][:3] == ("Spacecraft", "Voyager 1", False)
    strip = page.findChild(FavoriteTrackStrip)
    voyager = next(iter(strip.cards.values()))
    ephem.pose_updated.emit("primary", {"object_type": "Spacecraft", "name": "Voyager 1", "az": 19.0, "el": 5.0})
    submissions[-1][-1].set_result({"data_error": "No cached track"})
    manager._browse_tick()
    assert voyager.lbl_now.text() == "19.0°"
    manager.clear_spacecraft_pose()
    assert voyager.lbl_now.text() == "-"
    assert voyager.lbl_next.text() == "Unavailable"
    assert not ephem.starts
    manager.stop_all()
    tabs.close()


def test_visible_spacecraft_favorites_warm_trajectories_even_with_pose_worker_busy(application, tmp_path):
    ephem = CardEphemeris()
    tabs = QTabWidget()
    tabs.addTab(QWidget(), "Solar System")
    manager = MultiTrackTabsManager(ephem, lambda *_: None, tabs)
    favorite_names = ["Voyager 1", "Voyager 2"] + [f"Mission {index}" for index in range(10)]
    favorites = FavoriteTargets(
        QSettings(str(tmp_path / "favorites.ini"), QSettings.IniFormat),
        defaults={"Spacecraft": favorite_names},
    )
    work = []

    def submit_task(_method, kind, query, **_kwargs):
        future = Future()
        work.append((kind, query, future))
        return future

    manager.bind_favorites(favorites, submit_task=submit_task)
    manager._browse_timer.stop()
    tabs.resize(460, 220)
    tabs.show()
    application.processEvents()
    manager._browse_tick()
    assert len(work) == 1 and not ephem.refreshes
    sun_work = work[0][-1]
    ephem.pose_updated.emit("primary", {"object_type": "Spacecraft", "name": "Voyager 1", "az": 19.0, "el": 5.0})
    ephem.refresh_states["Voyager 2"] = "queued"

    page = tabs.findChild(QWidget, "tab_spacecraft")
    tabs.setCurrentWidget(page)
    application.processEvents()
    manager._browse_tick()
    manager._browse_tick()
    assert not sun_work.done() and len(work) == 1
    assert len(ephem.refreshes) == 1
    warmed, priority = ephem.refreshes[0]
    assert warmed[:2] == ("Voyager 1", "Voyager 2")
    assert favorite_names[-1] not in warmed
    assert priority > 0
    cards = {card.target_query: card for card in page.findChild(FavoriteTrackStrip).cards.values()}
    assert cards["Voyager 1"].lbl_now.text() == "19.0°"
    voyager = cards["Voyager 2"]
    assert voyager.lbl_next.text() == "Loading…"

    sun_work.set_result({"az": 100.0, "el": 30.0})
    manager._browse_tick()
    assert work[-1][:2] == ("Spacecraft", "Voyager 2")
    work[-1][-1].set_result({"data_error": "No cached track"})
    manager._browse_tick()
    assert voyager.lbl_next.text() == "Loading…"
    ephem.refresh_states["Voyager 2"] = "cooldown"
    manager._browse_tick()
    assert voyager.lbl_next.text() == "Unavailable"

    ephem.refresh_states["Voyager 2"] = "ready"
    for _ in warmed:
        _, query, future = work[-1]
        pose = {"az": 25.0, "el": 12.0} if query == "Voyager 2" else {"data_error": "No cached track"}
        future.set_result(pose)
        manager._browse_tick()
        if query == "Voyager 2":
            break
    assert voyager.lbl_now.text() == "25.0°"
    assert not ephem.starts
    manager.stop_all()
    tabs.close()
