import asyncio
import time

import pytest

from antrack.core.antenna.config import AxisDriverConnectionConfig
from antrack.core.antenna.types import AntennaConnectionState
from antrack.core.axis.axis_driver_backend import AxisDriverBackend, AxisDriverForcedReturnError
from antrack.core.axis.axis_driver_constants import (
    CCW_LIMIT_REGISTER,
    COMMAND_REGISTER,
    COMMAND_TRIGGER_REGISTER,
    CW_LIMIT_REGISTER,
    ENDSTOP_REGISTER,
    INDEX_REGISTER,
    MODBUS_FAIL,
    MODBUS_OK,
    MOTION_DIRECTION_REGISTER,
    MOTION_STATE_REGISTER,
    MOTOR_ALARM_REGISTER,
    PARAMETER_TRIGGER_REGISTER,
    RAW_POSITION_REGISTER,
    RELEASE_REGISTER,
    SPEED_REGISTER,
    decode_axis_limit_degrees,
)
from antrack.core.axis.modbus_rtu import append_crc, build_fc03_request, build_fc06_request, build_fc16_request


def _fc03_response(slave: int, value: int) -> bytes:
    return append_crc(bytes((slave, 0x03, 0x02, (value >> 8) & 0xFF, value & 0xFF)))


def _fc03_block_response(slave: int, values: list[int]) -> bytes:
    payload = bytes((slave, 0x03, 2 * len(values)))
    for value in values:
        payload += bytes(((value >> 8) & 0xFF, value & 0xFF))
    return append_crc(payload)


def _fc16_response(slave: int, start_register: int, quantity: int) -> bytes:
    return append_crc(
        bytes(
            (
                slave,
                0x10,
                (start_register >> 8) & 0xFF,
                start_register & 0xFF,
                (quantity >> 8) & 0xFF,
                quantity & 0xFF,
            )
        )
    )


class FakeSerial:
    def __init__(self, responses, **kwargs):
        self.responses = responses
        self.kwargs = kwargs
        self.writes = []
        self.last_request = b""
        self.pending_response = b""
        self.is_open = True

    def write(self, data: bytes) -> int:
        self.writes.append(data)
        self.last_request = data
        self.pending_response = self.responses.get(data, b"")
        return len(data)

    def read(self, size: int) -> bytes:
        chunk = self.pending_response[:size]
        self.pending_response = self.pending_response[size:]
        return chunk

    def reset_input_buffer(self) -> None:
        self.pending_response = b""

    def close(self) -> None:
        self.is_open = False


class SequenceSerial(FakeSerial):
    def __init__(self, responses, read_sequences, **kwargs):
        super().__init__(responses, **kwargs)
        self.read_sequences = {key: list(value) for key, value in read_sequences.items()}

    def write(self, data: bytes) -> int:
        result = super().write(data)
        if data in self.read_sequences:
            self.pending_response = b""
        return result

    def read(self, size: int) -> bytes:
        sequence = self.read_sequences.get(self.last_request)
        if sequence:
            chunk = sequence.pop(0)
            if len(chunk) > size:
                head, tail = chunk[:size], chunk[size:]
                sequence.insert(0, tail)
                return head
            return chunk
        return super().read(size)


class BlockingCountSerial(FakeSerial):
    """Model pyserial's wait when more bytes are requested than available."""

    def __init__(self, responses, **kwargs):
        super().__init__(responses, **kwargs)
        self.read_sizes = []
        self.overrequests = 0

    def read(self, size: int) -> bytes:
        self.read_sizes.append(size)
        if size > len(self.pending_response):
            self.overrequests += 1
            time.sleep(0.02)
        return super().read(size)


def _driver_responses():
    responses = {
        build_fc03_request(10, RELEASE_REGISTER, 1): _fc03_response(10, 150),
        build_fc03_request(20, RELEASE_REGISTER, 1): _fc03_response(20, 151),
        build_fc03_request(10, RAW_POSITION_REGISTER, 1): _fc03_response(10, 32768),
        build_fc03_request(20, RAW_POSITION_REGISTER, 1): _fc03_response(20, 16384),
        build_fc03_request(10, MOTION_STATE_REGISTER, 7): _fc03_block_response(10, [30, 1, 32768, 1, 150, 2, 0]),
        build_fc03_request(20, MOTION_STATE_REGISTER, 7): _fc03_block_response(20, [30, 1, 16384, 1, 151, 2, 0]),
        build_fc03_request(10, COMMAND_TRIGGER_REGISTER, 1): _fc03_response(10, 0),
        build_fc03_request(20, COMMAND_TRIGGER_REGISTER, 1): _fc03_response(20, 0),
        build_fc16_request(10, COMMAND_REGISTER, [10, 25]): _fc16_response(10, COMMAND_REGISTER, 2),
        build_fc16_request(10, COMMAND_REGISTER, [10, 500]): _fc16_response(10, COMMAND_REGISTER, 2),
        build_fc16_request(10, COMMAND_REGISTER, [100, 25]): _fc16_response(10, COMMAND_REGISTER, 2),
        build_fc16_request(10, COMMAND_REGISTER, [100, 300]): _fc16_response(10, COMMAND_REGISTER, 2),
        build_fc16_request(20, COMMAND_REGISTER, [100, 300]): _fc16_response(20, COMMAND_REGISTER, 2),
    }
    for slave in (10, 20):
        for register, value in ((101, 30), (104, 1), (106, 2), (107, 0)):
            responses[build_fc03_request(slave, register, 1)] = _fc03_response(slave, value)
    for request in (
        build_fc06_request(10, SPEED_REGISTER, 25),
        build_fc06_request(10, SPEED_REGISTER, 300),
        build_fc06_request(10, SPEED_REGISTER, 500),
        build_fc06_request(10, PARAMETER_TRIGGER_REGISTER, 1),
        build_fc06_request(10, COMMAND_TRIGGER_REGISTER, 1),
        build_fc06_request(10, COMMAND_REGISTER, 100),
        build_fc06_request(20, COMMAND_REGISTER, 100),
        build_fc06_request(10, COMMAND_REGISTER, 10),
        build_fc06_request(20, COMMAND_TRIGGER_REGISTER, 1),
        build_fc06_request(20, COMMAND_REGISTER, 10),
    ):
        responses[request] = request
    return responses


def _backend_and_serial():
    fake_serial = FakeSerial(_driver_responses())
    config = AxisDriverConnectionConfig(
        comport="COM7",
        legacy_accept_short_fc6_response=False,
        use_fc16_for_motion_speed=True,
    )
    backend = AxisDriverBackend(config, serial_factory=lambda **kwargs: fake_serial)
    return backend, fake_serial


