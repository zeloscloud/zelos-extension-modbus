"""Modbus RTU frames out of a byte stream heard on a bus another master drives.

No I/O. Frames are found by content (function-code length, field limits and CRC),
not by the 3.5-character silence: a host cannot time it, and real masters break it.
A reply carries no address, so it is decoded against the request heard just before it.

Some bytes read as both a request and the reply being waited for: the echo of a
single write (FC 5, 6) is byte for byte the master sending it again, and a few coil
replies are shaped like read requests. Timing settles those: a device answers at
once, a master moves on only after its timeout. Such bytes are the reply if they
start within the echo window of the request, else a request. Where the reader cannot
vouch for the timing (it was away longer than the window), they are a request, so a
value is dropped rather than guessed.

What content and timing cannot rule out: a master whose timeout is shorter than the
echo window, and a request that goes unheard while the previous request of the same
shape to that unit is still awaiting its reply (the reply window). In both a value is
decoded against the wrong request.
"""

from __future__ import annotations

import struct
from bisect import bisect_right
from dataclasses import dataclass

from pymodbus.framer import FramerRTU

from zelos_extension_modbus.constants import (
    MODBUS_MAX_BIT_READ_COUNT,
    MODBUS_MAX_READ_COUNT,
    MODBUS_MAX_WRITE_COUNT,
    RegisterType,
)

#: A reply must start within this long of its request (ns), and within MAX_STRAYS
#: dropped bytes of it (a line turnaround leaves a byte or two; more means a frame
#: was missed). Past either, the request is forgotten: its reply would be decoded
#: against the wrong address if another request went unheard in between.
REPLY_WINDOW_NS = 500_000_000
MAX_STRAYS = 2
#: Bytes that read as a request too are the reply only if they start within this long
#: of the request (ns): above a device's turnaround, below a master's timeout.
ECHO_WINDOW_NS = 100_000_000
#: A started frame with no byte for this long is abandoned (ns): one stray byte
#: must not hold up a slow bus.
IDLE_NS = 100_000_000
#: Longest RTU frame (serial line 2.5.1: 256 bytes).
MAX_FRAME = 256

READ_TABLES = {
    1: RegisterType.COIL,
    2: RegisterType.DISCRETE_INPUT,
    3: RegisterType.HOLDING,
    4: RegisterType.INPUT,
}
_BIT_READS, _WORD_READS = (1, 2), (3, 4)
FUNCTION_CODES = (*READ_TABLES, 5, 6, 15, 16, 23)
#: Most coils FC 15 writes and most registers FC 23 writes (application protocol 6.11, 6.17).
_MAX_COIL_WRITE, _MAX_RW_WRITE = 1968, 121
_COIL_STATES = (b"\xff\x00", b"\x00\x00")

_crc = FramerRTU.compute_CRC  # bound at import: a rename fails at start, not mid-stream


@dataclass(frozen=True)
class Seen:
    """Values a device confirmed: a read's reply, or a write it acknowledged."""

    time_ns: int
    unit: int
    type: str  # RegisterType value
    address: int  # wire address of the first value
    values: tuple[int, ...] | tuple[bool, ...]


@dataclass(frozen=True)
class _Request:
    since_ns: int  # clock: it ended no earlier than this
    raw: bytes  # the frame, CRC included

    @property
    def frame(self) -> bytes:
        """Unit, function code, data (no CRC)."""
        return self.raw[:-2]

    @property
    def unit(self) -> int:
        return self.frame[0]

    @property
    def fc(self) -> int:
        return self.frame[1]


def _word(data: bytes, at: int) -> int:
    return int.from_bytes(data[at : at + 2], "big")


