"""A listen-only RTU connection: traces what another master reads and writes.

The port is only read, with pyserial alone: there is no pymodbus client here, no
request path and no write call. What this module cannot rule out is the operating
system's handling of the port between its open and pyserial's configuring it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from typing import Any

import serial
import zelos_sdk

from zelos_extension_modbus.blocks import ReadBlock
from zelos_extension_modbus.client import (
    RECONNECT_INITIAL,
    RECONNECT_MAX,
    ModbusDevice,
    apply_scale_ref,
    decode_block,
)
from zelos_extension_modbus.constants import Transport, trace_layout
from zelos_extension_modbus.register_map import Register, RegisterMap
from zelos_extension_modbus.sniffer import ECHO_WINDOW_NS, REPLY_WINDOW_NS, Seen, Sniffer

logger = logging.getLogger(__name__)

#: Seconds a read waits for bytes: how soon a stop is seen, and how closely the
#: sniffer can time what it hears (well under its ECHO_WINDOW_NS).
READ_TIMEOUT = 0.02
#: Seconds between traffic reports (the STATUS_EVENT row, and a log line when the state changed).
STATUS_PERIOD = 10.0
#: The connection's traffic event; not a device name on a listen-only connection.
STATUS_EVENT = "listen_only"
_COUNTS = ("requests", "replies", "other_bytes")
#: Periods a reading is taken over: a master may poll slower than one period, and an
#: exchange may straddle two.
READING_PERIODS = 3

HEARD = "hearing the master and replies"
NO_REPLIES = "the master's requests get no reply"
NO_REQUESTS = "hearing replies but not the master's requests"
UNDECODED = "bytes received but no valid frame: check baudrate, data format and A/B wiring"
SILENT = "nothing heard"


class ListenConnection:
    """One serial port, only ever read. Its devices are the unit IDs to trace."""

    transport = Transport.RTU

    def __init__(
        self,
        serial_port: str = "/dev/ttyUSB0",
        baudrate: int = 9600,
        parity: str = "N",
        stopbits: int = 1,
        bytesize: int = 8,
        name: str | None = None,
        reply_window: float = REPLY_WINDOW_NS / 1e9,
        echo_window: float = ECHO_WINDOW_NS / 1e9,
        single_writes: bool = True,
    ) -> None:
        """``reply_window``, ``echo_window`` (s) and ``single_writes``: see ``Sniffer``."""
        self.serial_port = serial_port
        self.baudrate = baudrate
        self.parity = parity
        self.stopbits = stopbits
        self.bytesize = bytesize
        self.name = name or zelos_sdk.sanitize_name(serial_port, kind="source")
        self.devices: list[ListenDevice] = []  # each registers itself
        self.connected = False
        self.connect_error = ""
        self.state: str | None = None  # the last report's reading
        self.sniffer = Sniffer(int(reply_window * 1e9), int(echo_window * 1e9), single_writes)
        self._port: serial.SerialBase | None = None
        self._running = False
        self._reported = (0, 0, 0)
        self._periods: deque[tuple[int, int, int]] = deque(maxlen=READING_PERIODS)
        self._late: set[int] = set()  # units already reported as answering too late
        self._since_ns = 0  # clock: the next read's bytes arrived no earlier than this
        self._status_event: Any = None

    @property
    def endpoint(self) -> str:
        return f"{self.serial_port}@{self.baudrate}"

    @property
    def _connection_str(self) -> str:
        return f"{self.name} (listen-only, {self.endpoint})"

    def _open(self) -> None:
        port = serial.serial_for_url(
            self.serial_port,
            do_not_open=True,
            baudrate=self.baudrate,
            parity=self.parity,
            stopbits=self.stopbits,
            bytesize=self.bytesize,
            timeout=READ_TIMEOUT,
            exclusive=True,
        )
        # pyserial raises both at open unless told not to; an adapter that keys its
        # driver from RTS would then hold the bus.
        port.rts = port.dtr = False
        # Whatever the first read returns arrived after this: the OS buffers the bus
        # from the open on, however long the first read takes to come.
        self._since_ns = time.monotonic_ns()
        port.open()
        self._port = port

    async def ensure_connected(self) -> bool:
        """Open the port if it is closed; False (and ``connect_error``) if it will not open."""
        if self.connected:
            return True
        try:
            await asyncio.to_thread(self._open)
        except (OSError, ValueError) as e:  # SerialException is an OSError
            # No serial diagnosis here: it opens the port itself, unconfigured.
            self.connect_error = f": {e}"
            return False
        self.connected, self.connect_error = True, ""
        self.sniffer.reset()
        logger.info(f"{self._connection_str}: listening")
        return True

    async def disconnect(self) -> None:
        port, self._port, self.connected = self._port, None, False
        if port is not None:
            with contextlib.suppress(OSError):
                await asyncio.to_thread(port.close)

    def start(self, prefix: str, source: zelos_sdk.TraceSource | None = None) -> None:
        """Declare every device's trace events and the traffic event (see ``trace_layout``)."""
        self._running = True
        source_name, status = trace_layout(prefix, self.name, STATUS_EVENT)
        source = source or zelos_sdk.TraceSource(source_name)
        for device in self.devices:
            device.init_trace(source, trace_layout(prefix, self.name, device.name)[1])
        uint32 = zelos_sdk.DataType.UInt32
        fields = [zelos_sdk.TraceEventFieldMetadata(name, uint32) for name in _COUNTS]
        self._status_event = source.add_event(status, fields)
        logger.info(f"{self._connection_str} started with {len(self.devices)} device(s)")

    def stop(self) -> None:
        self._running = False
        logger.info(f"{self._connection_str} stopped")

    def _read(self) -> tuple[bytes, int, int, int]:
        """(bytes, wall time, clock, clock when this read began)."""
        began = time.monotonic_ns()
        data = self._port.read(self._port.in_waiting or 1)
        return data, time.time_ns(), time.monotonic_ns(), began

    async def run_async(self) -> None:
        """Read the port until stopped, reopening it when it goes away."""
        by_unit = {d.unit_id: d for d in self.devices}
        backoff, logged = RECONNECT_INITIAL, 0.0
        report_at = time.monotonic() + STATUS_PERIOD
        reading: asyncio.Future | None = None
        try:
            while self._running:
                if not await self.ensure_connected():
                    if backoff != logged:
                        logger.warning(
                            f"Cannot open {self._connection_str}{self.connect_error}; "
                            f"retrying in {backoff:g}s"
                        )
                        logged = backoff
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, RECONNECT_MAX)
                    report_at = time.monotonic() + STATUS_PERIOD
                    continue
                reading = asyncio.ensure_future(asyncio.to_thread(self._read))
                try:
                    data, time_ns, clock_ns, began_ns = await asyncio.shield(reading)
                except OSError as e:  # the adapter went away
                    logger.warning(f"{self._connection_str}: port lost: {e}")
                    await self.disconnect()
                    continue
                backoff, logged = RECONNECT_INITIAL, 0.0
                # Bytes this read returned arrived after the read before it began: true
                # even if this process was stopped for a while in between.
                heard = self.sniffer.feed(data, time_ns, clock_ns, self._since_ns)
                self._since_ns = began_ns
                for seen in heard:
                    if device := by_unit.get(seen.unit):
                        try:
                            device.seen(seen)
                            device.last_error = None
                        except Exception as e:  # one bad register must not end the listening
                            if (error := f"{type(e).__name__}: {e}") != device.last_error:
                                device.last_error = error
                                logger.error(f"[{device.path}] {error}")
                if time.monotonic() >= report_at:
                    report_at += STATUS_PERIOD
                    self._report()
        finally:
            # A read in flight returns within READ_TIMEOUT; the port is not closed under it.
            if reading is not None and not reading.done():
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await reading
            await self.disconnect()

    def _report(self) -> None:
        """Trace the period's counts; log the reading of the last few periods when it changed."""
        totals = tuple(getattr(self.sniffer, name) for name in _COUNTS)
        period = tuple(now - was for now, was in zip(totals, self._reported, strict=True))
        self._reported = totals
        if self._status_event:
            self._status_event.log(**dict(zip(_COUNTS, period, strict=True)))
        for unit in sorted(self.sniffer.late - self._late):
            logger.warning(
                f"{self._connection_str}: unit {unit} answers more than "
                f"{self.sniffer.reply_window_ns / 1e9:g} s after the request: those replies "
                "are not decoded"
            )
        self._late |= self.sniffer.late
        self._periods.append(period)
        requests, replies, other = map(sum, zip(*self._periods, strict=True))
        if requests:
            state = HEARD if replies else NO_REPLIES
        elif replies:
            state = NO_REQUESTS
        elif other:
            state = UNDECODED
        elif len(self._periods) == READING_PERIODS:
            state = SILENT
        else:
            return  # too early to call the line silent
        if state != self.state:
            self.state = state
            logger.log(
                logging.INFO if state == HEARD else logging.WARNING,
                f"{self._connection_str}: {state}",
            )