def _backend_and_serial_with_responses(responses):
    fake_serial = FakeSerial(responses)
    config = AxisDriverConnectionConfig(
        comport="COM7",
        legacy_accept_short_fc6_response=False,
        use_fc16_for_motion_speed=True,
    )
    backend = AxisDriverBackend(config, serial_factory=lambda **kwargs: fake_serial)
    return backend, fake_serial


def _backend_and_sequence_serial(responses, read_sequences):
    fake_serial = SequenceSerial(responses, read_sequences)
    config = AxisDriverConnectionConfig(
        comport="COM7",
        legacy_accept_short_fc6_response=False,
        use_fc16_for_motion_speed=True,
    )
    backend = AxisDriverBackend(config, serial_factory=lambda **kwargs: fake_serial)
    return backend, fake_serial


def _confirm_frames(slave: int) -> list[bytes]:
    return [
        build_fc03_request(slave, COMMAND_TRIGGER_REGISTER, 1),
        build_fc03_request(slave, MOTION_STATE_REGISTER, 7),
    ]


def test_axis_driver_connect_reads_versions_and_status():
    backend, fake_serial = _backend_and_serial()

    asyncio.run(backend.connect())

    assert backend.is_connected()
    assert backend.versions.server_version == "AxisDriver"
    assert backend.versions.driver_version_az == "1.50"
    assert backend.telemetry.index_az == 2
    assert backend.telemetry.index_el == 2
    assert backend.telemetry.status_update_monotonic is not None
    assert backend.telemetry.status_update_timestamp is not None
    assert fake_serial.is_open is True


def test_axis_driver_disconnect_closes_serial():
    backend, fake_serial = _backend_and_serial()
    asyncio.run(backend.connect())

    asyncio.run(backend.disconnect())

    assert fake_serial.is_open is False
    assert backend.get_connection_state() == AntennaConnectionState.DISCONNECTED


def test_axis_driver_set_speed_and_move_emit_expected_frames():
    backend, fake_serial = _backend_and_serial()
    asyncio.run(backend.connect())
    fake_serial.writes.clear()

    asyncio.run(backend.set_az_speed(25))
    asyncio.run(backend.move_cw())

    assert fake_serial.writes == [
        build_fc16_request(10, COMMAND_REGISTER, [10, 25]),
        build_fc06_request(10, COMMAND_TRIGGER_REGISTER, 1),
        *_confirm_frames(10),
        build_fc16_request(10, COMMAND_REGISTER, [100, 25]),
        build_fc06_request(10, COMMAND_TRIGGER_REGISTER, 1),
        *_confirm_frames(10),
    ]


def test_axis_driver_manual_jog_combines_motion_and_speed():
    backend, fake_serial = _backend_and_serial()
    asyncio.run(backend.connect())
    fake_serial.writes.clear()

    ack = asyncio.run(backend.manual_jog("az", "CW", 300))

    assert ack == 100
    assert backend.telemetry.az_setrate == 300.0
    assert backend.axis_status["azimuth"] == "CW"
    assert fake_serial.writes == [
        build_fc16_request(10, COMMAND_REGISTER, [100, 300]),
        build_fc06_request(10, COMMAND_TRIGGER_REGISTER, 1),
        *_confirm_frames(10),
    ]


def test_axis_driver_manual_jog_uses_reliable_fc06_sequence_by_default():
    fake_serial = FakeSerial(_driver_responses())
    config = AxisDriverConnectionConfig(
        comport="COM7",
        legacy_accept_short_fc6_response=False,
    )
    backend = AxisDriverBackend(config, serial_factory=lambda **_kwargs: fake_serial)
    asyncio.run(backend.connect())
    fake_serial.writes.clear()

    asyncio.run(backend.manual_jog("az", "CW", 300))

    assert fake_serial.writes == [
        build_fc06_request(10, COMMAND_REGISTER, 100),
        build_fc06_request(10, SPEED_REGISTER, 300),
        build_fc06_request(10, COMMAND_TRIGGER_REGISTER, 1),
        *_confirm_frames(10),
    ]


def test_axis_driver_reads_complete_frames_without_overrequesting():
    fake_serial = BlockingCountSerial(_driver_responses())
    config = AxisDriverConnectionConfig(
        comport="COM7",
        legacy_accept_short_fc6_response=False,
        inter_request_gap_s=0.0,
    )
    backend = AxisDriverBackend(config, serial_factory=lambda **_kwargs: fake_serial)

    asyncio.run(backend.connect())

    assert backend.is_connected()
    assert fake_serial.read_sizes
    assert max(fake_serial.read_sizes) == 1
    assert fake_serial.overrequests == 0


def test_axis_driver_set_speed_while_moving_preserves_motion_state():
    backend, fake_serial = _backend_and_serial()
    asyncio.run(backend.connect())
    asyncio.run(backend.move_cw())
    fake_serial.writes.clear()

    asyncio.run(backend.set_az_speed(25))

    assert fake_serial.writes == [
        build_fc16_request(10, COMMAND_REGISTER, [100, 25]),
        build_fc06_request(10, COMMAND_TRIGGER_REGISTER, 1),
        *_confirm_frames(10),
    ]


def test_axis_driver_explicit_set_speed_rewrites_even_when_cached():
    backend, fake_serial = _backend_and_serial()
    asyncio.run(backend.connect())
    asyncio.run(backend.set_az_speed(25))
    fake_serial.writes.clear()

    asyncio.run(backend.set_az_speed(25))

    assert fake_serial.writes == [
        build_fc16_request(10, COMMAND_REGISTER, [10, 25]),
        build_fc06_request(10, COMMAND_TRIGGER_REGISTER, 1),
        *_confirm_frames(10),
    ]


def test_axis_driver_set_speed_uses_requested_settings_value():
    backend, fake_serial = _backend_and_serial()
    asyncio.run(backend.connect())
    fake_serial.writes.clear()

    ack = asyncio.run(backend.set_az_speed(500))

    assert ack == 500
    assert backend.telemetry.az_setrate == 500.0
    assert fake_serial.writes == [
        build_fc16_request(10, COMMAND_REGISTER, [10, 500]),
        build_fc06_request(10, COMMAND_TRIGGER_REGISTER, 1),
        *_confirm_frames(10),
    ]


def test_axis_driver_explicit_set_speed_retriggers_motion_even_when_cached():
    backend, fake_serial = _backend_and_serial()
    asyncio.run(backend.connect())
    asyncio.run(backend.set_az_speed(25))
    asyncio.run(backend.move_cw())
    fake_serial.writes.clear()

    asyncio.run(backend.set_az_speed(25))

    assert fake_serial.writes == [
        build_fc16_request(10, COMMAND_REGISTER, [100, 25]),
        build_fc06_request(10, COMMAND_TRIGGER_REGISTER, 1),
        *_confirm_frames(10),
    ]


