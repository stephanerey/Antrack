"""Time synchronization controls in the Antrack Settings dialog."""

from dataclasses import asdict
from datetime import UTC, datetime, timedelta
import json
from time import monotonic

from PyQt5.QtCore import QSignalBlocker, Qt, QTimer, QUrl, pyqtSignal
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import (
    QCheckBox, QComboBox, QDoubleSpinBox, QFormLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QPushButton, QSpinBox, QTabWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from antrack.core.time_config import MAX_TIME_SERVERS, TIME_PROTOCOLS, TIME_SYNC_SECTION, TimeSettingsError, load_time_settings
from antrack.core.time_sync import TimeServer
from antrack.gui.time_history_ui import TimeHistoryDialog, format_ms


_PROTOCOL_LABELS = ("NTP / SNTP", "Time (TCP)", "Time (UDP)", "HTTP Date")
_MODES = (("Measure only", "measure"), ("Manual correction", "manual"), ("Automatic correction", "automatic"))
_SCHEDULES = (("On request", "manual"), ("Once, then stop", "once"), ("Periodic", "periodic"))


class TimeSyncPage(QWidget):
    changed = pyqtSignal()
    enabled_preview = pyqtSignal(bool)

    def __init__(self, controller, history, *, listener_status, retry_listener=None, can_retry_listener=None, parent=None):
        super().__init__(parent)
        self._controller = controller
        self._history = history
        self._listener_status = listener_status
        self._retry_listener = retry_listener
        self._can_retry_listener = can_retry_listener or (lambda: False)
        self._history_dialog = None
        self._original = {}
        self._loading = False
        self._checks = {}
        self._numbers = {}

        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        self.enabled = self._check("ENABLED", "Enable time synchronization")
        self.enabled.toggled.connect(self._preview_enabled)
        header.addWidget(self.enabled, 1)
        self.status = QLabel()
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        layout.addLayout(header)
        layout.addWidget(self.status)
        self.result = QLabel()
        self.result.setTextFormat(Qt.PlainText)
        self.result.setWordWrap(True)
        self.result.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.result)

        buttons = QHBoxLayout()
        self.measure = QPushButton("Measure now")
        self.correct = QPushButton("Synchronize now")
        self.measure.clicked.connect(lambda: self._controller.request())
        self.correct.clicked.connect(lambda: self._controller.request(correct=True))
        buttons.addWidget(self.measure)
        buttons.addWidget(self.correct)
        buttons.addStretch(1)
        history_button = QPushButton("History…")
        history_button.clicked.connect(self._show_history)
        buttons.addWidget(history_button)
        layout.addLayout(buttons)

        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)
        self.tabs.addTab(self._general_page(), "Schedule")
        self.tabs.addTab(self._servers_page(), "Servers")
        self.tabs.addTab(self._advanced_page(), "Windows Time and LAN")

        self._timer = QTimer(self)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self.refresh_status)

    def select_settings_section(self, *, servers: bool) -> None:
        """Select the appropriate part of the shared time settings draft."""
        for index in (0, 1, 2):
            self.tabs.setTabVisible(index, servers if index else not servers)
        if not servers or self.tabs.currentIndex() == 0:
            self.tabs.setCurrentIndex(1 if servers else 0)
        self.tabs.tabBar().setVisible(servers)

    def setting_editor(self, key: str) -> QWidget:
        if key.startswith("LAN_"):
            self.tabs.setCurrentIndex(2)
        specials = {"SERVERS": self.servers, "FIXED_SERVER": self.preferred, "MODE": self.mode,
                    "SCHEDULE": self.schedule, "LAN_ADDRESS": self.lan_address}
        return specials.get(key) or self._checks.get(key) or self._numbers.get(key) or self.enabled

    def reset_setting_fields(self, settings, fields: set[str]) -> None:
        previous = self._original
        self.load_settings(settings)
        for key, value in previous.items():
            if key not in fields:
                self._original[key] = value

    def _check(self, key: str, label: str) -> QCheckBox:
        check = QCheckBox(label)
        check.toggled.connect(self._edited)
        self._checks[key] = check
        return check

    def _number(self, key, low, high, *, decimal=False):
        spin = QDoubleSpinBox() if decimal else QSpinBox()
        if decimal:
            spin.setDecimals(3)
        spin.setRange(low, high)
        spin.valueChanged.connect(self._edited)
        self._numbers[key] = spin
        return spin

    def _choice(self, options):
        combo = QComboBox()
        for name, value in options:
            combo.addItem(name, value)
        combo.currentIndexChanged.connect(self._edited)
        return combo

    def _general_page(self):
        page = QWidget()
        layout = QFormLayout(page)
        self.mode = self._choice(_MODES)
        self.schedule = self._choice(_SCHEDULES)
        layout.addRow("Mode", self.mode)
        layout.addRow("Schedule", self.schedule)
        layout.addRow("Interval (s)", self._number("INTERVAL_S", 10, 604800))
        layout.addRow("Response timeout (s)", self._number("TIMEOUT_S", 0.1, 30, decimal=True))
        layout.addRow("Retry interval (s)", self._number("RETRY_S", 5, 86400))
        layout.addRow("Network check interval (s)", self._number("NETWORK_CHECK_S", 1, 3600))
        layout.addRow("Maximum correction (s)", self._number("MAXIMUM_CORRECTION_S", 0.001, 86400, decimal=True))
        layout.addRow(self._check("WAIT_FOR_NETWORK", "Wait for the network"))
        layout.addRow(self._check("NOTIFY", "Show result notifications"))
        return page

    def _servers_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        self.servers = QTableWidget(0, 6)
        self.servers.setHorizontalHeaderLabels(("Enabled", "Address", "Protocol", "Port", "Location", "Notes"))
        self.servers.horizontalHeader().setStretchLastSection(True)
        self.servers.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.servers.setColumnWidth(0, 65)
        self.servers.setColumnWidth(2, 115)
        self.servers.setColumnWidth(3, 62)
        self.servers.verticalHeader().hide()
        self.servers.setSelectionBehavior(QTableWidget.SelectRows)
        self.servers.setAlternatingRowColors(True)
        self.servers.itemChanged.connect(self._edit_server)
        self.servers.itemSelectionChanged.connect(self.refresh_status)
        layout.addWidget(self.servers, 1)
        row = QHBoxLayout()
        self.add_server = QPushButton("Add server")
        self.remove_server = QPushButton("Remove selected")
        self.test_server = QPushButton("Test selected")
        self.add_server.clicked.connect(self._add_server)
        self.remove_server.clicked.connect(self._remove_server)
        self.test_server.clicked.connect(self._test_server)
        row.addWidget(self.add_server)
        row.addWidget(self.remove_server)
        row.addWidget(self.test_server)
        row.addStretch(1)
        layout.addLayout(row)
        fixed = QFormLayout()
        self.preferred = self._choice((("Automatic (best response)", "auto"),))
        fixed.addRow("Server selection", self.preferred)
        layout.addLayout(fixed)
        return page

    def _advanced_page(self):
        page = QWidget()
        layout = QFormLayout(page)
        zone = QPushButton("Windows date, time and time zone…")
        zone.clicked.connect(lambda: QDesktopServices.openUrl(QUrl("ms-settings:dateandtime")))
        layout.addRow(zone)
        layout.addRow(self._check("LAN_ENABLED", "Serve time to other devices"))
        self.lan_address = QLineEdit()
        self.lan_address.textChanged.connect(self._edited)
        layout.addRow("LAN bind address", self.lan_address)
        layout.addRow("LAN UDP port", self._number("LAN_PORT", 1, 65535))
        self.lan_status = QLabel()
        self.lan_status.setWordWrap(True)
        layout.addRow("LAN listener", self.lan_status)
        self.retry_listener_button = QPushButton("Retry LAN listener")
        if self._retry_listener is not None:
            self.retry_listener_button.clicked.connect(self._retry_listener)
        self.retry_listener_button.hide()
        layout.addRow(self.retry_listener_button)
        return page

    def _append_server(self, server):
        row = self.servers.rowCount()
        self.servers.insertRow(row)
        active = QTableWidgetItem()
        active.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
        active.setCheckState(Qt.Checked if server.enabled else Qt.Unchecked)
        self.servers.setItem(row, 0, active)
        self.servers.setItem(row, 1, QTableWidgetItem(server.address))
        protocol = self._choice(zip(_PROTOCOL_LABELS, TIME_PROTOCOLS, strict=True))
        protocol.setCurrentIndex(protocol.findData(server.protocol))
        self.servers.setCellWidget(row, 2, protocol)
        self.servers.setItem(row, 3, QTableWidgetItem(str(server.port) if server.port is not None else ""))
        self.servers.setItem(row, 4, QTableWidgetItem(server.location))
        self.servers.setItem(row, 5, QTableWidgetItem(server.notes))

    def _sync_preferred_list(self, selection):
        with QSignalBlocker(self.preferred):
            self.preferred.clear()
            self.preferred.addItem("Automatic (best response)", "auto")
            for row in range(self.servers.rowCount()):
                name = self.servers.item(row, 1).text().strip()
                self.preferred.addItem(name or f"Server {row + 1}", str(row + 1))
            self.preferred.setCurrentIndex(max(0, self.preferred.findData(selection)))

    def _add_server(self):
        if self.servers.rowCount() >= MAX_TIME_SERVERS:
            return
        with QSignalBlocker(self.servers):
            self._append_server(TimeServer(""))
        self._edit_server()
        address = self.servers.item(self.servers.rowCount() - 1, 1)
        self.servers.setCurrentItem(address)
        self.servers.editItem(address)

    def _remove_server(self):
        row = self.servers.currentRow()
        if row < 0:
            return
        fixed = self.preferred.currentData()
        if fixed != "auto":
            previous = int(fixed) - 1
            fixed = "auto" if previous == row else str(previous if previous > row else previous + 1)
        with QSignalBlocker(self.servers):
            self.servers.removeRow(row)
        if not any(self.servers.item(index, 0).checkState() == Qt.Checked for index in range(self.servers.rowCount())):
            self.enabled.setChecked(False)
        self._sync_preferred_list(fixed)
        self._edited()

    def _edit_server(self, item=None):
        if not self._loading:
            fixed = self.preferred.currentData()
            if item is not None and item.column() == 0 and item.checkState() != Qt.Checked:
                if fixed == str(item.row() + 1):
                    fixed = "auto"
                if not any(self.servers.item(row, 0).checkState() == Qt.Checked for row in range(self.servers.rowCount())):
                    self.enabled.setChecked(False)
            self._sync_preferred_list(fixed)
            self._edited()

    def _preview_enabled(self, enabled):
        if not self._loading:
            self.enabled_preview.emit(enabled)
            self.refresh_status()

    def _values(self):
        servers = []
        for row in range(self.servers.rowCount()):
            port = self.servers.item(row, 3).text().strip()
            servers.append({
                "address": self.servers.item(row, 1).text().strip(),
                "protocol": self.servers.cellWidget(row, 2).currentData(),
                "port": int(port) if port.isascii() and port.isdecimal() and len(port) <= 5 else port or None,
                "location": self.servers.item(row, 4).text(),
                "notes": self.servers.item(row, 5).text(),
                "enabled": self.servers.item(row, 0).checkState() == Qt.Checked,
            })
        return {
            **{key: "true" if check.isChecked() else "false" for key, check in self._checks.items()},
            **{key: format(spin.value(), "g") for key, spin in self._numbers.items()},
            "MODE": self.mode.currentData(), "SCHEDULE": self.schedule.currentData(),
            "SERVERS": json.dumps(servers, ensure_ascii=False), "FIXED_SERVER": self.preferred.currentData(),
            "LAN_ADDRESS": self.lan_address.text().strip(),
        }

    @property
    def changes(self):
        return {key: value for key, value in self._values().items() if value != self._original.get(key)}

    def validation_errors(self):
        try:
            load_time_settings({TIME_SYNC_SECTION: self._values()})
        except TimeSettingsError as exc:
            return {(TIME_SYNC_SECTION, exc.field): str(exc)}
        return {}

    def load_settings(self, settings):
        error = ""
        try:
            data = load_time_settings(settings)
        except TimeSettingsError as exc:
            error = f"{exc.field} · {exc}"
            data = load_time_settings({})
        self._loading = True
        options = data.options
        checks = {**asdict(data), **asdict(options)}
        for key, check in self._checks.items():
            check.setChecked(bool(checks[key.lower()]))
        for key, spin in self._numbers.items():
            number = checks[key.lower()]
            spin.setValue(int(number) if isinstance(spin, QSpinBox) else number)
        self.mode.setCurrentIndex(self.mode.findData(options.mode))
        self.schedule.setCurrentIndex(self.schedule.findData(options.schedule))
        self.lan_address.setText(data.lan_address)
        self.servers.setRowCount(0)
        for server in options.servers:
            self._append_server(server)
        fixed = "auto" if options.preferred_index is None else str(options.preferred_index + 1)
        self._sync_preferred_list(fixed)
        self._loading = False
        self._original = {} if error else self._values()
        self._load_error = error
        self.refresh_status()

    def _edited(self, *_args):
        if not self._loading and hasattr(self, "servers"):
            self.refresh_status()
            self.changed.emit()

    def _test_server(self):
        row = self.servers.currentRow()
        try:
            options = load_time_settings({TIME_SYNC_SECTION: self._values()}).options
        except TimeSettingsError as exc:
            self.result.setText(str(exc))
            return
        if row >= 0 and options.servers[row].enabled:
            self._controller.request(server=options.servers[row], test_only=True)

    def refresh_status(self):
        if not hasattr(self, "lan_status"):
            return
        controller = self._controller
        row = self.servers.currentRow()
        selected = row >= 0 and self.servers.item(row, 0) is not None
        active = controller.options.enabled and self.enabled.isChecked()
        self.measure.setEnabled(active and not controller.busy)
        self.correct.setEnabled(active and not controller.busy and controller.options.mode != "measure")
        self.test_server.setEnabled(active and not controller.busy and selected and self.servers.item(row, 0).checkState() == Qt.Checked)
        self.remove_server.setEnabled(selected)
        self.add_server.setEnabled(self.servers.rowCount() < MAX_TIME_SERVERS)
        next_run = controller.next_run_monotonic
        if not controller.options.enabled:
            status = "Disabled"
        elif controller.busy:
            status = "Measuring time…"
        elif next_run is None:
            status = "Ready"
        else:
            remaining = timedelta(seconds=max(0, round(next_run - monotonic())))
            status = f"Next measurement in {remaining}"
        self.status.setText(getattr(self, "_load_error", "") or status)
        latest = controller.latest
        sample = controller.latest_sample
        correction = controller.latest_correction
        text = [] if latest is None else [" · ".join(filter(None, (latest.status.capitalize(), latest.detail)))]
        if sample is not None:
            sample_time = sample.measured_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")
            text.append(
                f"{sample.host} · {sample_time} UTC · offset {format_ms(sample.offset_s, signed=True)} ms"
                f" · RTT {format_ms(sample.rtt_s)} ms · uncertainty {format_ms(sample.uncertainty_s)} ms"
            )
        if correction is not None:
            corrected_at = correction.measured_at_utc.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")
            text.append(f"Last applied correction {format_ms(correction.applied_offset_s, signed=True)} ms · {corrected_at} UTC")
        self.result.setText("\n".join(text))
        self.lan_status.setText(self._listener_status())
        self.retry_listener_button.setVisible(self._can_retry_listener())

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh_status()
        self._timer.start()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def _show_history(self):
        if self._history_dialog is None:
            self._history_dialog = TimeHistoryDialog(self._history, self)
            self._history_dialog.setAttribute(Qt.WA_DeleteOnClose)
            self._history_dialog.finished.connect(self._release_history)
        self._history_dialog.show()
        self._history_dialog.raise_()

    def _release_history(self, _result):
        self._history_dialog = None