class ListenDevice(ModbusDevice):
    """One unit ID on a listen-only connection: its map and trace events, no I/O."""

    listen_only = True

    def __init__(
        self,
        connection: ListenConnection,
        unit_id: int = 1,
        register_map: RegisterMap | None = None,
        name: str | None = None,
    ) -> None:
        super().__init__(connection, unit_id=unit_id, register_map=register_map, rate=0, name=name)
        self._by_type: dict[str, list[tuple[str, Register]]] = {}
        for event, registers in self.events.items():
            for reg in registers:
                self._by_type.setdefault(reg.type, []).append((event, reg))
        self._exponents: dict[int, Any] = {}  # id(exponent register) -> its last value
        self.split: list[str] = []  # registers the master reads across two requests
        self._heard: set[int] = set()  # id(register) of every mapped register decoded

    @property
    def traced_events(self) -> dict[str, list[Register]]:
        """Every event: the master decides what is read."""
        return {event: regs for event, regs in self.events.items() if regs}

    def listen_status(self) -> dict[str, Any]:
        sniffer = self.connection.sniffer
        return {
            "state": self.connection.state,
            **{name: getattr(sniffer, name) for name in _COUNTS},
            "units_heard": sorted(sniffer.units),
            "registers_heard": len(self._heard),  # of the map's; the rest the master never read
            "split": self.split,
        }

    def seen(self, seen: Seen) -> None:
        """Trace values this unit confirmed: mapped registers decoded, the rest raw."""
        self.successful_reads += 1
        start, end = seen.address, seen.address + len(seen.values)
        inside: list[tuple[str, Register]] = []
        mapped: set[int] = set()
        for event, reg in self._by_type.get(seen.type, ()):
            first, last = reg.address, reg.address + reg.address_span
            if last <= start or first >= end:
                continue
            mapped.update(range(first, last))
            if start <= first and last <= end:
                inside.append((event, reg))
            elif (path := f"{event}/{reg.name}") not in self.split:
                self.split.append(path)
                logger.warning(
                    f"[{self.path}] {path} (address {reg.map_address}) is only partly covered "
                    "by one of the master's requests: not decoded"
                )
        block = ReadBlock(seen.type, start, end - start, tuple(reg for _, reg in inside))
        values = {id(reg): value for reg, value in decode_block(block, list(seen.values))}
        self._heard.update(values)
        self._exponents.update((id(reg), values[id(reg)]) for _, reg in inside if reg.is_exponent)
        rows: dict[str, dict[str, Any]] = {}
        for event, reg in inside:
            value = values[id(reg)]
            if reg.ref:  # the exponent last heard: a master need not read both together
                value = apply_scale_ref(value, self._exponents.get(id(reg.ref)))
            if not reg.is_exponent:
                rows.setdefault(event, {})[reg.field_name] = value
            self._last_values[f"{event}/{reg.name}"] = (value, seen.time_ns // 1_000_000)
        for event, fields in rows.items():
            if trace := self._events.get(event):
                trace.log_at(seen.time_ns, **fields)
        for address, value in zip(range(start, end), seen.values, strict=True):
            if address in mapped or (names := self._raw_event(seen.type, address)) is None:
                continue
            event, field = names
            if trace := self._events.get(event):
                trace.log_at(seen.time_ns, **{field: value})
            self._last_values[f"{event}/{field}"] = (value, seen.time_ns // 1_000_000)
