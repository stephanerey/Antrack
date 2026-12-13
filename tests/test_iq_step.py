from dataclasses import replace

import pytest

from antrack.core.instruments.iq_step import analyze_iq_step, read_iq_timing_csv
from antrack.core.instruments.iq_timing import BlockTiming, TimingRow, write_timing_csv


_START_NS = 9_007_199_254_750_321


def _trace(before_db: float = -42.0, after_db: float = -30.0) -> list[TimingRow]:
    rows = []
    for index in range(40):
        receive_ns = _START_NS + index * 1_000_000
        # A one-block outlier precedes the sustained change.
        power = after_db if index == 8 or index >= 20 else before_db
        rows.append(TimingRow(
            source="sdrbridge_udp", generation=1 if index == 0 else 2, event="iq",
            read_started_monotonic_ns=receive_ns - 500_000, read_completed_monotonic_ns=receive_ns + 20_000,
            sample_rate_hz=32_000, center_frequency_hz=1_420_000_000, average_power_dbfs=power,
            stream_id=1, epoch=4, sequence=index, rf_revision=1, replay=False,
            discontinuity=index == 0, change_reason="start" if index == 0 else None,
            block=BlockTiming(32, index * 32, receive_ns, index * 1_000_000, "device_relative", True, None),
        ))
    return rows


@pytest.mark.parametrize(("before", "after"), [(-42.0, -30.0), (-30.0, -42.0)])
def test_iq_step_separates_the_source_clock_and_signed_receiver_offset(before, after, tmp_path):
    rows = _trace(before, after)
    csv_path = tmp_path / "timing.csv"
    write_timing_csv(csv_path, tuple(rows))
    restored = read_iq_timing_csv(csv_path)
    assert restored == tuple(rows)
    reference = _START_NS + 18_500_000
    result = analyze_iq_step(restored, reference_monotonic_ns=reference)
    assert result.status == "accepted"
    assert (result.before_dbfs, result.after_dbfs, result.change_db) == (before, after, after - before)
    assert result.before_receive_ns == _START_NS + 19_000_000
    assert result.after_receive_ns == _START_NS + 20_000_000
    assert result.after_sample_index == 640
    assert result.source_timestamp_ns == 20_000_000
    assert result.source_clock_domain == "device_relative"
    assert result.arrival_offset_ms == 1.5
    assert result.receive_basis == "local receive"
    assert analyze_iq_step(restored, reference_monotonic_ns=reference + 2_000_000).arrival_offset_ms == -0.5
    assert analyze_iq_step(restored).arrival_offset_ms is None


def test_iq_step_rejects_a_gap_replay_or_multiple_sustained_changes():
    rows = _trace()
    assert "sample indexes" in analyze_iq_step(rows[:20] + rows[21:]).reason
    rows[15] = replace(rows[15], replay=True)
    assert "replay" in analyze_iq_step(rows).reason
    rows = _trace()
    rows[24:31] = [replace(row, average_power_dbfs=-42.0) for row in rows[24:31]]
    assert "one sustained RF step" in analyze_iq_step(rows).reason


def test_iq_step_reports_missing_power_or_incompatible_reference():
    rows = _trace()
    with pytest.raises(ValueError, match="outside"):
        analyze_iq_step(rows, reference_monotonic_ns=_START_NS - 1)
    rows[18] = replace(rows[18], event="overflow")
    assert "overflow" in analyze_iq_step(rows).reason


def test_rf_settings_or_gain_changes_invalidate_the_step():
    rows = _trace()
    rows[20:] = [replace(row, generation=3) for row in rows[20:]]
    assert "RF settings" in analyze_iq_step(rows).reason


def test_csv_refuses_rounded_clock_values(tmp_path):
    csv_path = tmp_path / "rounded.csv"
    write_timing_csv(csv_path, tuple(_trace()))
    formatted = csv_path.read_text(encoding="utf-8").replace(str(_START_NS), "9.00719925475032E+15", 1)
    csv_path.write_text(formatted, encoding="utf-8")
    with pytest.raises(ValueError, match="exact decimal integer"):
        read_iq_timing_csv(csv_path)
