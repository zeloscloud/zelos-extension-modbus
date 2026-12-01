"""Bundled device maps: each loads read-only, vendor test vectors decode, and each
fingerprint matches its own device only."""

import asyncio
import struct

import pytest

from zelos_extension_modbus.cli.app import _map_source
from zelos_extension_modbus.client import READ_METHODS, decode_register
from zelos_extension_modbus.fingerprint import FINGERPRINTS, LISTED, _by_path, detect_maps
from zelos_extension_modbus.register_map import library_maps, load_library_map
from zelos_extension_modbus.scan import BUDGETS, Reply


def test_every_bundled_map_loads_read_only():
    assert library_maps()
    for name in library_maps():
        registers = load_library_map(name).registers
        # One rate per map: an event of mixed rates logs sparse rows.
        odd = [r.name for r in registers if r.writable or r.name != r.field_name or r.rate]
        assert registers and not odd, f"{name}: {odd}"


@pytest.mark.parametrize(
    ("name", "field", "words", "expected"),
    [
        # Victron's own tests (dbus_modbustcp test/mapping_test.h).
        ("victron/gx_gps", "Latitude", [831234568 >> 16, 831234568 & 0xFFFF], 83.1234568),
        (
            "victron/gx_system",
            "Serial",
            list(struct.unpack(">6H", b"a1b2c3e4f5a6")),
            "a1b2c3e4f5a6",
        ),
        # Examples printed in the vendor documents each map's description names.
        ("dse/gencomm_73xx", "Engine_Battery_voltage", [126], 12.6),
        ("eastron/sdm630", "Phase_1_line_to_neutral_volts", [0x4366, 0x3334], 230.2),
        ("sungrow/sh_hybrid", "Total_Output_Energy", [0x2BF6, 0x000B], 73215.0),  # low word first
        ("keba/kecontact_p30", "Firmware", [0x0003, 0x0B54], 0x00030B54),
        ("deif/agc_150", "Generator_frequency_L1", [5000], 50.0),
        ("woodward/easygen_3000xt_5010", "Generator_frequency", [5000], 50.0),
    ],
)
def test_vendor_examples_decode(name, field, words, expected):
    reg = next(r for r in load_library_map(name).registers if r.name == field)
    value = decode_register(reg, words)
    assert value == (expected if isinstance(expected, str) else pytest.approx(expected, rel=1e-6))


def test_library_map_source():
    device = {"register_map": "library", "device_map": "victron/gx_system"}
    assert _map_source(device)["register_map"].name == "victron_gx_system"
    with pytest.raises(SystemExit):
        _map_source(device | {"device_map": "victron/gx_sistem"})


class _Device:
    """A link to one device: wire words per (table, address); ``fill`` answers the rest."""

    def __init__(self, image=None, transport="tcp", fill=None):
        self.endpoint, self.image, self.fill, self.requests = (
            {"transport": transport},
            image,
            fill,
            0,
        )

    async def request(self, method, unit, address, count):
        self.requests += 1
        table = next(t for t, m in READ_METHODS.items() if m == method)
        words = [
            (self.image or {}).get((table, a), self.fill) for a in range(address, address + count)
        ]
        return Reply(exc=2) if None in words else Reply(values=words)


def _text(table, address, text, count):
    words = struct.unpack(f">{count}H", text.encode().ljust(2 * count, b"\0"))
    return {(table, address + i): w for i, w in enumerate(words)}


def _u32(table, address, value):
    return {(table, address): value >> 16, (table, address + 1): value & 0xFFFF}


SCHNEIDER = {"VendorName": "Schneider Electric", "ProductCode": "A9MEM3255"}
SN = _text("input", 4989, "A2260112345", 10)


