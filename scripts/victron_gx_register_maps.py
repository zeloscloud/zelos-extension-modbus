#!/usr/bin/env python3
"""Build register maps for a Victron GX device from Victron's own register list.

Source: https://github.com/victronenergy/dbus_modbustcp (MIT, Victron Energy BV).
`attributes.csv` is the table the GX gateway itself loads, so it decides address,
type, scale and unit. The register-list spreadsheet in the same repository adds
the descriptions and marks deprecated rows.

One map per device class (`system`, `battery`, `genset`, ...): on a GX the unit
ID selects the device, and each class has its own registers.

    <class>/<first path segment>.<rest>      /Ac/L1/Power -> Ac.L1_Power
    <class>/<class>.<name>                   /Soc         -> battery.Soc

- Read-only: no entry is writable, whatever the source says.
- Where a value has a 16-bit and a 32-bit register, only the wider one is kept.
- Deprecated and reserved rows are left out.
- The gateway stores `value * scale`, so a map `scale` is its inverse.

Usage:
    uv run --with openpyxl python scripts/victron_gx_register_maps.py \\
        attributes.csv CCGX-Modbus-TCP-register-list.xlsx <commit> maps/victron
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import openpyxl

REPO = "https://github.com/victronenergy/dbus_modbustcp"
WIDTH = {"int16": 1, "uint16": 1, "int32": 2, "uint32": 2, "uint64": 4}
#: Registers the gateway computes itself (`INTERNAL` in the CSV): type from mappings.cpp.
INTERNAL = {
    830: ("uint64", "s"),
    834: ("uint16", ""),
    3214: ("uint16", None),
    5202: ("uint16", None),
}
UNITS = {
    "Degrees Celsius": "°C",
    "Degrees celsius": "°C",
    "Degrees centigrade": "°C",
    "Decimal degrees": "°",
    "Degrees": "°",
    "Seconds": "s",
    "seconds": "s",
    "V AC": "V",
    "V DC": "V",
    "A AC": "A",
    "A DC": "A",
    "W AC": "W",
    "W DC": "W",
    "count": "",
    "config_idx": "",
    "timestamp": "",
}
ENUM = re.compile(r"^-?\d+=")


def _enum(text: str) -> dict[str, str] | None:
    """`0=Open;1=Closed` as a values table; None when the text is a unit."""
    parts = [p for p in text.split(";") if p.strip()]
    if not parts or not all(ENUM.match(p.strip()) for p in parts):
        return None
    return dict(p.strip().split("=", 1) for p in parts)


def _notes(xlsx: Path) -> dict[int, tuple[str, str]]:
    """address -> (description, remark) from the spreadsheet's field list."""
    sheet = openpyxl.load_workbook(xlsx, read_only=True, data_only=True)["Field list"]
    out = {}
    for row in sheet.iter_rows(min_row=3, values_only=True):
        if row and isinstance(row[2], int):
            out[row[2]] = (str(row[1] or "").strip(), str(row[9] or "").strip())
    return out


def _register(row: list[str], notes: dict[int, tuple[str, str]]) -> dict[str, Any] | None:
    """One map entry for a CSV row; None for a row that is left out."""
    _, path, _, unit_text, address, mb_type, scale, _ = row
    address = int(address)
    description, remark = notes.get(address, ("", ""))
    if "deprecated" in remark.lower() or mb_type.startswith("reserved"):
        return None
    reg: dict[str, Any] = {"address": address}
    values = _enum(unit_text)
    unit = "" if values else UNITS.get(unit_text, unit_text)
    if mb_type.startswith("INTERNAL"):
        if address not in INTERNAL:
            return None  # a backwards-compatibility register
        mb_type, internal_unit = INTERNAL[address]
        unit = unit if internal_unit is None else internal_unit
    if mb_type.startswith("string"):
        reg |= {"datatype": "string", "length": int(mb_type[7:-1])}
    else:
        reg["datatype"] = mb_type
        factor = Decimal(scale or "1")
        if factor != 1:
            reg["scale"] = float(1 / factor)
            values = None  # a scaled value has no labels
    if unit:
        reg["unit"] = unit
    if values:
        reg["values"] = values
    reg["description"] = ". ".join(t for t in (description, remark) if t)
    return reg


def build(csv_path: Path, xlsx: Path, commit: str) -> dict[str, dict[str, Any]]:
    """{class: map} for every device class in the CSV."""
    notes = _notes(xlsx)
    digest = hashlib.sha256(csv_path.read_bytes()).hexdigest()
    with csv_path.open(newline="") as f:
        rows = [r for r in csv.reader(f) if len(r) == 8]
    # (class, path) -> the widest register; a later row wins a tie.
    kept: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        reg = _register(row, notes)
        key = (row[0].rsplit(".", 1)[1], row[1])
        old = kept.get(key)
        if reg and (not old or WIDTH.get(reg["datatype"], 0) >= WIDTH.get(old["datatype"], 0)):
            kept[key] = reg
    maps: dict[str, dict[str, Any]] = {}
    for (cls, path), reg in kept.items():
        head, _, rest = path.strip("/").partition("/")
        event, name = (head, rest) if rest else (cls, head)
        entry = {"name": name.replace("/", "_"), **reg}
        doc = maps.setdefault(
            cls,
            {
                "name": f"victron_gx_{cls}",
                "description": f"Victron GX device (Modbus TCP), com.victronenergy.{cls}. "
                f"Generated from {REPO} attributes.csv at {commit[:7]} "
                f"(sha256 {digest[:12]}). Copyright (c) 2014 Victron Energy BV, MIT License. "
                "Read-only.",
                "device": {"address_base": 0},
                "events": {},
            },
        )
        doc["events"].setdefault(event, []).append(entry)
    for doc in maps.values():
        for event in doc["events"].values():
            event.sort(key=lambda r: r["address"])
    return dict(sorted(maps.items()))


def main() -> None:
    if len(sys.argv) != 5:
        sys.exit(__doc__)
    csv_path, xlsx, commit, out = (
        Path(sys.argv[1]),
        Path(sys.argv[2]),
        sys.argv[3],
        Path(sys.argv[4]),
    )
    out.mkdir(parents=True, exist_ok=True)
    for cls, doc in build(csv_path, xlsx, commit).items():
        text = json.dumps(doc, indent=2) + "\n"
        (out / f"gx_{cls}.json").write_text(text, encoding="utf-8")
        count = sum(len(e) for e in doc["events"].values())
        print(f"gx_{cls}.json: {len(doc['events'])} events, {count} registers")


if __name__ == "__main__":
    main()