def test_axis_driver_move_retries_when_update1_is_not_consumed():
    responses = _driver_responses()
    update_request = build_fc03_request(10, COMMAND_TRIGGER_REGISTER, 1)
    backend, fake_serial = _backend_and_sequence_serial(
        responses,
        read_sequences={
            update_request: [_fc03_response(10, 1), _fc03_response(10, 0)],
        },
    )
    backend.config.command_apply_confirmation_timeout_s = 0.0
    asyncio.run(backend.connect())
    fake_serial.writes.clear()

    asyncio.run(backend.move_cw())

    assert fake_serial.writes == [
        build_fc06_request(10, COMMAND_REGISTER, 100),
        build_fc06_request(10, COMMAND_TRIGGER_REGISTER, 1),
        *_confirm_frames(10),
        build_fc06_request(10, COMMAND_REGISTER, 100),
        build_fc06_request(10, COMMAND_TRIGGER_REGISTER, 1),
        *_confirm_frames(10),
    ]
    assert backend._last_command_diagnostics[10]["confirmation_attempt"] == 2
    assert backend._last_command_diagnostics[10]["command_final_status"] == "confirmed"


def test_axis_driver_move_retry_falls_back_to_fc06_after_unconfirmed_fc16():
    responses = _driver_responses()
    update_request = build_fc03_request(10, COMMAND_TRIGGER_REGISTER, 1)
    status_request = build_fc03_request(10, MOTION_STATE_REGISTER, 7)
    backend, fake_serial = _backend_and_sequence_serial(
        responses,
        read_sequences={
            update_request: [_fc03_response(10, 0), _fc03_response(10, 0), _fc03_response(10, 0)],
            status_request: [
                _fc03_block_response(10, [0, 1, 32768, 1, 150, 2, 0]),
                _fc03_block_response(10, [0, 1, 32768, 1, 150, 2, 0]),
                _fc03_block_response(10, [30, 1, 32768, 1, 150, 2, 0]),
            ],
        },
    )
    backend.config.command_apply_confirmation_timeout_s = 0.0
    asyncio.run(backend.connect())
    asyncio.run(backend.set_az_speed(25))
    fake_serial.writes.clear()

    asyncio.run(backend.move_cw())

    assert fake_serial.writes == [
        build_fc16_request(10, COMMAND_REGISTER, [100, 25]),
        build_fc06_request(10, COMMAND_TRIGGER_REGISTER, 1),
        *_confirm_frames(10),
        build_fc06_request(10, COMMAND_REGISTER, 100),
        build_fc06_request(10, SPEED_REGISTER, 25),
        build_fc06_request(10, COMMAND_TRIGGER_REGISTER, 1),
        *_confirm_frames(10),
    ]
    assert backend._last_command_diagnostics[10]["confirmation_attempt"] == 2
    assert backend._last_command_diagnostics[10]["command_final_status"] == "confirmed"


def test_axis_driver_stop_consumed_but_still_moving_does_not_spam_immediately():
    backend, fake_serial = _backend_and_serial()
    backend.config.stop_reinforce_delay_s = 10.0
    asyncio.run(backend.connect())
    asyncio.run(backend.move_cw())
    fake_serial.writes.clear()

    asyncio.run(backend.stop_az())

    assert fake_serial.writes == [
        build_fc06_request(10, COMMAND_REGISTER, 10),
        build_fc06_request(10, COMMAND_TRIGGER_REGISTER, 1),
        *_confirm_frames(10),
    ]
    assert backend._last_command_diagnostics[10]["command_final_status"] == "accepted_pending_stop_effect"


def test_axis_driver_timeout_sets_degraded_state():
    backend, fake_serial = _backend_and_serial()
    asyncio.run(backend.connect())
    fake_serial.responses.clear()

    for _ in range(2):
        try:
            asyncio.run(backend.get_position())
        except Exception:
            pass

    assert backend.get_connection_state() == AntennaConnectionState.CONNECTED

    try:
        asyncio.run(backend.get_position())
    except Exception:
        pass

    assert backend.get_connection_state() == AntennaConnectionState.DEGRADED


def test_axis_driver_connect_tolerates_echoed_fc03_frames():
    responses = {}
    for request, response in _driver_responses().items():
        if request[1] == 0x03:
            responses[request] = request + response
        else:
            responses[request] = response

    backend, _fake_serial = _backend_and_serial_with_responses(responses)

    asyncio.run(backend.connect())

    assert backend.is_connected()
    assert backend.versions.driver_version_az == "1.50"
    assert backend.telemetry.index_az == 2


def test_axis_driver_parameter_snapshot_is_cached_and_labels_unread_fields():
    backend, fake_serial = _backend_and_serial()
    disconnected = backend.get_parameter_snapshot()
    assert not disconnected["connected"]
    assert disconnected["axes"]["AZ"]["firmware"] is None
    assert disconnected["limits"] is None
    assert fake_serial.writes == []
    asyncio.run(backend.connect())
    asyncio.run(backend.get_position())
    traffic = list(fake_serial.writes)

    snapshot = backend.get_parameter_snapshot()

    assert snapshot["connected"]
    assert snapshot["configured"]["move_refresh_mode"] == "edge_only"
    assert snapshot["configured"]["speed_readback_enabled"] is False
    az = snapshot["axes"]["AZ"]
    assert az["slave_address"] == 10
    assert az["firmware"] == "1.50"
    assert az["registers"][RAW_POSITION_REGISTER]["value"] == 32768
    assert az["registers"][ENDSTOP_REGISTER]["value"] == 1
    assert az["registers"][RELEASE_REGISTER]["measured_at"] is not None
    assert az["registers"][RELEASE_REGISTER]["age_s"] >= 0
    assert az["registers"][SPEED_REGISTER] == {"value": None, "measured_at": None, "age_s": None}
    assert az["registers"][CW_LIMIT_REGISTER]["value"] is None
    assert az["registers"][CCW_LIMIT_REGISTER]["value"] is None
    assert snapshot["limits"] is None
    assert {"endstop_enable_203", "firmware_offset_303"} <= snapshot["unavailable"].keys()
    assert fake_serial.writes == traffic

    asyncio.run(backend.disconnect())
    assert backend.get_parameter_snapshot()["axes"]["AZ"]["firmware"] is None


