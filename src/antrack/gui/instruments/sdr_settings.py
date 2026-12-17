"""Translate profile edits to the SDR controls without restarting a scan."""

from math import isclose

from PyQt5.QtCore import QSignalBlocker

from antrack.utils.settings_activation import APPLIED, Activation


DISPLAY_DEFAULTS = {
    "display_offset_hz": 0.0, "spectrum_y_min_db": -130.0, "spectrum_y_range_db": 100.0,
    "waterfall_baseline_db": -120.0, "waterfall_time_stride": 1, "view_mode": "center",
    "power_unit": "db_per_bin", "level_unit": "dbm", "relative_scale_mode": "full",
}

_INPUT_FIELDS = {"source_mode", "udp_bind_host", "udp_bind_port", "udp_peer_host", "source_index", "source_key"}
_RECEIVER_FIELDS = {"center_freq_hz", "sample_rate_hz", "antenna", "ppm", "agc", "if_gain", "rf_gain",
                    "auto_table", "fm_notch", "dab_notch", "bias_tee", "if_mode"}
_STRUCTURAL_FIELDS = {"buffer_size", "history_size", "sample_rate_hz", "if_mode"}
_SETTERS = (
    ("sample_rate_hz", "set_sample_rate", 2_000_000.0),
    ("center_freq_hz", "set_center_frequency", 137_000_000.0),
    ("if_mode", "set_if_mode", "auto"),
    ("antenna", "set_antenna", "Antenna A"),
    ("agc", "update_agc", False),
    ("if_gain", "update_if_gain", 40),
    ("rf_gain", "update_rf_gain", 4),
    ("auto_table", "set_auto_table_enabled", True),
    ("ppm", "set_ppm", 0.0),
    ("fm_notch", "set_fm_notch", False),
    ("dab_notch", "set_dab_notch", False),
    ("bias_tee", "set_bias_tee", False),
    ("bandwidth_hz", "set_bandwidth", 25_000.0),
    ("noise_floor_ref_db", "set_noise_floor_ref_db", -110.0),
    ("snr_mode", "set_snr_mode", "absolute"),
    ("smoothing", "set_smoothing", "light"),
    ("fft_window", "set_fft_window", "blackman"),
)


def apply_sdr_profile(view, candidate, fields, *, display_only=False):
    client = view.sdr_client
    options = candidate.get("SDR", {})
    keys = {key.lower() for section, key in fields if section == "SDR"}
    if display_only:
        _apply_display_settings(view, options, keys)
        return APPLIED
    if not view._sdr_source_change_allowed():
        return Activation("waiting", "Waiting for the scan and any scheduled repetitions to end.")

    source = str(options.get("source_mode", client.source_mode)).strip().lower()
    structural = keys & _STRUCTURAL_FIELDS or keys & {"source_mode", "source_index", "source_key"}
    structural = structural or (client.source_mode == "sdrbridge_udp" and keys & _INPUT_FIELDS)
    if client.running and structural:
        return Activation("waiting", "Stop SDR to apply the saved acquisition settings.")
    if source == "sdrbridge_udp" and keys & _RECEIVER_FIELDS:
        return Activation("waiting", "Receiver settings are controlled by the UDP sender. Select a local SDR source to apply them.")
    if source == "soapy" and keys & _RECEIVER_FIELDS and client.mode != "hardware":
        return Activation("waiting", "A local Soapy receiver is required for these settings.")
    # The driver's center frequency is committed when a stopped hardware receiver
    # is configured for acquisition. Avoid acknowledging a queued retune early.
    if client.mode == "hardware" and client.running and "center_freq_hz" in keys:
        return Activation("waiting", "Stop SDR to verify the new center frequency with the driver.")

    try:
        _apply_acquisition_settings(view, candidate, keys)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        try:
            _apply_acquisition_settings(view, view.settings, keys)
        except Exception:
            view.logger.exception("Unable to restore the previous SDR settings")
            return Activation("error", f"{exc} · SDR state is uncertain. Check the receiver before retrying.")
        return Activation("error", str(exc))
    return APPLIED


