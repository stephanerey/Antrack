"""Translate profile edits to the SDR controls without restarting a scan."""

from dataclasses import dataclass
from math import isclose, isfinite

from PyQt5.QtCore import QSignalBlocker

from antrack.core.dsp import select_fft_size
from antrack.core.instruments.sdr_profile import (
    SDR_INPUT_FIELDS, SDR_PROFILE_DEFAULTS, SDR_RF_FIELDS, SDR_SOURCE_MODES, normalize_plot_refresh_fps,
)
from antrack.utils.settings_activation import APPLIED, Activation


DISPLAY_DEFAULTS = {
    "display_offset_hz": 0.0, "spectrum_y_min_db": -130.0, "spectrum_y_range_db": 100.0,
    "waterfall_baseline_db": -120.0, "waterfall_time_stride": 1, "view_mode": "center",
    "power_unit": "db_per_bin", "level_unit": "dbm", "relative_scale_mode": "full",
}

_INPUT_FIELDS = frozenset(key.lower() for key in SDR_INPUT_FIELDS)
_RECEIVER_FIELDS = frozenset(key.lower() for key in SDR_RF_FIELDS)
_STRUCTURAL_FIELDS = {"buffer_size", "history_size", "sample_rate_hz", "if_mode"}
_FFT_FIELDS = {"fft_size_mode", "fft_size", "fft_fps", "plot_refresh_fps"}
_DEVICE_FIELDS = {"source_key", "source_index"}
_SETTERS = (
    ("sample_rate_hz", "set_sample_rate"),
    ("center_freq_hz", "set_center_frequency"),
    ("if_mode", "set_if_mode"),
    ("antenna", "set_antenna"),
    ("agc", "update_agc"),
    ("if_gain", "update_if_gain"),
    ("rf_gain", "update_rf_gain"),
    ("auto_table", "set_auto_table_enabled"),
    ("ppm", "set_ppm"),
    ("fm_notch", "set_fm_notch"),
    ("dab_notch", "set_dab_notch"),
    ("bias_tee", "set_bias_tee"),
    ("bandwidth_hz", "set_bandwidth"),
    ("noise_floor_ref_db", "set_noise_floor_ref_db"),
    ("snr_mode", "set_snr_mode"),
    ("smoothing", "set_smoothing"),
    ("fft_window", "set_fft_window"),
)


@dataclass(frozen=True)
class _InputPlan:
    mode: str
    endpoint: tuple[str, int, str | None]
    device: tuple[int, str] | None = None
    select_receiver: bool = False


@dataclass(frozen=True)
class _SpectrumPlan:
    optimized: bool
    fft_fps: float
    plot_fps: float | None
    fft_size: int | None
    resize: bool


def sdr_setting_default(settings, section, key):
    """Return the requested default independently from the current hardware/CPU caps."""
    name = key.lower()
    if section.upper() == "PERFORMANCE":
        requested_fft_fps = settings.get("SDR", {}).get("fft_fps", SDR_PROFILE_DEFAULTS["fft_fps"])
        return {"cpu_optimized": False, "fft_fps": requested_fft_fps, "plot_refresh_fps": "auto", "max_fft_size": 2048}.get(name)
    if section.upper() != "SDR":
        return None
    if name == "snr_mode":
        return "absolute"  # The monitor window opens in absolute mode.
    if name in DISPLAY_DEFAULTS:
        return DISPLAY_DEFAULTS[name]
    defaults = SDR_PROFILE_DEFAULTS
    options = settings.get("SDR", {})
    if name == "receiver_freq_hz":
        return options.get("center_freq_hz", defaults["center_freq_hz"])
    if name == "fft_size":
        return select_fft_size(float(options.get("sample_rate_hz", defaults["sample_rate_hz"])),
                               int(options.get("buffer_size", defaults["buffer_size"])))
    return defaults.get(name)