def _stopped_driver_responses():
    responses = _driver_responses()
    for slave in (10, 20):
        responses[build_fc03_request(slave, MOTION_STATE_REGISTER, 1)] = _fc03_response(slave, 10)
        responses[build_fc03_request(slave, MOTION_DIRECTION_REGISTER, 1)] = _fc03_response(slave, 0)
    for slave, cw, ccw in ((10, 36123, 64536), (20, 9950, 65286)):
        responses[build_fc03_request(slave, CW_LIMIT_REGISTER, 1)] = _fc03_response(slave, cw)
        responses[build_fc03_request(slave, CCW_LIMIT_REGISTER, 1)] = _fc03_response(slave, ccw)
    return responses


def test_axis_driver_limit_words_respect_unsigned_and_signed_units():
    assert decode_axis_limit_degrees(0xFFFF, signed=False) == 655.35
    assert decode_axis_limit_degrees(0x7FFF, signed=True) == 327.67
    assert decode_axis_limit_degrees(0x8000, signed=True) == -327.68
    assert decode_axis_limit_degrees(0xFFFF, signed=True) == -0.01


def test_axis_driver_parameter_refresh_sends_only_known_reads_from_stopped_axes():
    backend, fake_serial = _backend_and_serial_with_responses(_stopped_driver_responses())
    asyncio.run(backend.connect())
    fake_serial.writes.clear()
    safety_update = backend.telemetry.status_update_monotonic

    refreshed = asyncio.run(backend.refresh_parameter_snapshot())

    assert refreshed["status"] == "refreshed"
    reads = [(request[0], request[1], int.from_bytes(request[2:4], "big")) for request in fake_serial.writes]
    assert reads[:2] == [(10, 3, MOTION_STATE_REGISTER), (20, 3, MOTION_STATE_REGISTER)]
    assert set(reads) == {(slave, 3, register) for slave in (10, 20) for register in range(101, 110)}
    assert len(reads) == 18
    assert refreshed["snapshot"]["axes"]["EL"]["registers"][MOTION_DIRECTION_REGISTER]["value"] == 0
    assert backend.telemetry.status_update_monotonic == safety_update
    limits = refreshed["snapshot"]["limits"]
    assert limits["AZ"] == {"cw_raw": 36123, "ccw_raw": 64536, "cw_deg": 361.23, "ccw_deg": -10.0, "endstop_raw": 1}
    assert limits["EL"] == {"cw_raw": 9950, "ccw_raw": 65286, "cw_deg": 99.5, "ccw_deg": -2.5, "endstop_raw": 1}
    assert limits["measured_at"] > 0 and limits["age_s"] >= 0
    assert backend.get_parameter_snapshot()["limits"]["AZ"] == limits["AZ"]
    assert refreshed["snapshot"]["axes"]["AZ"]["registers"][CCW_LIMIT_REGISTER]["value"] == 64536
    asyncio.run(backend.disconnect())
    assert backend.get_parameter_snapshot()["limits"] is None


def test_axis_driver_parameter_refresh_waits_for_recent_connection_commands():
    backend, fake_serial = _backend_and_serial_with_responses(_stopped_driver_responses())
    asyncio.run(backend.connect())
    fake_serial.writes.clear()
    backend._mark_command_priority()
    backend._release_command_priority()

    refreshed = asyncio.run(backend.refresh_parameter_snapshot())

    assert refreshed["status"] == "refreshed"
    assert refreshed["snapshot"]["limits"] is not None
    assert len(fake_serial.writes) == 18


def test_axis_driver_parameter_refresh_defers_for_firmware_movement_or_queued_command(monkeypatch):
    backend, fake_serial = _backend_and_serial_with_responses(_stopped_driver_responses())
    asyncio.run(backend.connect())
    assert asyncio.run(backend.refresh_parameter_snapshot())["snapshot"]["limits"] is not None
    fake_serial.writes.clear()
    az_motion = build_fc03_request(10, MOTION_STATE_REGISTER, 1)
    fake_serial.responses[az_motion] = _fc03_response(10, 30)

    deferred = asyncio.run(backend.refresh_parameter_snapshot())

    assert deferred["status"] == "deferred" and deferred["snapshot"] is None
    assert fake_serial.writes == [az_motion]
    assert backend.get_parameter_snapshot()["limits"] is None
    fake_serial.writes.clear()
    fake_serial.responses.update(_stopped_driver_responses())
    serial_write = fake_serial.write

    def command_arrives(data):
        asyncio.get_running_loop().call_soon(backend._mark_command_priority)
        return serial_write(data)

    monkeypatch.setattr(fake_serial, "write", command_arrives)
    deferred = asyncio.run(backend.refresh_parameter_snapshot())
    assert deferred["status"] == "deferred" and deferred["snapshot"] is None
    assert fake_serial.writes == [az_motion]
    assert backend.get_parameter_snapshot()["limits"] is None


def test_axis_driver_parameter_refresh_failure_never_returns_old_values_as_success():
    responses = _stopped_driver_responses()
    backend, fake_serial = _backend_and_serial_with_responses(responses)
    backend.config.command_timeout_s = 0.02
    asyncio.run(backend.connect())
    assert asyncio.run(backend.refresh_parameter_snapshot())["snapshot"]["limits"] is not None
    backend._axis_failure_counts["EL"] = backend._FAILURE_THRESHOLD - 1
    previous_failures = dict(backend._axis_failure_counts)
    previous_firmware = backend.get_parameter_snapshot()["axes"]["EL"]["firmware"]
    del fake_serial.responses[build_fc03_request(20, CCW_LIMIT_REGISTER, 1)]

    failed = asyncio.run(backend.refresh_parameter_snapshot())

    assert failed["status"] == "failed" and failed["snapshot"] is None
    assert backend.get_parameter_snapshot()["axes"]["EL"]["firmware"] == previous_firmware
    snapshot = backend.get_parameter_snapshot()
    assert snapshot["limits"] is None
    for axis in ("AZ", "EL"):
        assert snapshot["axes"][axis]["registers"][CW_LIMIT_REGISTER]["value"] is None
        assert snapshot["axes"][axis]["registers"][CCW_LIMIT_REGISTER]["value"] is None
    assert backend.get_connection_state() == AntennaConnectionState.CONNECTED
    assert backend._axis_failure_counts == previous_failures


def test_axis_driver_parameter_refresh_never_combines_samples_across_reconnection(monkeypatch):
    backend, fake_serial = _backend_and_serial_with_responses(_stopped_driver_responses())

    async def simulate():
        await backend.connect()
        assert (await backend.refresh_parameter_snapshot())["snapshot"]["limits"] is not None
        reconnect_task = None
        write = fake_serial.write

        async def reconnect():
            await backend.disconnect()
            fake_serial.is_open = True
            await backend.connect()

        def write_with_reconnect(data):
            nonlocal reconnect_task
            response = write(data)
            if data == build_fc03_request(10, CW_LIMIT_REGISTER, 1) and reconnect_task is None:
                reconnect_task = asyncio.create_task(reconnect())
            return response

        monkeypatch.setattr(fake_serial, "write", write_with_reconnect)
        result = await backend.refresh_parameter_snapshot()
        assert reconnect_task is not None
        await reconnect_task
        assert result["status"] == "deferred"
        assert result["snapshot"] is None
        snapshot = backend.get_parameter_snapshot()
        assert snapshot["connected"] and snapshot["limits"] is None

    asyncio.run(simulate())


