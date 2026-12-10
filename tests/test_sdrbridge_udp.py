import socket
import struct

import numpy as np
import pytest

from antrack.core.instruments.sdrbridge_udp import (
    SDBUSampleFormat,
    SDBUTimeDomain,
    SDRBridgeUDPReceiver,
    decode_sdbu_datagram,
)


# Datagrams emitted by SDRBridge 0.7's SDBUEncoder(42) with revision 7,
# sample index 5, and 192 kS/s at 144.3 MHz.
CS16_PACKET = bytes.fromhex(
    "53444255 0201 0005 0048 0200 0000002a 0000000000000003"
    "0000000000000000 0000000000000005 00000000499602d2"
    "00000007 0002ee00 000000000899d7e0 00000002 00000000"
    "0080 ff7f 0040 00e0"
)
CF32_PACKET = bytes.fromhex(
    "53444255 0202 0005 0048 0200 0000002a 0000000000000003"
    "0000000000000000 0000000000000005 00000000499602d2"
    "00000007 0002ee00 000000000899d7e0 00000002 00000000"
    "0000003e 000080be 000000bf 0000403f"
)


def _packet(sequence, *, epoch=3, revision=7, center=144_300_000, stream_id=42):
    packet = bytearray(CF32_PACKET)
    struct.pack_into(">H", packet, 6, 5 if sequence == 0 else 1)
    struct.pack_into(">IQQQ", packet, 12, stream_id, epoch, sequence, 5 + 2 * sequence)
    struct.pack_into(">IIQ", packet, 48, revision, 192_000, center)
    return packet


@pytest.mark.parametrize(
    ("packet", "sample_format", "expected"),
    [
        (CS16_PACKET, SDBUSampleFormat.CS16, [-1 + (32767 / 32768) * 1j, .5 - .25j]),
        (CF32_PACKET, SDBUSampleFormat.CF32, [.125 - .25j, -.5 + .75j]),
    ],
)
def test_decodes_packets_from_sdrbridge_encoder(packet, sample_format, expected):
    decoded = decode_sdbu_datagram(packet, received_monotonic=15.0)
    assert decoded.sample_format == sample_format
    assert decoded.samples.dtype == np.complex64
    np.testing.assert_array_equal(decoded.samples, expected)
    assert decoded.sample_rate_hz == 192_000
    assert decoded.center_frequency_hz == 144_300_000
    assert (decoded.stream_id, decoded.epoch, decoded.sequence, decoded.first_sample_index) == (42, 3, 0, 5)
    assert decoded.rf_revision == 7
    assert decoded.time_domain is SDBUTimeDomain.HOST_MONOTONIC
    assert decoded.timestamp_ns == 1_234_567_890
    assert decoded.received_monotonic == 15.0
    assert decoded.discontinuity and not decoded.hardware_timestamp and not decoded.replay


@pytest.mark.parametrize(
    ("index", "replacement"),
    [
        (4, b"\x01"),  # version
        (11, b"\x01"),  # reserved field
        (10, b"\x00"),  # unknown time domain with valid timestamp
        (24, b"\xff" * 8),  # sequence overflow
        (64, b"\x00" * 4),  # zero sample count
        (72, struct.pack("<f", float("nan"))),
    ],
)
def test_rejects_invalid_metadata_and_samples(index, replacement):
    packet = bytearray(CF32_PACKET)
    packet[index:index + len(replacement)] = replacement
    with pytest.raises(ValueError):
        decode_sdbu_datagram(packet)


def test_udp_reorders_a_short_burst_and_declares_loss_at_the_deadline():
    with SDRBridgeUDPReceiver("127.0.0.1", 0, timeout_s=0.1) as receiver:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            for sequence in (0, 2, 1):
                sender.sendto(_packet(sequence), receiver.address)
            blocks = [receiver.read_block() for _ in range(3)]
            assert [block.sequence for block in blocks] == [0, 1, 2]
            assert [block.discontinuity for block in blocks] == [True, False, False]
            assert receiver.stats.reordered_packets == 1
            assert receiver.stats.lost_packets == 0

            sender.sendto(_packet(2), receiver.address)  # late duplicate
            sender.sendto(_packet(4), receiver.address)
            gap = receiver.read_block()
            assert gap.sequence == 4
            assert gap.discontinuity and gap.change_reason == "sample_gap"
            assert receiver.stats.ignored_packets == 1
            assert receiver.stats.lost_packets == 1
            assert receiver.stats.lost_samples == 2


def test_udp_filters_stream_and_preserves_configuration_and_epoch_boundaries():
    with SDRBridgeUDPReceiver(
        "127.0.0.1", 0, timeout_s=0.05, expected_stream_id=42, peer_host="127.0.0.1",
    ) as receiver:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            sender.sendto(_packet(0, stream_id=33), receiver.address)
            sender.sendto(_packet(0), receiver.address)
            sender.sendto(_packet(1, revision=8, center=145_000_000), receiver.address)
            start, changed = receiver.read_block(), receiver.read_block()
            assert start.stream_id == 42
            assert changed.rf_revision == 8 and changed.center_frequency_hz == 145_000_000
            assert changed.discontinuity and changed.change_reason == "configuration_change"

            sender.sendto(_packet(0, epoch=4), receiver.address)
            sender.sendto(_packet(0, epoch=3), receiver.address)
            sender.sendto(_packet(1, epoch=4), receiver.address)
            epoch_start, following = receiver.read_block(), receiver.read_block()
            assert epoch_start.epoch == following.epoch == 4
            assert epoch_start.change_reason == "epoch_change"
            assert not following.discontinuity
            assert receiver.stats.stream_resets == 1
            assert receiver.stats.ignored_packets == 2
            assert receiver.read_block() is None


def test_udp_ignores_other_addresses_and_malformed_packets():
    with SDRBridgeUDPReceiver("127.0.0.1", 0, peer_host="127.0.0.2", timeout_s=0.01) as receiver:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            sender.sendto(CF32_PACKET, receiver.address)
            assert receiver.read_block() is None
            assert receiver.stats.ignored_packets == 1
    with SDRBridgeUDPReceiver("127.0.0.1", 0, timeout_s=0.01) as receiver:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            sender.sendto(CF32_PACKET[:-1], receiver.address)
            assert receiver.read_block() is None
            assert receiver.stats.invalid_packets == 1