def apply_sdr_profile(view, candidate, fields, *, display_only=False):
    client = view.sdr_client
    options = candidate.get("SDR", {})
    keys = {key.lower() for section, key in fields if section == "SDR"}
    if display_only:
        _apply_display_settings(view, options, keys)
        return APPLIED
    if not view._sdr_source_change_allowed():
        return Activation("waiting", "Waiting for the scan and any scheduled repetitions to end.")

    source = str(options.get("source_mode", SDR_PROFILE_DEFAULTS["source_mode"])
                 if "source_mode" in keys else client.source_mode).strip().lower()
    local_preferences = keys & _RECEIVER_FIELDS if source == "sdrbridge_udp" else set()
    inactive = Activation("inactive", "Controlled by SDRbridge. Saved for a local source.")
    active_keys = keys - local_preferences
    if keys and not active_keys:
        return inactive
    structural = active_keys & _STRUCTURAL_FIELDS or active_keys & {"source_mode", *_DEVICE_FIELDS}
    structural = structural or (client.source_mode == "sdrbridge_udp" and keys & _INPUT_FIELDS)
    if client.running and structural:
        return Activation("waiting", "Stop SDR to apply the saved acquisition settings.")
    if source == "soapy" and active_keys & _RECEIVER_FIELDS and client.mode != "hardware" and not keys & _INPUT_FIELDS:
        return Activation("error", "A local Soapy receiver is required. Connect the device and retry.")
    # The driver's center frequency is committed when a stopped hardware receiver
    # is configured for acquisition. Avoid acknowledging a queued retune early.
    if client.mode == "hardware" and client.running and "center_freq_hz" in keys:
        return Activation("waiting", "Stop SDR to verify the new center frequency with the driver.")

    try:
        input_plan, values, spectrum = _prepare_acquisition(view, candidate, active_keys, source)
    except (TypeError, ValueError, OverflowError) as exc:
        return Activation("error", str(exc))
    previous = client.snapshot_state()
    previous["history_size"] = client.data_storage.max_history_size
    previous["snr_integration_s"] = getattr(view, "_sdr_snr_integration_s", SDR_PROFILE_DEFAULTS["snr_integration_s"])
    previous_settings = client.settings
    previous_fft_fps = client.fft_fps
    previous_optimization = client.cpu_optimized
    previous_local_rf = client._local_rf
    try:
        _apply_acquisition_settings(view, candidate, input_plan, values, spectrum)
    except (OSError, RuntimeError, TypeError, ValueError, OverflowError) as exc:
        try:
            previous_input = _InputPlan(
                previous["source_mode"], (previous["udp_bind_host"], previous["udp_bind_port"], previous["udp_peer_host"]),
                (previous["source_index"], previous["source_key"]), select_receiver=input_plan.select_receiver,
            ) if input_plan else None
            # Source changes and bandwidth/sample rate can change the receiver's center/band limits.
            restored = {key: previous[key] for key in values}
            if input_plan and client.source_mode != previous["source_mode"]:
                restored.update({key: previous[key] for key in ("sample_rate_hz", "center_freq_hz", "receiver_freq_hz", "antenna", "bandwidth_hz")})
            if previous["source_mode"] == "sdrbridge_udp":
                restored = {key: value for key, value in restored.items() if key not in _RECEIVER_FIELDS}
            _apply_acquisition_settings(view, previous_settings, previous_input, restored, None,
                                        verify_receiver=previous["mode"] == "hardware")
            client._local_rf = previous_local_rf
            client.cpu_optimized = previous_optimization
            client.fft_fps = previous_fft_fps
            client.plot_refresh_fps = previous["plot_refresh_fps"]
            client._set_fft_configuration(previous["fft_size_mode"], previous["fft_size"])
            client._refresh_plot_interval()
            view._refresh_sdr_controls(client.snapshot_state())
        except Exception:
            view.logger.exception("Unable to restore the previous SDR settings")
            return Activation("error", f"{exc} · SDR state is uncertain. Check the receiver before retrying.")
        return Activation("error", str(exc))
    return inactive if local_preferences else APPLIED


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


