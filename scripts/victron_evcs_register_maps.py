#!/usr/bin/env python3
"""Build the register map of a Victron EV Charging Station (direct Modbus TCP).

Source: Victron's `EVCS-Modbus-TCP-register-list-v<n>.xlsx`, sheet `Holding registers`
(https://www.victronenergy.com/upload/documents/EVCS-Modbus-TCP-register-list-v3.9.xlsx).
This is the charger's own Modbus server (unit ID 1), not the GX gateway's `evcharger`.

What the sheet settles, and what it leaves open:

- `Unit-id: 1`, holding registers. The address base is not stated; the numbers are
  used as wire addresses (`address_base` 0), as on Victron's GX register list.
- A 32-bit value is two rows, `<name> H` and `<name> L` (`(H * 65536 + L)`). They
  become one uint32 named `<name>`; the row order gives the word order (errors and
  warnings are printed low word first).
- Scales are free text in `Notes`: `kWh*100` is a register of value * 100, so the
  map scale is 1/100. `N - label` lists become value tables, and the two reboot
  reason registers take theirs from the `Reboot reason code` sheet.

What is kept (a commissioning view, read-only):

- Rows with access `R`, and the operating state in `KEEP_RW`. Settings are left out.
- The two string rows are left out: the sheet does not say which byte of a
  register holds the first character.

Usage:
    uv run --with openpyxl python scripts/victron_evcs_register_maps.py \\
        EVCS-Modbus-TCP-register-list-v3.9.xlsx zelos_extension_modbus/maps/victron
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

import openpyxl

URL = "https://www.victronenergy.com/upload/documents/"
#: R/W rows kept (read-only) because they are operating state, not settings.
KEEP_RW = {5009, 5010, 5016, 5017, 5099, 5129}
UNIT = re.compile(r"^(kWh|ms|°C|currency|[AVWs%])(?:\*(\d+))?(?![\w*])")
ENUM = re.compile(r"(?<![\w.])(\d+) - ([^,.\n]+)")


def clean(name: str) -> str:
    """The sheet's description as a trace field name."""
    return re.sub(r"[^A-Za-z0-9_-]+", "_", name).strip("_")


def parse_note(note: str) -> dict[str, Any]:
    """`unit` and `scale`, or `values`, from a Notes cell; {} when it has neither."""
    if note.startswith("Bitmask"):
        return {}  # "1 - active, 0 - not active" describes each bit, not the value
    if labels := ENUM.findall(note):
        return {"values": {k: v.strip() for k, v in labels if v.strip() != "Reserved"}}
    if m := UNIT.match(note):
        out: dict[str, Any] = {} if m[1] == "currency" else {"unit": m[1]}
        return out | ({"scale": 1 / int(m[2])} if m[2] else {})
    return {"unit": "s"} if "in seconds" in note else {}


def _rows(sheet: Any) -> list[dict[str, Any]]:
    """Typed rows of the register sheet, in sheet order."""
    out = []
    for address, name, kind, _, _, access, _, note in sheet.iter_rows(
        min_row=3, max_col=8, values_only=True
    ):
        if not kind or not access:
            continue  # unassigned
        first = int(str(address).split("-")[0].split(".")[0])
        out.append(
            {
                "address": first,
                "name": str(name).strip(),
                "type": kind,
                "access": access,
                "note": str(note or "").strip(),
            }
        )
    return out


def _reboot_reasons(sheet: Any) -> dict[str, dict[str, str]]:
    """{table title: {code: description}} from the `Reboot reason code` sheet."""
    rows = list(sheet.iter_rows(values_only=True))
    tables: dict[str, dict[str, str]] = {}
    for col, title in enumerate(rows[0]):
        if title:
            tables[title.lower()] = {
                str(int(r[col])): r[col + 1] for r in rows[2:] if r[col] is not None
            }
    return tables


def registers(workbook: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """Map entries, and the kept rows whose note gave no unit, scale or labels."""
    rows = _rows(workbook["Holding registers"])
    reasons = _reboot_reasons(workbook["Reboot reason code"])
    out, unparsed, skip = [], [], False
    for row, after in zip(rows, rows[1:] + [None], strict=True):
        if skip:
            skip = False
            continue
        if row["type"] == "string" or (row["access"] != "R" and row["address"] not in KEEP_RW):
            continue
        entry: dict[str, Any] = {"address": row["address"], "datatype": row["type"]}
        name, notes = row["name"], [row["note"]]
        stem, _, half = name.rpartition(" ")
        other = {"H": "L", "L": "H"}.get(half)
        if other and after and after["name"] == f"{stem} {other}":
            # Two halves of one value; the first row is the word at the lower address.
            name, skip = stem, True
            entry["datatype"] = "uint32"
            if half == "L":
                entry["byte_order"] = "big_swap"
            notes.append(after["note"])
        parsed = parse_note(notes[0]) or parse_note(notes[-1])
        table = reasons.get(name.lower().replace("last ", ""))
        if table:
            parsed = {"values": table}
        if not parsed:
            unparsed.append(f"{row['address']} {name}: {notes[0]!r}")
        # The note as printed, unless it is only the unit.
        text = " / ".join(dict.fromkeys(n for n in notes if n and not UNIT.fullmatch(n)))
        extra = {"description": " ".join(text.split())} if text else {}
        out.append({"name": clean(name), **entry, **parsed, **extra})
    return out, unparsed


def build(xlsx: Path) -> tuple[dict[str, Any], list[str]]:
    workbook = openpyxl.load_workbook(xlsx, read_only=True, data_only=True)
    version = [r[1] for r in workbook["Revision history"].iter_rows(values_only=True) if r[1]][-1]
    digest = hashlib.sha256(xlsx.read_bytes()).hexdigest()
    entries, unparsed = registers(workbook)
    doc = {
        "name": "victron_evcs",
        "description": "Victron Energy EV Charging Station (EVCS), direct Modbus TCP, unit ID 1, "
        f"holding registers. Generated from {xlsx.name} ({version}), {URL}{xlsx.name} "
        f"(sha256 {digest[:12]}). Read-only.",
        "device": {"address_base": 0},
        "events": {"Holding_registers": entries},
    }
    return doc, unparsed


def main() -> None:
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    xlsx, out = Path(sys.argv[1]), Path(sys.argv[2])
    doc, unparsed = build(xlsx)
    out.mkdir(parents=True, exist_ok=True)
    text = json.dumps(doc, indent=2) + "\n"
    (out / "evcs.json").write_text(text, encoding="utf-8")
    print(f"evcs.json: {len(doc['events']['Holding_registers'])} registers")
    for line in unparsed:
        print(f"  no unit, scale or labels: {line}")


if __name__ == "__main__":
    main()