def _bits(data: bytes, count: int) -> tuple[bool, ...]:
    return tuple(bool(data[i // 8] >> (i % 8) & 1) for i in range(count))


def _words(data: bytes) -> tuple[int, ...]:
    return struct.unpack(f">{len(data) // 2}H", data)


def _request_length(head: bytes) -> int | None:
    """Length of the request ``head`` starts; 0 = it cannot be one, None = too short to tell.

    Quantities and byte counts must be within the protocol's limits and agree.
    """
    fc = head[1]
    if fc == 6:
        return 8
    if fc in READ_TABLES or fc == 5:
        if len(head) < 6:
            return None
        if fc == 5:
            return 8 if head[4:6] in _COIL_STATES else 0
        most = MODBUS_MAX_BIT_READ_COUNT if fc in _BIT_READS else MODBUS_MAX_READ_COUNT
        return 8 if 1 <= _word(head, 4) <= most else 0
    if fc in (15, 16):
        if len(head) < 7:
            return None
        count, size = _word(head, 4), head[6]
        if fc == 15:
            ok = 1 <= count <= _MAX_COIL_WRITE and size == (count + 7) // 8
        else:
            ok = 1 <= count <= MODBUS_MAX_WRITE_COUNT and size == 2 * count
        return 9 + size if ok else 0
    if fc == 23:
        if len(head) < 11:
            return None
        read, write, size = _word(head, 4), _word(head, 8), head[10]
        ok = 1 <= read <= MODBUS_MAX_READ_COUNT and 1 <= write <= _MAX_RW_WRITE
        return 13 + size if ok and size == 2 * write else 0
    return 0


def _reply_length(head: bytes) -> int | None:
    """As ``_request_length``, for a reply (an exception included)."""
    fc = head[1]
    if not head[0]:  # the broadcast address never answers
        return 0
    if fc & 0x80:
        return 5 if fc & 0x7F in FUNCTION_CODES else 0
    if fc in (5, 6):  # the echo: a request too
        return _request_length(head)
    if fc in (15, 16):
        if len(head) < 6:
            return None
        most = _MAX_COIL_WRITE if fc == 15 else MODBUS_MAX_WRITE_COUNT
        return 8 if 1 <= _word(head, 4) <= most else 0
    if fc not in FUNCTION_CODES:
        return 0
    if len(head) < 3:
        return None
    size = head[2]
    if fc in _BIT_READS:
        return 5 + size if 1 <= size <= (MODBUS_MAX_BIT_READ_COUNT + 7) // 8 else 0
    return 5 + size if size and not size % 2 and size <= 2 * MODBUS_MAX_READ_COUNT else 0


def _candidate(head: bytes, is_reply: bool) -> tuple[bytes | None, bool]:
    """(the frame ``head`` starts, if whole and CRC-valid; more bytes could still make one)."""
    length = (_reply_length if is_reply else _request_length)(head)
    if length == 0:
        return None, False
    if length is None or len(head) < length:
        return None, True
    frame = head[:length]
    ok = _crc(frame[:-2]) == int.from_bytes(frame[-2:], "big")
    return (frame if ok else None), False


def _answers(request: _Request, reply: bytes) -> bool:
    """Whether ``reply`` (a whole frame, CRC or not) is the reply ``request`` expects."""
    if reply[0] != request.unit or reply[1] & 0x7F != request.fc:
        return False
    if reply[1] & 0x80:
        return True
    fc, count = request.fc, _word(request.frame, 4)
    if fc in _BIT_READS:
        return reply[2] == (count + 7) // 8
    if fc in _WORD_READS or fc == 23:
        return reply[2] == 2 * count
    return reply[:6] == request.frame[:6]  # FC 5, 6: the echo; FC 15, 16: address, quantity


def _confirmed(request: _Request, reply: bytes, time_ns: int) -> list[Seen]:
    """What ``reply`` (no CRC) to ``request`` says the device now holds."""
    fc, unit, data = request.fc, request.unit, request.frame[2:]
    address, count = struct.unpack(">HH", data[:4])
    if fc in _BIT_READS:
        return [Seen(time_ns, unit, READ_TABLES[fc], address, _bits(reply[3:], count))]
    if fc in _WORD_READS:
        return [Seen(time_ns, unit, READ_TABLES[fc], address, _words(reply[3:]))]
    if fc == 5:
        return [Seen(time_ns, unit, RegisterType.COIL, address, (count == 0xFF00,))]
    if fc == 6:
        return [Seen(time_ns, unit, RegisterType.HOLDING, address, (count,))]
    if fc == 15:
        return [Seen(time_ns, unit, RegisterType.COIL, address, _bits(data[5:], count))]
    if fc == 16:
        return [Seen(time_ns, unit, RegisterType.HOLDING, address, _words(data[5:]))]
    # FC 23: the write lands before the read
    return [
        Seen(time_ns, unit, RegisterType.HOLDING, _word(data, 4), _words(data[9:])),
        Seen(time_ns, unit, RegisterType.HOLDING, address, _words(reply[3:])),
    ]


class Sniffer:
    """Feed it the bytes heard; it returns what devices confirmed and counts the traffic."""

    def __init__(
        self,
        reply_window_ns: int = REPLY_WINDOW_NS,
        echo_window_ns: int = ECHO_WINDOW_NS,
        single_writes: bool = True,
    ) -> None:
        """The windows default to REPLY_WINDOW_NS and ECHO_WINDOW_NS; the echo window is
        never longer than the reply window. ``single_writes`` off: an FC 5/6 echo is
        never taken for a confirmation."""
        self.reply_window_ns = reply_window_ns
        self.echo_window_ns = min(echo_window_ns, reply_window_ns)
        self.single_writes = single_writes
        self._buffer = bytearray()
        self._ends: list[int] = []  # bytes buffered once each chunk had arrived
        # Each chunk's (time_ns, clock_ns, clock its bytes arrived no earlier than).
        self._stamps: list[tuple[int, int, int]] = []
        self._fed: int | None = None  # clock of the last feed
        self._pending: _Request | None = None
        self._strays = 0  # bytes dropped since the pending request
        self.requests = 0  # valid requests heard
        self.replies = 0  # valid replies heard (exceptions included)
        self.other_bytes = 0  # bytes that were part of no frame decoded here
        self.units: set[int] = set()  # units that replied
        self.late: set[int] = set()  # units that replied past the reply window: not decoded

    def reset(self) -> None:
        """Forget the bytes and the request held (the port was reopened); counts stay."""
        self._buffer.clear()
        self._ends, self._stamps, self._pending, self._strays, self._fed = [], [], None, 0, None

    def feed(
        self,
        data: bytes,
        time_ns: int,
        clock_ns: int | None = None,
        since_ns: int | None = None,
    ) -> list[Seen]:
        """Take ``data`` received at ``time_ns`` (empty: only the clocks moved).

        ``clock_ns``: a monotonic clock for the intervals; default ``time_ns``.
        ``since_ns``: that clock when ``data`` cannot yet have arrived (the read before
        this one began); default the feed before this one. It bounds how long ago a
        request ended even if the reader was stopped in between.
        """
        clock_ns = time_ns if clock_ns is None else clock_ns
        if since_ns is None:
            since_ns = clock_ns if self._fed is None else self._fed
        if data:
            self._buffer += data
            self._ends.append(len(self._buffer))
            self._stamps.append((time_ns, clock_ns, since_ns))
        self._fed = clock_ns
        seen: list[Seen] = []
        at = 0
        while at < len(self._buffer):
            idle = clock_ns - self._stamps[-1][1] >= IDLE_NS
            started = self._stamps[bisect_right(self._ends, at)][1]
            frame, is_reply, waiting = self._next(at, started, idle)
            if frame is None:
                if waiting and not idle:
                    break
                at += 1
                self.other_bytes += 1
                self._strays += 1
                if self._strays > MAX_STRAYS:
                    self._pending = None
                continue
            ended = self._stamps[bisect_right(self._ends, at + len(frame) - 1)]
            at += len(frame)
            if is_reply:
                seen += self._reply(frame, started, ended[0])
            else:
                self._request(frame, ended[2])
        if at:
            del self._buffer[:at]
            keep = bisect_right(self._ends, at)
            self._ends = [end - at for end in self._ends[keep:]]
            self._stamps = self._stamps[keep:]
        return seen

    def _next(self, at: int, started_ns: int, idle: bool) -> tuple[bytes | None, bool, bool]:
        """(frame at ``at`` or None, it is a reply, more bytes could complete one).

        A whole request is taken at once, never held back for a longer reply. A whole
        reply waits while its bytes could still turn out to start a request.
        """
        head = bytes(self._buffer[at : at + MAX_FRAME])
        if len(head) < 2:
            return None, False, True
        request, more = _candidate(head, False)
        reply, more_reply = _candidate(head, True)
        if request and reply and self._is_reply(request[:-2], reply[:-2], started_ns):
            return reply, True, False
        if request:
            return request, False, False
        if reply and (idle or not more):
            return reply, True, False
        return None, False, more or more_reply

    def _is_reply(self, request: bytes, reply: bytes, started_ns: int) -> bool:
        """Bytes that read as ``request`` and as ``reply``: the pending request's reply?

        ``started_ns - since_ns`` is the longest the gap can have been: a reader that
        was away makes it long, and the bytes a request.
        """
        pending = self._pending
        return (
            pending is not None
            and _answers(pending, reply)
            and started_ns - pending.since_ns <= self.echo_window_ns
            # A read repeated byte for byte is the master's retry.
            and (self.single_writes if pending.fc in (5, 6) else request != pending.frame)
        )

    def _request(self, raw: bytes, since_ns: int) -> None:
        self.requests += 1
        # A broadcast (unit 0) is never answered.
        self._pending, self._strays = (_Request(since_ns, raw) if raw[0] else None), 0

    def _reply(self, raw: bytes, started_ns: int, time_ns: int) -> list[Seen]:
        """``raw`` (with CRC) heard from ``started_ns`` (clock); its last byte at ``time_ns``."""
        pending, self._pending = self._pending, None
        frame = raw[:-2]
        self.replies += 1
        self.units.add(frame[0])
        if pending is None or frame[1] & 0x80 or not _answers(pending, frame):
            return []
        if pending.fc not in (5, 6) and pending.raw.startswith(raw):
            return []  # the request again, cut short: CRC and all, it is the request's start
        if started_ns - pending.since_ns > self.reply_window_ns:
            self.late.add(frame[0])
            return []
        return _confirmed(pending, frame, time_ns)