def test_axis_driver_forced_return_defers_limit_reads_and_allows_explicit_stop():
    responses = _stopped_driver_responses()
    responses[build_fc03_request(10, ENDSTOP_REGISTER, 1)] = _fc03_response(10, 3)
    backend, fake_serial = _backend_and_serial_with_responses(responses)
    backend.config.stop_reinforce_enabled = False
    asyncio.run(backend.connect())
    fake_serial.writes.clear()

    refresh = asyncio.run(backend.refresh_parameter_snapshot())
    assert refresh["status"] == "deferred" and refresh["snapshot"] is None
    assert all(request[1] == 3 and int.from_bytes(request[2:4], "big") < CW_LIMIT_REGISTER for request in fake_serial.writes)
    fake_serial.writes.clear()

    with pytest.raises(AxisDriverForcedReturnError):
        asyncio.run(backend.move_cw())
    with pytest.raises(AxisDriverForcedReturnError):
        asyncio.run(backend.manual_jog("az", "CCW", 300))
    with pytest.raises(AxisDriverForcedReturnError):
        asyncio.run(backend.set_az_speed(25))
    assert fake_serial.writes == []

    assert asyncio.run(backend.stop_az()) == 10
    assert build_fc06_request(10, COMMAND_REGISTER, 10) in fake_serial.writes


@pytest.mark.parametrize("endstop_state", [2, 3])
@pytest.mark.parametrize(
    "axis,slave,limit_cw,limit_ccw,angle,approach,blocked,retreat,motion",
    [
        ("az", 10, 32500, -800, 326.0, 1, "CW", "CCW", 101),
        ("az", 10, 32500, -800, 351.0, 0, "CCW", "CW", 100),
        ("az", 10, 32600, 35100, 328.49, 1, "CW", "CCW", 101),
        ("az", 10, 32600, 35100, 348.5, 0, "CCW", "CW", 100),
        ("az", 10, 36123, -1000, 2.0, 1, "CW", "CCW", 101),
        ("az", 10, 36000, 0, 360.0, 1, "CW", "CCW", 101),
        ("az", 10, 36000, 0, 0.0, 0, "CCW", "CW", 100),
        ("el", 20, 9000, -250, -3.0, 0, "DOWN", "UP", 100),
        ("el", 20, 9000, -250, 91.0, 1, "UP", "DOWN", 101),
    ],
)
def test_axis_driver_manual_retreat_only_moves_away_from_reached_endstop(
    axis, slave, limit_cw, limit_ccw, angle, approach, blocked, retreat, motion, endstop_state,
):
    responses = _stopped_driver_responses()
    position = round(angle * 65535 / 360) & 0xFFFF
    for register, value in (
        (ENDSTOP_REGISTER, endstop_state), (MOTION_DIRECTION_REGISTER, approach), (RAW_POSITION_REGISTER, position),
        (CW_LIMIT_REGISTER, limit_cw), (CCW_LIMIT_REGISTER, limit_ccw & 0xFFFF),
    ):
        responses[build_fc03_request(slave, register, 1)] = _fc03_response(slave, value)
    move = build_fc16_request(slave, COMMAND_REGISTER, [motion, 300])
    responses[move] = _fc16_response(slave, COMMAND_REGISTER, 2)
    alarm = build_fc03_request(slave, MOTOR_ALARM_REGISTER, 1)
    status = build_fc03_request(slave, MOTION_STATE_REGISTER, 7)
    responses[status] = _fc03_block_response(slave, [30, 1 - approach, position, endstop_state, 150, 2, 0])
    backend, serial = _backend_and_serial_with_responses(responses)
    backend.config.stop_reinforce_enabled = False
    asyncio.run(backend.connect())
    serial.writes.clear()

    assert backend.manual_jog_block_reason(axis, blocked)
    assert backend.manual_jog_block_reason(axis, retreat) is None
    with pytest.raises(RuntimeError, match="opposite direction"):
        asyncio.run(backend.manual_jog(axis, blocked, 300))
    automatic_move = {
        "CW": backend.move_cw, "CCW": backend.move_ccw, "UP": backend.move_up, "DOWN": backend.move_down,
    }[retreat]
    with pytest.raises(RuntimeError, match="endstop is active|forced endstop return"):
        asyncio.run(automatic_move())
    assert not serial.writes

    # The alarm may have changed after the GUI enabled the arrow.
    responses[alarm] = _fc03_response(slave, 1)
    with pytest.raises(RuntimeError, match="motor alarm"):
        asyncio.run(backend.manual_jog(axis, retreat, 300))
    assert all(request[1] == 3 for request in serial.writes)
    responses[alarm] = _fc03_response(slave, 0)
    asyncio.run(backend.get_status())

    assert asyncio.run(backend.manual_jog(axis, retreat, 300)) == motion
    assert move in serial.writes
    # Direction register changes during retreat. Keep the original side until 104 clears.
    direction = build_fc03_request(slave, MOTION_DIRECTION_REGISTER, 1)
    responses[direction] = _fc03_response(slave, 1 - approach)
    asyncio.run(backend.get_status())
    assert backend.manual_jog_block_reason(axis, blocked)
    assert backend.manual_jog_block_reason(axis, retreat) is None

    responses[status] = _fc03_block_response(slave, [10, 1 - approach, position, endstop_state, 150, 2, 0])
    stop = backend.stop_az if axis == "az" else backend.stop_el
    assert asyncio.run(stop()) == 10
    assert build_fc06_request(slave, COMMAND_REGISTER, 10) in serial.writes
    endstop = build_fc03_request(slave, ENDSTOP_REGISTER, 1)
    responses[endstop] = _fc03_response(slave, 1)
    asyncio.run(backend.get_status())
    assert backend.manual_jog_block_reason(axis, blocked) is None


