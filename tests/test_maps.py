"""Bundled device maps: each loads read-only, and vendor test vectors decode."""

import struct

import pytest

from zelos_extension_modbus.cli.app import _map_source
from zelos_extension_modbus.client import decode_register
from zelos_extension_modbus.register_map import library_maps, load_library_map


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
