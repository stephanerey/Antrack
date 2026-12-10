"""Qt adapter for EphemerisService signals."""

from __future__ import annotations

from PyQt5.QtCore import QObject, Qt, pyqtSignal, pyqtSlot

from antrack.tracking.ephemeris_service import EphemerisService


class EphemerisQtAdapter(QObject):
    """Bridge EphemerisService callbacks to a Qt signal."""

    pose_updated = pyqtSignal(str, dict)
    _pose_received = pyqtSignal(str, dict)

    def __init__(self, service: EphemerisService, parent=None) -> None:
        super().__init__(parent)
        self._service = service
        self._pose_received.connect(self._deliver_pose, Qt.QueuedConnection)
        self._service.pose_updated.connect(self._pose_received.emit)

    @property
    def service(self) -> EphemerisService:
        """Return the underlying EphemerisService instance."""
        return self._service

    @pyqtSlot(str, dict)
    def _deliver_pose(self, key: str, payload: dict) -> None:
        # The selection can change after computation and before Qt delivers the result.
        payload = dict(payload)
        revision = payload.pop("_target_revision", None)
        if revision is not None and self._service.is_current_target(key, revision):
            self.pose_updated.emit(key, payload)

    def __getattr__(self, name: str):
        return getattr(self._service, name)
