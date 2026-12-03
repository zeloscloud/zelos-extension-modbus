#!/usr/bin/env python3
"""Build register maps for the Woodward easYgen-3000XT from Woodward's protocol sheets.

Source: `Data_Protocol_<n>.xls`, published beside manual B37574 in
https://wss.woodward.com/manuals/PGC/easYgen-3000XT_series/easYgen-3100XT-3200XT-P1/06_Others/
One map per visualization data protocol (parameter 3184 selects it; 5010 is the
default). Protocols 5010 and 5016 share the sheet layout this script reads; 5003
has no topic rows, unnamed bit lists and blank sizes, so it is not built.

What the sheet and the manual settle:

- `Modbus-Address` is the address on the wire (manual 7.6: Modicon 450001 "may
  become bus address 50000"), read with function 3. `address_base` is 0.
- Big-endian; a 32-bit value has its high word at the lower address (manual 6.5.1.2).
- Scale `*N`: the register holds value * N, so the map scale is 1/N.
- A `Mask: xxxxh` row is one bit of the word above it.

What is kept (a commissioning view, read-only):

- Rows for model `All` only (the P1 controllers the sheet is published for).
- `Internal`, `configurable` (user-scaled analog) and setpoint rows are left out,
  as is a value whose unit follows a display setting.
- A 16-bit value whose format is set by exponent 3181/3182/3183 is left out: each
  has a fixed-scale 32-bit twin (`TWINS`), which is kept instead.
- Bit lists in `BITLISTS`, each its own event; J1939 values in `J1939`.
- Masks wider than one bit (FMI/OC) cannot be mapped and are left out, and with
  them the trouble-code SPNs they qualify.

Events are the sheet's Topic (plus Subtopic) or bit-list name; a field is the
sheet's description with characters outside `[A-Za-z0-9_-]` replaced by `_`.
Where a topic prints one name twice, the row under the sheet's "Int32 (Long)"
heading carries that heading as a suffix.

Usage:
    uv run --with xlrd python scripts/woodward_easygen_register_maps.py \\
        Data_Protocol_5010.xls Data_Protocol_5016.xls zelos_extension_modbus/maps/woodward
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import xlrd

URL = (
    "https://wss.woodward.com/manuals/PGC/easYgen-3000XT_series/easYgen-3100XT-3200XT-P1/06_Others/"
)
SIZES = {"int16", "uint16", "int32", "uint32"}
UNITS = {"days": "d"}
#: 16-bit value scaled by an exponent register -> index of its fixed-scale 32-bit twin.
TWINS = {
    246: 135, 247: 136, 248: 108, 249: 109, 250: 110, 251: 114, 252: 115, 253: 116,
    255: 111, 256: 112, 257: 113, 254: 182, 258: 140, 259: 150, 260: 118, 261: 119,
    262: 120, 263: 121, 264: 122, 265: 123, 266: 134, 301: 289, 302: 290, 303: 291,
}  # fmt: skip
#: The exponents: only the dropped 16-bit copies use them.
EXPONENTS = {3181, 3182, 3183}
#: Setpoints are left out (the 5010 and 5016 sheets disagree on their scale).
SETPOINT = re.compile(r"set ?point", re.I)
#: Value rows with no Scale cell that are plain numbers.
UNSCALED = {10202}
#: Bit lists kept, by index: ControlBits1-3, Alarm General, Alarms 1 and 2,
#: Alarms Gen, Alarms Gen 1, Alarms Mains, Alarms AI 1 (latched).
BITLISTS = {4153, 4154, 4155, 10131, 10133, 10149, 10134, 10138, 10135, 10136}
#: J1939 values kept, by index (the sheets list well over a hundred).
J1939 = {15308, 15202, 15309, 15205, 15307, 15206, 15208, 15214, 15215, 15312, 15201}
#: Subtopics left out whole.
SKIP_SUBTOPICS = ("Active Diagnostic Trouble Code", "Especially Failure Codes", "Lamp Status")
#: Topics left out whole (5016): cylinder temperatures, load-share and LS5 detail.
SKIP_TOPICS = ("Miscellenous", "LS5", "LSx")
ENUM_LINE = re.compile(r"^(\d+)=\S+\s+-\s+(.+)$")
MASK = re.compile(r"^Mask:?\s*([0-9A-Fa-f]{4})h$")
UNSAFE = re.compile(r"[^A-Za-z0-9_-]+")


def safe(text: str) -> str:
    """A name the trace layer keeps as is."""
    return UNSAFE.sub("_", text).strip("_")


@dataclass
class Row:
    """One addressed row of the sheet, with the mask rows under it."""

    address: int
    size: str
    index: int | None
    text: str
    unit: str
    scale: str
    model: str
    topic: str
    subtopic: str
    long: bool  # under the sheet's "Int32 (Long)" heading
    bits: list[tuple[str, str, str]] = field(default_factory=list)  # (text, scale, model)


def _cell(value: Any) -> str:
    if isinstance(value, float) and value == int(value):
        value = int(value)
    return str(value).strip()


def read_sheet(path: Path) -> tuple[int, list[Row]]:
    """(protocol number, addressed rows) of a protocol sheet."""
    sheet = xlrd.open_workbook(path).sheet_by_index(0)
    header = [_cell(c) for c in sheet.row_values(0)]
    col = {
        name: header.index(name)
        for name in ("Modbus-Address", "Size", "Index", "Description", "Unit", "Scale", "Model")
    }
    rows: list[Row] = []
    topic = subtopic = ""
    long = False
    for r in range(1, sheet.nrows):
        cells = sheet.row_values(r)
        cell = {name: _cell(cells[i]) for name, i in col.items()}
        model = " ".join(cell["Model"].split())
        address = cells[col["Modbus-Address"]]
        if isinstance(address, float):
            rows.append(
                Row(
                    int(address),
                    cell["Size"],
                    int(cell["Index"]) if cell["Index"] else None,
                    cell["Description"],
                    cell["Unit"],
                    cell["Scale"],
                    model,
                    topic,
                    subtopic,
                    long,
                )
            )
        elif _cell(address):
            title = _cell(address)
            if title.startswith("Topic "):
                topic, subtopic = title[6:].strip(), ""
            elif title.startswith("Subtopic "):
                subtopic = title[9:].strip()
            elif title == "Int32 (Long)":
                long = True
            elif "Diagnostic Trouble Code" not in title:
                raise ValueError(f"{path.name} row {r + 1}: unknown heading {title!r}")
        elif any(_cell(c) for c in cells):
            if not rows:
                raise ValueError(f"{path.name} row {r + 1}: mask row before any address")
            rows[-1].bits.append((cell["Description"], cell["Scale"], model))
    first = re.fullmatch(r"Protocoll?-ID, always (\d+)", rows[0].text)
    if not first or rows[0].address != 50000:
        raise ValueError(f"{path.name}: first row is not the protocol ID at 50000")
    return int(first[1]), rows


def _scale(row: Row) -> float | None:
    """Map scale of a kept value row; None for 1."""
    if not row.scale and (row.index in UNSCALED or row.address == 50000):
        return None
    match = re.fullmatch(r"\*(1|10|100|1000)", row.scale)
    if not match:
        raise ValueError(f"{row.address} {row.text!r}: unknown scale {row.scale!r}")
    return None if match[1] == "1" else 1 / int(match[1])


def _bit(mask: str, where: str) -> int:
    match = MASK.fullmatch(mask)
    value = int(match[1], 16) if match else 0
    if value == 0 or value & (value - 1):
        raise ValueError(f"{where}: {mask!r} is not a one-bit mask")
    return value.bit_length() - 1


def _control_mode(row: Row) -> list[dict[str, Any]]:
    """The one-hot control mode (mask 000Fh): one bit per `n=NAME - label` line."""
    text = next(
        t
        for t in [row.text, *(b[0] for b in row.bits)]
        if t.startswith(("Control mode", "BITGROUP Control mode"))
    )
    out = []
    for line in text.splitlines()[1:]:
        value, label = ENUM_LINE.fullmatch(line.strip()).groups()
        if int(value) not in (1, 2, 4, 8):
            raise ValueError(f"{row.address}: control mode {line!r} is outside mask 000Fh")
        bit = int(value).bit_length() - 1
        description = f"Control mode {line.strip()}"
        out.append(
            {"name": safe(label), "address": row.address, "bit": bit, "description": description}
        )
    if len(out) != 4:
        raise ValueError(f"{row.address}: expected four control modes")
    return out


def build(path: Path) -> tuple[int, dict[str, Any]]:
    """(protocol, map) for one protocol sheet."""
    protocol, rows = read_sheet(path)
    by_index = {r.index: r for r in rows if r.index is not None and r.size in ("int32", "uint32")}
    events: dict[str, list[dict[str, Any]]] = {}
    kept_index: set[int] = set()
    for row in rows:
        head = row.text.splitlines()[0].strip() if row.text else ""
        if "Control mode" in head or any(b[0].startswith("Control mode") for b in row.bits):
            events.setdefault(safe(row.topic), []).extend(_control_mode(row))
            continue
        if head.startswith(("BITLIST", "BITGROUP")) or row.bits:
            if row.index not in BITLISTS:
                continue
            name = head.removeprefix("BITLIST").strip()
            if not name:
                raise ValueError(f"{row.address}: bit list {row.index} has no name")
            fields = events.setdefault(safe(name), [])
            for text, mask, model in row.bits:
                if text == "Internal" or model != "All":
                    continue
                bit = _bit(mask, f"{row.address} {text!r}")
                description = f"{text}. {name}, ID {row.index}, mask {1 << bit:04X}h"
                fields.append(
                    {
                        "name": safe(text),
                        "address": row.address,
                        "bit": bit,
                        "description": description,
                    }
                )
            continue
        if row.address != 50000 and (head == "Internal" or row.model != "All"):
            continue
        if row.index in EXPONENTS or SETPOINT.search(head):
            continue
        if row.scale == "configurable" or "\n" in row.unit or row.topic in SKIP_TOPICS:
            continue  # user-scaled, or a unit that follows a display setting
        if any(s in row.subtopic for s in SKIP_SUBTOPICS):
            continue
        if row.scale.startswith("format defined by index"):
            twin = by_index.get(TWINS.get(row.index))
            if twin is None or twin.model != "All":
                raise ValueError(f"{row.address} {head!r}: no 32-bit twin")
            continue
        if row.subtopic == "Values" and row.index not in J1939:
            continue
        if row.index in kept_index:
            continue  # the sheet lists the value twice
        if row.size not in SIZES:
            raise ValueError(f"{row.address} {head!r}: unknown size {row.size!r}")
        name = head.split(", please refer")[0]
        reg: dict[str, Any] = {"name": safe(name), "address": row.address, "datatype": row.size}
        if scale := _scale(row):
            reg["scale"] = scale
        if unit := UNITS.get(row.unit, row.unit):
            reg["unit"] = unit
        reg["description"] = head + (f". ID {row.index}" if row.index else "")
        if row.index:
            kept_index.add(row.index)
        fields = events.setdefault(
            safe(f"{row.topic} {row.subtopic}") or f"Protocol_{protocol}", []
        )
        if row.long and any(f["name"] == reg["name"] for f in fields):
            reg["name"] += "_Int32_Long"  # 5016 prints one name for a % and a kW value
        fields.append(reg)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return protocol, {
        "name": f"woodward_easygen_3000xt_{protocol}",
        "description": f"Woodward easYgen-3000XT genset control (easYgen-3100XT-P1, 3200XT-P1), "
        f"Modbus RTU/TCP data protocol {protocol} (parameter 3184; 5010 is the default). "
        f"Generated from Woodward {path.name} (no revision printed; published in the "
        f"documentation folder of manual B37574 revision U, release 2.17-0): {URL}{path.name} "
        f"(sha256 {digest[:12]}). © 2025 Woodward GmbH. All rights reserved. Read-only.",
        "device": {"address_base": 0, "max_read_gap": 125},
        "events": {
            e: sorted(regs, key=lambda r: (r["address"], -r.get("bit", 0)))
            for e, regs in events.items()
            if regs
        },
    }


def main() -> None:
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    out = Path(sys.argv[-1])
    out.mkdir(parents=True, exist_ok=True)
    for sheet in sys.argv[1:-1]:
        protocol, doc = build(Path(sheet))
        target = out / f"easygen_3000xt_{protocol}.json"
        target.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        count = sum(len(e) for e in doc["events"].values())
        print(f"{target.name}: {len(doc['events'])} events, {count} registers")


if __name__ == "__main__":
    main()
