import csv
from types import SimpleNamespace

import numpy as np

from antrack.core.instruments import iq_timing
from antrack.core.instruments.iq_sources import IQRead
from antrack.core.instruments.iq_timing import IQTimingRecorder, write_timing_csv
from antrack.core.instruments.sdrbridge_udp import SDBUIQBlock, SDBUSampleFormat, SDBUTimeDomain


def test_timing_trace_preserves_declared_and_local_clock_domains(monkeypatch, tmp_path):
    clock = 50_000_000_000
    monkeypatch.setattr(iq_timing, "time", SimpleNamespace(monotonic_ns=lambda: clock))
    recorder = IQTimingRecorder()
    assert not recorder.status().active

    earlier_read = clock - 1_000_000
    recorder.start()
    iq = np.full(32, 0.5, dtype=np.complex64)
    remote = SDBUIQBlock(
        samples=iq, stream_id=8, epoch=9, sequence=4, first_sample_index=128, sample_rate_hz=96_000,
        center_frequency_hz=1_420_000_000, rf_revision=2, sample_format=SDBUSampleFormat.CF32,
        timestamp_ns=0, time_domain=SDBUTimeDomain.DEVICE_RELATIVE, hardware_timestamp=True,
        replay=False, discontinuity=True, received_monotonic=50.003, change_reason="sample_gap",
    )
    block = IQRead(iq, remote=remote, first_sample_index=128, received_monotonic=50.003)
    recorder.record(
        earlier_read, clock + 4_000_000, source="sdrbridge_udp", generation=3, sample_rate_hz=1,
        center_frequency_hz=1, block=block, event="iq",
    )
    recorder.stop()
    assert recorder.status().reason == "stopped"
    path = tmp_path / "timing.csv"
    write_timing_csv(path, recorder.rows())
    with path.open(newline="", encoding="utf-8") as handle:
        row, = list(csv.DictReader(handle))
    assert row["timestamp_ns"] == "0"
    assert row["received_monotonic_ns"] == "50003000000"
    assert row["clock_domain"] == "device_relative"
    assert row["first_sample_index"] == "128"
    assert row["sample_count"] == "32"
    assert row["sample_rate_hz"] == "96000"
    assert row["change_reason"] == "sample_gap"
    assert float(row["average_power_dbfs"]) < -6

    clock += 10_000_000
    recorder.start()
    recorder.record(
        earlier_read, clock - 1, source="soapy", generation=4, sample_rate_hz=96_000, center_frequency_hz=1,
        block=None, event="no_data",
    )
    assert recorder.status().rows == 0
    clock += 5_000_000_001
    assert not recorder.status().active
    assert recorder.status().reason == "complete"
