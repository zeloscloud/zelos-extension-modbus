"""Recognise the device a bundled map is for, with reads only.

A fingerprint names registers of its map and what each must hold, so every
read uses the map's own table, address and word order: a map that does not fit
the device does not match. Expected values are constants the vendor's document
prints, or the map's own value table. Where the vendor prints the FC 43/14
strings, those identify the device with no read.
"""

from __future__ import annotations

import functools
import re
from dataclasses import dataclass, field
from typing import Any

from zelos_extension_modbus.client import READ_METHODS, decode_register
from zelos_extension_modbus.constants import Transport
from zelos_extension_modbus.register_map import Register, library_maps, load_library_map

#: Expected value: any the register's own `values` table names.
LISTED = object()


@dataclass(frozen=True)
class Fingerprint:
    """What identifies a map's device.

    ``registers``: `<event>.<name>` -> a pattern for the whole value as text,
    ``LISTED``, or a tuple of values. ``device_id``: FC 43/14 object -> pattern.
    """

    map: str
    registers: dict[str, Any] = field(default_factory=dict)
    device_id: dict[str, str] = field(default_factory=dict)
    unit: int | None = None  # the only unit ID the device answers on
    tcp: bool = False  # Modbus TCP only


_SMA = {"Nameplate.MainModel": LISTED, "Nameplate.Model": LISTED}  # device class, type
_SCHNEIDER = {"VendorName": "Schneider Electric"}
_SERIAL = "[A-Za-z0-9]{6,20}"

FINGERPRINTS = [
    Fingerprint("huawei/sun2000", device_id={"VendorName": "HUAWEI", "ProductCode": "SUN2000"}),
    Fingerprint("schneider/iem3150", device_id=_SCHNEIDER | {"ProductCode": "A9MEM3[123]50"}),
    Fingerprint("schneider/iem3155", device_id=_SCHNEIDER | {"ProductCode": "A9MEM3[123]55"}),
    Fingerprint(
        "woodward/easygen_3000xt_5010", {"Protocol_5010.Protocoll-ID_always_5010": (5010,)}
    ),
    Fingerprint(
        "woodward/easygen_3000xt_5016", {"Protocol_5016.Protocoll-ID_always_5016": (5016,)}
    ),
    Fingerprint(
        "sungrow/sg_string",
        {"Device attributes.Device_type_code": LISTED, "Device attributes.SN": _SERIAL},
    ),
    Fingerprint(
        "sungrow/sh_hybrid",
        {"Running Information.Device_type_code": LISTED, "Running Information.SN": _SERIAL},
    ),
    Fingerprint("deif/agc_150", {"Counter.Controller_name": "AGC150GEN"}),
    *(Fingerprint(m, _SMA, tcp=True) for m in library_maps() if m.startswith("sma/")),
    Fingerprint(
        "victron/evcs", {"Holding_registers.Product_ID": (0xC024, 0xC025, 0xC026)}, tcp=True
    ),
    Fingerprint("alfen/eve_station", {"Identity.Manufacturer": "Alfen.*"}, unit=200, tcp=True),
    # The GX system service: its serial is the gateway's MAC address (not one pair repeated).
    Fingerprint(
        "victron/gx_system",
        {"system.Serial": r"(?!(..)\1{5})[0-9a-fA-F]{12}"},
        unit=100,
        tcp=True,
    ),
    # Product digits: P30, socket or cable, current, series, meter, RFID.
    Fingerprint(
        "keba/kecontact_p30",
        {"Readable_registers.Product": "3[01][1-4][01][123][01]"},
        unit=255,
        tcp=True,
    ),
]


@functools.cache
def _by_path(name: str) -> dict[str, Register]:
    """`<event>.<name>` -> register of a bundled map."""
    events = load_library_map(name).events
    return {f"{event}.{r.name}": r for event, regs in events.items() for r in regs}


@functools.cache
def _ordered() -> list[Fingerprint]:
    """Holding reads first: a device silent to FC 04 ends the pass at its first input read."""
    return sorted(
        FINGERPRINTS,
        key=lambda fp: any(_by_path(fp.map)[p].type != "holding" for p in fp.registers),
    )


class _Silent(Exception):
    """The unit did not answer a read."""


def _fits(reg: Register, value: Any, want: Any) -> bool:
    if value is None:
        return False
    if want is LISTED:
        return value in reg.values
    if isinstance(want, tuple):
        return value in want
    return re.fullmatch(want, str(value)) is not None


async def detect_maps(link: Any, unit: int, identity: dict[str, Any]) -> list[str]:
    """Bundled maps whose fingerprint this unit matches (``link``: a ScanLink)."""
    rtu = link.endpoint.get("transport") == Transport.RTU
    ids = identity.get("device_id", {})
    reads: dict[tuple[str, int, int], list[int] | None] = {}

    async def value(reg: Register) -> Any:
        key = (reg.type, reg.address, reg.count)
        if key not in reads:
            reply = await link.request(READ_METHODS[reg.type], unit, address=key[1], count=key[2])
            if reply.values is None and reply.exc is None:
                raise _Silent
            whole = reply.values is not None and len(reply.values) >= reg.count
            reads[key] = reply.values if whole else None
        return None if reads[key] is None else decode_register(reg, reads[key])

    found = []
    for fp in _ordered():
        if (fp.tcp and rtu) or fp.unit not in (None, unit):
            continue
        if any(not re.fullmatch(p, ids.get(k, "").strip("\x00 ")) for k, p in fp.device_id.items()):
            continue
        try:
            for path, want in fp.registers.items():
                reg = _by_path(fp.map)[path]
                if not _fits(reg, await value(reg), want):
                    break
            else:
                found.append(fp.map)
        except _Silent:
            break  # a unit that stopped answering matches nothing more
    return found
