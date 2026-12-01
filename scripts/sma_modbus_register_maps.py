#!/usr/bin/env python3
"""Build a register map for one SMA device family from SMA's own register list.

Source: the per-device ZIPs on https://files.sma.de/downloads/ ("Modbus parameters
and measured values"). Each holds one HTML table, `modbuslist_en.html` (classic
devices) or `parameterlist_en.html` (ennexOS devices), read here by column title.

SMA Modbus profile (unit ID 3), as SMA's technical information states it:

- Addresses are sent as printed (the "- 1" offset is given for SunSpec only).
- Read with function code 3 or 4. Classic lists are mapped as holding registers;
  ennexOS lists as input registers, as SMA's ennexOS example reads them.
- Values are big-endian, high word first.
- FIXn is a decimal number with n decimal places: `scale` 10^-n. TEMP has one.
  The ennexOS lists print the same as a Resolution column, asserted here.
- NaN per type (0x8000, 0x8000 0000, 0xFFFF, 0xFFFF FFFF, 16777213 for tags,
  all zero for strings) becomes `invalid`.

What is kept:

- Read-only (RO) rows only. Rows for other unit IDs than 3 are left out.
- Configuration (a `...Cfg` name segment) and the network settings are left out.
- Where a value has a 32-bit and a 64-bit register, only the 64-bit one is kept.
- A name SMA lists at several addresses gets the address appended to each.

    <first name segment>/<rest>      Bat.ChaStt -> Bat/ChaStt

Usage:
    python scripts/sma_modbus_register_maps.py <list>.zip <map>.json
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

URL = "https://files.sma.de/downloads/"
LISTS = ("modbuslist_en.html", "parameterlist_en.html")
#: SMA type -> (datatype, registers, NaN)
TYPES = {
    "S16": ("int16", 1, 0x8000),
    "U16": ("uint16", 1, 0xFFFF),
    "S32": ("int32", 2, 0x8000_0000),
    "U32": ("uint32", 2, 0xFFFF_FFFF),
    "U64": ("uint64", 4, 0xFFFF_FFFF_FFFF_FFFF),
}
TAG_NAN = 16777213  # 0xFFFFFD, "Information not available"
#: Format -> decimal places. Formats not listed are not kept.
PLACES = {
    "FIX0": 0,
    "FIX1": 1,
    "FIX2": 2,
    "FIX3": 3,
    "FIX4": 4,
    "TEMP": 1,
    "TEMPERATURE": 1,
    "TAGLIST": 0,
    "RAW": 0,
    "FW": 0,
    "FW_VERSION": 0,
    "REV": 0,
    "DT": 0,
    "DATE_TIME": 0,
    "TM": 0,
    "Dauer": 0,
    "DURATION": 0,
    "UTF8": 0,
}
NOTES = {
    "FW": "Firmware version: bytes major (BCD), minor (BCD), build, release type",
    "FW_VERSION": "Firmware version: bytes major (BCD), minor (BCD), build, release type",
    "DT": "Seconds since 1970-01-01",
    "DATE_TIME": "Seconds since 1970-01-01",
    "TM": "UTC time",
}
UNITS = {"-": "", "Ohm": "Ω", "VAr": "var", "VArh": "varh", "DT": "s", "TM": "s"}
#: Minimum time between requests, from the technical information shipped with the list.
MIN_RATE = {"SMA-Modbus-general-TI-en-10.pdf": 10, "SMAModbus-ennexOS-TI-en-13.pdf": 1}
UNSAFE = re.compile(r"[^A-Za-z0-9_-]+")
TAG = re.compile(r"^(\d+):\s*(.+)$")
RANGE_UNIT = re.compile(r"^(?:-?[\d.]+(?: \.\. -?[\d.]+)?)? ?([^\s\d]\S*|)$")


class _Table(HTMLParser):
    """Rows of the list's table; a cell is its paragraphs, one per line."""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[str]] = []
        self.heads: list[str] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None
        self._head: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []
        elif tag in ("p", "br") and self._cell is not None:
            self._cell.append("\n")
        elif tag in ("h1", "h2", "p") and self._row is None:
            self._head = []

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self._cell is not None:
            lines = (" ".join(x.split()) for x in "".join(self._cell).split("\n"))
            self._row.append("\n".join(x for x in lines if x))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None
        elif tag in ("h1", "h2", "p") and self._head is not None:
            self.heads.append(" ".join("".join(self._head).split()))
            self._head = None

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)
        elif self._head is not None:
            self._head.append(data)


