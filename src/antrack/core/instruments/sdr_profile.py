"""SDR profile defaults and value normalization shared by the client and editor."""

import math


SDR_SOURCE_MODES = ("soapy", "sdrbridge_udp", "simulation")
DEFAULT_SDRBRIDGE_BIND_HOST = "127.0.0.1"
DEFAULT_SDRBRIDGE_BIND_PORT = 7355

SDR_INPUT_FIELDS = frozenset({"SOURCE_MODE", "UDP_BIND_HOST", "UDP_BIND_PORT", "UDP_PEER_HOST", "SOURCE_INDEX", "SOURCE_KEY"})
SDR_RF_FIELDS = frozenset({"CENTER_FREQ_HZ", "SAMPLE_RATE_HZ", "ANTENNA", "PPM", "AGC", "IF_GAIN", "RF_GAIN",
                           "AUTO_TABLE", "FM_NOTCH", "DAB_NOTCH", "BIAS_TEE", "IF_MODE"})

SDR_PROFILE_DEFAULTS = {
    "source_mode": "soapy",
    "udp_bind_host": DEFAULT_SDRBRIDGE_BIND_HOST,
    "udp_bind_port": DEFAULT_SDRBRIDGE_BIND_PORT,
    "udp_peer_host": "",
    "source_index": 0,
    "source_key": "",
    "sample_rate_hz": 2_000_000.0,
    "center_freq_hz": 137_000_000.0,
    "buffer_size": 16_384,
    "history_size": 150,
    "fft_fps": 20.0,
    "fft_size_mode": "auto",
    "plot_refresh_fps": "auto",
    "if_mode": "auto",
    "antenna": "Antenna A",
    "agc": False,
    "if_gain": 40,
    "rf_gain": 4,
    "auto_table": True,
    "ppm": 0.0,
    "fm_notch": False,
    "dab_notch": False,
    "bias_tee": False,
    "bandwidth_hz": 25_000.0,
    "noise_floor_ref_db": -110.0,
    "snr_mode": "relative",
    "snr_integration_s": 2.0,
    "smoothing": "light",
    "fft_window": "blackman",
}


def normalize_plot_refresh_fps(value, *, strict: bool = False) -> float | None:
    if value is None or str(value).strip().casefold() in {"", "auto", "none"}:
        return None
    try:
        fps = float(value)
    except (TypeError, ValueError, OverflowError):
        fps = math.nan
    if math.isfinite(fps) and not isinstance(value, bool):
        if fps >= 1.0:
            return fps
        if not strict:
            return 1.0
    if strict:
        raise ValueError("Plot refresh rate must be 'auto' or a finite number of at least 1 fps.")
    return None