def _apply_display_settings(view, options, keys):
    for key in keys & DISPLAY_DEFAULTS.keys():
        default = DISPLAY_DEFAULTS[key]
        setattr(view, f"_sdr_{key}", type(default)(options.get(key, default)))
    if "waterfall_time_stride" in keys:
        view.sdr_client.data_storage.set_waterfall_time_stride(view._sdr_waterfall_time_stride)
    if "level_unit" in keys:
        view.sdr_level_meter.set_unit(view._sdr_level_unit)
    if "power_unit" in keys:
        view._populate_power_unit_combo()
        view._apply_sdr_power_unit_to_plots()
    if "view_mode" in keys:
        view._populate_view_mode_combo()
    view._sync_plot_scale_controls()
    view._apply_sdr_plot_scales()
    view._refresh_sdr_controls(view.sdr_client.snapshot_state())
    view._schedule_sdr_snr_display_update()


def _apply_acquisition_settings(view, candidate, keys):
    client = view.sdr_client
    options = candidate.get("SDR", {})
    if keys & _INPUT_FIELDS:
        host, port = str(options.get("udp_bind_host", "127.0.0.1")), int(options.get("udp_bind_port", 7355))
        peer = str(options.get("udp_peer_host", "") or "").strip() or None
        mode = str(options.get("source_mode", "soapy"))
        if not client.configure_udp_source(host, port, peer_host=peer) or not client.set_source_mode(mode):
            raise RuntimeError("The SDR input is still stopping. Retry once it has stopped.")
        if client.source_mode == "soapy" and keys & {"source_key", "source_index"}:
            device = str(options.get("source_key", "")).strip()
            index = int(options.get("source_index", 0))
            records = client.snapshot_state().get("sources", ())
            if device:
                index = next((i for i, record in enumerate(records) if record.get("key") == device), -1)
            if not 0 <= index < len(records):
                raise ValueError("The requested Soapy device is unavailable.")
            client.set_source_index(index)
            if client.mode != "hardware" or client.source_index != index:
                raise RuntimeError("The requested Soapy device could not be opened.")
    prior_settings = client.settings
    client.settings = candidate
    try:
        if "buffer_size" in keys:
            client.buff_size = int(options.get("buffer_size", 16_384))
            client._read_buffer = None
            client._update_fft_size_for_rate()
        if "history_size" in keys:
            client.data_storage.max_history_size = int(options.get("history_size", 150))
            client.data_storage.reset()
        for key, setter, default in _SETTERS:
            if key in keys:
                value = options.get(key, default)
                value = client._to_bool(value) if isinstance(default, bool) else type(default)(value)
                getattr(client, setter)(value)
                if client.mode == "hardware" and key in _RECEIVER_FIELDS and key != "auto_table":
                    client.verify_profile_receiver_setting(key, value)
        if "receiver_freq_hz" in keys or "center_freq_hz" in keys:
            client.set_receiver_frequency(float(options.get("receiver_freq_hz", client.center_freq)))
        if "snr_integration_s" in keys:
            view._sdr_snr_integration_s = float(options.get("snr_integration_s", 2.0))
            with QSignalBlocker(view.sdr_snr_average_spin):
                view.sdr_snr_average_spin.setValue(view._sdr_snr_integration_s)
            view._refresh_scan_integration_label()
        if not keys or keys & {"fft_size_mode", "fft_size", "fft_fps", "plot_refresh_fps"}:
            client.cpu_optimized = client._to_bool(candidate.get("PERFORMANCE", {}).get("cpu_optimized", False))
            client.fft_fps = float(options.get("fft_fps", 20.0))
            client.set_plot_refresh_fps(options.get("plot_refresh_fps", "auto"))
            fft_size = int(options.get("fft_size", client.fft_size)) if options.get("fft_size_mode") == "manual" else None
            client.set_fft_size(fft_size)
            client._apply_cpu_optimized_profile()
            client._refresh_plot_interval()
        applied = client.snapshot_state()
        if "sample_rate_hz" in keys and not isclose(applied["sample_rate_hz"], float(options.get("sample_rate_hz", 2_000_000.0))):
            raise ValueError("The receiver did not accept the requested sample rate.")
    except Exception:
        client.settings = prior_settings
        raise
    view._refresh_sdr_controls(applied)