def _column(header: list[str], *titles: str) -> int:
    """Index of the one column whose title starts with one of `titles`."""
    hits = [i for i, h in enumerate(header) if h.lower().startswith(titles)]
    if len(hits) != 1:
        raise ValueError(f"column {titles}: {len(hits)} matches in {header}")
    return hits[0]


def _rows(table: _Table) -> list[dict[str, Any]]:
    """The list as rows of one shape, whichever layout it has."""
    header = [h.replace("\xa0", " ") for h in table.rows[0]]
    ennexos = "Unit ID" in header
    if ennexos:
        cols = {
            "address": _column(header, "sma modbus register address"),
            "type": _column(header, "sma modbus data type"),
            "format": _column(header, "sma modbus data format"),
            "access": _column(header, "sma modbus access"),
            "range": _column(header, "value range"),
            "name": _column(header, "channel"),
            "text": _column(header, "name"),
            "units": _column(header, "unit id"),
            "step": _column(header, "resolution"),
        }
    else:
        cols = {
            "address": _column(header, "register adress sma", "register adresse sma"),
            "count": _column(header, "number of contiguous sma"),
            "type": _column(header, "data type sma"),
            "format": _column(header, "data format sma"),
            "access": _column(header, "access sma"),
            "unit": _column(header, "unit"),
            "range": _column(header, "value range"),
            "name": _column(header, "object name sma", "objekt name sma"),
            "text": _column(header, "definition", "parameter name for speedwire"),
        }
    out = []
    for cells in table.rows[1:]:
        if len(cells) != len(header):
            raise ValueError(f"row of {len(cells)} cells, header has {len(header)}: {cells[:3]}")
        row = {k: cells[i].replace("\xa0", " ") for k, i in cols.items()}
        if not row["address"].isdigit():
            continue  # a SunSpec-only row
        row["address"] = int(row["address"])
        lines = row["range"].split("\n")
        row["values"] = dict(m.groups() for m in map(TAG.match, lines) if m)
        if ennexos:
            row["name"] = re.sub(r"^(Measurement|Parameter)\.", "", row["name"])
            row["count"] = TYPES.get(row["type"], ("", 0))[1]
            unit = RANGE_UNIT.match(row["range"])
            row["unit"] = unit.group(1) if unit else None  # None: a tag list, or not kept
            row["here"] = "3" in row["units"].split(" / ")
        else:
            row["count"] = int(row["count"])
            row["here"] = True
        out.append(row)
    return out


def _kept(row: dict[str, Any]) -> bool:
    """Whether a row belongs on a commissioning view of unit ID 3."""
    name = row["name"]
    return (
        row["access"] == "RO"
        and row["here"]
        and "." in name
        and row["format"] in PLACES
        and (row["type"] in TYPES or (row["type"] == "STR32" and row["count"] >= 8))
        and "Cfg" not in name
        and not name.startswith("Spdwr.")
    )


