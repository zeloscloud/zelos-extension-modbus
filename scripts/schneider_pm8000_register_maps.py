#!/usr/bin/env python3
"""Build the PowerLogic PM8000 register map from Schneider Electric's Modbus map.

Source: the zip served at
https://download.schneider-electric.com/files?p_Doc_Ref=PM8000_Modbus_Map
(PM8000_Modbus_Map.xlsx, sheet "Detailed Modbus Map"). The sheet decides register,
size, type and unit. It lists 3236 quantities; the map keeps a commissioning set:

    Config        Meter Name, Meter Model, Current Version
    Measurements  the 1 s values (MEM rows below the half-cycle "HS" block)
    Energy        delivered / received totals, as the exact INT64 Wh registers
    Demand        "Last Demand" of currents and powers
    Power_Quality THD, K-Factor, Crest Factor, disturbance counts
    IO            base-unit digital input counts

- Read-only: only R/O rows are taken, and no entry is writable.
- Addresses are the sheet's "Modbus Register" numbers (address_base 1).
- Left out: harmonics, EN50160, time of use, min/max and other statistics,
  setpoints, timestamped (6-word) and DATETIME values, bitmaps (no bit names in
  the sheet), option-module I/O, rows without a register.
- `invalid` is the "reserved register" response per type from the PM8000 user
  manual (7EN02-0336, "Modbus invalid read registers responses").

Usage:
    uv run --with openpyxl python scripts/schneider_pm8000_register_maps.py \\
        PM8000_Modbus_Map.zip zelos_extension_modbus/maps/schneider
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import sys
import zipfile
from pathlib import Path
from typing import Any

import openpyxl

URL = "https://download.schneider-electric.com/files?p_Doc_Ref=PM8000_Modbus_Map"
#: Word order and reserved-register responses are not in the sheet: they are the manual's.
MANUAL = (
    "'PowerLogic PM8000 series User manual', 7EN02-0336-12, 03/2026, "
    "https://download.schneider-electric.com/files?p_Doc_Ref=7EN02-0336 (sha256 d964738c58a2)"
)
#: Sheet type -> (map datatype, reserved-register response).
TYPES = {
    "FLOAT32": ("float32", 0xFFC00000),
    "INT64": ("int64", 0x8000000000000000),
    "INT32U": ("uint32", 0xFFFFFFFF),
}
UNITS = {"---": "", "VAR": "var", "VARh": "varh", "kVARh": "kvarh", "seconds": "s", "degrees": "°"}
#: "Data Mapping Module" column -> event (the module's subject, per the sheet of that name).
EVENTS = {
    "Config": "Config",
    "MEM": "Measurements",
    "ENM": "Energy",
    "DEM": "Demand",
    "PQM": "Power_Quality",
    "IO": "IO",
}
DI_COUNT = re.compile(r"Digital Input S\d Count")


def _keep(name: str, register: int, kind: str, module: str) -> bool:
    """The commissioning set (see the module docstring)."""
    if module == "Config":
        return kind == "UTF8"
    if module == "MEM":
        return register < 21000  # 21000+ repeats the block at half-cycle rate
    if module == "ENM":
        return kind == "INT64" and 3204 <= register <= 3248
    if module == "DEM":
        return kind == "FLOAT32" and name.endswith("Last Demand") and register < 30130
    if module == "PQM":
        return register in (13598, 13600) or 21300 <= register < 21400
    if module == "IO":
        return bool(DI_COUNT.fullmatch(name))
    return False


def build(source: Path) -> dict[str, Any]:
    """The map for the downloaded zip."""
    data = source.read_bytes()
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        xlsx = z.read("PM8000_Modbus_Map.xlsx")
    book = openpyxl.load_workbook(io.BytesIO(xlsx), read_only=True, data_only=True)
    release = book["readme"]["B5"].value
    events: dict[str, list[dict[str, Any]]] = {e: [] for e in EVENTS.values()}
    for row in book["Detailed Modbus Map"].iter_rows(min_row=2, values_only=True):
        name, register, size, kind, unit, access, _, _, tag, _, module = row[:11]
        if not isinstance(register, int) or access != "R/O" or module not in EVENTS:
            continue
        name = name.strip()
        if not _keep(name, register, kind, module):
            continue
        reg: dict[str, Any] = {
            # "+" spelled out: sanitising would drop it ("Delivered + Received")
            "name": re.sub(r"[^A-Za-z0-9_-]+", "_", name.replace("+", " plus ")).strip("_"),
            "address": register,
        }
        if kind == "UTF8":
            reg |= {"datatype": "string", "length": size}
        else:
            datatype, reserved = TYPES[kind]
            reg |= {"datatype": datatype, "invalid": [reserved]}
        if unit := UNITS.get(unit or "---", unit):
            reg["unit"] = unit
        reg["description"] = f"{name} ({tag})"
        events[EVENTS[module]].append(reg)
    for regs in events.values():
        regs.sort(key=lambda r: r["address"])
    return {
        "name": "schneider_pm8000",
        "description": "Schneider Electric PowerLogic PM8000 series power meter (Modbus TCP/RTU, "
        "default Modbus map). Generated from PM8000_Modbus_Map.xlsx "
        f"({release}), {URL} (sha256 {hashlib.sha256(data).hexdigest()[:12]}). "
        f"Word order and reserved-register values from {MANUAL}. "
        "'This guide and its content are protected under applicable "
        "copyright laws and furnished for informational use only.' (Schneider Electric). "
        "Read-only.",
        # No bridged gaps: a read ending inside a multi-word value is refused (user manual).
        "device": {"address_base": 1, "max_read_gap": 0},
        "events": {e: regs for e, regs in events.items() if regs},
    }


def main() -> None:
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    out = Path(sys.argv[2])
    out.mkdir(parents=True, exist_ok=True)
    doc = build(Path(sys.argv[1]))
    text = json.dumps(doc, indent=2) + "\n"
    (out / "pm8000.json").write_text(text, encoding="utf-8")
    count = sum(len(e) for e in doc["events"].values())
    print(f"pm8000.json: {len(doc['events'])} events, {count} registers")


if __name__ == "__main__":
    main()