@pytest.mark.parametrize("cw,ccw,angle,direction", [
    (32500, -800, 338.5, 1),
    (32000, -4000, 320.0, 1),
    (36000, 0, 360.0, 0),
])
@pytest.mark.parametrize("endstop_state", [2, 3])
def test_axis_driver_rejects_manual_retreat_when_azimuth_side_is_ambiguous(cw, ccw, angle, direction, endstop_state):
    responses = _stopped_driver_responses()
    for register, value in (
        (ENDSTOP_REGISTER, endstop_state), (MOTION_DIRECTION_REGISTER, direction),
        (RAW_POSITION_REGISTER, round(angle * 65535 / 360)),
        (CW_LIMIT_REGISTER, cw), (CCW_LIMIT_REGISTER, ccw & 0xFFFF),
    ):
        responses[build_fc03_request(10, register, 1)] = _fc03_response(10, value)
    backend, serial = _backend_and_serial_with_responses(responses)
    asyncio.run(backend.connect())
    serial.writes.clear()

    for direction in ("CW", "CCW"):
        with pytest.raises(RuntimeError, match="endstop side is unknown"):
            asyncio.run(backend.manual_jog("az", direction, 300))
    assert not serial.writes


@pytest.mark.parametrize("direction,switched,endstop", [(1, False, 2), (0, False, 2), (1, True, 2), (1, True, 3)])
def test_axis_driver_uses_drive_confirmed_approach_when_limit_words_are_unavailable(direction, switched, endstop):
    responses = _stopped_driver_responses()
    for register in (CW_LIMIT_REGISTER, CCW_LIMIT_REGISTER):
        del responses[build_fc03_request(10, register, 1)]
    outward, inward = (100, 101) if direction else (101, 100)
    blocked, retreat = ("CW", "CCW") if direction else ("CCW", "CW")
    move = build_fc16_request(10, COMMAND_REGISTER, [outward, 300])
    reverse = build_fc16_request(10, COMMAND_REGISTER, [inward, 300])
    block = build_fc03_request(10, MOTION_STATE_REGISTER, 7)
    responses[move] = responses[reverse] = _fc16_response(10, COMMAND_REGISTER, 2)
    responses[block] = _fc03_block_response(10, [30, direction, 58254, 1, 150, 2, 0])
    backend, serial = _backend_and_serial_with_responses(responses)
    backend.config.stop_reinforce_enabled = False

    async def simulate():
        await backend.connect()
        assert await backend.manual_jog("az", blocked, 300) == outward
        state_read = build_fc03_request(10, ENDSTOP_REGISTER, 1)
        direction_read = build_fc03_request(10, MOTION_DIRECTION_REGISTER, 1)
        responses[state_read] = _fc03_response(10, endstop)
        responses[direction_read] = _fc03_response(10, 1 - direction if switched else direction)
        serial.writes.clear()

        await backend.get_status()
        assert all(int.from_bytes(request[2:4], "big") < CW_LIMIT_REGISTER for request in serial.writes)
        assert backend.manual_jog_block_reason("az", blocked)
        if switched and endstop == 2:
            assert backend.manual_jog_block_reason("az", retreat) == "Axis endstop side is unknown."
            assert reverse not in serial.writes
            return

        assert backend.manual_jog_block_reason("az", retreat) is None
        responses[block] = _fc03_block_response(10, [30, 1 - direction, 58254, endstop, 150, 2, 0])
        assert await backend.manual_jog("az", retreat, 300) == inward
        assert reverse in serial.writes
        responses[block] = _fc03_block_response(10, [10, 1 - direction, 58254, endstop, 150, 2, 0])
        assert await backend.stop_az() == 10
        assert build_fc06_request(10, COMMAND_REGISTER, 10) in serial.writes

    asyncio.run(simulate())


def test_axis_driver_keeps_the_verified_retreat_through_forced_return_after_stop():
    responses = _stopped_driver_responses()
    status = build_fc03_request(10, MOTION_STATE_REGISTER, 7)
    endstop = build_fc03_request(10, ENDSTOP_REGISTER, 1)
    direction = build_fc03_request(10, MOTION_DIRECTION_REGISTER, 1)
    reverse = build_fc16_request(10, COMMAND_REGISTER, [101, 300])
    responses[reverse] = _fc16_response(10, COMMAND_REGISTER, 2)
    responses[status] = _fc03_block_response(10, [30, 1, 59435, 1, 2400, 2, 0])
    backend, serial = _backend_and_serial_with_responses(responses)
    backend.config.stop_reinforce_enabled = False

    async def simulate():
        await backend.connect()
        await backend.manual_jog("az", "CW", 300)
        responses[endstop] = _fc03_response(10, 2)
        responses[direction] = _fc03_response(10, 1)
        await backend.get_status()
        assert backend.manual_jog_block_reason("az", "CCW") is None
        responses[status] = _fc03_block_response(10, [10, 1, 59799, 3, 2400, 2, 0])
        await backend.stop_az()

        responses[endstop] = _fc03_response(10, 3)
        responses[direction] = _fc03_response(10, 0)
        await backend.get_status()
        assert backend.manual_jog_block_reason("az", "CW") is not None
        assert backend.manual_jog_block_reason("az", "CCW") is None
        responses[status] = _fc03_block_response(10, [30, 0, 59799, 3, 2400, 2, 0])
        assert await backend.manual_jog("az", "CCW", 300) == 101
        assert reverse in serial.writes

    asyncio.run(simulate())


def test_axis_driver_queued_move_rechecks_forced_return_under_the_io_lock():
    backend, fake_serial = _backend_and_serial()

    async def simulate():
        await backend.connect()
        fake_serial.writes.clear()
        async with backend._io_lock:
            move = asyncio.create_task(backend.move_cw())
            await asyncio.sleep(0)
            request = build_fc03_request(10, ENDSTOP_REGISTER, 1)
            fake_serial.responses[request] = _fc03_response(10, 3)
            assert backend._read_register_locked(10, ENDSTOP_REGISTER) == 3
        with pytest.raises(AxisDriverForcedReturnError):
            await move
        assert fake_serial.writes == [request]

    asyncio.run(simulate())


def test_axis_driver_forced_return_observed_during_confirmation_prevents_a_retry():
    responses = _driver_responses()
    responses[build_fc03_request(10, MOTION_STATE_REGISTER, 7)] = _fc03_block_response(
        10, [30, 1, 32768, 3, 150, 2, 0],
    )
    backend, fake_serial = _backend_and_serial_with_responses(responses)
    asyncio.run(backend.connect())
    fake_serial.writes.clear()

    with pytest.raises(AxisDriverForcedReturnError):
        asyncio.run(backend.move_cw())

    assert backend.get_forced_return_axes() == ("AZ",)
    assert backend.telemetry.endstop_az == 1
    assert fake_serial.writes.count(build_fc06_request(10, COMMAND_REGISTER, 100)) == 1
    assert fake_serial.writes.count(build_fc06_request(10, COMMAND_TRIGGER_REGISTER, 1)) == 1

    fake_serial.responses.update(_driver_responses())
    asyncio.run(backend.get_status())
    assert backend.get_forced_return_axes() == ()
    fake_serial.writes.clear()
    asyncio.run(backend.set_az_speed(25))
    assert fake_serial.writes[0] == build_fc16_request(10, COMMAND_REGISTER, [10, 25])


