"""Coordinate saved settings and their application at runtime boundaries."""

from dataclasses import dataclass, field

from PyQt5.QtCore import QTimer

from antrack.core.pointing_feed import PointingFeed
from antrack.core.pointing_server import PointingServer
from antrack.gui.profile_preferences import FAVORITES_KEY, ProfilePreferences, profile_preference_values
from antrack.gui.widgets.multi_track_card import load_fixed_references
from antrack.tracking.horizon import load_artificial_horizon
from antrack.tracking.horizons_precision import load_precision_window
from antrack.tracking.observer import Observer
from antrack.utils.settings_activation import APPLIED, Activation, activation_group, replace_settings_fields, setting_value
from antrack.utils.settings_json import option_key
from antrack.utils.settings_loader import open_settings_snapshot, preview_settings_batch, rebase_settings_changes, save_settings_batch
from antrack.utils.settings_schema import get_setting_spec, pointing_server_settings, validate_settings


_MOTION_GROUPS = frozenset({"tracking", "next_motion", "mechanical", "diagnostics", "performance"})
_MISSING = object()


@dataclass
class _PendingGroup:
    fields: set[tuple[str, str]] = field(default_factory=set)
    approved: dict = field(default_factory=dict)
    allow_cycle: bool = False
    status: Activation = APPLIED


def _show_value(settings, key):
    value = setting_value(settings, key, _MISSING)
    if value is _MISSING:
        return "Default"
    text = str(value).replace("\n", " · ")
    return text[:137] + "…" if len(text) > 138 else text


