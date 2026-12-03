"""Listen-only connections: decode against the map, never transmit, refuse every request."""

from __future__ import annotations

import asyncio
import json
import os

import pytest

from zelos_extension_modbus import actions, registry
from zelos_extension_modbus.cli.app import _create_connections
from zelos_extension_modbus.constants import RegisterType, port_node
from zelos_extension_modbus.listen import (
    HEARD,
    NO_REPLIES,
    SILENT,
    ListenConnection,
    ListenDevice,
)
from zelos_extension_modbus.register_map import RegisterMap
from zelos_extension_modbus.sniffer import Seen

MAP = {  # addresses 1-based: wire address + 1
    "events": {
        "power": [
            {"name": "total", "address": 11, "datatype": "float32"},
            {"name": "energy", "address": 21, "datatype": "int16", "scale_ref": "energy_sf"},
            {"name": "energy_sf", "address": 31, "datatype": "int16"},
        ],
        "state": [{"name": "run", "address": 1, "type": "coil"}],
    },
}


def device(register_map: dict | None = MAP, port: str = "/dev/null") -> ListenDevice:
    reg_map = RegisterMap.from_dict(register_map) if register_map else None
    return ListenDevice(ListenConnection(serial_port=port, name="bus"), 1, reg_map)


def heard(dev: ListenDevice, table: str, address: int, *values: int | bool) -> dict:
    dev.seen(Seen(5_000_000, 1, table, address, values))
    return {path: value for path, (value, _) in dev.last_values.items()}


def test_mapped_registers_decode_and_the_rest_trace_raw():
    dev = device()
    got = heard(dev, RegisterType.HOLDING, 9, 7, 0x4248, 0x0000)  # 9 unmapped, 10-11 float32
    assert got == {"power/total": 50.0, "holding_registers/10/hr_10": 7}
    assert heard(dev, RegisterType.COIL, 0, True, False)["state/run"] is True
    assert dev.last_values["coils/2/coil_2"] == (False, 5)


def test_register_split_across_the_masters_reads_is_named_not_decoded(caplog):
    dev = device()
    assert heard(dev, RegisterType.HOLDING, 10, 0x4248) == {}
    heard(dev, RegisterType.HOLDING, 11, 0)
    assert dev.split == ["power/total"]
    assert caplog.text.count("partly covered") == 1


def test_scale_ref_uses_the_exponent_last_heard():
    dev = device()
    assert heard(dev, RegisterType.HOLDING, 20, 1234)["power/energy"] is None
    heard(dev, RegisterType.HOLDING, 30, 0xFFFE)  # -2, in another reply
    assert heard(dev, RegisterType.HOLDING, 20, 1234)["power/energy"] == 12.34


def test_traffic_reading_is_logged_once_per_change(caplog):
    conn = ListenConnection(serial_port="/dev/null", name="bus")
    caplog.set_level("INFO")
    # (requests, replies, other_bytes) per 10 s; an exchange may straddle two periods.
    for period in [(0, 0, 0), (1, 0, 0), (0, 1, 0), (5, 5, 0), (0, 0, 0), (0, 0, 0), (0, 0, 0)]:
        totals = zip(conn._reported, period, strict=True)
        sniffer = conn.sniffer
        sniffer.requests, sniffer.replies, sniffer.other_bytes = (a + b for a, b in totals)
        conn._report()
    said = [r.getMessage().split(": ", 1)[1] for r in caplog.records]
    assert said == [NO_REPLIES, HEARD, SILENT]


@pytest.fixture
def listening():
    dev = device()
    registry.register(dev)
    yield dev
    registry.clear()


def test_every_request_is_refused_before_any_other_check(listening):
    """Not the raw-write refusal: that one points at a setting that would not help."""
    for result in (
        actions.read_register(address=1, reg_type="holding", count=1),
        actions.read_named_register(name="power/total"),
        actions.write_single_register(address=1, value=1),
        actions.write_registers(address=1, values="1"),
        actions.write_named_register(name="power/total", value=1),
        actions.write_coil(address=1, value="ON"),
    ):
        assert result["error"] == actions.LISTEN_ONLY["error"]
    status = actions.get_status()
    assert status["listen_only"] is True
    assert (status["traffic"]["requests"], status["traffic"]["registers_heard"]) == (0, 0)
    assert actions.list_devices()["devices"][0]["listen_only"] is True


LISTENING = {"transport": "rtu", "serial_port": "/dev/ttyLISTEN", "listen_only": True}


def test_standalone_actions_send_nothing_on_a_listen_only_port(monkeypatch, tmp_path):
    saved = [{**LISTENING, "devices": [{}]}]
    # The saved config does not validate (an unknown key): its listen-only port still counts.
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"connections": saved, "advanced": {"no_such_key": 1}}))
    monkeypatch.setenv("ZELOS_CONFIG_PATH", str(config))
    monkeypatch.setattr(actions, "_configured_connections", lambda: saved)
    listed = ["/dev/ttyLISTEN", "/dev/ttyUSB9"]
    monkeypatch.setattr(actions, "_search_ports", lambda: (listed, []))
    for target in ("", "/dev/ttyLISTEN", "/dev/../dev/ttyLISTEN"):
        with pytest.raises(ValueError, match="listen-only"):
            actions._endpoint(target, "rtu", 502, 9600, "N", 1)
    named = actions.find_devices(serial_ports="/dev/ttyLISTEN")
    assert "listen-only" in named["message"]
    # Other ports exist, but a form of listen-only connections is not an empty form.
    quick = actions.find_devices(config={"connections": saved})
    assert quick["message"].startswith("Every connection is listen-only")
    assert actions.find_devices(config={"connections": saved}, sweep=True)["status"] == "error"
    # A polling connection on the same port does not make it a target.
    both = [*saved, {"transport": "rtu", "serial_port": "/dev/ttyLISTEN", "devices": [{}]}]
    targets, _ = actions._targets(both[1:], "rtu", [], [], [], [], actions._listen_only_ports(both))
    assert targets == []