def test_axis_driver_single_register_status_mode_issues_individual_fc03_reads():
    backend, fake_serial = _backend_and_serial()
    asyncio.run(backend.connect())
    fake_serial.writes.clear()

    asyncio.run(backend.get_status())

    assert build_fc03_request(10, MOTION_STATE_REGISTER, 7) not in fake_serial.writes
    assert build_fc03_request(10, MOTION_STATE_REGISTER, 1) in fake_serial.writes
    assert build_fc03_request(10, RAW_POSITION_REGISTER, 1) not in fake_serial.writes


def test_axis_driver_status_include_position_reads_raw_position_when_enabled():
    fake_serial = FakeSerial(_driver_responses())
    config = AxisDriverConnectionConfig(
        comport="COM7",
        legacy_accept_short_fc6_response=False,
        status_read_mode="minimal_single_register",
        status_include_position=True,
    )
    backend = AxisDriverBackend(config, serial_factory=lambda **kwargs: fake_serial)
    asyncio.run(backend.connect())
    fake_serial.writes.clear()

    asyncio.run(backend.get_status())

    assert build_fc03_request(10, RAW_POSITION_REGISTER, 1) in fake_serial.writes


def test_axis_driver_minimal_status_does_not_refresh_global_position_timestamp():
    backend, _fake_serial = _backend_and_serial()
    asyncio.run(backend.connect())
    backend.telemetry.last_update_monotonic = 123.0

    asyncio.run(backend.get_status())

    assert backend.telemetry.last_update_monotonic == 123.0


def test_axis_driver_block_status_mode_issues_block_fc03_reads():
    fake_serial = FakeSerial(_driver_responses())
    config = AxisDriverConnectionConfig(
        comport="COM7",
        legacy_accept_short_fc6_response=False,
        status_read_mode="block",
    )
    backend = AxisDriverBackend(config, serial_factory=lambda **_kwargs: fake_serial)
    asyncio.run(backend.connect())
    fake_serial.writes.clear()

    asyncio.run(backend.get_status())

    assert build_fc03_request(10, MOTION_STATE_REGISTER, 7) in fake_serial.writes
    assert build_fc03_request(10, MOTION_STATE_REGISTER, 1) not in fake_serial.writes


def test_axis_driver_background_timeout_is_relaxed_but_below_command_timeout():
    backend, _fake_serial = _backend_and_serial()

    timeout_s = backend._request_timeout(background=True)

    assert timeout_s == 0.2


def test_axis_driver_success_clears_stale_diag_last_error():
    backend, _fake_serial = _backend_and_serial()
    backend._diag_last_error = "stale"
    backend._diag_failures = 0

    backend._record_modbus_success(0x03, latency_s=0.01)

    assert backend._diag_last_error is None


def test_axis_driver_isolated_failure_keeps_last_good_axis_status():
    backend, _fake_serial = _backend_and_serial()
    backend.telemetry.modbus_status_az = MODBUS_OK
    backend.telemetry.modbus_status_el = MODBUS_OK

    backend._record_modbus_failure(
        0x03,
        TimeoutError("isolated timeout"),
        background=True,
        context="EL position",
        latency_s=0.2,
        axis="EL",
    )

    assert backend.telemetry.modbus_status_az == MODBUS_OK
    assert backend.telemetry.modbus_status_el == MODBUS_OK
    assert backend._axis_failure_counts == {"AZ": 0, "EL": 1}


def test_axis_driver_marks_only_affected_axis_after_failure_threshold():
    backend, _fake_serial = _backend_and_serial()
    backend.telemetry.modbus_status_az = MODBUS_OK
    backend.telemetry.modbus_status_el = MODBUS_OK

    for failure_number in range(backend._FAILURE_THRESHOLD):
        backend._record_modbus_failure(
            0x03,
            TimeoutError(f"timeout {failure_number}"),
            background=True,
            context="EL position",
            latency_s=0.2,
            axis="EL",
        )
        backend._record_modbus_success(0x03, latency_s=0.01, axis="AZ")

    assert backend.telemetry.modbus_status_az == MODBUS_OK
    assert backend.telemetry.modbus_status_el == MODBUS_FAIL
    assert backend._axis_failure_counts == {"AZ": 0, "EL": backend._FAILURE_THRESHOLD}
    assert backend.state == AntennaConnectionState.DEGRADED

    backend._record_modbus_success(0x03, latency_s=0.01, axis="EL")

    assert backend.telemetry.modbus_status_el == MODBUS_OK
    assert backend._axis_failure_counts == {"AZ": 0, "EL": 0}


def test_axis_driver_notifies_communication_loss_once_at_failure_threshold():
    backend, _fake_serial = _backend_and_serial()
    notifications = []
    backend.set_disconnect_callback(lambda: notifications.append("lost"))

    for failure_number in range(backend._FAILURE_THRESHOLD + 2):
        backend._record_modbus_failure(
            0x03,
            TimeoutError(f"timeout {failure_number}"),
            background=True,
            context="AZ position",
            latency_s=0.2,
            axis="AZ",
        )

    assert notifications == ["lost"]
    assert backend.state == AntennaConnectionState.DEGRADED


def test_axis_driver_snapshot_exposes_configured_and_observed_intervals():
    backend, _fake_serial = _backend_and_serial()

    snapshot = backend.get_diagnostics_snapshot()

    assert snapshot["configured_position_interval_s"] == pytest.approx(0.15)
    assert snapshot["configured_status_interval_s"] == pytest.approx(1.0)
    assert "position_interval_last_s" in snapshot
    assert "status_interval_last_s" in snapshot


def test_axis_driver_background_status_poll_skips_while_motion_active():
    backend, fake_serial = _backend_and_serial()
    asyncio.run(backend.connect())
    fake_serial.writes.clear()

    backend.axis_status["azimuth"] = "CW"
    payload = asyncio.run(backend.poll_status())

    assert payload["endstop_az"] == 1
    assert build_fc03_request(10, ENDSTOP_REGISTER, 1) in fake_serial.writes
    assert build_fc03_request(10, RAW_POSITION_REGISTER, 1) not in fake_serial.writes


def test_axis_driver_background_status_refreshes_indexes_every_ten_seconds():
    backend, fake_serial = _backend_and_serial()
    asyncio.run(backend.connect())
    fake_serial.writes.clear()

    asyncio.run(backend.poll_status())

    assert build_fc03_request(10, INDEX_REGISTER, 1) not in fake_serial.writes
    assert build_fc03_request(20, INDEX_REGISTER, 1) not in fake_serial.writes

    backend._index_last_update_monotonic -= backend._INDEX_REFRESH_INTERVAL_S
    fake_serial.writes.clear()
    asyncio.run(backend.poll_status())

    assert build_fc03_request(10, INDEX_REGISTER, 1) in fake_serial.writes
    assert build_fc03_request(20, INDEX_REGISTER, 1) in fake_serial.writes