@pytest.mark.parametrize(
    ("maps", "unit", "transport", "image", "device_id"),
    [
        # Identity values as the vendor documents print them, at wire addresses.
        (["woodward/easygen_3000xt_5010"], 1, "rtu", {("holding", 50000): 5010}, {}),
        (["woodward/easygen_3000xt_5016"], 1, "tcp", {("holding", 50000): 5016}, {}),
        (["sungrow/sg_string"], 1, "rtu", {("input", 4999): 0x010F} | SN, {}),
        (["sungrow/sh_hybrid"], 1, "tcp", {("input", 4999): 0x0E03} | SN, {}),
        (["deif/agc_150"], 3, "rtu", _text("input", 770, "AGC150GEN", 6), {}),
        (
            ["sma/stp_x_12_25"],
            3,
            "tcp",
            _u32("input", 30051, 8001) | _u32("input", 30053, 9488),
            {},
        ),
        (["victron/evcs"], 1, "tcp", {("holding", 5000): 0xC024}, {}),
        (["alfen/eve_station"], 200, "tcp", _text("holding", 117, "Alfen B.V.", 5), {}),
        (["victron/gx_system"], 100, "tcp", _text("holding", 800, "a1b2c3e4f5a6", 6), {}),
        (["keba/kecontact_p30"], 255, "tcp", _u32("holding", 1016, 304111), {}),
        (["huawei/sun2000"], 1, "tcp", {}, {"VendorName": "HUAWEI", "ProductCode": "SUN2000"}),
        (["schneider/iem3155"], 1, "rtu", {}, SCHNEIDER),
        # Two firmware lists name the same type: both are offered, neither is set.
        (
            ["sma/sbs3_7_6_0_10", "sma/sbs3_7_6_0_10_gg10"],
            3,
            "tcp",
            _u32("holding", 30051, 8007) | _u32("holding", 30053, 9356),
            {},
        ),
        # Not the device: another unit ID, an unlisted type, a device answering anything.
        ([], 1, "tcp", _u32("holding", 1016, 304111), {}),
        ([], 1, "tcp", {("input", 4999): 0x0FFF} | SN, {}),
        ([], 1, "tcp", {("input", 4999): 0x0E03}, {}),
        ([], 1, "tcp", _text("holding", 117, "Alfen B.V.", 5), {}),
        (
            [],
            3,
            "tcp",
            {("holding", 30051): 0, ("holding", 30052): 8007, ("holding", 30053): 9356},
            {},
        ),
        ([], 3, "tcp", _u32("input", 30051, 8001) | _u32("input", 30053, 9999), {}),
        ([], 1, "tcp", _text("holding", 800, "a1b2c3e4f5a6", 6), {}),
        *(
            ([], unit, "tcp", fill, {})
            for unit in (1, 100, 200, 255)
            for fill in (0, 0x8000, 0xFFFF, 0x3030, 0x0E03)
        ),
    ],
)
def test_fingerprint_matches_its_device_only(maps, unit, transport, image, device_id):
    fill = image if isinstance(image, int) else None
    link = _Device(None if fill is not None else image, transport, fill)
    loop = asyncio.new_event_loop()  # asyncio.run would drop the loop later tests share
    found = loop.run_until_complete(detect_maps(link, unit, {"device_id": device_id}))
    loop.close()
    assert found == maps
    assert link.requests <= BUDGETS["fingerprint"][0]


def test_fingerprints_name_registers_of_their_maps():
    for fp in FINGERPRINTS:
        for path, want in fp.registers.items():
            reg = _by_path(fp.map)[path]
            assert want is not LISTED or reg.values, (fp.map, path)


def test_a_silent_unit_is_left_after_one_read():
    class Silent(_Device):
        async def request(self, *args, **kwargs):
            self.requests += 1
            return Reply()

    link = Silent()
    loop = asyncio.new_event_loop()
    assert loop.run_until_complete(detect_maps(link, 1, {})) == []
    loop.close()
    assert link.requests == 1


def test_a_reply_shorter_than_the_register_is_no_match():
    class Short(_Device):
        async def request(self, *args, **kwargs):
            return Reply(values=[8007])  # one word, whatever was asked

    loop = asyncio.new_event_loop()
    assert loop.run_until_complete(detect_maps(Short(), 255, {})) == []
    loop.close()


def test_discovery_and_scan_report_the_device_map():
    """The call sites, against a server: Auto-configure's search names the map, and
    Scan Device names it and still drafts."""
    from conftest import await_listening, free_port
    from pymodbus.datastore import ModbusDeviceContext, ModbusServerContext, ModbusSparseDataBlock
    from pymodbus.server import ModbusTcpServer

    from zelos_extension_modbus.scan import discover, scan

    async def run():
        block = ModbusSparseDataBlock({1: 7, 50001: 5010})  # +1: pymodbus offset
        context = ModbusServerContext(devices=ModbusDeviceContext(hr=block), single=True)
        port = free_port()
        server = ModbusTcpServer(context, address=("127.0.0.1", port))
        serving = asyncio.create_task(server.serve_forever())
        await await_listening(port)
        ep = {"transport": "tcp", "host": "127.0.0.1", "port": port}
        try:
            found = (await discover([dict(ep)]))["found"]
            report = (await scan(dict(ep), windows=[(0, 9)], delay_ms=0))["report"]
        finally:
            await server.shutdown()
            serving.cancel()
        return found[0], report["devices"][0]

    loop = asyncio.new_event_loop()
    found, device = loop.run_until_complete(run())
    loop.close()
    want = ["woodward/easygen_3000xt_5010"]
    assert found["device_maps"] == want and device["device_maps"]["maps"] == want
    assert device["tables"]["holding"]["ranges"] == [[1, 1]]