def _register(row: dict[str, Any]) -> dict[str, Any]:
    """One map entry (without its name) for a kept row."""
    fmt, places = row["format"], PLACES[row["format"]]
    reg: dict[str, Any] = {"address": row["address"]}
    if row["type"] == "STR32":
        return reg | {"datatype": "string", "length": row["count"], "invalid": [0]}
    datatype, count, nan = TYPES[row["type"]]
    if row["count"] != count:
        raise ValueError(f"{row['address']}: {row['type']} over {row['count']} registers")
    if "step" in row and row["step"] not in ("-", f"{10**-places:.{places}f}"):
        raise ValueError(f"{row['address']}: {fmt} with resolution {row['step']}")
    reg["datatype"] = datatype
    if places:
        reg["scale"] = float(f"1e-{places}")
    if row["unit"] is None and fmt != "TAGLIST":
        raise ValueError(f"{row['address']}: no unit in {row['range']!r}")
    unit = UNITS.get(row["unit"], row["unit"]) or UNITS.get(fmt, "")
    if unit:
        reg["unit"] = unit
    reg["invalid"] = [nan]
    if fmt == "TAGLIST":
        reg["invalid"] = [TAG_NAN, nan]
        values = {k: v for k, v in row["values"].items() if int(k) != TAG_NAN}
        if values:
            reg["values"] = values
    text = ". ".join(t for t in (row["text"].strip("-"), NOTES.get(fmt, "")) if t)
    if text:
        reg["description"] = text
    return reg


def build(zip_path: Path, name: str) -> dict[str, Any]:
    """The map for the register list inside `zip_path`."""
    with zipfile.ZipFile(zip_path) as z:
        members = [n for n in z.namelist() if n.endswith(LISTS)]
        if len(members) != 1:
            raise ValueError(f"expected one English list, found {members}")
        bundled = {Path(n).name for n in z.namelist()}
        table = _Table()
        table.feed(z.read(members[0]).decode("utf-8-sig"))
    rows = _rows(table)
    ennexos = "step" in rows[0]
    # address -> row; a row printed twice keeps the union of its tag lists.
    by_address: dict[int, dict[str, Any]] = {}
    for row in filter(_kept, rows):
        old = by_address.setdefault(row["address"], row)
        if (old["type"], old["format"], old["count"], old["name"]) != (
            row["type"], row["format"], row["count"], row["name"]
        ):  # fmt: skip
            raise ValueError(f"{row['address']}: listed twice with different definitions")
        old["values"] |= row["values"]
    by_name: dict[str, list[dict[str, Any]]] = {}
    for row in by_address.values():
        by_name.setdefault(row["name"], []).append(row)
    events: dict[str, list[dict[str, Any]]] = {}
    for obj, group in by_name.items():
        if any(r["type"] == "U64" for r in group):
            group = [r for r in group if r["type"] == "U64"]
        event, _, rest = obj.partition(".")
        for row in group:
            field = UNSAFE.sub("_", rest).strip("_")
            if len(group) > 1:
                field += f"_{row['address']}"
            kind = {"type": "input"} if ennexos else {}
            events.setdefault(event, []).append({"name": field, **kind, **_register(row)})
    for regs in events.values():
        regs.sort(key=lambda r: r["address"])
    title, devices = table.heads[0].replace("®", ""), table.heads[1]
    valid = table.heads[2].removeprefix("This list is valid from the following ")
    rights = next(h for h in table.heads if "Copyright" in h)
    rates = [v for k, v in MIN_RATE.items() if k in bundled]
    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    return {
        "name": name,
        "description": f"SMA {devices}, SMA Modbus profile (Modbus TCP, unit ID 3). Generated from "
        f'"{title}", {valid}, {URL}{zip_path.name} (sha256 {digest[:12]}). {rights}. '
        "Read-only.",
        "device": {
            "address_base": 0,
            "byte_order": "big",
            "min_rate": rates[0] if rates else 1 if ennexos else 10,
        },
        "events": dict(sorted(events.items())),
    }


def main() -> None:
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    zip_path, out = Path(sys.argv[1]), Path(sys.argv[2])
    doc = build(zip_path, f"sma_{out.stem}")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    count = sum(len(e) for e in doc["events"].values())
    print(f"{out.name}: {len(doc['events'])} events, {count} registers")


if __name__ == "__main__":
    main()
