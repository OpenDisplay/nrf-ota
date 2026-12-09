"""Nordic Legacy DFU over the Adafruit nRF52 bootloader's serial transport (HCI/SLIP over USB CDC).

The bootloader's side is ``hci_transport.c`` and ``dfu_transport_serial.c`` in
Adafruit_nRF52_Bootloader (lib/sdk and lib/sdk11). Every packet is a reliable vendor-specific
HCI packet: a 4-byte header (sequence number, acknowledgement number, data-integrity and
reliable bits, type 14, 12-bit length, header checksum), the payload, a CRC-16/CCITT-FALSE
over header and payload, all SLIP-encoded between two ``0xC0``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Protocol

from ._const import DFUError, LogCallback, ProgressCallback
from ._zip import DFUZipInfo, crc16_ccitt

_SLIP_END = 0xC0
_SLIP_ESC = 0xDB
_SLIP_ESC_END = 0xDC
_SLIP_ESC_ESC = 0xDD

_HCI_PACKET_TYPE = 14
_FIRST_SEQ = 1  # INITIAL_ACK_NUMBER_EXPECTED in hci_transport.c
_DATA_INTEGRITY = 1 << 6
_RELIABLE = 1 << 7


def _slip_escape(data: bytes) -> bytes:
    out = bytearray()
    for byte in data:
        if byte == _SLIP_END:
            out += bytes([_SLIP_ESC, _SLIP_ESC_END])
        elif byte == _SLIP_ESC:
            out += bytes([_SLIP_ESC, _SLIP_ESC_ESC])
        else:
            out.append(byte)
    return bytes(out)


def hci_frame(seq: int, payload: bytes) -> bytes:
    """Return the SLIP-framed reliable HCI packet carrying *payload* with sequence number *seq*."""
    if not 0 <= seq <= 7:
        raise ValueError(f"sequence number {seq} is outside 0..7")
    length = len(payload)
    header = [
        seq | (((seq + 1) % 8) << 3) | _DATA_INTEGRITY | _RELIABLE,
        _HCI_PACKET_TYPE | ((length & 0x00F) << 4),
        (length & 0xFF0) >> 4,
    ]
    header.append((-sum(header)) & 0xFF)
    body = bytes(header) + payload
    crc = crc16_ccitt(body)
    return bytes([_SLIP_END]) + _slip_escape(body + crc.to_bytes(2, "little")) + bytes([_SLIP_END])


def ack_number(frame: bytes) -> int | None:
    """Return the acknowledgement number of a decoded acknowledgement *frame*, or ``None`` if invalid."""
    if len(frame) < 4 or sum(frame[:4]) & 0xFF:
        return None
    return (frame[0] >> 3) & 0x07


class SlipDecoder:
    """Turn a byte stream into decoded SLIP frames; bytes before the first ``0xC0`` are dropped."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._in_frame = False
        self._escaped = False

    def feed(self, data: bytes) -> list[bytes]:
        """Add *data* and return the frames it completed (empty frames are skipped)."""
        frames: list[bytes] = []
        for byte in data:
            if byte == _SLIP_END:
                if self._in_frame and self._buf:
                    frames.append(bytes(self._buf))
                self._buf.clear()
                self._in_frame = True
                self._escaped = False
            elif not self._in_frame:
                continue
            elif self._escaped:
                self._buf.append({_SLIP_ESC_END: _SLIP_END, _SLIP_ESC_ESC: _SLIP_ESC}.get(byte, byte))
                self._escaped = False
            elif byte == _SLIP_ESC:
                self._escaped = True
            else:
                self._buf.append(byte)
        return frames


# ── the DFU exchange ─────────────────────────────────────────────────────────────────────────

_INIT_PACKET = 1
_START_PACKET = 3
_DATA_PACKET = 4
_STOP_DATA_PACKET = 5
_MODE_APPLICATION = 4

_DATA_CHUNK = 512  # DFU_PACKET_MAX_SIZE in adafruit-nrfutil; the bootloader's RX buffer is 600 bytes
DEFAULT_CHUNK_SIZE = _DATA_CHUNK

# Flash timing of the nRF52840 the bootloader blocks on, as adafruit-nrfutil allows for it
# (dfu_transport_serial.py): a page erase takes up to ~90 ms and stalls the CPU, so after the start
# packet the host waits out the erase of the whole image, and pauses every 8 packets (4 kB, a page).
_FLASH_PAGE_SIZE = 4096
_PAGE_ERASE_S = 0.0897
_PAGE_WRITE_S = (_FLASH_PAGE_SIZE / 4) * 0.000100
_MIN_ERASE_WAIT_S = 0.5

DEFAULT_ACK_TIMEOUT_S = 1.0
DEFAULT_MAX_ATTEMPTS = 4


class SerialReader(Protocol):
    """The reading half of a serial connection (``asyncio.StreamReader`` fits)."""

    async def read(self, n: int = -1) -> bytes: ...


