"""Tests for Legacy DFU over the Adafruit bootloader's serial (HCI/SLIP) transport."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

import nrf_ota
from nrf_ota._const import DFUError
from nrf_ota._zip import DFUZipInfo, crc16_ccitt, parse_dfu_zip
from nrf_ota.serial_dfu import SlipDecoder, ack_number, flash_serial, hci_frame

# Frames produced by adafruit-nrfutil 0.5.3.post16 (nordicsemi.dfu.dfu_transport_serial.HciPacket).
NRFUTIL_START_SEQ1 = bytes.fromhex("c0d14e01e00300000004000000000000000000000000dbdc00009c89c0")
NRFUTIL_DATA_SEQ2 = bytes.fromhex("c0daae007804000000dbdcdbdd01dcddffc2d8c0")


def test_start_frame_matches_nrfutil() -> None:
    payload = (3).to_bytes(4, "little") + (4).to_bytes(4, "little") + bytes(8) + (49152).to_bytes(4, "little")
    assert hci_frame(1, payload) == NRFUTIL_START_SEQ1


def test_data_frame_escapes_like_nrfutil() -> None:
    payload = (4).to_bytes(4, "little") + bytes([0xC0, 0xDB, 0x01, 0xDC, 0xDD, 0xFF])
    assert hci_frame(2, payload) == NRFUTIL_DATA_SEQ2


def test_decoder_splits_frames_and_skips_noise() -> None:
    decoder = SlipDecoder()
    frames = decoder.feed(b"\x00\x11\xc0\xc0\x01\xdb\xdc")
    assert frames == []
    assert decoder.feed(b"\xdb\xdd\x02\xc0") == [b"\x01\xc0\xdb\x02"]


def test_ack_number_reads_header() -> None:
    header = bytes([2 << 3, 0, 0])
    assert ack_number(header + bytes([(-sum(header)) & 0xFF])) == 2


def test_ack_number_rejects_bad_checksum() -> None:
    assert ack_number(bytes([2 << 3, 0, 0, 0x55])) is None


def test_ack_number_rejects_short_frame() -> None:
    assert ack_number(b"\x10\x00") is None


@pytest.mark.parametrize("seq", [-1, 8])
def test_hci_frame_rejects_out_of_range_sequence(seq: int) -> None:
    with pytest.raises(ValueError):
        hci_frame(seq, b"\x04\x00\x00\x00")


# ── protocol, against a fake bootloader ─────────────────────────────────────────────────────


class FakeBootloader:
    """The receiving side of hci_transport.c: ack on arrival, re-ack and discard a duplicate.

    Acts as the client's writer; acknowledgements are fed into ``reader``. ``drop_writes`` holds
    indexes of written frames lost on the way in, ``drop_acks`` indexes of acks lost on the way out.
    """

    def __init__(self, *, drop_writes: set[int] = frozenset(), drop_acks: set[int] = frozenset(),
                 silent: bool = False) -> None:
        self.reader = asyncio.StreamReader()
        self.accepted: list[bytes] = []
        self.writes = 0
        self._acks = 0
        self._expected = 1
        self._decoder = SlipDecoder()
        self._drop_writes = drop_writes
        self._drop_acks = drop_acks
        self._silent = silent

    def write(self, data: bytes) -> None:
        index = self.writes
        self.writes += 1
        if index in self._drop_writes or self._silent:
            return
        for frame in self._decoder.feed(data):
            self._receive(frame)

    async def drain(self) -> None:
        await asyncio.sleep(0)

    def _receive(self, frame: bytes) -> None:
        header, body, crc = frame[:4], frame[4:-2], frame[-2:]
        assert sum(header) & 0xFF == 0, "header checksum"
        assert crc16_ccitt(frame[:-2]).to_bytes(2, "little") == crc, "crc"
        length = (header[1] >> 4) | (header[2] << 4)
        assert length == len(body), "length field"
        if header[0] & 0x07 == self._expected:
            self._expected = (self._expected + 1) % 8
            self.accepted.append(body)
        self._ack()

    def _ack(self) -> None:
        index = self._acks
        self._acks += 1
        if index in self._drop_acks:
            return
        header = [self._expected << 3, 0, 0]
        header.append((-sum(header)) & 0xFF)
        self.reader.feed_data(bytes([0xC0, *header, 0xC0]))


def _word(value: int) -> bytes:
    return value.to_bytes(4, "little")


def _info(firmware: bytes, init_packet: bytes = b"\x52\x00") -> DFUZipInfo:
    return DFUZipInfo(init_packet=init_packet, firmware=firmware, bin_file="app.bin", crc16=None, app_version=None)


async def _no_sleep(_: float) -> None:
    await asyncio.sleep(0)


FIRMWARE = bytes(range(256)) * 20  # 5120 bytes: 10 data packets, so the sequence number wraps


async def test_flash_sends_start_init_data_stop_in_order() -> None:
    device = FakeBootloader()
    await flash_serial(_info(FIRMWARE), device.reader, device, sleep=_no_sleep)

    start, init, *data, stop = device.accepted
    assert start == _word(3) + _word(4) + _word(0) + _word(0) + _word(len(FIRMWARE))
    assert init == _word(1) + b"\x52\x00" + b"\x00\x00"
    assert all(chunk[:4] == _word(4) for chunk in data)
    assert [len(chunk) - 4 for chunk in data] == [512] * 10
    assert b"".join(chunk[4:] for chunk in data) == FIRMWARE
    assert stop == _word(5)


async def test_flash_retransmits_a_lost_packet() -> None:
    device = FakeBootloader(drop_writes={3})
    await flash_serial(_info(FIRMWARE), device.reader, device, sleep=_no_sleep, ack_timeout=0.05)

    assert b"".join(chunk[4:] for chunk in device.accepted[2:-1]) == FIRMWARE
    assert device.writes == 13 + 1  # start, init, 10 data, stop; one resent


async def test_flash_survives_a_lost_ack() -> None:
    device = FakeBootloader(drop_acks={4})
    await flash_serial(_info(FIRMWARE), device.reader, device, sleep=_no_sleep, ack_timeout=0.05)

    assert len(device.accepted) == 13  # the resent duplicate is discarded
    assert b"".join(chunk[4:] for chunk in device.accepted[2:-1]) == FIRMWARE


async def test_flash_gives_up_when_the_device_never_answers() -> None:
    device = FakeBootloader(silent=True)
    with pytest.raises(DFUError, match="no acknowledgement"):
        await flash_serial(_info(FIRMWARE), device.reader, device, sleep=_no_sleep,
                           ack_timeout=0.01, max_attempts=3)
    assert device.writes == 3


async def test_flash_waits_for_the_erase_before_the_init_packet() -> None:
    slept: list[tuple[int, float]] = []
    device = FakeBootloader()

    async def sleep(seconds: float) -> None:
        slept.append((len(device.accepted), seconds))

    await flash_serial(_info(FIRMWARE), device.reader, device, sleep=sleep)

    # After the start packet (1 accepted) and before the init packet: the erase of 2 pages,
    # never under 0.5 s (adafruit-nrfutil get_erase_wait_time).
    assert slept[0] == (1, 0.5)


async def test_flash_reports_progress_to_100() -> None:
    device = FakeBootloader()
    seen: list[float] = []
    await flash_serial(_info(FIRMWARE), device.reader, device, sleep=_no_sleep, on_progress=seen.append)

    assert seen == sorted(seen)
    assert seen[-1] == 100.0


# ── public API ───────────────────────────────────────────────────────────────────────────────


async def test_perform_serial_dfu_flashes_a_zip_file(dfu_zip: Path) -> None:
    device = FakeBootloader()
    await nrf_ota.perform_serial_dfu(str(dfu_zip), device.reader, device, sleep=_no_sleep)

    info = parse_dfu_zip(str(dfu_zip))
    assert device.accepted[1] == _word(1) + info.init_packet + b"\x00\x00"
    assert b"".join(chunk[4:] for chunk in device.accepted[2:-1]) == info.firmware


async def test_perform_serial_dfu_takes_a_parsed_package() -> None:
    device = FakeBootloader()
    await nrf_ota.perform_serial_dfu(_info(FIRMWARE), device.reader, device, sleep=_no_sleep)

    assert b"".join(chunk[4:] for chunk in device.accepted[2:-1]) == FIRMWARE


# ── chunk size ───────────────────────────────────────────────────────────────────────────────


async def test_flash_sends_data_in_the_chunk_size_given() -> None:
    """A port on an ESPHome USB serial proxy passes about 256 bytes per write: smaller chunks."""
    device = FakeBootloader()
    await flash_serial(_info(FIRMWARE), device.reader, device, sleep=_no_sleep, chunk_size=64)

    data = device.accepted[2:-1]
    assert all(len(chunk) - 4 <= 64 for chunk in data)
    assert len(data) == -(-len(FIRMWARE) // 64)
    assert b"".join(chunk[4:] for chunk in data) == FIRMWARE
    assert max(len(hci_frame(1, chunk)) for chunk in data) <= 256


async def test_flash_pauses_once_per_flash_page_whatever_the_chunk_size() -> None:
    slept: list[float] = []
    device = FakeBootloader()

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    await flash_serial(_info(FIRMWARE), device.reader, device, sleep=sleep, chunk_size=64)

    page_pauses = [s for s in slept[1:-2]]  # after the erase wait, before the final waits
    assert len(page_pauses) == -(-len(FIRMWARE) // 4096)


@pytest.mark.parametrize("chunk_size", [0, 6, 516])
async def test_flash_refuses_a_chunk_size_the_bootloader_cannot_take(chunk_size: int) -> None:
    """The bootloader writes whole 32-bit words, and its receive buffer holds 512 bytes of data."""
    device = FakeBootloader()
    with pytest.raises(ValueError, match="chunk"):
        await flash_serial(_info(FIRMWARE), device.reader, device, sleep=_no_sleep, chunk_size=chunk_size)
