import pytest
from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication, QLabel, QMainWindow, QPushButton, QToolButton, QVBoxLayout, QWidget

from antrack.gui.compact_ui import CompactView
from antrack.gui.connection_ui import _axis_index_style
from antrack.gui.main_ui import MainUi
from antrack.gui.ui_styles import green_label_color, lightgrey_label_color, orange_label_color, red_label_color
from antrack.gui.widgets.angle_gauge_widget import AngleGauge


@pytest.fixture
def application(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    instance = QApplication.instance() or QApplication([])
    previous_font = instance.font()
    compact_font = instance.font()
    compact_font.setPixelSize(12)
    instance.setFont(compact_font)
    yield instance
    instance.setFont(previous_font)


def test_compact_mirrors_axes_and_target_and_restores_full_view(application):
    window = QMainWindow()
    normal = QWidget()
    window.setCentralWidget(normal)
    normal_layout = QVBoxLayout(normal)
    window.frame_top_bar = QWidget(normal)
    window.frame_top_bar.setFixedHeight(80)
    normal_layout.addWidget(window.frame_top_bar)
    window.groupBox_Time = QLabel("Time", window.frame_top_bar)
    window.groupBox_Time.setGeometry(610, 0, 241, 71)
    window.sdr_run_toggle_button = QPushButton("Start", window.frame_top_bar)
    window.sdr_run_toggle_button.setGeometry(859, 24, 42, 42)
    status = QLabel("Connected")
    axis_labels = (
        tuple(QLabel(text) for text in ("STOP", "150", "2.75 °/s", "", "", "")),
        tuple(QLabel(text) for text in ("UP", "70", "0.40 °/s", "", "", "")),
    )
    axis_labels[0][3].setAccessibleDescription("Monitoring")
    axis_labels[0][3].setStyleSheet(green_label_color)
    axis_labels[0][4].setAccessibleDescription("REF")
    axis_labels[0][4].setStyleSheet(_axis_index_style("REF"))
    axis_labels[0][5].setAccessibleDescription("Clear")
    axis_labels[0][5].setStyleSheet(green_label_color)
    axis_labels[1][3].setAccessibleDescription("Reached")
    axis_labels[1][3].setStyleSheet(red_label_color)
    axis_labels[1][4].setAccessibleDescription("PASSING")
    axis_labels[1][4].setStyleSheet(_axis_index_style("PASSING"))
    axis_labels[1][5].setAccessibleDescription("Alarm active")
    axis_labels[1][5].setStyleSheet(red_label_color)
    axis_labels[1][5].setToolTip("Live drive alarm detail")
    target_name = "A long selected spacecraft name wider than the compact title space"
    target = QLabel(target_name)
    stop = QPushButton("Emergency Stop")
    stop_requests = []
    stop.clicked.connect(lambda: stop_requests.append(True))
    for source in (status, target, stop, *axis_labels[0], *axis_labels[1]):
        normal_layout.addWidget(source)
    g1, g2 = AngleGauge(), AngleGauge()
    normal_layout.addWidget(g1, 2, Qt.AlignCenter)
    normal_layout.addWidget(g2, 1)
    state = {"connected": True}
    compact = CompactView(
        window, normal_layout, (g1, g2), stop,
        status_labels=(status,), axis_labels=axis_labels, target_label=target,
        is_connected=lambda: state["connected"],
    )
    window._compact_view = compact
    window.menuBar().addMenu("View").addAction(compact.action)
    MainUi._setup_compact_view_button(window)
    button = window.findChild(QToolButton, "compactViewButton")
    assert button.defaultAction() is compact.action
    first_index = normal_layout.indexOf(g1)
    first_minimum = g1.minimumSize()
    window.resize(1280, 920)
    window.show()
    for width in (1280, 1080):
        window.resize(width, 920)
        application.processEvents()
        assert button.isVisible()
        assert button.geometry().right() == window.frame_top_bar.contentsRect().right() - 8
        assert button.geometry().left() > window.sdr_run_toggle_button.geometry().right()
    button.click()
    application.processEvents()
    assert compact.action.isChecked()
    assert not button.isVisible()

    def reading(axis, detail):
        label = window.findChild(QLabel, f"compact{axis}{detail}")
        return label.text()

    assert window.width() == 440
    assert g1.isVisible() and g2.isVisible()
    assert min(g1.height(), g2.height()) >= 140
    assert reading("AZ", "MotionStatus") == "STOP"
    assert reading("AZ", "RateSet") == "150"
    assert reading("AZ", "RateActual") == "2.75"
    assert "2.75 °/s" in window.findChild(QLabel, "compactAZRateActual").toolTip()
    az_endstop = window.findChild(QLabel, "compactAZEndstop")
    assert az_endstop.text() == "" and az_endstop.accessibleDescription() == "Monitoring"
    assert az_endstop.styleSheet() == green_label_color
    az_index = window.findChild(QLabel, "compactAZIndex")
    assert az_index.text() == "" and az_index.accessibleDescription() == "REF"
    assert az_index.styleSheet() == _axis_index_style("REF")
    az_motor = window.findChild(QLabel, "compactAZMotor")
    assert az_motor.text() == "" and az_motor.accessibleDescription() == "Clear"
    assert az_motor.styleSheet() == green_label_color
    assert reading("EL", "MotionStatus") == "UP"
    assert reading("EL", "RateSet") == "70"
    assert reading("EL", "RateActual") == "0.40"
    el_endstop = window.findChild(QLabel, "compactELEndstop")
    assert el_endstop.text() == "" and el_endstop.accessibleDescription() == "Reached"
    assert el_endstop.styleSheet() == red_label_color
    el_index = window.findChild(QLabel, "compactELIndex")
    assert el_index.text() == ""
    assert el_index.accessibleDescription() == "PASSING"
    assert el_index.styleSheet() == _axis_index_style("PASSING")
    assert "PASSING" in el_index.toolTip()
    el_motor = window.findChild(QLabel, "compactELMotor")
    assert el_motor.text() == "" and el_motor.accessibleDescription() == "Alarm active"
    assert el_motor.styleSheet() == red_label_color
    for name in ("Endstop", "Index", "Motor"):
        heading = window.findChild(QLabel, f"compact{name}Heading")
        assert heading.isVisible() and heading.width() >= heading.sizeHint().width()
        az = window.findChild(QLabel, f"compactAZ{name}")
        el = window.findChild(QLabel, f"compactEL{name}")
        assert az.isVisible() and az.width() == az.height() == 14
        assert el.isVisible() and el.width() == el.height() == 14
        assert az.x() == el.x()
        assert az.y() < el.y()

    axis_labels[1][4].setAccessibleDescription("REF")
    axis_labels[1][4].setStyleSheet(_axis_index_style("REF"))
    compact._refresh_status()
    assert el_index.accessibleDescription() == "REF"
    assert el_index.styleSheet() == _axis_index_style("REF")
    header_target = window.findChild(QLabel, "compactTarget")
    assert header_target.text() != target_name
    assert target_name in header_target.toolTip()
    assert header_target.font().bold()
    assert header_target.styleSheet() == orange_label_color

    compact.set_replay_active(True, tracking_state="tracking", target_name="Voyager 1")
    application.processEvents()
    assert header_target.text().startswith("Vo")
    assert header_target.accessibleDescription() == "Voyager 1"
    assert "Voyager 1" in header_target.toolTip()
    assert "Live antenna" in el_motor.toolTip() and "Live drive alarm detail" in el_motor.toolTip()
    assert el_motor.accessibleDescription() == "Alarm active"
    window.findChild(QPushButton, "compactEmergencyStop").click()
    assert stop_requests == [True]

    state["connected"] = False
    compact._refresh_status()
    indicators = {"Endstop", "Index", "Motor"}
    for _, field, _, label in compact._axis_readings:
        if field in indicators:
            assert label.text() == "" and label.accessibleDescription() == "Unavailable"
            assert label.styleSheet() == lightgrey_label_color
        else:
            assert label.text() == "—"
    assert "Live drive alarm detail" not in el_motor.toolTip()
    assert header_target.accessibleDescription() == "Voyager 1"

    target.setText("Sirius")
    compact.set_replay_active(False)
    assert header_target.accessibleDescription() == "Sirius"
    window.findChild(QPushButton, "exitCompactView").click()
    assert window.centralWidget() is normal
    assert not compact.action.isChecked()
    assert button.isVisible()
    assert normal_layout.indexOf(g1) == first_index
    assert normal_layout.stretch(first_index) == 2
    assert g1.minimumSize() == first_minimum
    assert not compact._status_timer.isActive()
    window.close()