class SettingsRuntimeMixin:
    def setup_settings_runtime(self, snapshot=None) -> None:
        self._settings_saved = snapshot
        self._settings_pending: dict[str, _PendingGroup] = {}
        self._profile_preferences = ProfilePreferences(lambda: self.settings, self._save_direct_settings)
        self._settings_geometry_job = None
        self._pointing_transition = None
        self._settings_timer = QTimer(self)
        self._settings_timer.setInterval(250)
        self._settings_timer.timeout.connect(self._apply_pending_settings)

    def close_settings_runtime(self) -> None:
        if getattr(self, "_settings_timer", None) is not None:
            self._settings_timer.stop()
        self._discard_pending_geometry()

    def _profile_snapshot(self):
        snapshot = getattr(self, "_settings_saved", None)
        return open_settings_snapshot(snapshot.path if snapshot is not None else None)

    def _approve_profile_fields(self, snapshot, fields):
        previous = self._settings_saved
        if previous is None or previous.path != snapshot.path or previous.document is None or snapshot.document is None:
            self._settings_saved = snapshot
            return
        approved = {}
        for section, key in fields:
            name = section.casefold()
            options = snapshot.document.get(name, {})
            approved.setdefault(section, {})[key] = options.get(option_key(name, key))
        self._settings_saved = preview_settings_batch(previous, approved)

    def _save_direct_settings(self, changes, *, already_active=True):
        """Persist commands from the main window through the profile store."""
        snapshot = self._profile_snapshot()
        fields = {(section.upper(), key.upper()) for section, options in changes.items() for key in options}
        merged = rebase_settings_changes(self._settings_saved, snapshot, changes) if self._settings_saved is not None else changes
        preview = preview_settings_batch(snapshot, merged)
        errors = validate_settings(preview.settings, fields)
        if errors:
            (section, key), message = next(iter(errors.items()))
            raise ValueError(f"{section}/{key} · {message}")
        saved = save_settings_batch(snapshot, merged)
        if already_active:
            self._approve_profile_fields(saved, fields)
            self.settings = replace_settings_fields(self.settings, saved.settings, fields)
            if "SDR" in changes and getattr(self, "sdr_client", None) is not None:
                self.sdr_client.settings = self.settings
            for group, item in self._settings_pending.items():
                overlap = item.fields & fields
                if overlap:
                    if group == "tracking":
                        self.cancel_motion_configuration()
                    item.approved = replace_settings_fields(item.approved, saved.settings, overlap)
                    item.status = APPLIED
            self._apply_pending_settings()
        else:
            self._schedule_settings_activation(saved, fields)
        self._notify_profile_updated(self._settings_saved)
        return saved

    def _notify_profile_updated(self, snapshot) -> None:
        dialog = getattr(self, "_settings_dialog", None)
        if dialog is not None:
            dialog.profile_updated(snapshot)

    def _schedule_settings_activation(self, snapshot, fields, *, allow_cycle=False) -> None:
        fields = {(section.upper(), key.upper()) for section, key in fields}
        self._approve_profile_fields(snapshot, fields)
        if "tracking" in self._settings_pending and any(activation_group(*key) == "tracking" for key in fields):
            self.cancel_motion_configuration()
        for section, key in fields:
            field_id = section.upper(), key.upper()
            group = activation_group(*field_id)
            if group is None:
                continue
            item = self._settings_pending.setdefault(group, _PendingGroup())
            item.fields.add(field_id)
            item.approved = replace_settings_fields(item.approved, snapshot.settings, {field_id})
            item.allow_cycle = group == "tracking" and bool(allow_cycle)
            item.status = APPLIED
        if any(section.upper() == "ARTIFICIAL_HORIZON" for section, _ in fields):
            self._show_pending_horizon(True)
        self._apply_pending_settings()

    def _apply_pending_settings(self) -> None:
        pending = self._settings_pending
        saved = self._settings_saved
        if saved is None:
            return
        for group, item in tuple(pending.items()):
            fields = frozenset(key for key in item.fields
                               if setting_value(self.settings, key, _MISSING) != setting_value(item.approved, key, _MISSING))
            if not fields:
                if group == "tracking":
                    self.cancel_motion_configuration()
                elif group == "geometry":
                    self._discard_pending_geometry()
                    self._show_pending_horizon(False)
                elif group == "pointing" and getattr(self, "_pointing_transition", None) is not None:
                    # A listener transition can already have stopped the old
                    # socket. Restore the saved (active) config before retiring it.
                    fields = frozenset(item.fields)
                if not fields:
                    pending.pop(group)
                    continue
            if item.status.state in {"error", "action"}:
                continue
            candidate = replace_settings_fields(self.settings, item.approved, fields)
            try:
                item.status = self._activate_settings_group(group, candidate, fields, item.allow_cycle)
            except Exception as exc:
                self.logger.exception("Settings activation failed for %s", group)
                item.status = Activation("error", str(exc))
            if item.status == APPLIED:
                self.settings = candidate
                if group in _MOTION_GROUPS:
                    self.refresh_motion_configuration(fields)
                pending.pop(group)
        if any(item.status.state == "waiting" and group != "launch" for group, item in pending.items()):
            if not self._settings_timer.isActive():
                self._settings_timer.start()
        else:
            self._settings_timer.stop()
        self._show_settings_activation()

    def _show_settings_activation(self) -> None:
        dialog = getattr(self, "_settings_dialog", None)
        if dialog is None or self._settings_saved is None:
            return
        rows = []
        for group, item in self._settings_pending.items():
            for key in sorted(item.fields):
                spec = get_setting_spec(*key)
                label = spec.label if spec is not None else key[1].replace("_", " ").title()
                rows.append((group, label, _show_value(self.settings, key),
                             _show_value(item.approved, key), item.status.reason, key))
        dialog.set_activation_status(rows)

    def _retry_settings_activation(self) -> None:
        for item in self._settings_pending.values():
            if item.status.state == "error":
                item.status = APPLIED
        self._apply_pending_settings()

    def _revert_pending_settings(self) -> None:
        changes = {}
        for item in self._settings_pending.values():
            for section, key in item.fields:
                changes.setdefault(section, {})[key] = setting_value(self.settings, (section, key))
        if not changes:
            return
        try:
            self._save_direct_settings(changes, already_active=False)
        except (OSError, RuntimeError, ValueError) as exc:
            self.status_bar.showMessage(f"Unable to restore settings · {exc}", 8000)

    def _activate_settings_group(self, group, candidate, fields, allow_cycle):
        if group == "launch":
            return Activation("waiting", "Takes effect at the next launch.")
        if group in _MOTION_GROUPS:
            if group == "performance":
                if self.motion_settings_busy() or not self._sdr_source_change_allowed():
                    return Activation("waiting", "Waiting for motion and scanning to stop.")
                outcome = self._apply_sdr_profile(candidate, fields)
                if outcome != APPLIED:
                    return outcome
            if self.apply_motion_configuration(candidate, fields, allow_tracking_cycle=allow_cycle):
                return APPLIED
            reason = "Waiting for a safe tracking cycle." if allow_cycle else "Waiting for motion and scanning to stop."
            return Activation("waiting", reason)
        if group == "connection":
            return self._activate_connection_settings(candidate, fields)
        if group in {"sdr", "sdr_display"}:
            return self._apply_sdr_profile(candidate, fields, display_only=group == "sdr_display")
        if group == "geometry":
            return self._apply_ephemeris_geometry(candidate)
        if group == "references":
            if self.motion_settings_busy():
                return Activation("waiting", "Waiting for motion and scanning to stop.")
            self._update_fixed_references(candidate)
        if group == "catalogues":
            self.ephem.configure_catalogues(candidate)
            self._refresh_ephemeris_data_info()
        if group == "time_sync":
            self._apply_time_sync_configuration(candidate)
        if group == "application":
            self._apply_application_configuration(candidate, changed=fields, path=self._settings_saved.path, strict=True)
        if group == "pointing":
            return self._apply_pointing_configuration(candidate)
        if group == "preferences":
            self._apply_profile_preferences(candidate, fields)
        return APPLIED

    def _activate_connection_settings(self, candidate, fields):
        sections = {"axis_driver": "AXIS_DRIVER", "axis_server": "AXIS_SERVER", "pst_rotator": "PST_ROTATOR"}
        mode = self.selected_antenna_mode()
        targets_current_connection = any(section in {"ANTENNA_CONNECTION", sections.get(mode)} for section, _ in fields)
        if targets_current_connection and (self.connection_ready or self.has_connection()):
            return Activation("waiting", "Takes effect after disconnecting the current antenna connection.")
        if self.connection_ready or self.has_connection():
            return APPLIED
        updates = {}
        for section, key in fields:
            updates.setdefault(section, {})[key.lower()] = setting_value(candidate, (section, key))
        self.queue_connection_settings(updates)
        return APPLIED

    def _apply_profile_preferences(self, candidate, fields) -> None:
        values = profile_preference_values(candidate)
        noise = getattr(self, "noise_measurement_widget", None)
        if noise is not None and any(section == "NOISE_MONITOR" for section, _ in fields):
            defaults = {"audio_device_id": "__default__", "audio_device_label": "Default system output",
                        "auto_scale_y": True, "y_min": -120.0, "y_max": -20.0}
            if not noise.apply_saved_preferences({f"noise_monitor/{key}": values.get(f"noise_monitor/{key}", default)
                                                  for key, default in defaults.items() if ("NOISE_MONITOR", key.upper()) in fields}):
                raise ValueError("The saved audio output is unavailable. Reconnect it and retry.")
        if any(section == "FAVORITES" for section, _ in fields):
            self.favorites.apply_profile_records(values.get(FAVORITES_KEY))

    def _discard_pending_geometry(self) -> None:
        job = getattr(self, "_settings_geometry_job", None)
        if job is not None:
            job[1].cancel()
            self._settings_geometry_job = None

    def _apply_ephemeris_geometry(self, candidate):
        if self.motion_settings_busy():
            return Activation("waiting", "Waiting for motion and scanning to stop.")
        relevant = {section: candidate.get(section, {})
                    for section in ("OBSERVER", "ARTIFICIAL_HORIZON", "SPACECRAFT_PRECISION")}
        job = self._settings_geometry_job
        if job is not None and job[0] != relevant:
            self._discard_pending_geometry()
            job = None
        if job is None:
            replace_observer = relevant["OBSERVER"] != self.settings.get("OBSERVER", {})
            replace_precision = relevant["SPACECRAFT_PRECISION"] != self.settings.get("SPACECRAFT_PRECISION", {})
            future = self.thread_manager.submit_task(
                _prepare_geometry, self.ephem.service, self.observer, self.planets, relevant, replace_observer, replace_precision,
            )
            self._settings_geometry_job = relevant, future
            return Activation("waiting", "Preparing the observing geometry.")
        if not job[1].done():
            return Activation("waiting", "Preparing the observing geometry.")
        self._settings_geometry_job = None
        observer, horizon, caches = job[1].result()
        self.ephem.configure_site(observer, horizon, caches)
        self.observer = observer
        self._show_pending_horizon(False)
        self.target_table.invalidate_geometry()
        self.multi_cards.invalidate_geometry()
        self._queue_pass_forecast()
        return APPLIED

    def _update_fixed_references(self, settings):
        references = load_fixed_references(settings, max_references=9)
        self._fixed_references_by_name = {item["name"].casefold(): item for item in references}
        self.favorites.update_reference_defaults([item["name"] for item in references])
        self.multi_cards.update_references(self._fixed_references_by_name)

    def _apply_pointing_configuration(self, candidate):
        config = pointing_server_settings(candidate)
        if config.error:
            return Activation("error", config.error)
        transition = self._pointing_transition
        server = self._pointing_server
        if transition != config:
            if server is not None:
                server.close(timeout=0)
                if server.status.state not in {"stopped", "error"}:
                    return Activation("waiting", "Waiting for the previous TCP listener to close.")
            self._pointing_server = None
            self._pointing_transition = config
            self._pointing_server_error = None
            if config.enabled:
                self._pointing_server = self._start_configured_pointing_server(config)
                return Activation("waiting", "Opening the TCP listener.")
        if self._pointing_server is None:
            self._pointing_transition = None
            return APPLIED
        status = self._pointing_server.status
        if status.state == "listening":
            self._pointing_transition = None
            return APPLIED
        if status.state != "error":
            return Activation("waiting", "Opening the TCP listener.")
        self._pointing_transition = None
        self._pointing_server_error = status.error
        previous = pointing_server_settings(self.settings)
        self._pointing_server = self._start_configured_pointing_server(previous) if previous.enabled else None
        return Activation("error", f"Unable to listen on {config.host}:{config.port} · {status.error}")

    def _start_configured_pointing_server(self, config):
        feed = PointingFeed(self.telemetry)
        server = PointingServer(config.host, config.port, interval_s=config.interval_s, snapshot=feed.snapshot)
        server.start()
        return server

    def _pointing_settings_status(self) -> str:
        server = getattr(self, "_pointing_server", None)
        error = getattr(self, "_pointing_server_error", None)
        if server is None:
            return f"Error · {error}" if error else "Stopped"
        status = server.status
        if status.state == "listening" and status.address is not None:
            host, port = status.address
            endpoint = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
            text = f"Listening on {endpoint} · {status.client_count} client(s)"
            return f"{text} · Last change failed: {error}" if error else text
        if status.error:
            return f"Error · {status.error}"
        return status.state.capitalize()


def _prepare_geometry(service, observer, planets, settings, replace_observer, replace_precision):
    if replace_observer:
        site = settings["OBSERVER"]
        observer = Observer()
        earth = planets["earth"] if planets is not None else None
        observer.create_observer(site.get("name"), site.get("longitude"), site.get("latitude"), site.get("altitude"), earth)
    horizon = load_artificial_horizon(settings)
    caches = None
    if replace_observer or replace_precision:
        caches = service.prepare_site_caches(observer, load_precision_window(settings))
    return observer, horizon, caches