class SerialWriter(Protocol):
    """The writing half of a serial connection (``asyncio.StreamWriter`` fits)."""

    def write(self, data: bytes) -> None: ...

    async def drain(self) -> None: ...


def _word(value: int) -> bytes:
    return value.to_bytes(4, "little")


class _Link:
    """Stop-and-wait delivery: send a packet, wait for its ack, resend it on a timeout.

    The bootloader acks on arrival with the next sequence number it expects. A resent packet it
    already has carries an old sequence number, so it discards it and acks again; a packet that
    was lost or corrupted gets no ack and is resent. Either way the next ack it sends is the one
    this side waits for.
    """

    def __init__(self, reader: SerialReader, writer: SerialWriter, ack_timeout: float, max_attempts: int) -> None:
        self._reader = reader
        self._writer = writer
        self._ack_timeout = ack_timeout
        self._max_attempts = max_attempts
        self._decoder = SlipDecoder()
        self._seq = _FIRST_SEQ

    async def send(self, payload: bytes) -> None:
        frame = hci_frame(self._seq, payload)
        expected = (self._seq + 1) % 8
        for _ in range(self._max_attempts):
            self._writer.write(frame)
            await self._writer.drain()
            if await self._ack_within_timeout(expected):
                self._seq = expected
                return
        raise DFUError(f"no acknowledgement from the bootloader after {self._max_attempts} attempts")

    async def _ack_within_timeout(self, expected: int) -> bool:
        try:
            async with asyncio.timeout(self._ack_timeout):
                while True:
                    data = await self._reader.read(64)
                    if not data:
                        raise DFUError("the serial port closed")
                    if expected in (ack_number(frame) for frame in self._decoder.feed(data)):
                        return True
        except TimeoutError:
            return False


async def flash_serial(
    info: DFUZipInfo,
    reader: SerialReader,
    writer: SerialWriter,
    *,
    on_progress: ProgressCallback | None = None,
    on_log: LogCallback | None = None,
    ack_timeout: float = DEFAULT_ACK_TIMEOUT_S,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> None:
    """Flash an application package to an Adafruit nRF52 bootloader in serial DFU mode.

    *reader* and *writer* are an open connection to the bootloader's USB CDC port at any baud rate
    (USB ignores it); opening and closing it is the caller's. On return the bootloader has the
    image and resets into it.

    ``chunk_size`` is the firmware carried per data packet: 512 by default, as adafruit-nrfutil
    sends. A port on an ESPHome USB serial proxy passes about 256 bytes per write, so a packet must
    stay under that even fully SLIP-escaped: 64 does (150 bytes at most). Measured on a Seeed XIAO
    nRF52840 (Adafruit bootloader 0.9.2): 512 and 64 are written and activated; with 112 every
    packet was acknowledged but the image was not activated. Prefer a size that divides 4096.

    Raises:
        DFUError: If the bootloader stops acknowledging or the port closes.
        ValueError: A chunk size that is not a multiple of 4 from 4 to 512.
    """
    if not (4 <= chunk_size <= _DATA_CHUNK and chunk_size % 4 == 0):
        raise ValueError(f"chunk_size {chunk_size}: the bootloader takes whole words, 4 to {_DATA_CHUNK} bytes")
    log = on_log or (lambda _msg: None)
    link = _Link(reader, writer, ack_timeout, max_attempts)
    firmware = info.firmware

    log(f"Serial DFU: {len(firmware)} bytes")
    await link.send(_word(_START_PACKET) + _word(_MODE_APPLICATION) + _word(0) + _word(0) + _word(len(firmware)))
    await sleep(max(_MIN_ERASE_WAIT_S, (len(firmware) // _FLASH_PAGE_SIZE + 1) * _PAGE_ERASE_S))

    await link.send(_word(_INIT_PACKET) + info.init_packet + b"\x00\x00")

    chunks = [firmware[i : i + chunk_size] for i in range(0, len(firmware), chunk_size)]
    for count, chunk in enumerate(chunks):
        await link.send(_word(_DATA_PACKET) + chunk)
        if on_progress:
            on_progress((count + 1) / len(chunks) * 100)
        start, end = count * chunk_size, count * chunk_size + len(chunk)
        if start % _FLASH_PAGE_SIZE == 0 or start // _FLASH_PAGE_SIZE != (end - 1) // _FLASH_PAGE_SIZE:
            await sleep(_PAGE_WRITE_S)  # a page begins in this packet: its write stalls the CPU
    await sleep(_PAGE_WRITE_S)

    await link.send(_word(_STOP_DATA_PACKET))
    # Single bank, application only: the bootloader saves its settings page, then resets.
    await sleep(_PAGE_ERASE_S + _PAGE_WRITE_S)
    log("Serial DFU: image sent, the bootloader activates it")