def test_port_spellings_are_one_port():
    assert port_node("\\\\.\\COM10") == port_node("COM10")
    if os.name == "nt":
        assert port_node("com8") == port_node("COM8")
    else:  # macOS lists a port twice
        assert port_node("/dev/tty.usbserial-A1") == port_node("/dev/cu.usbserial-A1")


def test_listen_only_counts_on_rtu_only():
    stale = {"transport": "tcp", "host": "10.0.0.5", "listen_only": True, "devices": [{}]}
    (built,) = _create_connections({"connections": [stale]}, {})
    assert not isinstance(built, ListenConnection)
    assert actions._listen_only_ports([{**stale, "serial_port": "/dev/ttyUSB0"}]) == {}
    assert actions._listen_only_ports([{"transport": "rtu", "listen_only": True}]) == {}


def test_auto_configure_leaves_a_listen_only_connection_as_it_is():
    connections = [{**LISTENING, "devices": [{"unit_id": 5}]}]
    found = {"transport": "rtu", "serial_port": "/dev/ttyUSB7", "baudrate": 19200, "parity": "E"}
    found |= {"stopbits": 1, "unit_id": 1, "at": "/dev/ttyUSB7 19200 8E1"}
    actions._merge(connections, [found])
    assert connections[0] == {**LISTENING, "devices": [{"unit_id": 5}]}
    assert connections[1]["serial_port"] == "/dev/ttyUSB7" and "listen_only" not in connections[1]


def test_config_builds_listen_only_connections_and_refuses_sunspec(caplog):
    conn = {**LISTENING, "devices": [{"unit_id": 3}]}
    advanced = {"listen_reply_window": 2, "listen_echo_window": 0.2, "listen_single_writes": False}
    (built,) = _create_connections({"connections": [conn]}, advanced)
    assert isinstance(built, ListenConnection) and isinstance(built.devices[0], ListenDevice)
    sniffer = built.sniffer
    tuned = (sniffer.reply_window_ns, sniffer.echo_window_ns, sniffer.single_writes)
    assert tuned == (2_000_000_000, 200_000_000, False)
    assert not hasattr(built, "request")
    polling = {"transport": "rtu", "serial_port": "/dev/ttyLISTEN", "name": "plc", "devices": [{}]}
    with pytest.raises(SystemExit):  # one port, a listener and a master
        _create_connections({"connections": [conn, polling]}, {})
    conn["devices"] = [{"register_map": "sunspec"}]
    with pytest.raises(SystemExit):
        _create_connections({"connections": [conn]}, {})
    conn["devices"] = [{"register_map": "library", "device_map": "victron/gx_system"}]
    (built,) = _create_connections({"connections": [conn]}, {})
    assert built.devices[0].register_map.events  # a bundled map needs no request


@pytest.mark.skipif(os.name == "nt", reason="a pty is the serial port")
def test_bytes_buffered_before_the_first_read_are_not_timed_as_one_instant():
    """A write and its retry 150 ms apart, both waiting in the OS when the loop starts."""
    master, slave = os.openpty()
    conn = ListenConnection(serial_port=os.ttyname(slave), name="bus")
    ListenDevice(conn, 1)
    write = bytes.fromhex("010600100001") + b"\x49\xcf"

    async def run() -> None:
        assert await conn.ensure_connected()
        os.write(master, write)
        await asyncio.sleep(0.15)
        os.write(master, write)
        await asyncio.sleep(0.05)
        conn._running = True
        task = asyncio.create_task(conn.run_async())
        await asyncio.sleep(0.3)
        conn.stop()
        await task

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(run())
        assert (conn.sniffer.requests, conn.sniffer.replies) == (2, 0)
    finally:
        loop.close()
        os.close(master)
        os.close(slave)


@pytest.mark.skipif(os.name == "nt", reason="a pty is the serial port")
def test_port_is_read_and_never_written():
    master, slave = os.openpty()
    os.set_blocking(master, False)
    conn = ListenConnection(serial_port=os.ttyname(slave), name="bus")
    dev = ListenDevice(conn, 1)

    async def run() -> None:
        conn._running = True
        task = asyncio.create_task(conn.run_async())
        for _ in range(200):  # the open puts the pty in raw mode, echo off
            if conn.connected:
                break
            await asyncio.sleep(0.01)
        os.write(master, bytes.fromhex("010300000001840a0103020007f986"))
        for _ in range(50):
            await asyncio.sleep(0.05)
            if dev.last_values:
                break
        conn.stop()
        await task

    loop = asyncio.new_event_loop()  # asyncio.run would unset the loop the suite shares
    try:
        loop.run_until_complete(run())
        assert dev.last_values["holding_registers/1/hr_1"][0] == 7
        with pytest.raises(BlockingIOError):
            os.read(master, 1)  # nothing came back from the listener
    finally:
        loop.close()
        os.close(master)
        os.close(slave)