def _prepare_acquisition(view, candidate, keys, source):
    client = view.sdr_client
    options = candidate.get("SDR", {})
    defaults = SDR_PROFILE_DEFAULTS
    input_plan = None
    if keys & _INPUT_FIELDS:
        if source not in SDR_SOURCE_MODES:
            raise ValueError(f"Unknown SDR source mode {source!r}.")
        peer = str(options.get("udp_peer_host", "") or "").strip() or None
        endpoint = client._validate_udp_endpoint(options.get("udp_bind_host", defaults["udp_bind_host"]),
                                                 options.get("udp_bind_port", defaults["udp_bind_port"]), peer)
        device = None
        if keys & _DEVICE_FIELDS or (source == "soapy" and client.source_mode != source):
            device = int(options.get("source_index", defaults["source_index"])), str(options.get("source_key", "")).strip()
        input_plan = _InputPlan(source, endpoint, device, select_receiver=bool(keys & {"source_mode", *_DEVICE_FIELDS}))

    values = {}
    for key in keys - _INPUT_FIELDS - _FFT_FIELDS:
        default = sdr_setting_default(candidate, "SDR", key)
        if default is None:
            continue
        value = options.get(key, default)
        value = client._to_bool(value) if isinstance(default, bool) else type(default)(value)
        if isinstance(value, float) and not isfinite(value):
            raise ValueError(f"SDR setting {key} requires a finite number.")
        values[key] = value
    if "center_freq_hz" in keys and "receiver_freq_hz" not in values:
        values["receiver_freq_hz"] = float(options.get("receiver_freq_hz", values["center_freq_hz"]))

    spectrum = None
    if not keys or keys & _FFT_FIELDS:
        perf = candidate.get("PERFORMANCE", {})
        optimized = client._to_bool(perf.get("cpu_optimized", False))
        plot_fps = normalize_plot_refresh_fps(options.get("plot_refresh_fps"), strict=True)
        fft_fps = float(options.get("fft_fps", defaults["fft_fps"]))
        limit = float(perf.get("fft_fps", fft_fps))
        mode = str(options.get("fft_size_mode", defaults["fft_size_mode"])).lower()
        if mode not in {"auto", "manual"}:
            raise ValueError("FFT sizing must be 'auto' or 'manual'.")
        size = int(options.get("fft_size", sdr_setting_default(candidate, "SDR", "fft_size"))) if mode == "manual" else None
        if not isfinite(fft_fps) or fft_fps < 1.0 or not isfinite(limit) or limit < 1.0 or (size is not None and size < 1):
            raise ValueError("FFT rate must be a finite number of at least 1 fps and FFT size must be positive.")
        normalize_plot_refresh_fps(perf.get("plot_refresh_fps"), strict=True)
        spectrum = _SpectrumPlan(optimized, fft_fps, plot_fps, size, not keys or bool(keys & {"fft_size_mode", "fft_size"}))
    return input_plan, values, spectrum


def _apply_input(client, plan, *, verify_receiver):
    host, port, peer = plan.endpoint
    switching = plan.mode != client.source_mode
    if plan.device is not None and (switching or plan.mode != "soapy"):
        client.source_index, client.source_key = plan.device
    if not client.configure_udp_source(host, port, peer_host=peer) or not client.set_source_mode(plan.mode):
        raise RuntimeError("The SDR input is still stopping. Retry once it has stopped.")
    if not (verify_receiver and plan.select_receiver and plan.mode == "soapy"):
        return
    if client.mode != "hardware" and not switching:
        client.refresh_sources(open_selected=True)
    if client.mode != "hardware":
        raise RuntimeError("A local Soapy receiver is unavailable. Connect the device and retry.")
    if plan.device is not None:
        index, key = plan.device
        records = client.snapshot_state().get("sources", ())
        if key:
            index = next((i for i, record in enumerate(records) if record.get("key") == key), -1)
        if not 0 <= index < len(records):
            raise ValueError("The requested Soapy device is unavailable.")
        if client.source_index != index:
            client.set_source_index(index)
        if client.mode != "hardware" or client.source_index != index:
            raise RuntimeError("The requested Soapy device could not be opened.")


def _apply_acquisition_settings(view, candidate, input_plan, values, spectrum, *, verify_receiver=True):
    client = view.sdr_client
    client.settings = candidate
    if input_plan is not None:
        _apply_input(client, input_plan, verify_receiver=verify_receiver)
    if "buffer_size" in values:
        client.buff_size = values["buffer_size"]
        client._read_buffer = None
        client._update_fft_size_for_rate()
    for key, setter in _SETTERS:
        if key in values:
            value = values[key]
            getattr(client, setter)(value)
            if verify_receiver and client.mode == "hardware" and key in _RECEIVER_FIELDS and key != "auto_table":
                client.verify_profile_receiver_setting(key, value)
    if "receiver_freq_hz" in values:
        client.set_receiver_frequency(values["receiver_freq_hz"])
    if "sample_rate_hz" in values and not isclose(client.sample_rate, values["sample_rate_hz"]):
        raise ValueError("The receiver did not accept the requested sample rate.")
    if spectrum is not None:
        client.cpu_optimized = spectrum.optimized
        client.fft_fps = spectrum.fft_fps
        client.set_plot_refresh_fps(spectrum.plot_fps)
        if spectrum.resize:
            client.set_fft_size(spectrum.fft_size)
        client._apply_cpu_optimized_profile()
        client._refresh_plot_interval()
    if "snr_integration_s" in values:
        view._sdr_snr_integration_s = values["snr_integration_s"]
        with QSignalBlocker(view.sdr_snr_average_spin):
            view.sdr_snr_average_spin.setValue(view._sdr_snr_integration_s)
        view._refresh_scan_integration_label()
    if "history_size" in values and client.data_storage.max_history_size != values["history_size"]:
        client.data_storage.max_history_size = values["history_size"]
        client.data_storage.reset()
    view._refresh_sdr_controls(client.snapshot_state())