def test_axis_driver_periodic_index_refresh_detects_lost_reference_after_reboot():
    responses = _driver_responses()
    responses[build_fc03_request(10, INDEX_REGISTER, 1)] = _fc03_response(10, 0)
    responses[build_fc03_request(20, INDEX_REGISTER, 1)] = _fc03_response(20, 0)
    backend, _fake_serial = _backend_and_serial_with_responses(responses)
    asyncio.run(backend.connect())
    backend.telemetry.index_az = 2
    backend.telemetry.index_el = 2
    backend._index_last_update_monotonic -= backend._INDEX_REFRESH_INTERVAL_S

    payload = asyncio.run(backend.poll_status())

    assert payload["index_az"] == 0
    assert payload["index_el"] == 0
    assert backend.telemetry.index_az == 0
    assert backend.telemetry.index_el == 0


def test_axis_driver_background_position_poll_continues_during_motion_priority_window():
    backend, fake_serial = _backend_and_serial()
    asyncio.run(backend.connect())
    fake_serial.writes.clear()

    backend.axis_status["azimuth"] = "CW"
    backend._command_priority_until_monotonic = time.monotonic() + 1.0

    payload = asyncio.run(backend.poll_position())

    assert payload[0] is not None
    assert payload[1] is not None
    assert build_fc03_request(10, RAW_POSITION_REGISTER, 1) in fake_serial.writes
    assert build_fc03_request(20, RAW_POSITION_REGISTER, 1) in fake_serial.writes


def test_axis_driver_background_position_poll_defer_only_while_command_active_when_enabled():
    backend, fake_serial = _backend_and_serial()
    backend.config.background_position_defer_commands = True
    asyncio.run(backend.connect())
    fake_serial.writes.clear()

    backend._command_pending_count = 1

    payload = asyncio.run(backend.poll_position())

    assert payload == (backend.telemetry.az, backend.telemetry.el)
    assert fake_serial.writes == []


def test_axis_driver_background_status_poll_defer_only_while_command_active():
    backend, fake_serial = _backend_and_serial()
    asyncio.run(backend.connect())
    fake_serial.writes.clear()

    backend._command_pending_count = 1

    payload = asyncio.run(backend.poll_status())

    assert payload == backend._last_status_payload
    assert fake_serial.writes == []


def test_axis_driver_waits_until_command_deadline_when_first_read_is_empty():
    responses = _driver_responses()
    request = build_fc03_request(10, RELEASE_REGISTER, 1)
    fake_serial = SequenceSerial(
        responses,
        read_sequences={
            request: [b"", responses[request]],
        },
    )
    backend = AxisDriverBackend(
        AxisDriverConnectionConfig(
            comport="COM7",
            serial_timeout_s=0.01,
            command_timeout_s=0.05,
            legacy_accept_short_fc6_response=False,
        ),
        serial_factory=lambda **kwargs: fake_serial,
    )

    asyncio.run(backend.connect())

    assert backend.versions.driver_version_az == "1.50"


def test_axis_driver_raises_timeout_when_command_deadline_expires():
    request = build_fc03_request(10, RELEASE_REGISTER, 1)
    fake_serial = SequenceSerial(
        _driver_responses(),
        read_sequences={request: [b"", b"", b""]},
    )
    backend = AxisDriverBackend(
        AxisDriverConnectionConfig(
            comport="COM7",
            serial_timeout_s=0.01,
            command_timeout_s=0.03,
            legacy_accept_short_fc6_response=False,
        ),
        serial_factory=lambda **kwargs: fake_serial,
    )

    with pytest.raises(TimeoutError):
        asyncio.run(backend.connect())


def test_axis_driver_connect_passes_explicit_serial_8n1_and_flow_control():
    captured = {}

    def factory(**kwargs):
        captured.update(kwargs)
        return FakeSerial(_driver_responses(), **kwargs)

    backend = AxisDriverBackend(AxisDriverConnectionConfig(comport="COM8"), serial_factory=factory)

    asyncio.run(backend.connect())

    assert captured["bytesize"] == 8
    assert captured["stopbits"] == 1
    assert captured["xonxoff"] is False
    assert captured["rtscts"] is False
    assert captured["dsrdtr"] is False
    assert captured["write_timeout"] == pytest.approx(0.25)


def test_axis_driver_stop_reinforcement_sends_exactly_one_delayed_stop():
    backend, fake_serial = _backend_and_serial()
    backend.config.stop_reinforce_delay_s = 0.01
    asyncio.run(backend.connect())
    fake_serial.writes.clear()

    async def scenario():
        await backend.move_cw()
        await backend.stop_az()
        await asyncio.sleep(0.03)

    asyncio.run(scenario())

    assert fake_serial.writes == [
        build_fc06_request(10, COMMAND_REGISTER, 100),
        build_fc06_request(10, COMMAND_TRIGGER_REGISTER, 1),
        *_confirm_frames(10),
        build_fc06_request(10, COMMAND_REGISTER, 10),
        build_fc06_request(10, COMMAND_TRIGGER_REGISTER, 1),
        *_confirm_frames(10),
        build_fc06_request(10, COMMAND_REGISTER, 10),
        build_fc06_request(10, COMMAND_TRIGGER_REGISTER, 1),
        *_confirm_frames(10),
    ]


def test_axis_driver_stop_reinforcement_is_canceled_by_new_move():
    backend, fake_serial = _backend_and_serial()
    backend.config.stop_reinforce_delay_s = 0.02
    asyncio.run(backend.connect())
    fake_serial.writes.clear()

    async def scenario():
        await backend.move_cw()
        await backend.stop_az()
        await asyncio.sleep(0.005)
        await backend.move_cw()
        await asyncio.sleep(0.04)

    asyncio.run(scenario())

    assert fake_serial.writes == [
        build_fc06_request(10, COMMAND_REGISTER, 100),
        build_fc06_request(10, COMMAND_TRIGGER_REGISTER, 1),
        *_confirm_frames(10),
        build_fc06_request(10, COMMAND_REGISTER, 10),
        build_fc06_request(10, COMMAND_TRIGGER_REGISTER, 1),
        *_confirm_frames(10),
        build_fc06_request(10, COMMAND_REGISTER, 100),
        build_fc06_request(10, COMMAND_TRIGGER_REGISTER, 1),
        *_confirm_frames(10),
    ]
